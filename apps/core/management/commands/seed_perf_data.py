"""
Fill a throwaway database with production-sized data, for EXPLAIN ANALYZE.

    docker compose exec db createdb -U booking booking_perf
    docker compose run --rm -e DATABASE_URL=postgres://booking:booking@db:5432/booking_perf \
        web sh -c "python manage.py migrate && python manage.py seed_perf_data"

Defaults: 20,000 users, 200 venues, 5,000 events with 200 seats each (1,000,000 seats), and
a booking on every fifth seat (200,000 bookings). Everything is generated inside Postgres
with generate_series, so it takes seconds; creating a million model instances in Python would
take many minutes.

Refuses to run unless the database name contains "perf", so it can't fill your dev database.
"""

import time

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

CITIES = ["Pune", "Mumbai", "Bengaluru", "Delhi", "Chennai", "Kolkata", "Hyderabad", "Jaipur"]


class Command(BaseCommand):
    help = "Generate large volumes of users, events, seats and bookings for performance work."

    def add_arguments(self, parser):
        parser.add_argument("--users", type=int, default=20_000)
        parser.add_argument("--venues", type=int, default=200)
        parser.add_argument("--events", type=int, default=5_000)
        # 10 rows x 20 seats, fixed, so every venue's layout matches its events' seats.
        parser.add_argument("--force", action="store_true", help="Skip the database-name check.")

    def handle(self, *args, users, venues, events, force, **options):
        name = connection.settings_dict["NAME"]
        if "perf" not in name and not force:
            raise CommandError(f"Refusing to seed database {name!r}: its name lacks 'perf'.")

        started = time.perf_counter()
        with transaction.atomic(), connection.cursor() as cursor:
            for label, sql, params in self._statements(users, venues, events):
                step = time.perf_counter()
                cursor.execute(sql, params)
                self.stdout.write(
                    f"{label:<28} {cursor.rowcount:>9,} rows  {time.perf_counter() - step:6.1f}s"
                )

        # Planner statistics: without them, EXPLAIN plans on fresh data are guesses. VACUUM
        # can't run inside a transaction, which is why it's outside the block above.
        with connection.cursor() as cursor:
            cursor.execute("VACUUM ANALYZE")
        self.stdout.write(
            f"done in {time.perf_counter() - started:.1f}s (including VACUUM ANALYZE)"
        )

    def _statements(self, users, venues, events):
        cities = "ARRAY[" + ", ".join(f"'{c}'" for c in CITIES) + "]"
        yield (
            "users",
            """
            INSERT INTO accounts_user (password, is_superuser, first_name, last_name, is_staff,
                                       is_active, date_joined, email, role)
            SELECT '!', false, '', '', false, true, now(), 'perf' || g || '@perf.local',
                   CASE WHEN g <= 50 THEN 'organizer' ELSE 'user' END
            FROM generate_series(1, %s) AS g
            """,
            [users],
        )
        yield (
            "venues",
            f"""
            INSERT INTO events_venue (name, city, address, rows, seats_per_row,
                                      created_at, updated_at)
            SELECT 'Perf Venue ' || g, ({cities})[1 + g %% {len(CITIES)}], '', 10, 20, now(), now()
            FROM generate_series(1, %s) AS g
            """,
            [venues],
        )
        # A year and a bit of events: some past, most upcoming. 70% published, 20% draft,
        # 10% cancelled. Start times on the hour, so many events share one: realistic, and the
        # case that breaks cursor pagination built on starts_at alone.
        yield (
            "events",
            """
            INSERT INTO events_event (organizer_id, venue_id, title, description, starts_at,
                                      ends_at, price, status, created_at, updated_at)
            SELECT o.first_id + g %% 50, v.first_id + g %% %s, 'Perf Event ' || g, '',
                   date_trunc('hour', now()) + ((g * 7) %% 9000 - 1500) * interval '1 hour',
                   date_trunc('hour', now()) + ((g * 7) %% 9000 - 1497) * interval '1 hour',
                   499.00,
                   CASE WHEN g %% 10 < 7 THEN 'published' WHEN g %% 10 < 9 THEN 'draft'
                        ELSE 'cancelled' END,
                   now(), now()
            FROM generate_series(1, %s) AS g
            -- IDs from one INSERT are consecutive, so pick by arithmetic. (A JOIN LATERAL with
            -- OFFSET n per row would skip n rows for every event: quadratic.)
            CROSS JOIN (SELECT min(id) AS first_id FROM accounts_user
                        WHERE email LIKE 'perf%%@perf.local') o
            CROSS JOIN (SELECT min(id) AS first_id FROM events_venue
                        WHERE name LIKE 'Perf Venue %%') v
            """,
            [venues, events],
        )
        yield (
            "seats",
            """
            INSERT INTO events_seat (event_id, row_number, number, price, status, version)
            SELECT e.id, r, n, e.price, 'available', 0
            FROM events_event e
            CROSS JOIN generate_series(1, 10) AS r
            CROSS JOIN generate_series(1, 20) AS n
            WHERE e.title LIKE 'Perf Event %%'
            """,
            [],
        )
        # One booking on every fifth seat, so at most one active booking per seat. The status
        # mix comes from (id / 5) % 10, since id % 10 of a multiple of 5 is only ever 0 or 5:
        # 60% confirmed, 10% live holds, 10% overdue holds the sweeper hasn't reached,
        # 10% cancelled, 10% expired.
        yield (
            "bookings",
            """
            INSERT INTO bookings_booking (user_id, seat_id, status, amount, hold_expires_at,
                                          created_at, updated_at)
            SELECT u.first_id + 50 + s.id %% (%s - 50), s.id,
                   CASE WHEN (s.id / 5) %% 10 < 6 THEN 'confirmed'
                        WHEN (s.id / 5) %% 10 < 8 THEN 'pending'
                        WHEN (s.id / 5) %% 10 = 8 THEN 'cancelled'
                        ELSE 'expired' END,
                   s.price,
                   CASE WHEN (s.id / 5) %% 10 = 6 THEN now() + interval '5 minutes'
                        ELSE now() - interval '1 hour' END,
                   now() - ((s.id / 5) %% 100000) * interval '1 minute', now()
            FROM events_seat s
            JOIN events_event e ON e.id = s.event_id AND e.title LIKE 'Perf Event %%'
            CROSS JOIN (SELECT min(id) AS first_id FROM accounts_user
                        WHERE email LIKE 'perf%%@perf.local') u
            WHERE s.id %% 5 = 0
            """,
            [users],
        )
        yield (
            "seat statuses",
            """
            UPDATE events_seat s
            SET status = CASE b.status WHEN 'confirmed' THEN 'booked' ELSE 'held' END
            FROM bookings_booking b
            WHERE b.seat_id = s.id AND b.status IN ('confirmed', 'pending')
            """,
            [],
        )
