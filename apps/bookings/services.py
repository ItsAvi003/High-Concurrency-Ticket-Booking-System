"""
Booking a seat safely when many people try to buy it at the same moment.

The race we must prevent ("check-then-act"):

    request A: SELECT seat 7 -> available
    request B: SELECT seat 7 -> available        <- both checks pass
    request A: UPDATE seat 7 -> held; INSERT booking
    request B: UPDATE seat 7 -> held; INSERT booking   <- seat sold twice

Two strategies, chosen by settings.BOOKING_LOCK_STRATEGY:

PESSIMISTIC (assume conflicts will happen; prevent them)
    SELECT ... FOR UPDATE locks the seat row until our transaction ends. B's SELECT
    blocks until A commits, then sees status=held and gets a clean 409.
    + Simple to reason about, no retries.
    - Requests for the same seat queue up and hold a DB connection while waiting.

OPTIMISTIC (assume conflicts are rare; detect them)
    Read without locking, remember `version`, then
    UPDATE ... SET version = version + 1 WHERE id = 7 AND version = <what we read>.
    If 0 rows changed, someone else wrote first: re-read and decide again.
    + No waiting on locks; great when contention is low.
    - Losers do wasted work and retry; every writer must bump `version`.

Either way, the partial unique index booking_one_active_per_seat (Phase 2) is the
final guarantee: if this code ever had a bug, Postgres still refuses a second active
booking for the seat.

Holds: a booking starts PENDING and owns the seat until hold_expires_at. Whether a hold is
live is decided by that column alone, at the moment someone asks:

    Redis (holds.py)    fast early "no". Optional.
    Celery sweeper      tidies expired holds so the seat map is accurate. Optional.
    Postgres            the answer. A buyer who finds an expired hold retires it on the
                        spot, so seats stay sellable even if Redis and Celery are both down.
"""

import logging

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework.exceptions import NotFound

from apps.bookings import holds
from apps.bookings.exceptions import (
    BookingNotCancellable,
    EventNotBookable,
    SeatContended,
    SeatUnavailable,
    TicketLimitReached,
)
from apps.bookings.models import Booking
from apps.events.models import Event, Seat

logger = logging.getLogger(__name__)

PESSIMISTIC = "pessimistic"
OPTIMISTIC = "optimistic"

TICKET_LIMIT_LOCK = 1001  # advisory lock namespace, see _enforce_ticket_limit


def book_seat(*, user, seat_id: int) -> Booking:
    """
    Entry point used by the API. Call it outside any transaction: the strategy functions
    must have committed before the Redis key is promoted.
    """
    claim = holds.try_claim(seat_id)
    if claim.taken:
        raise SeatUnavailable()  # rejected without using a database connection

    try:
        booking = _book_with_configured_strategy(user=user, seat_id=seat_id)
    except Exception:
        # We lost in Postgres, or something failed: don't let our claim block others.
        if claim.token:
            holds.release_claim(seat_id, claim.token)
        raise

    if claim.token:
        holds.promote(seat_id, claim.token, booking)
    return booking


def _book_with_configured_strategy(*, user, seat_id: int) -> Booking:
    strategy = settings.BOOKING_LOCK_STRATEGY
    if strategy == PESSIMISTIC:
        return book_seat_pessimistic(user=user, seat_id=seat_id)
    if strategy == OPTIMISTIC:
        return book_seat_optimistic(user=user, seat_id=seat_id)
    raise ValueError(f"Unknown BOOKING_LOCK_STRATEGY: {strategy!r}")


# --- Pessimistic ------------------------------------------------------------------------


@transaction.atomic
def book_seat_pessimistic(*, user, seat_id: int) -> Booking:
    # Per-user lock before the seat lock: see _enforce_ticket_limit for the order.
    _enforce_ticket_limit(user=user, event_id=_event_id_of(seat_id))
    try:
        seat = (
            Seat.objects.select_related("event")
            # FOR UPDATE OF <seat table> only. Without of=("self",), Postgres would also
            # lock the JOINed event row, and every booking for the event would queue
            # behind one lock even for different seats.
            .select_for_update(of=("self",))
            .get(pk=seat_id)
        )
    except Seat.DoesNotExist:
        raise NotFound("Seat not found.") from None

    # From here until COMMIT, no other transaction can lock, update or delete this seat.
    _ensure_event_open(seat.event)
    stale_hold = _find_stale_hold_or_raise(seat)
    Seat.objects.filter(pk=seat.pk).update(status=Seat.Status.HELD, version=F("version") + 1)
    return _create_booking(user=user, seat=seat, stale_hold=stale_hold)


