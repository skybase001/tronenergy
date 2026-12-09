import json
import logging
import re
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb
from tronenergy_storage.db import one, transaction

from .settings import settings

log = logging.getLogger("telegram-worker")


class RemoteError(Exception):
    def __init__(self, code, retryable=False, request_id="", delay=5, forbidden=False):
        self.code, self.retryable, self.request_id = code, retryable, request_id
        self.delay, self.forbidden = delay, forbidden
        super().__init__(code)  # Never retain an HTTP exception containing a bot-token URL.


@lru_cache
def client():
    return httpx.Client(timeout=30, follow_redirects=False)


def amount_units(value, decimals):
    if len(value) > 80 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("请输入正数金额，不使用科学计数法")
    if "." in value and len(value.split(".")[1]) > decimals:
        raise ValueError(f"最多允许 {decimals} 位小数")
    try:
        # Integer string conversion avoids Decimal context rounding on large input.
        whole, _, fraction = value.partition(".")
        units = int(whole) * 10**decimals + int(fraction.ljust(decimals, "0") or "0")
        if not 0 < units <= 9_000_000_000_000_000:
            raise ValueError("金额超出允许范围")
        return units
    except InvalidOperation as exc:
        raise ValueError("金额格式错误") from exc


def trx(sun):
    return format(Decimal(sun) / Decimal(1_000_000), "f")


def api(tenant, method, path, body=None, key=""):
    # Deliberately closed surface: no admin/internal/signing endpoint can be called.
    if not re.fullmatch(
        r"/v1/(catalog|pricing|quotes|orders(?:/[a-zA-Z0-9-]+(?:/cancel)?)?(?:\?limit=5&offset=[0-9]+)?|accounts/[a-zA-Z0-9]+/resources|estimates/transfers)",
        path,
    ):
        raise ValueError("unsupported customer endpoint")
    with transaction() as conn:
        customer = one(conn, "SELECT api_key FROM telegram_customers WHERE tenant_id=%s", (tenant,))
    if customer:
        credential = customer["api_key"]
    else:
        path_to_credentials = Path(settings().credentials_file)
        credentials = (
            json.loads(path_to_credentials.read_text(encoding="utf-8"))
            if path_to_credentials.exists()
            else {}
        )
        credential = credentials.get(tenant)
    if not isinstance(credential, str) or not credential:
        raise RemoteError("CUSTOMER_DISABLED")
    request_id = str(uuid4())
    try:
        response = client().request(
            method,
            settings().api_base_url.rstrip("/") + path,
            json=body,
            headers={"X-API-Key": credential, "Idempotency-Key": key, "X-Request-ID": request_id},
        )
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise RemoteError("BACKEND_UNAVAILABLE", True, request_id) from None
    if response.is_error:
        raise RemoteError(
            data.get("code", "BACKEND_ERROR"),
            response.status_code >= 500 or response.status_code == 429 or data.get("retryable", False),
            data.get("request_id", request_id),
        )
    return data


def action(binding, operation_id, method, path, body):
    """Freeze before I/O; a lost response is retried using the SAME persisted key/body."""
    with transaction() as conn:
        conn.execute(
            """INSERT INTO telegram_actions(operation_id,bot_id,user_id,tenant_id,method,path,body)
                     VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                operation_id,
                binding["bot_id"],
                binding["user_id"],
                binding["tenant_id"],
                method,
                path,
                Jsonb(body),
            ),
        )
        row = one(conn, "SELECT * FROM telegram_actions WHERE operation_id=%s", (operation_id,))
        if (row["tenant_id"], row["method"], row["path"], row["body"]) != (
            binding["tenant_id"],
            method,
            path,
            body,
        ):
            raise ValueError("operation parameters changed")
        if row["status"] == "DONE":
            log.debug("customer_action_replayed", extra={"operation_id": operation_id})
            return row["response"]
        if row["status"] == "REJECTED":
            raise RemoteError(row["response"]["code"], request_id=row["response"].get("request_id", ""))
    try:
        result = api(binding["tenant_id"], method, path, body, operation_id)
    except RemoteError as exc:
        # Estimation only simulates/builds an unsigned transaction. There is no
        # unknown business write to recover, so let this update finish instead
        # of indefinitely blocking the user's later messages (including /cancel).
        # Apply this to persisted actions too, to release pre-upgrade retries.
        if method == "POST" and path == "/v1/estimates/transfers":
            exc.retryable = False
        if not exc.retryable:
            with transaction() as conn:
                conn.execute(
                    "UPDATE telegram_actions SET status='REJECTED',response=%s WHERE operation_id=%s",
                    (Jsonb({"code": exc.code, "request_id": exc.request_id}), operation_id),
                )
        raise
    with transaction() as conn:
        conn.execute(
            "UPDATE telegram_actions SET status='DONE',response=%s WHERE operation_id=%s",
            (Jsonb(result), operation_id),
        )
        conn.execute(
            "INSERT INTO telegram_audit(bot_id,user_id,action,target) VALUES (%s,%s,%s,%s)",
            (binding["bot_id"], binding["user_id"], method + " " + path, operation_id),
        )
    log.info("customer_action_completed", extra={"operation_id": operation_id})
    return result


def telegram(method, data, timeout=60):
    try:
        response = client().post(
            "https://api.telegram.org/bot" + settings().bot_token.get_secret_value() + "/" + method,
            json=data,
            timeout=timeout,
        )
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise RemoteError("TELEGRAM_UNAVAILABLE", True) from None
    if not result.get("ok"):
        code = result.get("error_code", response.status_code)
        raise RemoteError(
            "TELEGRAM_" + str(code),
            code == 429 or code >= 500,
            delay=result.get("parameters", {}).get("retry_after", 5),
            forbidden=code == 403,
        )
    return result["result"]
