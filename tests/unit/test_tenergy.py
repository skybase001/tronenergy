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
                "resource": request.url.params["resource"],
                "tier": request.url.params["tier"],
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
    upstream[0]["items"].append(
        {"resource": "bandwidth", "tier": "1h", "available": True, "price_sun_per_unit": 16.67}
    )
    assert tenergy.fetch_prices("nile")["bandwidth_unit_trx"] == "0.00001667"


def test_bandwidth_estimates_use_distinct_price_step_quantities(upstream):
    table, calls, failures = upstream
    table["items"].append({
        "resource": "bandwidth", "tier": "1d", "available": True,
        "price_sun_per_unit": 400, "min_amount": 1000, "max_amount": 10000,
        "price_steps": [{"min_amount": n} for n in (1000, 5000, 5000, 12000)],
    })
    failures.add(5000)
    tier = tenergy.fetch_prices("nile")["tiers"]["1d"]
    assert tier["bandwidth_totals"] == {1000: 37345, 5000: None}
    assert len([r for r in calls if r.url.params.get("resource") == "bandwidth"]) == 2


def test_exact_package_totals_include_fees(upstream):
    result = tenergy.fetch_prices("nile")
    assert result["energy_unit_trx"] == "0.000025"
    assert result["bandwidth_unit_trx"] is None
    assert result["totals"] == {65000: 1637345, 131000: 3287345}
    assert len(upstream[1]) == 3


def test_all_tiers_and_amount_limits(upstream):
    row = upstream[0]["items"][0]
    upstream[0]["items"].extend(
        [
            {**row, "tier": "15m"},
            {**row, "tier": "1d", "max_amount": 100000},
            {**row, "tier": "30d", "available": False},
        ]
    )
    result = tenergy.fetch_prices("nile")
    assert set(result["tiers"]) == {"1h", "15m", "1d", "30d"}
    assert result["tiers"]["15m"]["totals"] == result["totals"]
    assert result["tiers"]["1d"]["totals"] == {65000: 1637345, 131000: None}
    assert result["tiers"]["30d"]["energy_unit_trx"] is None
    requests = {
        (r.url.params["tier"], int(r.url.params["amount"]))
        for r in upstream[1]
        if r.url.path.endswith("/estimate")
    }
    assert requests == {("1h", 65000), ("1h", 131000), ("15m", 65000), ("15m", 131000), ("1d", 65000)}


def test_missing_one_hour_keeps_other_tiers(upstream):
    upstream[0]["items"][0]["tier"] = "1d"
    result = tenergy.fetch_prices("nile")
    assert result["energy_unit_trx"] is None
    assert result["tiers"]["1d"]["totals"][65000] == 1637345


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


def test_live_quote_uses_exact_total(upstream):
    result = tenergy.fetch_quote("nile", "ENERGY", 65000, 3600)
    assert result["price_sun"] == 1637345
    assert result["price_version"].startswith("tenergy:1h:")
    assert len(upstream[1]) == 2


@pytest.mark.parametrize("duration", [900, 86400])
def test_live_quote_matches_duration(upstream, duration):
    upstream[0]["items"][0]["tier"] = {900: "15m", 86400: "1d"}[duration]
    assert tenergy.fetch_quote("nile", "ENERGY", 65000, duration)["price_sun"] == 1637345


@pytest.mark.parametrize("case", ["expired", "network", "unavailable", "limit", "duration", "http"])
def test_live_quote_fails_closed(upstream, case, caplog):
    from tronenergy_domain.models import Error

    table, calls, failures = upstream
    if case == "expired":
        table["valid_until"] = "2000-01-01T00:00:00Z"
    elif case == "network":
        table["network"] = "mainnet"
    elif case == "unavailable":
        table["items"][0]["available"] = False
    elif case == "limit":
        table["items"][0]["max_amount"] = 100
    elif case == "duration":
        table["items"][0]["tier"] = "1d"
    else:
        failures.add(65000)
    with pytest.raises(Error) as exc:
        tenergy.fetch_quote("nile", "ENERGY", 65000, 3600)
    assert exc.value.code == "PRICING_UNAVAILABLE"
    record, = [r for r in caplog.records if r.msg == "tenergy_quote_failed"]
    stage, reason = {
        "expired": ("/prices", "price_expired"),
        "network": ("/prices", "network_mismatch"),
        "http": ("/estimate", "request_failed"),
    }.get(case, ("package_match", "no_matching_package"))
    assert (record.pricing_stage, record.error_reason) == (stage, reason)
    assert record.upstream_status_code == (429 if case == "http" else 200)


@pytest.mark.parametrize("steps,expected", [([], 1300000), ([{"min_amount": 65000, "price_sun_per_unit": 19}], 1235000)])
def test_five_minute_energy_uses_price_table_for_menu_and_quote(upstream, steps, expected):
    table, calls, _ = upstream
    table["items"][0].update(tier="5m", available=False, price_sun_per_unit=20, volume_tiers=steps)
    quote = tenergy.fetch_quote("nile", "ENERGY", 65000, 300)
    assert quote["price_sun"] == expected
    assert quote["price_version"] == f"tenergy:prices:5m:{table['as_of']}"
    assert tenergy.fetch_prices("nile")["tiers"]["5m"]["totals"][65000] == expected
    assert [req.url.path for req in calls] == ["/v1/prices", "/v1/prices"]
