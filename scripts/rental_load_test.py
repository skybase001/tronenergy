"""Serial or parallel Nile TRX rentals. See docs/rental-load-test.md."""

import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime
from pathlib import Path

import httpx
from tronpy import Tron
from tronpy.exceptions import TransactionNotFound
from tronpy.keys import PrivateKey, is_base58check_address
from tronpy.providers import HTTPProvider

if __package__:
    from . import rental_metrics as metrics
else:
    import rental_metrics as metrics

FIELDS = "tenant_id idempotency_key quote_id receiver payment_mode payer_address".split()


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class RequestFailed(RuntimeError):
    def __init__(self, route, status, code, attempt):
        super().__init__(f"{route} HTTP {status} {code}")
        self.status = status
        self.code = code
        self.attempt = attempt


def request(client, key, route, token=None, body=None, *, retry_attempt=None):
    headers = {"X-API-Key": key}
    if token:
        headers["Idempotency-Key"] = token
    op = "quote" if route == "quotes" else "create_order" if route == "orders" else "get_order"
    delays = (2, 5, 15, 0) if retry_attempt is None else (0,)
    for attempt, delay in enumerate(delays, retry_attempt or 1):
        try:
            with metrics.measure(op, attempt, route.partition("/")[2]) as info:
                r = client.request("POST" if token else "GET", route, headers=headers, json=body)
                info["result"] = r.status_code
                if r.is_success:
                    data = r.json()
                    if op == "create_order":
                        info["order_id"] = data["order_id"]
                    if op == "quote":
                        require(data.get("quote_id"), "Quote missing ID")
        except httpx.TransportError:
            if not delay:
                raise
        else:
            if not delay or r.status_code not in (429, 502, 503, 504):
                break
            if r.status_code == 429:
                delay = 61
        time.sleep(delay)
    if not r.is_success:
        try:
            code = r.json().get("code") or r.json().get("error", {}).get("code")
        except (ValueError, AttributeError):
            code = None
        raise RequestFailed(route, r.status_code, code, attempt)
    return data


def issue(client, key, cfg, row, checkpoint, quote_only=False):
    token = row["idempotency_key"]
    if "quote_id" not in row:
        q = request(client, key, "quotes", token + "-q", cfg["quote"])
        row.update(quote_id=q["quote_id"], price=q["price_sun"])
        if q.get("expires_at"):
            row["quote_expires_at"] = q["expires_at"]
        checkpoint()
    if not quote_only and "order_id" not in row:
        body = dict(quote_id=row["quote_id"], receiver_address=row["receiver"], payer_address=cfg["payer"])
        try:
            order = request(client, key, "orders", token, body)
        except RequestFailed as exc:
            if exc.status != 409 or exc.code != "INSUFFICIENT_CAPACITY" or not row.get("quote_expires_at"):
                raise
            expires_at = datetime.fromisoformat(row["quote_expires_at"]).timestamp()
            if time.time() + 6 >= expires_at:
                raise
            time.sleep(6)
            if time.time() >= expires_at:
                raise
            order = request(client, key, "orders", token, body, retry_attempt=exc.attempt + 1)
        row["order_id"] = order["order_id"]
        checkpoint()


