from django.apps import AppConfig


class EventsConfig(AppConfig):
    name = "apps.events"
    label = "events"

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from apps.events.models import Event, Venue
        from apps.events.signals import invalidate_listing

        for model in (Event, Venue):
            post_save.connect(invalidate_listing, sender=model, dispatch_uid=f"cache-save-{model}")
            post_delete.connect(
                invalidate_listing, sender=model, dispatch_uid=f"cache-delete-{model}"
            )
