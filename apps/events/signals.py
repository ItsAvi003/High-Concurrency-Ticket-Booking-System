"""
Invalidate the public event cache whenever an event or venue is saved or deleted, from
anywhere: the organizer API, the Django admin, a shell. Connected in EventsConfig.ready().

Signals don't fire for QuerySet.update(), bulk_create() or raw SQL. In this codebase those
only touch seats (status, price, version), whose counts are allowed to be stale for the
cache TTL. Event-level writes all go through save(). A new bulk write to events or venues
must call bump_listing_version() itself.
"""

from django.db import transaction

from apps.events.cache import bump_listing_version


def invalidate_listing(sender, **kwargs):
    # After commit: invalidating earlier would let a request re-cache the OLD data in the
    # gap before the new data is visible, and keep it for the whole TTL.
    transaction.on_commit(bump_listing_version)
