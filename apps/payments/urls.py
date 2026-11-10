from django.conf import settings
from django.urls import path

from apps.payments import views

app_name = "payments"

urlpatterns = [
    path("payments/", views.PaymentCreateView.as_view(), name="payment-create"),
    path("payments/<int:pk>/", views.PaymentDetailView.as_view(), name="payment-detail"),
    path("payments/verify/", views.CheckoutVerifyView.as_view(), name="payment-verify"),
    path("payments/webhooks/razorpay/", views.razorpay_webhook, name="razorpay-webhook"),
]

if settings.DEBUG:
    urlpatterns += [
        path("payments/checkout/", views.dev_checkout_page, name="dev-checkout"),
    ]
