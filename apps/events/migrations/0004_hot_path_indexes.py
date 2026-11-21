# Hand-edited from makemigrations: AddIndex became AddIndexConcurrently.
#
# Plain CREATE INDEX blocks every INSERT, UPDATE and DELETE on the table until it finishes,
# so on a big, busy table it's an outage. CREATE INDEX CONCURRENTLY builds the index while
# writes continue (slower, two table scans). Postgres forbids it inside a transaction,
# hence atomic = False. If it fails halfway it leaves an INVALID index behind: drop it and
# run the migration again.

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("events", "0003_seat_hold"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="event",
            index=models.Index(
                condition=models.Q(("status", "published")),
                fields=["starts_at", "id"],
                name="event_public_listing_idx",
            ),
        ),
    ]
