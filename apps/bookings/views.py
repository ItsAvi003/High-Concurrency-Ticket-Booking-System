from django.http import FileResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from apps.accounts.models import User
from apps.accounts.permissions import IsOwnerOrAdminRole
from apps.bookings import services
from apps.bookings.models import Booking
from apps.bookings.serializers import BookingCreateSerializer, BookingSerializer
from apps.core.idempotency import idempotent
from apps.core.pagination import NewestFirstPagination
from apps.core.schema import CONFLICT, IDEMPOTENCY_KEY, THROTTLED, schema_generation
from apps.core.throttling import BookingRateThrottle
from apps.notifications.models import Ticket


class BookingViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    POST /bookings/              {"seat": <id>} -> 201 pending booking, holding the seat
                                 | 409 seat taken or ticket limit | 400 not bookable
                                 | 429 too many attempts
    GET  /bookings/              your bookings (admins: everyone's)
    GET  /bookings/<id>/
    POST /bookings/<id>/cancel/  free the seat (pending bookings only, for now)
    GET  /bookings/<id>/ticket/  the PDF ticket, once the booking is paid and it's generated

    No update/delete endpoints: a booking changes only through these actions.
    """

    serializer_class = BookingSerializer
    # Two layers: the queryset hides other users' bookings (404), and the object-level
    # permission would still refuse them if the queryset scoping were ever loosened.
    permission_classes = [IsOwnerOrAdminRole]
    pagination_class = NewestFirstPagination  # keyset on (created_at, id)

    def get_queryset(self):
        if schema_generation(self):
            return Booking.objects.none()
        queryset = Booking.objects.select_related("seat__event", "payment", "ticket")
        if self.request.user.role != User.Role.ADMIN:
            queryset = queryset.filter(user=self.request.user)
        return queryset

    def get_throttles(self):
        # Only taking seats is limited; reading your own bookings isn't.
        if self.action == "create":
            return [BookingRateThrottle()]
        return []

    @extend_schema(
        request=BookingCreateSerializer,
        responses={201: BookingSerializer, 409: CONFLICT, 429: THROTTLED},
        parameters=[IDEMPOTENCY_KEY],
    )
    @idempotent("bookings.create")
    def create(self, request, *args, **kwargs):
        payload = BookingCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        booking = services.book_seat(user=request.user, seat_id=payload.validated_data["seat"])
        return Response(BookingSerializer(booking).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=None, responses={200: BookingSerializer, 409: CONFLICT})
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        booking = services.cancel_booking(booking=self.get_object())
        return Response(BookingSerializer(booking).data)

    @extend_schema(
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            404: OpenApiResponse(description="Not paid yet, or not generated yet."),
        }
    )
    @action(detail=True, methods=["get"])
    def ticket(self, request, pk=None):
        booking = self.get_object()  # 404 for other users' bookings
        ticket = Ticket.objects.filter(booking=booking).exclude(pdf="").first()
        if ticket is None:
            raise NotFound("The ticket isn't ready yet.")
        return FileResponse(
            ticket.pdf.open("rb"),
            as_attachment=True,
            filename=f"ticket-{booking.pk}.pdf",
            content_type="application/pdf",
        )
