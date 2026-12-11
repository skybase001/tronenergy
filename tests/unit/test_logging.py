import json
import os
import subprocess
import sys

import pytest

SCRIPT = """
import logging
import sys
from tronenergy_observability.log import configure
configure(service=sys.argv[1])
logging.getLogger("example").info("hello 中文")
logging.getLogger("uvicorn.access").info("access")
configure(service=sys.argv[1])
logging.getLogger("example").info("once")
"""


def run(tmp_path, output, service="api-service", **extra):
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "TE_LOG_OUTPUT": output,
        "TE_LOG_DIR": str(tmp_path),
        "TE_LOG_MAX_BYTES": "10485760",
        "TE_LOG_BACKUP_COUNT": "5",
        **extra,
    }
    return subprocess.run(
        [sys.executable, "-c", SCRIPT, service], env=env, capture_output=True, encoding="utf-8"
    )


def test_stdout_only(tmp_path):
    result = run(tmp_path, "stdout")
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert [json.loads(line)["event"] for line in result.stdout.splitlines()] == [
        "hello 中文",
        "access",
        "once",
    ]
    assert not list(tmp_path.iterdir())


def test_separate_files_include_uvicorn_without_duplicate_handlers(tmp_path):
    for service in ("api-service", "telegram-worker"):
        result = run(tmp_path, "file", service)
        assert result.returncode == 0, result.stderr
        assert not result.stdout and not result.stderr
        rows = [
            json.loads(line)
            for line in (tmp_path / f"{service}.log").read_text(encoding="utf-8").splitlines()
        ]
        assert [row["event"] for row in rows] == ["hello 中文", "access", "once"]
    assert len(list(tmp_path.iterdir())) == 2


def test_rotation(tmp_path):
    result = run(tmp_path, "file", TE_LOG_MAX_BYTES="180", TE_LOG_BACKUP_COUNT="2")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "api-service.log.1").exists()
    assert len(list(tmp_path.iterdir())) <= 3


@pytest.mark.parametrize(
    "options",
    [
        {"output": "invalid"},
        {"output": "file", "service": "../escape"},
        {"output": "file", "TE_LOG_MAX_BYTES": "0"},
        {"output": "file", "TE_LOG_BACKUP_COUNT": "0"},
    ],
)
def test_invalid_config_fails_explicitly(tmp_path, options):
    result = run(tmp_path, **options)
    assert result.returncode != 0
    assert "ValueError" in result.stderr
