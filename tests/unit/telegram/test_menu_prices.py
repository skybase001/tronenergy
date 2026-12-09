from types import SimpleNamespace

import httpx
import pytest
from tronenergy_chain import main as chain
from tronenergy_domain.models import Error
from tronenergy_rental import main as rental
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
    return cfg


def test_menu_prices_use_configured_rent_and_chain_burn(price_config, monkeypatch):
    result = rental.pricing(("tenant", False))
    assert result["energy_unit_trx"] == result["bandwidth_unit_trx"] == "0.000001"
    assert result["energy_quotes"] == [
        {"units": 65000, "rental_sun": 65000, "burn_sun": 6500000},
        {"units": 131000, "rental_sun": 131000, "burn_sun": 13100000},
    ]
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    text = handlers.menu_prices("tenant")
    for expected in (
        "💎 实时租赁报价",
        "65K Energy / 1H</b>：0.065 TRX",
        "131K Energy / 1H</b>：0.131 TRX",
        "65K Energy：<s>6.50 TRX</s>",
        "131K Energy：<s>13.10 TRX</s>",
        "不含带宽",
        "识别尾差",
    ):
        assert expected in text


def test_price_rounding_and_unavailable_duration(price_config, monkeypatch):
    price_config.price_per_million_unit_hour_sun = 1
    price_config.duration_options = [86400]
    result = rental.pricing(("tenant", False))
    assert result["energy_unit_trx"] == "0.000000000001"
    assert [q["rental_sun"] for q in result["energy_quotes"]] == [1, 1]
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    assert "未开放 1 小时" in handlers.menu_prices("tenant")


@pytest.mark.parametrize("error", [Error("RPC_UNAVAILABLE", "offline", 503), httpx.ConnectError("offline")])
def test_rpc_failure_keeps_rental_prices(price_config, monkeypatch, error):
    def fail(*a):
        raise error

    monkeypatch.setattr(rental, "chain", fail)
    result = rental.pricing(("tenant", False))
    assert result["burn"] is None
    assert result["energy_quotes"][0]["burn_sun"] is None
    monkeypatch.setattr(handlers, "api", lambda *a: result)
    text = handlers.menu_prices("tenant")
    assert "0.065 TRX" in text
    assert "链上单价暂不可用" in text


def test_pricing_endpoint_failure_does_not_block_menu(monkeypatch):
    def fail(*a):
        raise RemoteError("BACKEND_UNAVAILABLE", True)

    monkeypatch.setattr(handlers, "api", fail)
    assert "价格暂时无法获取" in handlers.menu_prices("tenant")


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