def pay(chain, wallet, cfg, row, order, spent, checkpoint):
    p = order["payment"]
    require(
        order["status"] == "WAITING_PAYMENT" and p and p["status"] == "WAITING",
        "Not payable. Check order and scanner before resuming",
    )
    require(
        (order["id"], order["tenant_id"], order["quote_id"], order["receiver"])
        == (row["order_id"], row["tenant_id"], row["quote_id"], row["receiver"]),
        "Order mismatch",
    )
    require(
        (p["order_id"], p["network"], p["asset"], p["payer_address"], p["receiver_address"])
        == (row["order_id"], "nile", "TRX", cfg["payer"], cfg["collector"]),
        "Payment destination mismatch",
    )
    amount = p["expected_amount_sun"]
    require(
        type(amount) is int and 0 < row["price"] == p["base_amount_sun"] < amount <= row["price"] + 9999,
        "Invalid amount",
    )
    require(amount <= cfg["max_order_sun"] and spent + amount <= cfg["max_total_sun"], "Budget exceeded")
    ref = chain.get_latest_solid_block_id()
    tx = chain.trx.transfer(cfg["payer"], cfg["collector"], amount).build(offline=True, ref_block_id=ref)
    require(
        datetime.fromisoformat(p["expires_at"]).timestamp() > time.time() + 90, "Payment too close to expiry"
    )
    tx.sign(wallet)
    # Never construct a second transfer after an ambiguous broadcast, even after a crash.
    row.update(txid=tx.txid, payment_id=p["id"], amount=amount)
    checkpoint()
    print("Broadcasting", row["order_id"], tx.txid, amount, "SUN", flush=True)
    row["broadcast_at"] = time.time()
    with metrics.measure("broadcast", order_id=row["order_id"]):
        result = chain.broadcast(tx)
        require(result.get("result") is True and result["txid"] == tx.txid, "Verify broadcast manually")


def matched(row, order):
    p = order["payment"]
    require(p["id"] == row["payment_id"] and p["expected_amount_sun"] == row["amount"], "Payment changed")
    if p["status"] == "WAITING" and order["status"] == "WAITING_PAYMENT":
        return False
    require(
        p["status"] in ("PAID", "FULFILLED")
        and p["paid_txid"] == row["txid"]
        and order["status"]
        in ("WAITING_PAYMENT", "RESERVED", "DELEGATING", "ACTIVE", "RECLAIMING", "COMPLETED"),
        f"Check payment {row['order_id']} {p['status']} {order['status']}",
    )
    return True


def settle(client, key, chain, wallet, cfg, row, spent, checkpoint):
    def fetch():
        return request(client, key, "orders/" + row["order_id"])

    if "txid" not in row:
        pay(chain, wallet, cfg, row, fetch(), spent, checkpoint)
    deadline = time.monotonic() + 900
    while not matched(row, fetch()):
        require(time.monotonic() < deadline, "Payment timeout. Inspect saved txid, do not resend")
        time.sleep(5)
    if "broadcast_at" in row:
        row["matched_ms"] = round(1000 * (time.time() - row["broadcast_at"]), 3)
    row["paid"] = True
    checkpoint()

    print("Matched", row["order_id"], flush=True)


def nile_client():
    return Tron(provider=HTTPProvider("https://nile.trongrid.io", api_key=os.getenv("TE_RPC_API_KEY")))


def validate_parallel(cfg, args):
    require("concurrency" not in cfg, "Set concurrency via CLI only")
    if args.concurrency is None:
        require(not args.fund_wallets, "Specify --concurrency for wallet funding")
        return
    require(
        args.auto_register and 1 <= args.concurrency <= cfg["users"],
        "Use --auto-register and 1..users concurrency",
    )
    require(args.fund_wallets, "Explicit --fund-wallets required for generated wallets")
    for field in ("fund_per_wallet_sun", "max_funding_sun"):
        require(type(cfg.get(field)) is int and cfg[field] > 0, "Set positive " + field)
    total = cfg["users"] * cfg["fund_per_wallet_sun"]
    require(total <= cfg["max_funding_sun"], "Funding cap exceeded")
    require(
        cfg["max_order_sun"] * cfg["orders"] <= cfg["max_total_sun"], "Budget must cover all parallel orders"
    )
    require(
        cfg["fund_per_wallet_sun"] > cfg["orders_per_user"] * cfg["max_order_sun"],
        "Include fee headroom per wallet",
    )
    cfg["concurrency"] = args.concurrency
    print("Nile funding SUN", total, "excluding fees; concurrency", args.concurrency)


def check_private(path):
    require(not path.stat().st_mode & 0o077, "Protect wallet files and directories")


