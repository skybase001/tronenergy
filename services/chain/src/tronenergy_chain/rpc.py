import logging
from functools import lru_cache

import httpx
from tronenergy_domain.config import settings
from tronenergy_domain.models import Error


class RPC:
    def __init__(self):
        cfg = settings()
        self.client = httpx.Client(
            base_url=cfg.rpc_url,
            timeout=cfg.rpc_timeout,
            headers={"TRON-PRO-API-KEY": cfg.rpc_api_key.get_secret_value()},
        )

    def call(self, method, payload=None, solid=False):
        path = ("walletsolidity/" if solid else "wallet/") + method
        try:
            response = self.client.post(path, json=payload or {})
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise Error("RPC_UNAVAILABLE", "TRON node unavailable", 503, True) from exc
        if not isinstance(data, dict) or data.get("Error"):
            reason = (
                str(data.get("Error"))
                if isinstance(data, dict)
                else ("Expected JSON object; received " + type(data).__name__)
            )
            # Nodes may echo credentials in errors; keep diagnostics without exposing the API key.
            api_key = settings().rpc_api_key.get_secret_value()
            if api_key:
                reason = reason.replace(api_key, "[REDACTED]")
            logging.getLogger("chain-service").warning(
                "rpc_rejected",
                extra={
                    "rpc_method": path,
                    "status_code": response.status_code,
                    "error_code": "RPC_REJECTED",
                    "error_reason": reason[:4096],
                },
            )
            raise Error("RPC_REJECTED", "TRON node rejected the request", 502, True)
        logging.getLogger("chain-service").debug("rpc_completed")
        return data

    def network_check(self):
        expected = settings().genesis_block_id
        if not expected:
            raise Error("NETWORK_NOT_VERIFIED", "configure an independently verified genesis block ID", 503)
        block = self.call("getblockbynum", {"num": 0})
        if block.get("blockID") != expected:
            raise Error("NETWORK_MISMATCH", "RPC network does not match configuration", 503)

    def account(self, address):
        return self.call("getaccount", {"address": address, "visible": True})

    def resources(self, address):
        return self.call("getaccountresource", {"address": address, "visible": True})

    def receiver(self, address):
        account = self.account(address)
        if not account.get("address") or account.get("type") == "Contract":
            raise Error("INVALID_RECEIVER", "receiver must be an activated external account", 422)
        return account

    def capacity(self, address, resource):
        data = self.call(
            "getcandelegatedmaxsize",
            {"owner_address": address, "type": 1 if resource == "ENERGY" else 0, "visible": True},
        )
        return int(data.get("max_size", 0))

    def capacity_snapshot(self, address, resource, pending):
        """Identify HELD delegations already consumed in the sampled full-node state."""
        if pending:
            head = self.call("getnowblock")
            for _ in range(2):
                height = head["block_header"]["raw_data"]["number"]
                blocks = {height: head}
                reflected = []
                for operation in pending:
                    txid = operation["txid"]
                    receipt = self.call("gettransactioninfobyid", {"value": txid})
                    number = receipt.get("blockNumber")
                    if (
                        receipt.get("id") != txid
                        or receipt.get("result") == "FAILED"
                        or type(number) is not int
                        or not 0 <= number <= height
                    ):
                        continue
                    if number not in blocks:
                        blocks[number] = self.call("getblockbynum", {"num": number})
                    block = blocks[number]
                    if block.get("block_header", {}).get("raw_data", {}).get("number") != number:
                        continue
                    if any(
                        tx.get("txID") == txid
                        and len(tx.get("ret", [])) == 1
                        and tx["ret"][0].get("contractRet") == "SUCCESS"
                        for tx in block.get("transactions", [])
                    ):
                        reflected.append(operation["order_id"])
                amount = self.capacity(address, resource)
                end = self.call("getnowblock")
                if head.get("blockID") and head["blockID"] == end.get("blockID"):
                    return amount, height, reflected
                head = end
        amount = self.capacity(address, resource)
        height = self.call("getnowblock")["block_header"]["raw_data"]["number"]
        return amount, height, []

    def delegated(self, owner, receiver, resource, solid=True):
        data = self.call(
            "getdelegatedresourcev2",
            {"fromAddress": owner, "toAddress": receiver, "visible": True},
            solid=solid,
        )
        field = "frozen_balance_for_energy" if resource == "ENERGY" else "frozen_balance_for_bandwidth"
        return sum(int(row.get(field, 0)) for row in data.get("delegatedResource", []))


@lru_cache
def rpc():
    return RPC()