# --- Optimistic -------------------------------------------------------------------------


def book_seat_optimistic(*, user, seat_id: int) -> Booking:
    max_attempts = settings.BOOKING_OPTIMISTIC_MAX_ATTEMPTS
    for attempt in range(1, max_attempts + 1):
        seat = _read_seat(seat_id)  # plain SELECT, no lock
        _ensure_event_open(seat.event)
        stale_hold = _find_stale_hold_or_raise(seat)  # someone has it? fail fast with 409

        with transaction.atomic():
            _enforce_ticket_limit(user=user, event_id=seat.event_id)
            # The compare-and-swap. Postgres evaluates the WHERE against the latest
            # committed row (waiting briefly if another UPDATE on this row is in flight),
            # so only one of several concurrent writers can match version=<old>.
            updated = Seat.objects.filter(pk=seat.pk, version=seat.version).update(
                status=Seat.Status.HELD, version=F("version") + 1
            )
            if updated == 1:
                return _create_booking(user=user, seat=seat, stale_hold=stale_hold)

        # 0 rows: the seat changed since we read it (held, repriced, ...). Loop and
        # re-read; usually the next read shows it's held and we return a clean 409.
        logger.info(
            "optimistic booking conflict",
            extra={"seat_id": seat_id, "attempt": attempt, "read_version": seat.version},
        )

    raise SeatContended()


def _read_seat(seat_id: int) -> Seat:
    try:
        return Seat.objects.select_related("event").get(pk=seat_id)
    except Seat.DoesNotExist:
        raise NotFound("Seat not found.") from None


# --- Shared -----------------------------------------------------------------------------


def _event_id_of(seat_id: int) -> int:
    event_id = Seat.objects.filter(pk=seat_id).values_list("event_id", flat=True).first()
    if event_id is None:
        raise NotFound("Seat not found.")
    return event_id


def _enforce_ticket_limit(*, user, event_id: int) -> None:
    """
    At most BOOKING_MAX_TICKETS_PER_EVENT live holds plus paid tickets per user per event,
    so one account can't hold every seat for 10 minutes at a time.

    Count-then-insert is the check-then-act race from Phase 3 again: parallel requests from
    one user would all count 5 and all insert. A transaction-scoped advisory lock on the
    user makes their bookings take turns; other users are unaffected. Postgres releases it
    at COMMIT or ROLLBACK, like a row lock.

    Lock order for booking is therefore: user (advisory) -> seat -> booking. Nothing that
    holds a seat lock ever waits for this one, so the order can't form a cycle.
    """
    with connection.cursor() as cursor:
        # Two-key form: the first number is a namespace, so other advisory locks in the
        # app can't collide with "user 42".
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [TICKET_LIMIT_LOCK, user.pk])
    tickets = Booking.objects.filter(user=user, seat__event_id=event_id).filter(
        Q(status=Booking.Status.CONFIRMED)
        | Q(status=Booking.Status.PENDING, hold_expires_at__gt=timezone.now())
    )
    if tickets.count() >= settings.BOOKING_MAX_TICKETS_PER_EVENT:
        raise TicketLimitReached()


def _ensure_event_open(event: Event) -> None:
    if event.status != Event.Status.PUBLISHED or event.starts_at <= timezone.now():
        raise EventNotBookable()


def _find_stale_hold_or_raise(seat: Seat) -> Booking | None:
    """
    Is this seat free? Raises if someone really has it. Otherwise returns None, or the
    expired hold standing in the way, which _create_booking must retire.
    """
    if seat.status == Seat.Status.AVAILABLE:
        return None
    if seat.status == Seat.Status.BOOKED:
        raise SeatUnavailable()

    hold = Booking.objects.filter(seat=seat, status=Booking.Status.PENDING).first()
    if hold is None:
        # The seat says held but no booking owns it. Bookings are the truth, so treat it as
        # free: the unique index still protects us. Under the row lock, only a manual edit or
        # a bug gets here. An optimistic read can also see it briefly, if the hold ended
        # between our two queries; its version check then fails and it re-reads.
        logger.warning("held seat has no pending booking", extra={"seat_id": seat.pk})
        return None
    if not hold.hold_expired:
        raise SeatUnavailable()
    return hold