def prepare_wallets(folder, state, chain, master):
    cfg = state["config"]
    vault = folder / "wallets"
    vault.mkdir(mode=0o700, exist_ok=True)
    require(not vault.is_symlink(), "Unexpected wallet directory symlink")
    check_private(vault)
    wallets = {}

    def checkpoint():
        save(folder / "state.json", state)

    for i, user in enumerate(state["users"]):
        path = vault / f"{i}.key"
        require(not path.is_symlink(), "Unexpected wallet symlink")
        if not path.exists():
            require("payer" not in user and "fund_txid" not in user, "Restore original wallet keys")
            save(path, PrivateKey.random().hex())
        check_private(path)
        key = PrivateKey(bytes.fromhex(json.loads(path.read_text())))
        address = key.public_key.to_base58check_address()
        require(
            user.setdefault("payer", address) == address and address not in (cfg["payer"], cfg["collector"]),
            "Unexpected payer key",
        )
        wallets[user["tenant_id"]] = key
    require(len({u["payer"] for u in state["users"]}) == cfg["users"], "Duplicate wallet")
    checkpoint()
    amount = cfg["fund_per_wallet_sun"]
    missing = sum("fund_txid" not in user for user in state["users"])
    if missing:
        require(
            chain.get_account(cfg["payer"]).get("balance", 0) >= amount * missing,
            "Insufficient funding balance",
        )
    for user in state["users"]:
        if "fund_txid" in user:
            continue
        ref = chain.get_latest_solid_block_id()
        tx = chain.trx.transfer(cfg["payer"], user["payer"], amount).build(offline=True, ref_block_id=ref)
        tx.sign(master)
        user["fund_txid"] = tx.txid
        checkpoint()
        print("Funding", user["payer"], tx.txid, flush=True)
        result = chain.broadcast(tx)
        require(result.get("result") is True and result["txid"] == tx.txid, "Check funding transaction")
    deadline = time.monotonic() + 900
    for user in state["users"]:
        if user.get("funded"):
            continue
        while True:
            try:
                receipt = chain.get_solid_transaction_info(user["fund_txid"])
                break
            except TransactionNotFound:
                require(time.monotonic() < deadline, "Funding timeout; inspect saved txid")
                time.sleep(5)
        require(
            receipt.get("id") == user["fund_txid"]
            and "blockNumber" in receipt
            and receipt.get("result", "SUCCESS") == "SUCCESS"
            and receipt.get("receipt", {}).get("result", "SUCCESS") == "SUCCESS",
            "Funding failed",
        )
        require(chain.get_account(user["payer"]).get("balance", 0) >= amount, "Check funded wallet balance")
        user["funded"] = True
        checkpoint()
    return wallets


def parallel_orders(folder, state, keys, client, wallets):
    cfg = state["config"]
    lock = threading.Lock()

    def work(index, phase):
        row = state["rows"][index].copy()
        tenant = row["tenant_id"]
        wallet = wallets[tenant]
        payer = wallet.public_key.to_base58check_address()
        require(row["payer_address"] == payer, "Batch payer mismatch")
        local = dict(cfg, payer=payer)

        def checkpoint():
            with lock:
                state["rows"][index] = row.copy()
                save(folder / "state.json", state)

        if phase == "settle":
            # Preflight reserves max_order_sun for every planned order.
            settle(client, keys[tenant], nile_client(), wallet, local, row, 0, checkpoint)
        else:
            issue(client, keys[tenant], local, row, checkpoint, quote_only=phase == "quote")

    size = cfg["concurrency"]
    require(len(state["rows"]) == cfg["orders"], "Incomplete batch plan")
    with ThreadPoolExecutor(max_workers=size) as pool:
        for start in range(0, len(state["rows"]), size):
            indexes = [
                i
                for i in range(start, min(start + size, len(state["rows"])))
                if not state["rows"][i].get("paid")
            ]
            if not indexes:
                continue
            require(len({state["rows"][i]["tenant_id"] for i in indexes}) == len(indexes), "Duplicate tenant")
            print("Wave", start + 1, "pending", len(indexes), flush=True)
            failures = []
            for phase in ("quote", "order", "settle"):
                futures = [pool.submit(copy_context().run, work, i, phase) for i in indexes]
                succeeded = []
                for i, future in zip(indexes, futures):
                    try:
                        future.result()
                    except Exception as exc:
                        failures.append(exc)
                        print("Failed", phase, i + 1, type(exc).__name__, flush=True)
                    else:
                        succeeded.append(i)
                indexes = succeeded
            if failures:
                raise ExceptionGroup("Wave failed; inspect state before resuming", failures)


