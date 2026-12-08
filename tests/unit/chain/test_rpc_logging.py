import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from tronenergy_chain import rpc as rpc_module
from tronenergy_domain.models import Error
from tronenergy_observability.log import JsonFormatter, request_id_context


@pytest.mark.parametrize(
    "body,reason",
    [
        ({"Error": "balance is not sufficient"}, "balance is not sufficient"),
        ({"Error": "invalid key secret-for-test"}, "invalid key [REDACTED]"),
        ([], "Expected JSON object; received list"),
    ],
)
def test_rpc_rejection_logs_node_reason(monkeypatch, caplog, body, reason):
    monkeypatch.setattr(
        rpc_module, "settings", lambda: SimpleNamespace(rpc_api_key=SecretStr("secret-for-test"))
    )
    rpc = rpc_module.RPC.__new__(rpc_module.RPC)
    token = request_id_context.set("test-request")
    try:
        with httpx.Client(
            base_url="https://node.example",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body)),
        ) as client:
            rpc.client = client
            with caplog.at_level(logging.WARNING), pytest.raises(Error):
                rpc.call("createtransaction", {"amount": 1})
        record = next(r for r in caplog.records if r.getMessage() == "rpc_rejected")
        output = json.loads(JsonFormatter().format(record))
        assert output["rpc_method"] == "wallet/createtransaction"
        assert output["error_reason"] == reason
        assert output["request_id"] == "test-request"
        assert output["status_code"] == 200
        assert "secret-for-test" not in json.dumps(output)
    finally:
        request_id_context.reset(token)
