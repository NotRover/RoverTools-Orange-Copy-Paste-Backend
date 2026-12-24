"""What reaches the log, and what must not."""

import json
import logging

import pytest
from httpx import AsyncClient

from src.logs import JsonFormatter, scrub, setup_logging


def _line(msg: str, *args, **fields) -> dict:
    record = logging.LogRecord("src.x", logging.INFO, "f", 1, msg, args, None)
    record.fields = fields
    return json.loads(JsonFormatter().format(record))


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    yield
    root.handlers, root.level = handlers, level


def test_info_lines_are_not_dropped(capsys, restore_logging):
    """The regression: with no logging setup, only warnings and errors printed."""
    setup_logging("info")
    logging.getLogger("src.auth.service").info("account reset")
    assert '"msg": "account reset"' in capsys.readouterr().out


@pytest.mark.parametrize("secret", [
    "someone@example.com",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
    "Bearer abcdef123456",
    "A" * 120,
    "hunter2",
])
def test_secrets_are_scrubbed(secret):
    text = f"redis://:{secret}@redis:6379" if secret == "hunter2" else f"failed for {secret} today"
    assert secret not in scrub(text)
    assert secret not in json.dumps(_line("%s", text, note=text))


def test_ids_survive():
    uid = "0b6f0c2e-6f0f-4b43-9f6e-1f3b8a9c1d2e"
    assert _line("x", user_id=uid)["user_id"] == uid


async def test_request_log_has_the_route_template_and_no_path_values(client: AsyncClient, caplog):
    with caplog.at_level(logging.INFO, logger="src.middleware"):
        resp = await client.get("/api/v1/groups/SECRET-CODE?token=SECRET")
    assert len(resp.headers["x-request-id"]) == 32
    fields = [r.fields for r in caplog.records if r.message == "request"][-1]
    assert "SECRET" not in json.dumps(fields)
    assert fields["route"].endswith("/groups/{group_id}")