def run(folder, state, keys, client, chain, wallet):
    cfg, rows = state["config"], state["rows"]

    def checkpoint():
        save(folder / "state.json", state)

    def fetch(r):
        return request(client, keys[r["tenant_id"]], "orders/" + r["order_id"])

    if cfg.get("concurrency"):
        parallel_orders(folder, state, keys, client, wallet)
    for i, row in enumerate(rows, 1):
        if row.get("paid"):
            continue
        print(i, "/", len(rows), row["tenant_id"], flush=True)
        issue(client, keys[row["tenant_id"]], cfg, row, checkpoint)
        settle(
            client,
            keys[row["tenant_id"]],
            chain,
            wallet,
            cfg,
            row,
            sum(r.get("amount", 0) for r in rows),
            checkpoint,
        )
    with (folder / "batch.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    deadline = time.monotonic() + cfg["quote"]["duration_seconds"] + 3600
    while True:
        pending = 0
        for row in rows:
            if row.get("status") == "COMPLETED":
                continue
            order = fetch(row)
            require(matched(row, order), "Payment no longer confirmed")
            status = order["status"]
            if row.get("status") != status:
                print(row["order_id"], status, flush=True)
                row["status"] = status
            pending += status != "COMPLETED"
        checkpoint()
        if not pending:
            break
        require(time.monotonic() < deadline, f"{pending} incomplete. Check workers and resume")
        time.sleep(30)
    if os.getenv("TE_DATABASE_URL"):
        with (folder / "report.json").open("w") as out:
            subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).with_name("reconcile_batch.py")),
                    str(folder / "batch.csv"),
                ],
                stdout=out,
                check=True,
            )
        print("Reconciliation passed")
    else:
        print("COMPLETED via API only. Set TE_DATABASE_URL and resume for reconciliation.")


def configure(cfg, args):
    if not args.auto_register:
        require(args.users is None and args.orders_per_user is None, "Use --auto-register with user counts")
        keys = json.loads(Path(os.environ["TENANT_KEYS"]).read_text())
        require(cfg["targets"], "Missing targets")
        for tenant, receiver in cfg["targets"]:
            require(keys[tenant] and is_base58check_address(receiver), "Invalid target")
        return keys
    require(
        args.users and args.users > 0 and args.orders_per_user and args.orders_per_user > 0,
        "Specify positive --users and --orders-per-user",
    )
    require(os.getenv("TE_DATABASE_URL"), "Set TE_DATABASE_URL for the writable Nile test database")
    require("targets" not in cfg and "orders" not in cfg, "Replace targets and orders with receiver")
    require(("receiver" in cfg) != ("receivers" in cfg), "Set exactly one of receiver or receivers")
    if "receivers" in cfg:
        receivers = cfg["receivers"]
        require(isinstance(receivers, list) and len(receivers) == args.users,
                "Set one receiver per user in receivers")
        require(all(isinstance(address, str) and is_base58check_address(address) for address in receivers),
                "Invalid address in receivers")
        require(len(set(receivers)) == len(receivers), "Duplicate address in receivers")
    else:
        require(is_base58check_address(cfg["receiver"]), "Invalid receiver")
    cfg.update(
        users=args.users, orders_per_user=args.orders_per_user, orders=args.users * args.orders_per_user
    )
    return {}


