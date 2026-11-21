# Hand-edited from makemigrations: AddIndex became AddIndexConcurrently, so building the
# index doesn't block writes to bookings. See events/migrations/0004_hot_path_indexes.py.

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("bookings", "0003_held_seats_for_pending_bookings"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="booking",
            index=models.Index(
                condition=models.Q(("status", "pending")),
                fields=["hold_expires_at"],
                name="booking_pending_expiry_idx",
            ),
        ),
    ]
