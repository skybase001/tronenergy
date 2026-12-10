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
    def empty_tier():
        return {"energy_unit_trx": None, "bandwidth_unit_trx": None, "totals": {65000: None, 131000: None}}

    result = {
        "source": "tenergy",
        "observed_at": None,
        "tiers": {},
        **empty_tier(),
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
            tiers = {}
            jobs = []
            for row in table["items"]:
                tier, resource = row["tier"], row["resource"]
                prices = tiers.setdefault(tier, empty_tier())
                if resource in ("energy", "bandwidth") and row.get("available") is True:
                    raw = row["price_sun_per_unit"]
                    if type(raw) not in (int, float):
                        raise ValueError("invalid unit price")
                    sun = Decimal(str(raw))
                    if not sun.is_finite() or sun < 0:
                        raise ValueError("invalid unit price")
                    prices[resource + "_unit_trx"] = format(sun / 1_000_000, "f")
                    if resource == "energy":
                        jobs.extend(
                            (tier, units)
                            for units in (65000, 131000)
                            if row["min_amount"] <= units <= row["max_amount"]
                        )

            def estimate(job):
                tier, units = job
                try:
                    response = client.get(
                        "/estimate", params={"resource": "energy", "amount": units, "tier": tier}
                    )
                    response.raise_for_status()
                    data = response.json()
                    if data["resource"] != "energy" or data["tier"] != tier or data["amount"] != units:
                        raise ValueError("estimate mismatch")
                    timestamp(data["as_of"])
                    return tier, units, amount(data["total_amount_sun"])
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    return tier, units, None

            with ThreadPoolExecutor(max_workers=4) as executor:
                for tier, units, total in executor.map(estimate, jobs):
                    tiers[tier]["totals"][units] = total
            if timestamp(table["valid_until"]) <= datetime.now(timezone.utc):
                raise ValueError("price window expired")
            result.update(observed_at=table["as_of"], tiers=tiers)
            # Keep the existing menu's 1h fields compatible.
            result.update(tiers.get("1h", empty_tier()))
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return result
    return result
