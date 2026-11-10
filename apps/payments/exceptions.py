from rest_framework import status
from rest_framework.exceptions import APIException

from apps.core.exceptions import Conflict


class BookingNotPayable(Conflict):
    default_detail = "This booking can't be paid for: its hold has ended or it's already settled."
    default_code = "booking_not_payable"


class AmountBelowMinimum(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = "The amount is below the payment provider's minimum."
    default_code = "amount_below_minimum"


class PaymentProviderUnavailable(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "The payment provider could not be reached. Please try again."
    default_code = "payment_provider_unavailable"
