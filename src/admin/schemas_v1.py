import uuid

from pydantic import BaseModel, Field, model_validator

from src.tracing.schemas_v1 import ActionOut

_REASON = Field(min_length=3, max_length=500)


class StatsResponse(BaseModel):
    users_total: int
    devices_total: int
    devices_active: int
    devices_online: int
    entries_total: int
    entries_deleted: int
    blobs_total: int
    blobs_confirmed: int
    storage_bytes_used: int
    redis_memory_bytes: int | None


class EmailConfigResponse(BaseModel):
    """How the deployment is set up to send mail. No secret is echoed - only
    whether each one is present."""

    provider: str
    configured: bool
    email_from: str
    brevo_api_key_set: bool
    smtp_host: str
    smtp_port: int
    smtp_credentials_set: bool


class EmailTestRequest(BaseModel):
    to: str = Field(min_length=3, max_length=320)


class EmailTestResponse(BaseModel):
    sent: bool
    provider: str
    error: str | None = None


# ── Users, plans, settings and admins (`panel_v1.py`) ────────────────────────────


class UserRow(BaseModel):
    id: uuid.UUID
    display_name: str
    email: str | None
    plan: str
    suspended: bool
    # When a closed account will be erased; null when it is not being deleted.
    delete_after: int | None
    storage_bytes: int
    items: int
    devices: int
    created_at: int


class UsersPage(BaseModel):
    users: list[UserRow]
    total: int


class LimitOut(BaseModel):
    key: str
    value: int
    source: str
    reason: str | None
    expires_at: int | None


class DeviceAdminOut(BaseModel):
    id: uuid.UUID
    device_name: str
    platform: str
    app_version: str
    revoked: bool
    online: bool
    last_seen_at: int
    created_at: int


class AuditOut(BaseModel):
    id: int
    at: int
    actor: str
    action: str
    target: str | None
    reason: str | None
    before: dict | None
    after: dict | None

    model_config = {"from_attributes": True}


class AuditPage(BaseModel):
    records: list[AuditOut]
    next_before: int | None


class UserDetail(UserRow):
    plan_name: str
    plan_until: int | None
    plan_in_grace: bool
    suspended_reason: str | None
    email_confirmed: bool | None
    limits: list[LimitOut]
    device_list: list[DeviceAdminOut]
    last_sync_at: int | None
    recent_refusals: list[ActionOut]
    admin_history: list[AuditOut]


class ReasonRequest(BaseModel):
    reason: str = _REASON


class SignOutRequest(ReasonRequest):
    device_id: uuid.UUID | None = None


class SignedOut(BaseModel):
    devices: int


class LimitRequest(ReasonRequest):
    value: int
    expires_at: int | None = Field(default=None, ge=0)


class PlanRequest(ReasonRequest):
    plan: str = Field(max_length=32)
    until: int | None = Field(default=None, ge=0)


class DeletionPreview(BaseModel):
    groups_closed: int
    members_affected: int
    items: int


class DeletionScheduled(BaseModel):
    delete_after: int


class PlanOut(BaseModel):
    key: str
    name: str
    limits: dict[str, int]
    accounts: int


class PlanUpsert(ReasonRequest):
    name: str = Field(min_length=1, max_length=64)
    limits: dict[str, int] = Field(default_factory=dict)


class SettingOut(BaseModel):
    key: str
    about: str
    value: int | bool | str
    default: int | bool | str
    # Set in the environment, so it cannot be changed here.
    locked: bool
    # A plan or one account may have its own value.
    per_account: bool
    low: int | None
    high: int | None
    choices: list[str]


class SettingRequest(ReasonRequest):
    # Null goes back to the default.
    value: int | bool | str | None

    @model_validator(mode="before")
    @classmethod
    def _value_is_required(cls, data: object) -> object:
        if isinstance(data, dict) and "value" not in data:
            raise ValueError("value is required; null restores the default")
        return data


class AdminOut(BaseModel):
    email: str
    name: str
    role: str
    # When the role was last set on the Admins screen. Null still has the default, operate.
    created_at: int | None


class AdminUpsert(ReasonRequest):
    name: str = Field(min_length=1, max_length=128)
    role: str = Field(pattern="^(view|support|operate)$")


class WhoAmI(BaseModel):
    name: str
    role: str


class ReasonCount(BaseModel):
    action: str
    reason: str
    count: int


class SyncHealth(BaseModel):
    """The last `hours` hours, from the action log."""

    hours: int
    accepted: int
    refused: list[ReasonCount]
    # Sent down a live connection and never confirmed.
    unconfirmed: int
    rejected: list[ReasonCount]
    # Capture to applied, for items delivered live. Null with nothing to measure.
    apply_ms_p50: int | None
    apply_ms_p95: int | None
    live_connections: int


# ── The server itself (`host.py`, `docker.py`) ───────────────────────────────────


class ServerSample(BaseModel):
    """Percent in use, one a minute."""

    at: int
    cpu: float
    memory: float
    disk: float


class ServerOut(BaseModel):
    # Over the last minute. Null in the first minute after a start.
    cpu_percent: float | None
    cpu_count: int
    memory_used: int
    memory_total: int
    swap_used: int
    swap_total: int
    disk_used: int
    disk_total: int
    # Over 1, 5 and 15 minutes.
    load: list[float]
    uptime_seconds: int
    # Oldest first, at most a day.
    history: list[ServerSample]


class ContainerOut(BaseModel):
    name: str
    image: str
    state: str
    # Null when the image has no health check.
    health: str | None
    restarts: int
    started_at: int | None
    # 100 is one whole core.
    cpu_percent: float | None
    memory_bytes: int | None


class ImageOut(BaseModel):
    id: str
    tags: list[str]
    size_bytes: int
    created_at: int
    in_use: bool


class DockerOut(BaseModel):
    containers: list[ContainerOut]
    images: list[ImageOut]