def simulated_batch(cfg):
    import secrets

    # Separate bigint namespace, outside real Telegram IDs. Persist before the first registration.
    return dict(
        config=cfg,
        rows=[],
        bot_id=(1 << 60) + secrets.randbits(59),
        users=[
            dict(user_id=(1 << 60) + i) for i in secrets.SystemRandom().sample(range(1 << 59), cfg["users"])
        ],
    )


def register_targets(state, path, keys):
    from tronenergy_domain.config import settings as domain_settings
    from tronenergy_storage.db import one, transaction
    from tronenergy_telegram import repository

    require(domain_settings().network == "nile", "Nile test database only")
    bot = state["bot_id"]
    require(1 << 60 <= bot < 1 << 61, "Invalid simulated bot")
    os.environ["TE_TG_BOT_ID"] = str(bot)
    require(repository.settings().bot_id == bot, "Unexpected bot settings")
    targets = []
    cfg = state["config"]
    for index, user in enumerate(state["users"]):
        uid = user["user_id"]
        require(1 << 60 <= uid < 1 << 61, "Invalid simulated user")
        if "tenant_id" not in user:
            with metrics.measure("register"):
                binding = repository.register(uid, uid)
            require(binding["active"] and binding["chat_id"] == uid, "Inactive or unexpected binding")
            user["tenant_id"] = binding["tenant_id"]
            save(path, state)
        tenant = user["tenant_id"]
        with transaction() as conn:
            customer = one(
                conn,
                """SELECT c.api_key FROM telegram_customers c
                JOIN telegram_bindings b ON b.tenant_id=c.tenant_id
                WHERE b.bot_id=%s AND b.user_id=%s AND b.chat_id=%s AND b.active AND c.tenant_id=%s""",
                (bot, uid, uid, tenant),
            )
        require(customer and customer["api_key"], "Missing active test binding. Check batch database")
        keys[tenant] = customer["api_key"]
        receiver = cfg["receivers"][index] if "receivers" in cfg else cfg["receiver"]
        targets.append((tenant, receiver))
    require(len(keys) == state["config"]["users"], "Unexpected tenant count")
    print("Simulated Telegram tenants:", len(keys), flush=True)
    return targets


