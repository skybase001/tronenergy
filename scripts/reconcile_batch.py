"""Reconcile completed rental orders against the pre-submission CSV manifest."""
import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

FIELDS = ("tenant_id", "idempotency_key", "quote_id", "receiver", "payment_mode", "payer_address")


def read_manifest(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(FIELDS):
            raise ValueError(f"CSV header must be {','.join(FIELDS)}")
        rows = list(reader)
    if not rows:
        raise ValueError("empty manifest")
    keys, quotes = set(), set()
    for line, row in enumerate(rows, 2):
        if None in row or any(not row[f] for f in FIELDS[:-1]) or row["payer_address"] is None:
            raise ValueError(f"line {line}: missing field or unexpected column")
        key = (row["tenant_id"], row["idempotency_key"])
        if key in keys or row["quote_id"] in quotes:
            raise ValueError(f"line {line}: repeated tenant/key or quote")
        keys.add(key)
        quotes.add(row["quote_id"])
        if row["payment_mode"] not in ("auto", "manual") or (
            row["payment_mode"] == "auto" and not row["payer_address"]
        ):
            raise ValueError(f"line {line}: invalid payment mode or missing payer")
    return rows


QUERY = """
SELECT o.id, o.quote_id, o.tenant_id, o.receiver, o.status, o.settlement_reference,
       o.stake_sun, o.price_sun, q.stake_sun AS quoted_stake, q.price_sun AS quoted_price,
       r.status AS reservation, r.stake_sun AS reserved_stake,
       p.id AS payment_id, p.status AS payment_status, p.base_amount_sun,
       p.expected_amount_sun, p.paid_txid, p.payer_address, p.receiver_address, p.network,
       t.txid AS transfer_txid, t.event_index, t.amount_sun, t.payer_address AS transfer_payer,
       t.receiver_address AS transfer_receiver, t.network AS transfer_network,
       d.txid AS delegate_txid, d.status AS delegate_status,
       d.raw_tx #>> '{raw_data,contract,0,parameter,value,balance}' AS delegate_sun,
       c.txid AS reclaim_txid, c.status AS reclaim_status,
       c.raw_tx #>> '{raw_data,contract,0,parameter,value,balance}' AS reclaim_sun
FROM orders o
JOIN quotes q ON q.id=o.quote_id
LEFT JOIN reservations r ON r.order_id=o.id
LEFT JOIN payment_intents p ON p.order_id=o.id
LEFT JOIN payment_transfers t ON t.payment_id=p.id AND t.status='MATCHED'
LEFT JOIN chain_operations d ON d.order_id=o.id AND d.action='DELEGATE'
LEFT JOIN chain_operations c ON c.order_id=o.id AND c.action='RECLAIM'
WHERE o.quote_id=ANY(%s) OR o.id=ANY(%s)
ORDER BY o.quote_id,o.id
"""


def snapshot(conn, manifest):
    keys = conn.execute(
        """SELECT i.tenant_id,i.key,i.response->>'order_id' AS oid
           FROM idempotency_keys i JOIN unnest(%s::text[],%s::text[]) m(tenant,k)
           ON i.tenant_id=m.tenant AND i.key=m.k WHERE i.route='orders'""",
        ([r["tenant_id"] for r in manifest], [r["idempotency_key"] for r in manifest]),
    ).fetchall()
    mapping = {(r["tenant_id"], r["key"]): r["oid"] for r in keys}
    orders = conn.execute(QUERY, ([r["quote_id"] for r in manifest], list(mapping.values()))).fetchall()
    return mapping, orders


def reconcile(manifest, mapping, orders):
    by_quote = defaultdict(list)
    for order in orders:
        by_quote[order["quote_id"]].append(order)
    details = []
    claimed = {}
    for expected in manifest:
        errors = []
        oid = mapping.get((expected["tenant_id"], expected["idempotency_key"]))
        matches = by_quote[expected["quote_id"]]
        if not oid:
            errors.append("missing_idempotent_response")
        if len(matches) != 1:
            errors.append("order_count_mismatch")
        if oid not in {o["id"] for o in matches}:
            errors.append("response_order_mismatch")
        for o in matches:
            def check(ok, label):
                if not ok:
                    errors.append(f"{o['id']}:{label}")

            check(o["tenant_id"] == expected["tenant_id"] and o["receiver"] == expected["receiver"],
                  "identity_or_receiver")
            check(o["status"] == "COMPLETED", "order_status")
            check(o["stake_sun"] == o["quoted_stake"] == o["reserved_stake"]
                  and o["reservation"] == "RELEASED", "stake_or_reservation")
            check(o["price_sun"] == o["quoted_price"], "price")
            if expected["payment_mode"] == "manual":
                check(bool(o["settlement_reference"]) and not o["payment_id"], "manual_settlement")
            else:
                check(o["payment_status"] == "FULFILLED" and bool(o["transfer_txid"])
                      and o["paid_txid"] == o["transfer_txid"], "payment_match")
                check(o["base_amount_sun"] == o["price_sun"] and o["amount_sun"] == o["expected_amount_sun"],
                      "payment_amount")
                check(expected["payer_address"] == o["payer_address"] == o["transfer_payer"]
                      and o["receiver_address"] == o["transfer_receiver"]
                      and o["network"] == o["transfer_network"], "payment_parties_or_network")
                transfer = (o["network"], o["transfer_txid"], o["event_index"])
                if o["transfer_txid"]:
                    check(transfer not in claimed, f"payment_already_claimed_by_{claimed.get(transfer)}")
                    claimed[transfer] = o["id"]
            for action in ("delegate", "reclaim"):
                check(o[f"{action}_status"] == "CONFIRMED" and bool(o[f"{action}_txid"])
                      and str(o[f"{action}_sun"]) == str(o["quoted_stake"]), action)
        details.append({**expected, "response_order_id": oid, "orders": matches, "errors": errors})
    return {"expected_orders": len(manifest), "observed_orders": len(orders),
            "failed_rows": sum(bool(r["errors"]) for r in details), "rows": details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        manifest = read_manifest(args.manifest)
        url = os.getenv("TE_DATABASE_URL")
        if not url:
            raise ValueError("set TE_DATABASE_URL")
        with psycopg.connect(url, row_factory=dict_row) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            report = reconcile(manifest, *snapshot(conn, manifest))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(bool(report["failed_rows"]))
    except psycopg.Error as exc:
        print(f"database error: {type(exc).__name__} (SQLSTATE {exc.sqlstate})", file=sys.stderr)
    except (OSError, ValueError, csv.Error) as exc:
        print(exc, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
