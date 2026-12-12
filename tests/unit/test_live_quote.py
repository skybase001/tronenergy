from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

from tronenergy_domain.models import QuoteInput, now
from tronenergy_rental import main


def test_quote_persists_live_total_and_caps_expiry(monkeypatch):
    expiry = now() + timedelta(seconds=10)
    captured = []

    class Connection:
        def execute(self, sql, params):
            captured.append(params)

    @contextmanager
    def transaction():
        yield Connection()

    monkeypatch.setattr(main, "settings", lambda: SimpleNamespace(
        network="nile", duration_options=[3600], max_stake_sun=1000000, quote_ttl_seconds=30,
    ))
    monkeypatch.setattr(main, "replay_result", lambda *args: None)
    monkeypatch.setattr(main, "chain", lambda *args: {"stake_sun": 100})
    monkeypatch.setattr(main, "fetch_quote", lambda *args: {
        "price_sun": 1637345, "price_version": "tenergy:1h:snapshot", "valid_until": expiry,
    })
    monkeypatch.setattr(main, "transaction", transaction)
    monkeypatch.setattr(main, "audit", lambda *args: None)
    monkeypatch.setattr(main, "idem", lambda *args: args[-1]())
    data = QuoteInput(resource_type="ENERGY", target_units=65000, duration_seconds=3600)
    result = main.quote(data, ("tenant", False), "key")
    assert result["price_sun"] == 1637345
    assert result["expires_at"] == expiry.isoformat()
    assert captured[0][6:9] == (1637345, "tenergy:1h:snapshot", expiry)

    monkeypatch.setattr(main, "replay_result", lambda *args: result)
    monkeypatch.setattr(main, "fetch_quote", lambda *args: (_ for _ in ()).throw(AssertionError("refetch")))
    assert main.quote(data, ("tenant", False), "key") == result
