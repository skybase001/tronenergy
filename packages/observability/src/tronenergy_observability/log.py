import json
import logging
import os
import re
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

request_id_context = ContextVar("request_id", default=None)


class JsonFormatter(logging.Formatter):
    def format(self, record):
        data = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": record.name,
            "event": record.getMessage(),
            "request_id": request_id_context.get(),
        }
        # Only explicitly selected attributes are emitted; never serialize request bodies or secrets.
        for key in (
            "request_id",
            "order_id",
            "pool_id",
            "snapshot_version",
            "current_version",
            "max_delegatable_sun",
            "held_sun",
            "reservation_status",
            "shortfall_sun",
            "snapshot_observed_at",
            "reflected_order_ids",
            "candidate_stake_sun",
            "candidate_delegations",
            "required_sun",
            "operation_id",
            "txid",
            "duration_ms",
            "error_type",
            "error_code",
            "rpc_method",
            "error_reason",
            "pricing_stage",
            "network",
            "resource_type",
            "target_units",
            "duration_seconds",
            "upstream_status_code",
            "price_ttl_seconds",
            "bot_id",
            "update_id",
            "status_code",
            "block_number",
            "solid_head",
            "next_block",
            "scan_lag_blocks",
            "state",
        ):
            if hasattr(record, key):
                data[key] = getattr(record, key)
        return json.dumps(data, ensure_ascii=False)


def configure(level="INFO", service="application"):
    """Select one process-wide destination; each service process owns its log file."""
    output = os.environ.get("TE_LOG_OUTPUT", "stdout").strip().lower()
    if output not in ("stdout", "file"):
        raise ValueError("TE_LOG_OUTPUT must be stdout or file")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", service):
        raise ValueError("invalid log service name")
    if output == "file":
        max_bytes = int(os.environ.get("TE_LOG_MAX_BYTES", "10485760"))
        backups = int(os.environ.get("TE_LOG_BACKUP_COUNT", "5"))
        if max_bytes <= 0 or backups < 1:
            raise ValueError("log max bytes and backup count must be positive")
        directory = Path(os.environ.get("TE_LOG_DIR", "logs"))
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            directory / f"{service}.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
        )
    else:
        handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # Uvicorn installs its own console handlers before importing the application.
    # Route runtime/access records through the same destination without duplicates.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
        logger.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
