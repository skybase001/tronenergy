"""Public informational prices only; never creates quotes, orders or payments."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal

import httpx


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("invalid timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp needs timezone")
    return parsed


def amount(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid SUN amount")
    return value


def fetch_prices(network):
    result = {
        "source": "tenergy",
        "observed_at": None,
        "energy_unit_trx": None,
        "bandwidth_unit_trx": None,
        "totals": {65000: None, 131000: None},
    }
    hosts = {"nile": "https://api-nile.tenergy.me/v1", "mainnet": "https://api.tenergy.me/v1"}
    if network not in hosts:
        return result
    try:
        with httpx.Client(base_url=hosts[network], timeout=5, follow_redirects=False) as client:
            response = client.get("/prices")
            response.raise_for_status()
            table = response.json()
            if table["network"] != network or timestamp(table["valid_until"]) <= datetime.now(timezone.utc):
                return result
            timestamp(table["as_of"])
            rows = {
                r["resource"]: r for r in table["items"] if r["tier"] == "1h" and r.get("available") is True
            }
            for resource in ("energy", "bandwidth"):
                if resource in rows:
                    raw = rows[resource]["price_sun_per_unit"]
                    if type(raw) not in (int, float):
                        raise ValueError("invalid unit price")
                    sun = Decimal(str(raw))
                    if not sun.is_finite() or sun < 0:
                        raise ValueError("invalid unit price")
                    result[resource + "_unit_trx"] = format(sun / 1_000_000, "f")
            result["observed_at"] = table["as_of"]

            def estimate(units):
                row = rows.get("energy")
                if not row or not row["min_amount"] <= units <= row["max_amount"]:
                    return units, None
                try:
                    response = client.get(
                        "/estimate", params={"resource": "energy", "amount": units, "tier": "1h"}
                    )
                    response.raise_for_status()
                    data = response.json()
                    if data["resource"] != "energy" or data["tier"] != "1h" or data["amount"] != units:
                        raise ValueError("estimate mismatch")
                    timestamp(data["as_of"])
                    return units, amount(data["total_amount_sun"])
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    return units, None

            with ThreadPoolExecutor(max_workers=2) as executor:
                result["totals"] = dict(executor.map(estimate, (65000, 131000)))
            if timestamp(table["valid_until"]) <= datetime.now(timezone.utc):
                raise ValueError("price window expired")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {
            **result,
            "observed_at": None,
            "energy_unit_trx": None,
            "bandwidth_unit_trx": None,
            "totals": {65000: None, 131000: None},
        }
    return result
