from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import MagicMock

from tronenergy_telegram import handlers


def test_packages_filter_unavailable_and_unsupported(monkeypatch):
    monkeypatch.setattr(
        handlers,
        "api",
        lambda *a: {
            "tiers": {
                tier: {
                    "bandwidth_quotes": [{"units": 1000, "rental_sun": 400000}],
                    "energy_quotes": [
                        {"units": 65000, "rental_sun": 10},
                        {"units": 131000, "rental_sun": total},
                    ]
                }
                for tier, total in [("15m", 20), ("1h", None), ("1d", 30), ("unknown", 40)]
            }
        },
    )
    assert handlers.rental_packages("tenant", "ENERGY", [900, 3600]) == [
        ("65K / 15m", "package:65000:900"),
        ("131K / 15m", "package:131000:900"),
        ("65K / 1h", "package:65000:3600"),
    ]
    assert handlers.rental_packages("tenant", "BANDWIDTH", [3600]) == [
        ("1,000 / 1h · 0.4 TRX", "package:1000:3600")
    ]
    assert handlers.rental_packages("tenant", "ENERGY", []) == []


def test_selected_duration_reaches_quote(monkeypatch):
    draft = {"state": "package", "resource_type": "ENERGY", "receiver_address": "receiver"}
    monkeypatch.setattr(
        handlers, "session", lambda *a: {"draft": draft, "expires_at": handlers.now() + timedelta(hours=1)}
    )
    monkeypatch.setattr(handlers, "transaction", lambda: nullcontext(MagicMock()))
    monkeypatch.setattr(handlers, "one", lambda *a: None)
    monkeypatch.setattr(handlers, "register", lambda *a: {"active": True, "tenant_id": "tenant"})
    monkeypatch.setattr(handlers, "settings", lambda: MagicMock(bot_id=1))
    monkeypatch.setattr(handlers, "rental_packages", lambda *a: [("65K / 1d", "package:65000:86400")])
    monkeypatch.setattr(handlers, "api", lambda *a: {"network": "nile", "duration_options": [86400]})
    action = MagicMock(return_value={"price_sun": 100, "expires_at": "2026-12-10T00:00:00Z"})
    monkeypatch.setattr(handlers, "action", action)
    finished = MagicMock()
    monkeypatch.setattr(handlers, "finish", finished)
    handlers.handle({"user_id": 1, "chat_id": 1, "update_id": 1, "payload": {"text": "package:65000:86400"}})
    assert action.call_args.args[4]["duration_seconds"] == 86400
    assert finished.call_args.args[2]["duration_seconds"] == 86400
