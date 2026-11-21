"""
EXPLAIN ANALYZE the hot queries and print how long each really took.

    docker compose run --rm -e DATABASE_URL=postgres://booking:booking@db:5432/booking_perf \
        web python manage.py perf_report [--runs 7] [--plans]

Each query runs `runs` times; the table shows the median execution time (the first runs warm
Postgres's cache, so the median reflects steady state), the planning time, and the plan's
top-level access path. --plans prints the full plan of each.

Some rows compare two ways of writing the same query (marked old/new), so the improvement
of a code change is measured on the same data and the same indexes. Index improvements are
measured by running the report before and after the index migrations.
"""

import statistics
import time

from django.core.management.base import BaseCommand
from django.db import connection
from django.db.models import BooleanField, Count, OuterRef, Q, Subquery
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.bookings.models import Booking
from apps.events.models import Event, Seat


def _upcoming():
    return Event.objects.publicly_visible().select_related("venue").order_by("starts_at", "id")


def listing_group_by_counts():
    """The Phase 2 version: COUNT over a join, grouped per event."""
    return _upcoming().annotate(
        total_seats=Count("seats"),
        available_seats=Count("seats", filter=Q(seats__status=Seat.Status.AVAILABLE)),
    )[:20]


def _count_seats(**filters):
    seats = (
        Seat.objects.filter(event=OuterRef("pk"), **filters)
        .order_by()
        .values("event")
        .annotate(n=Count("pk"))
        .values("n")
    )
    return Coalesce(Subquery(seats), 0)


def listing_subquery_counts():
    """Counts as correlated subqueries: computed only for the rows the LIMIT keeps."""
    return _upcoming().annotate(
        total_seats=_count_seats(),
        available_seats=_count_seats(status=Seat.Status.AVAILABLE),
    )[:20]


def listing_as_the_app_builds_it():
    return _upcoming().with_seat_counts()[:20]


def listing_offset_page(page=100):
    return _upcoming().with_seat_counts()[(page - 1) * 20 : page * 20]


def listing_keyset_page(page=100):
    # The same page, reached by "rows after the last one of page 99" instead of "skip 1980".
    last = _upcoming().values_list("starts_at", "id")[(page - 1) * 20 - 1]
    after = RawSQL(
        '("events_event"."starts_at", "events_event"."id") > (%s, %s)',
        list(last),
        output_field=BooleanField(),
    )
    return _upcoming().with_seat_counts().filter(after)[:20]


def hold_sweep():
    return Booking.objects.filter(
        status=Booking.Status.PENDING, hold_expires_at__lte=timezone.now()
    ).order_by("hold_expires_at")[:500]


def busiest_users_bookings():
    # Find the user first, in its own query: only the page query below is what the app runs.
    user_id = (
        Booking.objects.values_list("user", flat=True)
        .annotate(n=Count("pk"))
        .order_by("-n")
        .first()
    )
    return (
        Booking.objects.filter(user_id=user_id)
        .select_related("seat__event")
        .order_by("-created_at", "-id")[:20]
    )


def seat_map_available():
    event_id = Event.objects.publicly_visible().order_by("pk").values_list("pk", flat=True)[0]
    return Seat.objects.filter(event_id=event_id, status=Seat.Status.AVAILABLE).order_by(
        "row_number", "number"
    )[:200]


QUERIES = [
    ("listing page 1 (old: GROUP BY counts)", listing_group_by_counts),
    ("listing page 1 (new: subquery counts)", listing_subquery_counts),
    ("listing page 1 (as the app runs it)", listing_as_the_app_builds_it),
    ("listing page 100 (OFFSET 1980)", listing_offset_page),
    ("listing page 100 (keyset)", listing_keyset_page),
    ("listing COUNT(*) for page numbers", None),  # handled specially below
    ("hold sweep (500 overdue)", hold_sweep),
    ("busiest user's bookings", busiest_users_bookings),
    ("seat map, available seats", seat_map_available),
]


def _explain(sql: str, params) -> dict:
    with connection.cursor() as cursor:
        cursor.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}", params)
        return cursor.fetchone()[0][0]


def _access_path(node: dict) -> str:
    """The first node that touches a table or index: the interesting part of the plan."""
    if "Relation Name" in node or "Index Name" in node:
        target = node.get("Index Name") or node.get("Relation Name")
        return f"{node['Node Type']} on {target}"
    for child in node.get("Plans", []):
        found = _access_path(child)
        if found:
            return found
    return node["Node Type"]


def _plan_text(sql: str, params) -> str:
    with connection.cursor() as cursor:
        cursor.execute(f"EXPLAIN (ANALYZE, BUFFERS) {sql}", params)
        return "\n".join(row[0] for row in cursor.fetchall())


class Command(BaseCommand):
    help = "EXPLAIN ANALYZE the hot queries and print their execution times."

    def add_arguments(self, parser):
        parser.add_argument("--runs", type=int, default=7)
        parser.add_argument("--plans", action="store_true")
        parser.add_argument(
            "--endpoints", action="store_true", help="Also time GET /events/, cached and not."
        )

    def handle(self, *args, runs, plans, endpoints, **options):
        self._queries(runs, plans)
        if endpoints:
            self._endpoints(runs)

    def _endpoints(self, runs):
        """
        The whole request in-process (routing, view, serializer, JSON), without the network.
        "cold" gives each request a fresh cache version, so every one is a miss.
        """
        from django.test import Client

        from apps.events.cache import bump_listing_version

        client = Client(HTTP_HOST="localhost")
        url = "/api/v1/events/?page_size=20"
        self.stdout.write(f"\n{'GET ' + url:<40} {'median ms':>9} {'p95 ms':>8}  X-Cache")
        self.stdout.write("-" * 70)
        for label, invalidate in (("cold (database)", True), ("warm (Redis)", False)):
            client.get(url)  # warm up imports and connections
            timings, outcome = [], ""
            for _ in range(max(runs, 20)):
                if invalidate:
                    bump_listing_version()
                started = time.perf_counter()
                response = client.get(url)
                timings.append((time.perf_counter() - started) * 1000)
                outcome = response["X-Cache"]
            timings.sort()
            p95 = timings[int(len(timings) * 0.95) - 1]
            median = statistics.median(timings)
            self.stdout.write(f"{label:<40} {median:>9.2f} {p95:>8.2f}  {outcome}")

    def _queries(self, runs, plans):
        counts = {
            "events": Event.objects.count(),
            "seats": Seat.objects.count(),
            "bookings": Booking.objects.count(),
        }
        self.stdout.write(
            "data: "
            + ", ".join(f"{n:,} {name}" for name, n in counts.items())
            + f"; {runs} runs each\n"
        )
        self.stdout.write(f"{'query':<40} {'exec ms':>9} {'plan ms':>8}  access path")
        self.stdout.write("-" * 110)
        for label, build in QUERIES:
            if build is None:
                inner, params = _upcoming().query.sql_with_params()
                sql = f"SELECT COUNT(*) FROM ({inner}) AS page_count"
            else:
                sql, params = build().query.sql_with_params()
            results = [_explain(sql, params) for _ in range(runs)]
            execution = statistics.median(r["Execution Time"] for r in results)
            planning = statistics.median(r["Planning Time"] for r in results)
            path = _access_path(results[-1]["Plan"])
            self.stdout.write(f"{label:<40} {execution:>9.2f} {planning:>8.2f}  {path}")
            if plans:
                self.stdout.write(_plan_text(sql, params) + "\n")
