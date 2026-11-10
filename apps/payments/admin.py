from django.contrib import admin

from apps.payments.models import Payment, WebhookEvent


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("provider_order_id", "booking", "status", "amount_paise", "created_at")
    list_filter = ("status",)
    search_fields = ("provider_order_id", "provider_payment_id", "booking__user__email")
    raw_id_fields = ("booking",)
    # Money records: change them through the services, which keep seats and bookings in step.
    readonly_fields = [field.name for field in Payment._meta.fields]


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    list_display = ("provider_event_id", "event_type", "outcome", "received_at")
    list_filter = ("event_type", "outcome")
    search_fields = ("provider_event_id",)
    readonly_fields = ("provider_event_id", "event_type", "payload", "outcome", "received_at")
