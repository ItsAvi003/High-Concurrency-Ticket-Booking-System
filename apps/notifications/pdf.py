"""
The ticket PDF, and the signed code in its QR.

The QR holds a signed booking reference (django.core.signing, keyed with SECRET_KEY). A door
scanner calls verify_ticket_code(): anyone can read the booking id inside, but nobody can
make a valid code for a different booking without the key. The scanner then checks the
booking itself is still confirmed, since a signature alone can't say a ticket wasn't refunded.
"""

import io

from django.core import signing
from django.utils import timezone
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A6, landscape
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

SIGNING_SALT = "notifications.ticket"  # a code signed for tickets can't be replayed elsewhere
QR_SIZE = 38 * mm


def ticket_code(booking_id: int) -> str:
    return signing.dumps({"booking": booking_id}, salt=SIGNING_SALT)


def verify_ticket_code(code: str) -> int:
    """Booking id from a scanned code. Raises signing.BadSignature for forged or altered codes."""
    return signing.loads(code, salt=SIGNING_SALT)["booking"]


def render_ticket_pdf(booking) -> bytes:
    """One landscape A6 page. `booking` needs seat__event__venue and user loaded."""
    seat = booking.seat
    event = seat.event
    starts = timezone.localtime(event.starts_at)

    buffer = io.BytesIO()
    width, height = landscape(A6)
    pdf = canvas.Canvas(buffer, pagesize=(width, height))
    pdf.setTitle(f"Ticket {booking.pk}: {event.title}")

    left, top = 10 * mm, height - 14 * mm
    pdf.setFont("Helvetica-Bold", 15)
    pdf.drawString(left, top, event.title[:40])
    pdf.setFont("Helvetica", 9)
    lines = [
        f"{event.venue.name}, {event.venue.city}",
        starts.strftime("%A %d %B %Y, %H:%M %Z"),
        "",
        f"Seat {seat.row_label}{seat.number}",
        f"Booking #{booking.pk}  ·  {booking.user.email}",
        f"Paid: INR {booking.amount}",
    ]
    for offset, line in enumerate(lines, start=1):
        pdf.drawString(left, top - offset * 5 * mm, line)

    qr = QrCodeWidget(ticket_code(booking.pk))
    x0, y0, x1, y1 = qr.getBounds()
    drawing = Drawing(
        QR_SIZE, QR_SIZE, transform=[QR_SIZE / (x1 - x0), 0, 0, QR_SIZE / (y1 - y0), 0, 0]
    )
    drawing.add(qr)
    renderPDF.draw(drawing, pdf, width - QR_SIZE - 8 * mm, 8 * mm)

    pdf.setFont("Helvetica", 7)
    pdf.drawString(left, 8 * mm, "Show this QR code at the entrance.")
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()