def _create_booking(*, user, seat: Seat, stale_hold: Booking | None) -> Booking:
    # Runs inside the caller's transaction, right after the seat UPDATE succeeded, so this
    # request has the seat row locked. Every writer of a pending booking's status locks that
    # row first, so nobody can pay for or cancel the stale hold while we retire it.
    if stale_hold is not None:
        # Must come before the INSERT, or the partial unique index would reject it.
        Booking.objects.filter(pk=stale_hold.pk, status=Booking.Status.PENDING).update(
            status=Booking.Status.EXPIRED, updated_at=timezone.now()
        )
    try:
        with transaction.atomic():  # savepoint, so a failure here can be handled cleanly
            return Booking.objects.create(user=user, seat=seat, amount=seat.price)
    except IntegrityError:
        # Only reachable if the locking above is broken or some other code path booked
        # the seat without updating Seat.status. The DB index saved us; make it loud.
        logger.error("partial unique index blocked a double booking", extra={"seat_id": seat.pk})
        raise SeatUnavailable() from None


# --- Cancel -----------------------------------------------------------------------------


def cancel_booking(*, booking: Booking) -> Booking:
    """
    Cancel a pending booking and free its seat. The Redis key goes after the commit: if we
    crash in between, the key's TTL removes it, and until then the seat gets false 409s.
    """
    with transaction.atomic():
        booking, seat_released = _cancel_in_transaction(booking)
    if seat_released:
        holds.release_booking(booking.seat_id, booking.pk)
    return booking


def _cancel_in_transaction(booking: Booking) -> tuple[Booking, bool]:
    """
    Locks the SEAT first, then the booking: the same order book_seat_pessimistic uses
    (seat, then the new booking row). Taking locks in one global order is what prevents
    deadlocks between a booking and a cancel touching the same seat.
    """
    seat = (
        Seat.objects.select_related("event").select_for_update(of=("self",)).get(pk=booking.seat_id)
    )
    booking = Booking.objects.select_for_update().get(pk=booking.pk)  # fresh, locked copy

    if booking.status == Booking.Status.CANCELLED:
        return booking, False  # idempotent: cancelling twice is not an error
    if booking.status == Booking.Status.EXPIRED:
        # The seat may belong to someone else by now, so it must not be touched.
        raise BookingNotCancellable("This hold has already expired.")
    if booking.status != Booking.Status.PENDING:
        # Confirmed (paid) bookings need a refund flow: Phase 5.
        raise BookingNotCancellable("Paid bookings can't be cancelled yet.")
    if seat.event.starts_at <= timezone.now():
        raise BookingNotCancellable("The event has already started.")

    booking.status = Booking.Status.CANCELLED
    booking.save(update_fields=["status", "updated_at"])
    Seat.objects.filter(pk=seat.pk).update(status=Seat.Status.AVAILABLE, version=F("version") + 1)
    return booking, True


# --- Expiry -----------------------------------------------------------------------------


def release_expired_holds(*, batch_size: int = 500) -> int:
    """
    Expire overdue holds and put their seats back on sale. Returns how many were released.

    One short transaction per booking, so a crash loses nothing already done and a worker
    never holds many seat locks at once. Safe to run concurrently with itself and with
    buyers, because everything is re-checked under the seat lock. A backlog bigger than
    batch_size drains across sweeps.
    """
    overdue = Booking.objects.filter(
        status=Booking.Status.PENDING, hold_expires_at__lte=timezone.now()
    ).order_by("hold_expires_at")
    released = 0
    for booking_id, seat_id in overdue.values_list("pk", "seat_id")[:batch_size]:
        if _release_one_expired_hold(booking_id, seat_id):
            holds.release_booking(seat_id, booking_id)
            released += 1
    if released:
        logger.info("released expired holds", extra={"released": released})
    return released


def _release_one_expired_hold(booking_id: int, seat_id: int) -> bool:
    with transaction.atomic():
        # skip_locked: a buyer has this seat locked right now and will deal with the hold
        # itself. The sweeper should never queue behind real customers.
        seat = Seat.objects.select_for_update(skip_locked=True).filter(pk=seat_id).first()
        if seat is None:
            return False
        booking = Booking.objects.select_for_update().get(pk=booking_id)
        # What we listed may be out of date: paid, cancelled or expired since then.
        if not booking.hold_expired:
            return False
        booking.status = Booking.Status.EXPIRED
        booking.save(update_fields=["status", "updated_at"])
        Seat.objects.filter(pk=seat_id).update(
            status=Seat.Status.AVAILABLE, version=F("version") + 1
        )
    return True
