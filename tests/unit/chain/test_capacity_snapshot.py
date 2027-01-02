from unittest.mock import Mock

import pytest
from tronenergy_chain.rpc import RPC


@pytest.mark.parametrize("case", ["included", "failed", "failed_receipt", "absent", "newer", "fork"])
def test_capacity_credits_only_success_in_same_snapshot(case):
    node = Mock(spec=RPC)
    node.capacity.return_value = 150
    heads = iter(["a", "b", "c", "d"] if case == "fork" else ["a", "a"])

    def call(method, payload=None):
        if method == "getnowblock":
            return {"blockID": next(heads), "block_header": {"raw_data": {"number": 20}}}
        if method == "gettransactioninfobyid":
            return {
                "id": "tx",
                "blockNumber": 21 if case == "newer" else 19,
                "result": "FAILED" if case == "failed_receipt" else "SUCCESS",
            }
        assert method == "getblockbynum" and payload == {"num": 19}
        return {
            "block_header": {"raw_data": {"number": 19}},
            "transactions": [
                {
                    "txID": "other" if case == "absent" else "tx",
                    "ret": [{"contractRet": "FAILED" if case == "failed" else "SUCCESS"}],
                }
            ],
        }

    node.call.side_effect = call
    snapshot = RPC.capacity_snapshot(node, "pool", "ENERGY", [{"order_id": "o", "txid": "tx"}])
    assert snapshot == (150, 20, ["o"] if case == "included" else [])
