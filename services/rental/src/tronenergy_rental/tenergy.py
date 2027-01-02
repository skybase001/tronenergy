"""Tenergy market prices and live estimates used to price local quotes."""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal

import httpx
from tronenergy_domain.models import Error

HOSTS = {"nile": "https://api-nile.tenergy.me/v1", "mainnet": "https://api.tenergy.me/v1"}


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


def five_minute_energy_total(row, units):
    rate = row["price_sun_per_unit"]
    steps = row.get("volume_tiers", [])
    if not isinstance(steps, list):
        raise ValueError("invalid volume tiers")
    threshold = -1
    for step in steps:
        minimum = step["min_amount"]
        if type(minimum) is not int or minimum < 0:
            raise ValueError("invalid tier threshold")
        if threshold < minimum <= units:
            threshold, rate = minimum, step["price_sun_per_unit"]
    if type(rate) not in (int, float):
        raise ValueError("invalid unit price")
    rate = Decimal(str(rate))
    if not rate.is_finite() or rate <= 0:
        raise ValueError("invalid unit price")
    return int((rate * units).to_integral_value(rounding=ROUND_CEILING))


def fetch_prices(network):
    def empty_tier():
        return {"energy_unit_trx": None, "bandwidth_unit_trx": None, "totals": {65000: None, 131000: None}, "bandwidth_totals": {}}

    result = {
        "source": "tenergy",
        "observed_at": None,
        "tiers": {},
        **empty_tier(),
    }
    if network not in HOSTS:
        return result
    try:
        with httpx.Client(base_url=HOSTS[network], timeout=5, follow_redirects=False) as client:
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
                local_price = resource == "energy" and tier == "5m"
                if resource in ("energy", "bandwidth") and (local_price or row.get("available") is True):
                    raw = row["price_sun_per_unit"]
                    if type(raw) not in (int, float):
                        raise ValueError("invalid unit price")
                    sun = Decimal(str(raw))
                    if not sun.is_finite() or sun < 0:
                        raise ValueError("invalid unit price")
                    prices[resource + "_unit_trx"] = format(sun / 1_000_000, "f")
                    if resource == "energy":
                        quantities = (65000, 131000)
                    elif "min_amount" in row and "max_amount" in row:
                        quantities = sorted({row["min_amount"], *(
                            step["min_amount"] for step in row.get("price_steps", [])
                        )})
                    else:
                        continue
                    if local_price:
                        for units in quantities:
                            if row["min_amount"] <= units <= row["max_amount"]:
                                prices["totals"][units] = five_minute_energy_total(row, units)
                        continue
                    jobs.extend(
                        (tier, resource, units) for units in quantities
                        if row["min_amount"] <= units <= row["max_amount"] and units > 0
                    )

            def estimate(job):
                tier, resource, units = job
                try:
                    response = client.get(
                        "/estimate", params={"resource": resource, "amount": units, "tier": tier}
                    )
                    response.raise_for_status()
                    data = response.json()
                    if data["resource"] != resource or data["tier"] != tier or data["amount"] != units:
                        raise ValueError("estimate mismatch")
                    timestamp(data["as_of"])
                    return tier, resource, units, amount(data["total_amount_sun"])
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    return tier, resource, units, None

            with ThreadPoolExecutor(max_workers=4) as executor:
                for tier, resource, units, total in executor.map(estimate, jobs):
                    key = "totals" if resource == "energy" else "bandwidth_totals"
                    tiers[tier][key][units] = total or None
            if timestamp(table["valid_until"]) <= datetime.now(timezone.utc):
                raise ValueError("price window expired")
            result.update(observed_at=table["as_of"], tiers=tiers)
            # Keep the existing menu's 1h fields compatible.
            result.update(tiers.get("1h", empty_tier()))
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return result
    return result


def log_pricing_failure(stage, reason, network, resource, units, duration_seconds, *,
                        response=None, valid_until=None, error=None):
    fields = {
        "error_code": "PRICING_UNAVAILABLE",
        "pricing_stage": stage,
        "error_reason": reason,
        "network": network,
        "resource_type": resource,
        "target_units": units,
        "duration_seconds": duration_seconds,
    }
    if response is not None:
        fields["upstream_status_code"] = response.status_code
    if valid_until is not None:
        fields["price_ttl_seconds"] = round((valid_until - datetime.now(timezone.utc)).total_seconds(), 3)
    if error is not None:
        fields["error_type"] = type(error).__name__
    logging.getLogger("rental-service").warning("tenergy_quote_failed", extra=fields)


def fetch_quote(network, resource, units, duration_seconds):
    """Use published rates for five-minute energy and upstream estimates for other packages."""
    stage = "network"
    reason = "unsupported_network"
    response = valid_until = None

    def report(error=None):
        log_pricing_failure(stage, reason, network, resource, units, duration_seconds,
                            response=response, valid_until=valid_until, error=error)

    if network not in HOSTS:
        report()
        raise Error("PRICING_UNAVAILABLE", "Tenergy pricing unavailable for this network", 503)
    resource = resource.lower()
    try:
        stage, reason = "/prices", "request_failed"
        with httpx.Client(base_url=HOSTS[network], timeout=5, follow_redirects=False) as client:
            response = client.get("/prices")
            response.raise_for_status()
            reason = "invalid_price_payload"
            table = response.json()
            valid_until = timestamp(table["valid_until"])
            if table["network"] != network:
                reason = "network_mismatch"
                raise ValueError(reason)
            if valid_until <= datetime.now(timezone.utc):
                reason = "price_expired"
                raise ValueError("invalid price snapshot")
            timestamp(table["as_of"])
            stage, reason = "package_match", "invalid_price_item"
            local_price = resource == "energy" and duration_seconds == 300
            selected = None
            for row in table["items"]:
                tier = row["tier"]
                scale = {"m": 60, "h": 3600, "d": 86400}.get(tier[-1:])
                if (scale and tier[:-1].isdigit() and int(tier[:-1]) * scale == duration_seconds
                        and row["resource"] == resource and (local_price or row.get("available") is True)
                        and row["min_amount"] <= units <= row["max_amount"]):
                    selected = tier
                    break
            if selected is None:
                reason = "no_matching_package"
                report()
                raise Error("PRICING_UNAVAILABLE", "Tenergy has no available price for this package", 503)
            if local_price:
                stage, reason = "/prices", "invalid_price_rate"
                return {
                    "price_sun": five_minute_energy_total(row, units),
                    "price_version": f"tenergy:prices:{selected}:{table['as_of']}",
                    "valid_until": valid_until,
                }
            stage, reason = "/estimate", "request_failed"
            response = None
            response = client.get(
                "/estimate", params={"resource": resource, "amount": units, "tier": selected}
            )
            response.raise_for_status()
            reason = "invalid_estimate_payload"
            data = response.json()
            if data["resource"] != resource or data["tier"] != selected or data["amount"] != units:
                reason = "estimate_mismatch"
                raise ValueError(reason)
            timestamp(data["as_of"])
            total = amount(data["total_amount_sun"])
            if total <= 0:
                reason = "invalid_total"
                raise ValueError(reason)
            if valid_until <= datetime.now(timezone.utc):
                reason = "price_expired"
                raise ValueError("invalid or expired estimate")
            return {
                "price_sun": total,
                "price_version": f"tenergy:{selected}:{data['as_of']}",
                "valid_until": valid_until,
            }
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        report(exc)
        raise Error("PRICING_UNAVAILABLE", "Tenergy live pricing unavailable", 503, True) from None
