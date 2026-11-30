import pytest
from tronenergy_telegram.api_client import amount_units, api


@pytest.mark.parametrize(
    "value,decimals,expected", [("1.000001", 6, 1000001), ("0.12345678", 8, 12345678), ("10", 0, 10)]
)
def test_exact_amount(value, decimals, expected):
    assert amount_units(value, decimals) == expected


@pytest.mark.parametrize("value", ["0", "-1", "1e6", "0.0000001", "NaN", "Infinity", "9000000001"])
def test_invalid_amount(value):
    with pytest.raises(ValueError):
        amount_units(value, 6)


@pytest.mark.parametrize(
    "path", ["/v1/admin/orders/o/approve", "/internal/sign", "/v1/orders/../../admin/pools"]
)
def test_customer_client_cannot_call_privileged_endpoint(path):
    with pytest.raises(ValueError):
        api("tenant", "POST", path, {})
