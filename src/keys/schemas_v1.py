import uuid

from pydantic import BaseModel, Field

# base64 of the largest honest object of each kind, rounded up.
BUNDLE_MAX = 1_800
PINS_MAX = 2_100_000


class BundleIn(BaseModel):
    bundle: str = Field(max_length=BUNDLE_MAX)


class BundleOut(BaseModel):
    user_id: uuid.UUID
    bundle: str

    model_config = {"from_attributes": True}


class LookupRequest(BaseModel):
    user_ids: list[uuid.UUID] = Field(max_length=256)


class PinsIn(BaseModel):
    pins: str = Field(max_length=PINS_MAX)


class PinsOut(BaseModel):
    pins: str | None
    revision: int


class SettingsIn(BaseModel):
    settings: str = Field(max_length=90_000)


class SettingsOut(BaseModel):
    settings: str | None
    revision: int


class MarkerIn(BaseModel):
    marker: str = Field(max_length=200)


class AccountKeysOut(BaseModel):
    """The caller's own. The app computes its bundle itself and only compares."""

    bundle: str | None
    marker: str | None
    pins_revision: int
    settings_revision: int
