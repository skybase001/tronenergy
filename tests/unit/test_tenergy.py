from datetime import datetime, timedelta, timezone

import httpx
import pytest
from tronenergy_rental import tenergy


@pytest.fixture
def upstream(monkeypatch):
    now = datetime.now(timezone.utc)
    table = {
        "network": "nile",
        "as_of": now.isoformat(),
        "valid_until": (now + timedelta(minutes=2)).isoformat(),
        "items": [
            {
                "resource": "energy",
                "tier": "1h",
                "available": True,
                "price_sun_per_unit": 25,
                "min_amount": 10000,
                "max_amount": 500000,
            }
        ],
    }
    calls = []
    failures = set()

    def respond(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.url.host == "api-nile.tenergy.me"
        assert "authorization" not in request.headers
        if request.url.path == "/v1/prices":
            return httpx.Response(200, json=table)
        assert request.url.path == "/v1/estimate"
        assert set(request.url.params) == {"resource", "amount", "tier"}
        units = int(request.url.params["amount"])
        if units in failures:
            return httpx.Response(429)
        return httpx.Response(
            200,
            json={
                "resource": "energy",
                "tier": "1h",
                "amount": units,
                "total_amount_sun": units * 25 + 12345,
                "as_of": now.isoformat(),
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        tenergy.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    return table, calls, failures


def test_fractional_sun_bandwidth_price(upstream):
    upstream[0]["items"].append({"resource": "bandwidth", "tier": "1h", "available": True,
                                "price_sun_per_unit": 16.67})
    assert tenergy.fetch_prices("nile")["bandwidth_unit_trx"] == "0.00001667"


def test_exact_package_totals_include_fees(upstream):
    result = tenergy.fetch_prices("nile")
    assert result["energy_unit_trx"] == "0.000025"
    assert result["bandwidth_unit_trx"] is None
    assert result["totals"] == {65000: 1637345, 131000: 3287345}
    assert len(upstream[1]) == 3


@pytest.mark.parametrize(
    "field,value", [("network", "mainnet"), ("valid_until", "2000-01-01T00:00:00Z"), ("as_of", 12)]
)
def test_invalid_snapshot_not_displayed(upstream, field, value):
    upstream[0][field] = value
    assert tenergy.fetch_prices("nile")["energy_unit_trx"] is None
    assert len(upstream[1]) == 1


def test_one_failed_estimate_does_not_hide_other(upstream):
    upstream[2].add(65000)
    result = tenergy.fetch_prices("nile")
    assert result["totals"] == {65000: None, 131000: 3287345}


def test_unavailable_tier_does_not_request_estimates(upstream):
    upstream[0]["items"][0]["available"] = False
    result = tenergy.fetch_prices("nile")
    assert result["energy_unit_trx"] is None
    assert result["totals"] == {65000: None, 131000: None}
    assert len(upstream[1]) == 1


def test_unsupported_network_never_falls_back_to_mainnet(upstream):
    assert tenergy.fetch_prices("shasta")["observed_at"] is None
    assert upstream[1] == []
