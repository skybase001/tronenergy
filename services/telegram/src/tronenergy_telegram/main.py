import hmac
import json

from fastapi import BackgroundTasks, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from tronenergy_domain.web import app

from .api_client import RemoteError, telegram
from .repository import ingest
from .settings import settings

app = app("telegram-service")


@app.post("/telegram/webhook")
async def webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_telegram_bot_api_secret_token: str = Header(default=""),
):
    cfg = settings()
    secret = cfg.webhook_secret.get_secret_value()
    if (
        cfg.mode != "webhook"
        or not secret
        or not hmac.compare_digest(secret, x_telegram_bot_api_secret_token)
    ):
        raise HTTPException(403, "forbidden")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, "update too large")
    try:
        update = json.loads(body)
        if not isinstance(update, dict):
            raise ValueError()
    except ValueError:
        raise HTTPException(422, "invalid update") from None
    accepted = await run_in_threadpool(ingest, update)
    if accepted and update.get("callback_query"):
        background_tasks.add_task(acknowledge, update["callback_query"]["id"])
    return {"ok": True}


def acknowledge(callback_id):
    # Response is already committed/sent. A failed cosmetic ACK cannot replay business work.
    try:
        telegram("answerCallbackQuery", {"callback_query_id": callback_id}, timeout=3)
    except RemoteError:
        pass
