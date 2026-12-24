"""Serial Nile TRX rentals. See docs/serial-rental.md."""

import argparse
import csv
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx
from tronpy import Tron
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


def request(client, key, route, token=None, body=None):
    headers = {"X-API-Key": key}
    if token:
        headers["Idempotency-Key"] = token
    op = "quote" if route == "quotes" else "create_order" if route == "orders" else "get_order"
    for attempt, delay in enumerate((2, 5, 15, 0), 1):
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
        raise RuntimeError(f"{route} HTTP {r.status_code} {code}")
    return data


def issue(client, key, cfg, row, checkpoint):
    token = row["idempotency_key"]
    if "quote_id" not in row:
        q = request(client, key, "quotes", token + "-q", cfg["quote"])
        row.update(quote_id=q["quote_id"], price=q["price_sun"])
        checkpoint()
    if "order_id" not in row:
        body = dict(quote_id=row["quote_id"], receiver_address=row["receiver"], payer_address=cfg["payer"])
        row["order_id"] = request(client, key, "orders", token, body)["order_id"]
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


def run(folder, state, keys, client, chain, wallet):
    cfg, rows = state["config"], state["rows"]

    def checkpoint():
        save(folder / "state.json", state)

    def fetch(r):
        return request(client, keys[r["tenant_id"]], "orders/" + r["order_id"])

    for i, row in enumerate(rows, 1):
        if row.get("paid"):
            continue
        print(i, "/", len(rows), row["tenant_id"], flush=True)
        issue(client, keys[row["tenant_id"]], cfg, row, checkpoint)
        if "txid" not in row:
            pay(chain, wallet, cfg, row, fetch(row), sum(r.get("amount", 0) for r in rows), checkpoint)
        deadline = time.monotonic() + 900
        while not matched(row, fetch(row)):
            require(time.monotonic() < deadline, "Payment timeout. Inspect saved txid, do not resend")
            time.sleep(5)
        if "broadcast_at" in row:
            row["matched_ms"] = round(1000 * (time.time() - row["broadcast_at"]), 3)
        row["paid"] = True
        checkpoint()
        print("Matched", row["order_id"], flush=True)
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
    for user in state["users"]:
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
        targets.append((tenant, state["config"]["receiver"]))
    require(len(keys) == state["config"]["users"], "Unexpected tenant count")
    print("Simulated Telegram tenants:", len(keys), flush=True)
    return targets


def main():

    if sys.argv[1:2] == ["--report-only"]:
        parser = argparse.ArgumentParser(description="Rebuild reports without issuing orders or payments")
        parser.add_argument("--report-only", type=Path, required=True)
        folder = parser.parse_args().report_only
        state = json.loads((folder / "state.json").read_text())
        metrics.publish(folder, state, "snapshot")
        return
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Reports only: python scripts/serial_rental.py --report-only FOLDER"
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
    args = parser.parse_args()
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
    url = httpx.URL(cfg["base_url"])
    require(
        url.scheme == "https" or (url.scheme == "http" and url.host in ("localhost", "127.0.0.1")),
        "Use HTTPS or local tunnel",
    )
    chain = Tron(provider=HTTPProvider("https://nile.trongrid.io", api_key=os.getenv("TE_RPC_API_KEY")))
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
        httpx.Client(base_url=str(url).rstrip("/") + "/v1/", timeout=30) as client,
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
            if not state["rows"]:
                rows = []
                for i in range(cfg["orders"]):
                    tenant, receiver = targets[i % len(targets)]
                    rows.append(
                        dict(
                            tenant_id=tenant,
                            receiver=receiver,
                            payer_address=cfg["payer"],
                            payment_mode="auto",
                            idempotency_key=uuid.uuid4().hex,
                        )
                    )
                state["rows"] = rows
                save(path, state)
            run(folder, state, keys, client, chain, wallet)


if __name__ == "__main__":
    main()
