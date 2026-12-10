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
            "energy_unit_trx": "0.000025",
            "bandwidth_unit_trx": None,
            "totals": {65000: 1637345, 131000: 3287345},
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
                ("1 Energy", "0.000025"),
                ("1 Bandwidth", "\u6682\u4e0d\u53ef\u7528"),
                ("65K Energy", "1.637345"),
                ("131K Energy", "3.287345"),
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


@pytest.mark.parametrize("error", [Error("RPC_UNAVAILABLE", "offline", 503), httpx.ConnectError("offline")])
def test_rpc_failure_keeps_rental_prices(price_config, monkeypatch, error):
    def fail(*a):
        raise error

    monkeypatch.setattr(rental, "chain", fail)
    result = rental.pricing(("tenant", False))
    assert result["burn"] is None
    assert result["energy_quotes"][0]["rental_sun"] == 1637345
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    assert "1.637345" in handlers.menu_prices("tenant")


def test_market_failure_keeps_menu_and_burn(price_config, monkeypatch):
    monkeypatch.setattr(
        tenergy,
        "fetch_prices",
        lambda network: {
            "observed_at": None,
            "energy_unit_trx": None,
            "bandwidth_unit_trx": None,
            "totals": {65000: None, 131000: None},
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
