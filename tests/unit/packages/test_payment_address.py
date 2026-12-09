from types import SimpleNamespace

import pytest
from tronenergy_domain.models import Error, OrderInput
from tronenergy_rental import payments
from tronenergy_telegram.handlers import ERRORS

COLLECTION = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"


@pytest.mark.parametrize(
    "payer,code",
    [(None, "PAYMENT_ADDRESS_REQUIRED"), (COLLECTION, "PAYMENT_PAYER_IS_RECEIVER")],
)
def test_missing_and_collection_payer_have_distinct_errors(monkeypatch, payer, code):
    monkeypatch.setattr(payments, "settings", lambda: SimpleNamespace(payment_receiver_address=COLLECTION))
    data = OrderInput(quote_id="quote", receiver_address=COLLECTION, payer_address=payer)
    # Reject before any reservation, payment record, or other database write.
    with pytest.raises(Error) as exc:
        payments.create_payment_order(None, "tenant", data, [])
    assert exc.value.code == code
    assert code in ERRORS