def sweep_wallets(folder, state, chain, destination, reserve, send):
    """One return transaction per funded wallet. Never replace an uncertain transaction."""
    cfg = state["config"]
    require(
        cfg.get("concurrency")
        and cfg["payer"] == destination != cfg["collector"]
        and is_base58check_address(destination),
        "Expected original Nile funding address",
    )
    require(reserve > 0, "Set a positive fee reserve in SUN")
    rows = state["rows"]
    report = json.loads((folder / "report.json").read_text(encoding="utf8"))
    require(
        len(rows)
        == cfg["orders"]
        == report["expected_orders"]
        == report["observed_orders"]
        == len(report["rows"])
        and report["failed_rows"] == 0,
        "Require complete, successful reconciliation",
    )
    users = state["users"]
    addresses = {u["tenant_id"]: u["payer"] for u in users}
    require(
        len(users) == len(addresses) == len(set(addresses.values())) == cfg["users"], "Invalid wallet list"
    )
    seen = set()
    for row, detail in zip(rows, report["rows"]):
        require(
            row.get("paid")
            and row.get("status") == "COMPLETED"
            and not detail["errors"]
            and row["order_id"] == detail["response_order_id"]
            and row["order_id"] not in seen
            and row["payer_address"] == detail["payer_address"] == addresses[row["tenant_id"]]
            and row["tenant_id"] == detail["tenant_id"]
            and len(detail["orders"]) == 1
            and detail["orders"][0]["paid_txid"] == row["txid"],
            "Unreconciled order",
        )
        seen.add(row["order_id"])
    require({r["tenant_id"] for r in rows} == set(addresses), "Missing tenant orders")
    vault = folder / "wallets"
    require(not vault.is_symlink(), "Unexpected wallet directory symlink")
    check_private(vault)
    wallets = {}
    for i, user in enumerate(users):
        path = vault / f"{i}.key"
        require(user.get("funded") and not path.is_symlink(), "Check funding and wallet files")
        check_private(path)
        key = PrivateKey(bytes.fromhex(json.loads(path.read_text())))
        address = key.public_key.to_base58check_address()
        require(
            address == user["payer"] and address not in (destination, cfg["collector"]), "Unexpected wallet"
        )
        wallets[address] = key
    path = folder / "sweep.json"
    ledger = (
        json.loads(path.read_text())
        if path.exists()
        else dict(destination=destination, reserve_sun=reserve, wallets={})
    )
    require(
        ledger["destination"] == destination and ledger["reserve_sun"] == reserve,
        "Use original sweep settings",
    )
    entries = ledger["wallets"]
    require(set(entries) <= set(wallets), "Unexpected sweep record")

    def checkpoint():
        ledger["confirmed_sun"] = sum(e["amount_sun"] for e in entries.values() if e["status"] == "confirmed")
        save(path, ledger)

    print("Nile return address", destination, "fee allowance per wallet SUN", reserve, flush=True)
    total = 0
    for address, key in wallets.items():
        if address in entries:
            print(address, entries[address]["status"], entries[address].get("txid", ""))
            continue
        balance = chain.get_account(address).get("balance", 0)
        amount = max(0, balance - reserve)
        print(address, "return SUN", amount, flush=True)
        total += amount
        if not send:
            continue
        entry = dict(balance_sun=balance, amount_sun=amount, status="skipped")
        entries[address] = entry
        if not amount:
            checkpoint()
            continue
        ref = chain.get_latest_solid_block_id()
        tx = chain.trx.transfer(address, destination, amount).build(offline=True, ref_block_id=ref)
        tx.sign(key)
        entry.update(status="pending", txid=tx.txid)
        checkpoint()
        result = chain.broadcast(tx)
        require(
            result.get("result") is True and result["txid"] == tx.txid, "Check sweep txid before resuming"
        )
    if not send:
        print("Preview only. New transfers SUN", total)
        return
    deadline = time.monotonic() + 900
    for entry in entries.values():
        if entry["status"] != "pending":
            continue
        while True:
            try:
                receipt = chain.get_solid_transaction_info(entry["txid"])
                break
            except TransactionNotFound:
                require(time.monotonic() < deadline, "Sweep timeout; inspect sweep.json")
                time.sleep(5)
        require(receipt.get("id") == entry["txid"] and "blockNumber" in receipt, "Unverified sweep receipt")
        success = (
            receipt.get("result", "SUCCESS") == "SUCCESS"
            and receipt.get("receipt", {}).get("result", "SUCCESS") == "SUCCESS"
        )
        entry.update(status="confirmed" if success else "failed", fee_sun=receipt.get("fee", 0))
        checkpoint()
    require(
        all(e["status"] in ("confirmed", "skipped") for e in entries.values()),
        "Inspect failed sweep in sweep.json",
    )
    print("Confirmed returns SUN", ledger["confirmed_sun"], "report", path)


