import uuid
from typing import Self

from pydantic import BaseModel, Field, model_validator

from src.tracing.catalogue import RECEIPT_REASONS, RECEIPT_RESULTS

MAX_RECEIPTS = 200


class Receipt(BaseModel):
    trace_id: uuid.UUID
    result: str
    reason: str | None = None
    # How long ago the device finished with it. An age, not a time, because device
    # clocks disagree.
    age_ms: int = Field(default=0, ge=0, le=90 * 24 * 3600 * 1000)

    @model_validator(mode="after")
    def _known_codes(self) -> Self:
        # Refused rather than stored: free text here would be a way for item content
        # to reach the log.
        if self.result not in RECEIPT_RESULTS or (self.reason is not None and self.reason not in RECEIPT_REASONS):
            raise ValueError("unknown result or reason")
        return self


class ReceiptsRequest(BaseModel):
    receipts: list[Receipt] = Field(max_length=MAX_RECEIPTS)


class ActionOut(BaseModel):
    id: int
    trace_id: uuid.UUID
    at: int
    user_id: uuid.UUID
    device_id: uuid.UUID | None
    action: str
    item_id: str
    entry_type: str
    group_ids: list[uuid.UUID]
    result: str
    reason: str | None
    server_ts: int | None
    size_bytes: int
    ms: int | None

    model_config = {"from_attributes": True}


class DeviceOutcome(BaseModel):
    device_id: uuid.UUID
    device_name: str
    # waiting | delivered | applied | skipped | rejected
    state: str
    reason: str | None
    ms: int | None


class OthersOut(BaseModel):
    """Devices of other people in the groups it went to, as counts only."""

    reached: int = 0
    applied: int = 0
    rejected: int = 0


class TraceOut(BaseModel):
    action: ActionOut
    devices: list[DeviceOutcome]
    others: OthersOut


class ActionsPage(BaseModel):
    actions: list[ActionOut]
    # Pass as `before` for the next page; null on the last one.
    next_before: int | None
