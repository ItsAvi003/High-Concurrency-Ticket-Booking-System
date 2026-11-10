from django.conf import settings
from rest_framework import serializers

from apps.payments.models import Payment


class PaymentCreateSerializer(serializers.Serializer):
    booking = serializers.IntegerField(min_value=1)


class PaymentSerializer(serializers.ModelSerializer):
    """Everything Razorpay Checkout needs to open, plus where the payment stands."""

    booking = serializers.IntegerField(source="booking_id", read_only=True)
    booking_status = serializers.CharField(source="booking.status", read_only=True)
    key_id = serializers.SerializerMethodField()  # public key; Checkout requires it

    class Meta:
        model = Payment
        fields = [
            "id",
            "booking",
            "booking_status",
            "status",
            "amount_paise",
            "currency",
            "provider_order_id",
            "key_id",
            "created_at",
        ]
        read_only_fields = fields

    def get_key_id(self, payment) -> str:
        return settings.RAZORPAY_KEY_ID or "rzp_fake"


class CheckoutResultSerializer(serializers.Serializer):
    """The three values Razorpay Checkout hands the browser after a successful payment."""

    razorpay_order_id = serializers.CharField(max_length=64)
    razorpay_payment_id = serializers.CharField(max_length=64)
    razorpay_signature = serializers.CharField(max_length=128)