def sweep_only():

    parser = argparse.ArgumentParser(description="Preview or resume returns for a reconciled Nile batch")
    parser.add_argument("--sweep-only", type=Path, required=True)
    parser.add_argument("--return-to", required=True, help="Must equal original funding address")
    parser.add_argument("--sweep-reserve-sun", type=int, default=1000000)
    parser.add_argument("--send-nile-trx", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    import fcntl

    folder = args.sweep_only
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads((folder / "state.json").read_text())
        chain = nile_client()
        require(chain.get_block(0)["blockID"] == state["config"]["genesis"], "Nile genesis mismatch")
        sweep_wallets(folder, state, chain, args.return_to, args.sweep_reserve_sun, args.send_nile_trx)


def main():
    if sys.argv[1:2] == ["--sweep-only"]:
        return sweep_only()

    if sys.argv[1:2] == ["--report-only"]:
        parser = argparse.ArgumentParser(description="Rebuild reports without issuing orders or payments")
        parser.add_argument("--report-only", type=Path, required=True)
        folder = parser.parse_args().report_only
        state = json.loads((folder / "state.json").read_text())
        metrics.publish(folder, state, "snapshot")
        return
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Reports only: python scripts/rental_load_test.py --report-only FOLDER"
    )
    parser.add_argument("config", type=Path)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--send-nile-trx", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--auto-register", action="store_true", help="Register synthetic users in the Nile test database"
    )
    parser.add_argument("--users", type=int)
    parser.add_argument("--orders-per-user", type=int)
    parser.add_argument(
        "--concurrency", type=int, help="Independent generated wallets per wave (auto registration only)"
    )
    parser.add_argument("--fund-wallets", action="store_true", help="Fund generated Nile wallets from payer")
    parser.add_argument(
        "--sweep-wallets", action="store_true", help="Return child TRX after successful reconciliation"
    )
    parser.add_argument("--sweep-reserve-sun", type=int, default=1000000)
    args = parser.parse_args()
    require(
        not args.sweep_wallets or (args.concurrency and args.sweep_reserve_sun > 0),
        "Sweep requires concurrent wallets and a positive reserve",
    )
    os.umask(0o077)
    cfg = json.loads(args.config.read_text())
    keys = configure(cfg, args)
    require(is_base58check_address(cfg["collector"]), "Check collector")
    secret = Path(os.environ["PAYER_KEY_FILE"])
    require(not secret.stat().st_mode & 0o077, "chmod 600 the payer key")
    wallet = PrivateKey(bytes.fromhex(secret.read_text().strip()))
    require(wallet.public_key.to_base58check_address() == cfg["payer"] != cfg["collector"], "Wrong wallet")
    for n in (cfg["orders"], cfg["max_order_sun"], cfg["max_total_sun"], cfg["quote"]["duration_seconds"]):
        require(type(n) is int and n > 0, "Expected positive integers")
    validate_parallel(cfg, args)
    url = httpx.URL(cfg["base_url"])
    require(
        url.scheme == "https" or (url.scheme == "http" and url.host in ("localhost", "127.0.0.1")),
        "Use HTTPS or local tunnel",
    )
    chain = nile_client()
    require(chain.get_block(0)["blockID"] == cfg["genesis"], "Nile genesis mismatch")
    print("Nile", cfg["orders"], "orders, max SUN", cfg["max_total_sun"], "to", cfg["collector"])
    if not args.send_nile_trx:
        print("Preflight only")
        return
    import fcntl

    folder = args.folder
    if not args.resume:
        folder.mkdir(parents=True, exist_ok=False)
    with (
        (folder / "lock").open("a") as lock,
        httpx.Client(
            base_url=str(url).rstrip("/") + "/v1/",
            timeout=30,
            limits=httpx.Limits(max_connections=max(100, args.concurrency or 1)),
        ) as client,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = folder / "state.json"
        if args.resume:
            state = json.loads(path.read_text())
            require(state["config"] == cfg, "Batch configuration changed")
        else:
            state = simulated_batch(cfg) if args.auto_register else dict(config=cfg, rows=[])
            save(path, state)
        with metrics.recording(folder, state):
            targets = register_targets(state, path, keys) if args.auto_register else cfg["targets"]
            if args.concurrency:
                wallet = prepare_wallets(folder, state, chain, wallet)
            if not state["rows"]:
                rows = []
                for i in range(cfg["orders"]):
                    tenant, receiver = targets[i % len(targets)]
                    rows.append(
                        dict(
                            tenant_id=tenant,
                            receiver=receiver,
                            payer_address=wallet[tenant].public_key.to_base58check_address()
                            if args.concurrency
                            else cfg["payer"],
                            payment_mode="auto",
                            idempotency_key=uuid.uuid4().hex,
                        )
                    )
                state["rows"] = rows
                save(path, state)
            run(folder, state, keys, client, chain, wallet)
        if args.sweep_wallets:
            sweep_wallets(folder, state, chain, cfg["payer"], args.sweep_reserve_sun, True)


if __name__ == "__main__":
    main()
