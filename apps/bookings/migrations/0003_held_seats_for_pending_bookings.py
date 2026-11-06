# Data migration: until now a pending booking marked its seat "booked". That status now
# means "paid", and unpaid seats are "held". 0002 gave existing pending bookings a fresh
# 10-minute hold through the field default.

from django.db import migrations


def mark_seats_held(apps, schema_editor):
    Booking = apps.get_model("bookings", "Booking")
    Seat = apps.get_model("events", "Seat")
    pending = Booking.objects.filter(status="pending")
    Seat.objects.filter(pk__in=pending.values("seat_id")).update(status="held")


def mark_seats_booked(apps, schema_editor):
    Seat = apps.get_model("events", "Seat")
    Seat.objects.filter(status="held").update(status="booked")


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0002_seat_hold"),
        ("events", "0003_seat_hold"),
    ]

    operations = [
        migrations.RunPython(mark_seats_held, mark_seats_booked),
    ]
