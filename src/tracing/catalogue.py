"""The event catalogue (`catalogue.json`) as Python, and the only way to log a sync step."""

import json
import logging
from pathlib import Path
from typing import Any

_RAW: dict[str, Any] = json.loads((Path(__file__).parent / "catalogue.json").read_text(encoding="utf-8"))

STEPS: frozenset[str] = frozenset(_RAW["steps"])
ACTIONS: frozenset[str] = frozenset(_RAW["actions"])
REFUSALS: frozenset[str] = frozenset(_RAW["refusals"])
RECEIPT_RESULTS: frozenset[str] = frozenset(_RAW["receipt_results"])
RECEIPT_REASONS: frozenset[str] = frozenset(_RAW["receipt_reasons"])
FIELDS: frozenset[str] = frozenset(_RAW["fields"])

logger = logging.getLogger("sync.trace")


def log_step(step: str, **fields: object) -> None:
    """Write one line for one step. Raises on a step or field the catalogue does not
    name, so an unlisted one fails the first test that reaches it."""
    unknown = fields.keys() - FIELDS
    if step not in STEPS or unknown:
        raise ValueError(f"not in the event catalogue: {step} {sorted(unknown)}")
    logger.info(step, extra={"fields": {k: v for k, v in fields.items() if v is not None}})
