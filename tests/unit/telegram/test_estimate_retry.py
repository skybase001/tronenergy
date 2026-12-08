from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from tronenergy_telegram import api_client
from tronenergy_telegram.api_client import RemoteError


@pytest.mark.parametrize(
    "path,retryable",
    [
        ("/v1/estimates/transfers", False),
        ("/v1/orders", True),
        ("/v1/orders/order-1/cancel", True),
    ],
)
@pytest.mark.parametrize("code", ["RPC_REJECTED", "BACKEND_UNAVAILABLE"])
def test_only_estimates_release_retry_queue(monkeypatch, path, retryable, code):
    conn = MagicMock()
    monkeypatch.setattr(api_client, "transaction", lambda: nullcontext(conn))
    monkeypatch.setattr(
        api_client,
        "one",
        lambda *args: {
            "tenant_id": "tenant",
            "method": "POST",
            "path": path,
            "body": {"amount": 1},
            "status": "UNKNOWN",
        },
    )
    error = RemoteError(code, True, "request-1")

    def fail(*args):
        raise error

    monkeypatch.setattr(api_client, "api", fail)
    with pytest.raises(RemoteError) as caught:
        api_client.action(
            {"bot_id": 1, "user_id": 2, "tenant_id": "tenant"},
            "existing-operation",
            "POST",
            path,
            {"amount": 1},
        )
    assert caught.value.retryable is retryable
    assert caught.value.request_id == "request-1"
    rejected = [c for c in conn.execute.call_args_list if "status='REJECTED'" in c.args[0]]
    assert bool(rejected) is (not retryable)
