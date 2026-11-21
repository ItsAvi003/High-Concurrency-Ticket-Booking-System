from rest_framework import serializers

from apps.bookings.models import Booking
from apps.events.models import Event, Seat


class BookingCreateSerializer(serializers.Serializer):
    # A plain integer, not PrimaryKeyRelatedField: that would SELECT the seat *without*
    # a lock during validation, and the service would read it again under the lock anyway.
    seat = serializers.IntegerField(min_value=1)


class BookedSeatSerializer(serializers.ModelSerializer):
    row = serializers.CharField(source="row_label", read_only=True)

    class Meta:
        model = Seat
        fields = ["id", "row", "number"]


class BookedEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = Event
        fields = ["id", "title", "starts_at"]


class BookingSerializer(serializers.ModelSerializer):
    seat = BookedSeatSerializer(read_only=True)
    event = BookedEventSerializer(source="seat.event", read_only=True)
    # From the reverse one-to-one relations booking.payment and booking.ticket. Views must
    # select_related("payment", "ticket"), or each booking costs two more queries.
    payment_status = serializers.SerializerMethodField()
    ticket_ready = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            "id",
            "status",
            "amount",
            "hold_expires_at",
            "seat",
            "event",
            "payment_status",
            "ticket_ready",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    # A reverse one-to-one with no row raises RelatedObjectDoesNotExist, a subclass of
    # AttributeError, so getattr(..., None) is the idiomatic "or nothing".
    def get_payment_status(self, booking) -> str | None:
        payment = getattr(booking, "payment", None)
        return payment.status if payment else None

    def get_ticket_ready(self, booking) -> bool:
        ticket = getattr(booking, "ticket", None)
        return bool(ticket and ticket.pdf)
