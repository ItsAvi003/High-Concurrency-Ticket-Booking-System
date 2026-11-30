"""
Check the booking invariants across the whole database. Run after a load test; exits with
status 1 if anything is wrong, so it can gate a pipeline.

    python manage.py check_integrity
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

# Each query returns the number of rows that break one invariant. All must be 0.
CHECKS = [
    (
        "seats with more than one active booking",
        """
        SELECT COUNT(*) FROM (
            SELECT seat_id FROM bookings_booking
            WHERE status IN ('pending', 'confirmed')
            GROUP BY seat_id HAVING COUNT(*) > 1
        ) doubled
        """,
    ),
    (
        "booked seats without a confirmed booking",
        """
        SELECT COUNT(*) FROM events_seat s
        WHERE s.status = 'booked' AND NOT EXISTS (
            SELECT 1 FROM bookings_booking b WHERE b.seat_id = s.id AND b.status = 'confirmed')
        """,
    ),
    (
        "confirmed bookings whose seat isn't booked",
        """
        SELECT COUNT(*) FROM bookings_booking b JOIN events_seat s ON s.id = b.seat_id
        WHERE b.status = 'confirmed' AND s.status <> 'booked'
        """,
    ),
    (
        "pending bookings whose seat isn't held",
        """
        SELECT COUNT(*) FROM bookings_booking b JOIN events_seat s ON s.id = b.seat_id
        WHERE b.status = 'pending' AND s.status <> 'held'
        """,
    ),
    (
        "confirmed bookings without a captured payment",
        """
        SELECT COUNT(*) FROM bookings_booking b
        LEFT JOIN payments_payment p ON p.booking_id = b.id
        WHERE b.status = 'confirmed' AND (p.id IS NULL OR p.status <> 'captured')
        """,
    ),
    (
        "captured payments whose booking isn't confirmed",
        """
        SELECT COUNT(*) FROM payments_payment p JOIN bookings_booking b ON b.id = p.booking_id
        WHERE p.status = 'captured' AND b.status <> 'confirmed'
        """,
    ),
    (
        "users over the per-event ticket limit",
        """
        SELECT COUNT(*) FROM (
            SELECT b.user_id, s.event_id FROM bookings_booking b
            JOIN events_seat s ON s.id = b.seat_id
            WHERE b.status = 'confirmed'
               OR (b.status = 'pending' AND b.hold_expires_at > now())
            GROUP BY b.user_id, s.event_id HAVING COUNT(*) > %s
        ) over_limit
        """,
    ),
]


class Command(BaseCommand):
    help = "Verify booking, seat and payment invariants; exit 1 on any violation."

    def handle(self, *args, **options):
        from django.conf import settings

        failures = 0
        with connection.cursor() as cursor:
            for label, sql in CHECKS:
                params = [settings.BOOKING_MAX_TICKETS_PER_EVENT] if "%s" in sql else []
                cursor.execute(sql, params)
                count = cursor.fetchone()[0]
                failures += count
                self.stdout.write(f"{'OK  ' if count == 0 else 'FAIL'} {label}: {count}")
            cursor.execute(
                "SELECT status, COUNT(*) FROM bookings_booking GROUP BY status ORDER BY status"
            )
            summary = ", ".join(f"{n} {status}" for status, n in cursor.fetchall())
        self.stdout.write(f"bookings: {summary or 'none'}")
        if failures:
            raise CommandError(f"{failures} integrity violation(s)")
