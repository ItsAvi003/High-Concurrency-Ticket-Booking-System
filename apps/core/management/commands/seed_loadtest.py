"""
Prepare data for the Locust load test (loadtests/locustfile.py).

    docker compose -f docker-compose.prod.yml exec web python manage.py seed_loadtest

Creates buyers with pre-issued access tokens, one big "flash sale" event, and some ordinary
events to browse, then writes loadtests/data/loadtest.json.

Why pre-issued tokens: every simulated user comes from the same IP, the Locust container.
Logging 300 users in would hit the per-IP login limit (10/minute) at once. That limit is
doing its job; it's just not what this test measures.
"""

import json
import pathlib
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import User
from apps.events.models import Event, Venue
from apps.events.services import create_event_with_seats

OUTPUT = pathlib.Path(settings.BASE_DIR) / "loadtests" / "data" / "loadtest.json"


class Command(BaseCommand):
    help = "Create users, tokens and events for the Locust load test."

    def add_arguments(self, parser):
        parser.add_argument("--buyers", type=int, default=300)
        parser.add_argument("--rows", type=int, default=40, help="Flash-sale venue rows.")
        parser.add_argument("--seats-per-row", type=int, default=50)
        parser.add_argument("--browse-events", type=int, default=60)

    def handle(self, *args, buyers, rows, seats_per_row, browse_events, **options):
        stamp = timezone.now().strftime("%Y%m%d%H%M%S")
        organizer = User.objects.create_user(
            email=f"loadtest-organizer-{stamp}@load.test", role=User.Role.ORGANIZER
        )
        starts_at = timezone.now() + timedelta(days=30)

        flash_venue = Venue.objects.create(
            name=f"Load Test Arena {stamp}", city="Pune", rows=rows, seats_per_row=seats_per_row
        )
        flash = self._event(organizer, flash_venue, "Flash Sale", starts_at)

        small_venue = Venue.objects.create(
            name=f"Load Test Hall {stamp}", city="Mumbai", rows=5, seats_per_row=10
        )
        for i in range(browse_events):
            self._event(organizer, small_venue, f"Browse {i}", starts_at + timedelta(hours=i))

        users = User.objects.bulk_create(
            [User(email=f"loadtest-{stamp}-{i}@load.test") for i in range(buyers)]
        )
        tokens = []
        for user in users:
            token = AccessToken.for_user(user)
            token.set_exp(lifetime=timedelta(hours=2))  # outlive the test run
            tokens.append(str(token))

        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(json.dumps({"flash_event_id": flash.pk, "tokens": tokens}))
        self.stdout.write(
            f"flash event {flash.pk} with {rows * seats_per_row} seats, {browse_events} browse "
            f"events, {buyers} buyers -> {OUTPUT.relative_to(settings.BASE_DIR)}"
        )

    @staticmethod
    def _event(organizer, venue, title, starts_at):
        event = create_event_with_seats(
            organizer=organizer, venue=venue, title=title, starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=3), price=Decimal("499.00"),
        )  # fmt: skip
        event.status = Event.Status.PUBLISHED
        event.save(update_fields=["status"])
        return event
