"""Structured logging: one JSON object per line on stdout, which Docker hands to
the system journal (`docs/DEPLOY.md`, section 5.8).

Until this existed nothing configured logging at all, so Python's fallback printed
warnings and errors only and every `logger.info` in the service was lost.

**What may be logged.** Ids, sizes, times, counts and outcomes. Never content,
names, emails, keys or tokens. Call sites are responsible for that; `scrub` below
is a net under them, not permission to rely on it. Sync events go through
`src.tracing.catalogue`, which refuses any field it does not name.
"""

import json
import logging
import re
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_JWT = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]*)?")
_BEARER = re.compile(r"(?i)\b(bearer|apikey|api-key|x-admin-key|password)\b(\s*[=:]?\s*)\S+")
# Long unbroken base64 is ciphertext or key material; nothing we log on purpose
# looks like it. Ids and hex digests are shorter.
_BLOB = re.compile(r"[A-Za-z0-9+/_\-]{80,}={0,2}")
# `scheme://user:password@host`, as a connection error prints it.
_URL_CREDENTIALS = re.compile(r"(\w+://)[^/\s:@]*:[^/\s@]*@")


def scrub(text: str) -> str:
    """Remove anything that looks like a credential, an address or ciphertext."""
    text = _URL_CREDENTIALS.sub(r"\1[redacted]@", text)
    text = _JWT.sub("[token]", text)
    text = _BEARER.sub(r"\1\2[redacted]", text)
    text = _EMAIL.sub("[email]", text)
    return _BLOB.sub("[data]", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": scrub(record.getMessage()),
        }
        rid = request_id.get()
        if rid:
            line["request_id"] = rid
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            line.update({k: scrub(v) if isinstance(v, str) else v for k, v in fields.items()})
        if record.exc_info:
            line["exc"] = scrub(self.formatException(record.exc_info))
        return json.dumps(line, default=str, ensure_ascii=True)


def setup_logging(level: str) -> None:
    """Send every logger, uvicorn's included, through the JSON formatter.

    uvicorn's access log is switched off: it prints the raw path and query, which
    can hold an invite code. `RequestLogMiddleware` logs the route template.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    set_level(level)
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    # Both print request URLs at info, and theirs carry user ids and signatures.
    for name in ("httpx", "httpcore", "botocore", "boto3", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)


def set_level(level: str) -> None:
    logging.getLogger().setLevel(getattr(logging, level.upper(), logging.INFO))


def new_request_id() -> str:
    return uuid.uuid4().hex
