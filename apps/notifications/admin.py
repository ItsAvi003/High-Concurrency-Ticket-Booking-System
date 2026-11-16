from django.contrib import admin

from apps.notifications.models import Ticket


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = ("booking", "pdf_generated_at", "emailed_at", "created_at")
    list_filter = ("emailed_at",)
    raw_id_fields = ("booking",)
    readonly_fields = ("pdf_generated_at", "emailed_at", "created_at")
