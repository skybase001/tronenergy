from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from tronenergy_telegram import handlers
from tronenergy_telegram.api_client import RemoteError


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_payment_creation_displays_actual_amount(monkeypatch, legacy, retry):
    draft = dict(state="payment_review" if legacy else "payer", resource_type="ENERGY",
                 receiver_address="receiver", target_units=65000, duration_seconds=3600,
                 quote={"quote_id": "quote-1"})
    if legacy:
        draft["payer_address"] = "payer"
    monkeypatch.setattr(handlers, "session", lambda *a: {
        "draft": draft, "expires_at": handlers.now() + timedelta(hours=1)})
    monkeypatch.setattr(handlers, "transaction", lambda: nullcontext(MagicMock()))
    monkeypatch.setattr(handlers, "one", lambda *a: None)
    monkeypatch.setattr(handlers, "register", lambda *a: {"active": True, "tenant_id": "tenant"})
    monkeypatch.setattr(handlers, "settings", lambda: MagicMock(bot_id=1))
    monkeypatch.setattr(handlers, "api", lambda *a: {"network": "nile", "payments_enabled": True})
    monkeypatch.setattr(handlers, "address", lambda text: text)
    payment = dict(status="WAITING", network="nile", expected_amount_sun=12345,
                   base_amount_sun=5417, expires_at="2026-12-11T10:00:00Z",
                   payer_address="payer", receiver_address="collection")

    def act(binding, operation, method, path, body):
        if path == "/v1/quotes":
            return {"quote_id": "quote-1"}
        assert path == "/v1/orders"
        assert operation == "tg:1:42:create"
        assert body == dict(quote_id="quote-1", receiver_address="receiver", payer_address="payer")
        if retry:
            raise RemoteError("BACKEND_UNAVAILABLE", True)
        return {"order_id": "order-1", "payment": payment}

    action = MagicMock(side_effect=act)
    monkeypatch.setattr(handlers, "action", action)
    finished = MagicMock()
    monkeypatch.setattr(handlers, "finish", finished)
    update = dict(user_id=1, chat_id=1, update_id=42,
                  payload={"text": "pay_submit" if legacy else "payer"})
    if retry:
        with pytest.raises(RemoteError):
            handlers.handle(update)
        finished.assert_not_called()
    else:
        handlers.handle(update)
        assert finished.call_args.args[2] == {}
        assert "0.012345 TRX" in finished.call_args.args[3]
        assert finished.call_args.args[5] == "order-1"
    assert action.call_count == (1 if legacy else 2)
