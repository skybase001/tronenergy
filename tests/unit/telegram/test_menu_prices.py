from types import SimpleNamespace

import httpx
import pytest
from tronenergy_chain import main as chain
from tronenergy_domain.models import Error
from tronenergy_rental import main as rental
from tronenergy_rental import tenergy
from tronenergy_telegram import handlers
from tronenergy_telegram.api_client import RemoteError


@pytest.fixture
def price_config(monkeypatch):
    cfg = SimpleNamespace(network="nile", price_per_million_unit_hour_sun=1_000_000, duration_options=[3600])
    monkeypatch.setattr(rental, "settings", lambda: cfg)
    monkeypatch.setattr(
        rental,
        "chain",
        lambda *a: {"energy_sun": 100, "bandwidth_sun": 1000, "observed_at": "2026-12-09T00:00:00+00:00"},
    )
    monkeypatch.setattr(
        tenergy,
        "fetch_prices",
        lambda network: {
            "source": "tenergy",
            "observed_at": "2026-12-10T00:00:00+00:00",
            "tiers": {
                "1h": {
                    "energy_unit_trx": "0.000025",
                    "bandwidth_unit_trx": None,
                    "totals": {65000: 1637345, 131000: 3287345},
                },
                "1d": {
                    "energy_unit_trx": "0.00006",
                    "bandwidth_unit_trx": "0.0004",
                    "totals": {65000: 3900000, 131000: None},
                },
            },
        },
    )
    return cfg


def test_menu_prices_use_market_estimates_and_chain_burn(price_config, monkeypatch):
    result = rental.pricing(("tenant", False))
    assert result["energy_unit_trx"] == "0.000025"
    assert result["energy_quotes"] == [
        {"units": 65000, "rental_sun": 1637345, "burn_sun": 6500000},
        {"units": 131000, "rental_sun": 3287345, "burn_sun": 13100000},
    ]
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    text = handlers.menu_prices("tenant")
    assert (
        handlers.price_table(
            [
                ("1 Energy / 1h", "0.000025"),
                ("1 Bandwidth / 1h", "\u6682\u4e0d\u53ef\u7528"),
                ("65K Energy / 1h", "1.637345"),
                ("131K Energy / 1h", "3.287345"),
                ("65K Energy / 1d", "3.9"),
                ("131K Energy / 1d", "\u6682\u4e0d\u53ef\u7528"),
            ]
        )
        in text
    )
    assert "2026-12-10 08:00:00" in text
    assert text.count("<pre>") == 2


def test_configured_price_does_not_override_market_price(price_config):
    price_config.price_per_million_unit_hour_sun = 1
    price_config.duration_options = [86400]
    result = rental.pricing(("tenant", False))
    assert result["energy_unit_trx"] == "0.000025"
    assert result["one_hour_available"] is False


def test_pricing_returns_all_tiers(price_config):
    result = rental.pricing(("tenant", False))
    assert set(result["tiers"]) == {"1h", "1d"}
    assert result["tiers"]["1h"]["energy_quotes"] == result["energy_quotes"]
    daily = result["tiers"]["1d"]
    assert daily["energy_unit_trx"] == "0.00006"
    assert daily["bandwidth_unit_trx"] == "0.0004"
    assert daily["energy_quotes"] == [
        {"units": 65000, "rental_sun": 3900000, "burn_sun": 6500000},
        {"units": 131000, "rental_sun": None, "burn_sun": 13100000},
    ]


def test_missing_one_hour_does_not_use_another_tier(price_config, monkeypatch):
    market = tenergy.fetch_prices("nile")
    del market["tiers"]["1h"]
    monkeypatch.setattr(tenergy, "fetch_prices", lambda network: market)
    result = rental.pricing(("tenant", False))
    assert result["energy_unit_trx"] is None
    assert result["energy_quotes"][0]["rental_sun"] is None
    assert result["tiers"]["1d"]["energy_quotes"][0]["rental_sun"] == 3900000
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    text = handlers.menu_prices("tenant")
    assert "65K Energy / 1d" in text
    assert "65K Energy / 1h" not in text


@pytest.mark.parametrize("error", [Error("RPC_UNAVAILABLE", "offline", 503), httpx.ConnectError("offline")])
def test_rpc_failure_keeps_rental_prices(price_config, monkeypatch, error):
    def fail(*a):
        raise error

    monkeypatch.setattr(rental, "chain", fail)
    result = rental.pricing(("tenant", False))
    assert result["burn"] is None
    assert result["energy_quotes"][0]["rental_sun"] == 1637345
    assert result["tiers"]["1d"]["energy_quotes"][0]["burn_sun"] is None
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    assert "1.637345" in handlers.menu_prices("tenant")


def test_market_failure_keeps_menu_and_burn(price_config, monkeypatch):
    monkeypatch.setattr(
        tenergy,
        "fetch_prices",
        lambda network: {
            "observed_at": None,
            "tiers": {},
        },
    )
    result = rental.pricing(("tenant", False))
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    text = handlers.menu_prices("tenant")
    assert text.count("\u6682\u4e0d\u53ef\u7528") == 4
    assert "6.5" in text
    assert "0.065" not in text


def test_pricing_endpoint_failure_does_not_block_menu(monkeypatch):
    def fail(*a):
        raise RemoteError("BACKEND_UNAVAILABLE", True)

    monkeypatch.setattr(handlers, "api", fail)
    assert handlers.menu_prices("tenant")


@pytest.mark.parametrize("energy", [100, 0, None, -1, "100"])
def test_chain_prices_verify_network_and_validate_parameters(monkeypatch, energy):
    calls = []

    class Node:
        def network_check(self):
            calls.append("network")

        def call(self, method):
            calls.append(method)
            return {
                "chainParameter": [
                    {"key": "getEnergyFee", "value": energy},
                    {"key": "getTransactionFee", "value": 1000},
                ]
            }

    monkeypatch.setattr(chain, "rpc", Node)
    if type(energy) is int and energy >= 0:
        assert chain.resource_prices()["energy_sun"] == energy
    else:
        with pytest.raises(Error):
            chain.resource_prices()
    assert calls == ["network", "getchainparameters"]
