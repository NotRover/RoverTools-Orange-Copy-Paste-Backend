from typing import Literal

from pydantic import Base64Bytes, BaseModel, Field

# The largest picture a notice may carry.
MAX_IMAGE_BYTES = 1024 * 1024


class AnnouncementOut(BaseModel):
    id: str
    kind: str
    title: str
    body: str
    # What the app reads: `level` (absent means normal), `details` and `image`.
    data: dict[str, str]
    created_at: int
    expires_at: int | None = None


class AnnouncementListResponse(BaseModel):
    announcements: list[AnnouncementOut]


class AnnouncementImageResponse(BaseModel):
    presigned_get_url: str


class SentAnnouncement(AnnouncementOut):
    # Null went to everyone.
    user_id: str | None


class AnnouncementCreateRequest(BaseModel):
    """Admin-side input. Everything but ``title`` has a sane default so the
    common case - one line to everybody - is a one-field call."""

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=2000)
    kind: str = Field(default="announcement", max_length=40)
    # Null addresses everyone. An explicit id is checked against the profiles
    # table, so a typo'd uuid fails loudly instead of writing a row nobody reads.
    user_id: str | None = None
    # Strings only: an app that meets anything else cannot read the whole list.
    data: dict[str, str] = Field(default_factory=dict)
    # How hard it asks for attention: the News tab, a bar as well, or a pop-up as well.
    level: Literal["normal", "important", "critical"] = "normal"
    # The full text, shown when the notice is opened. `## ` headings, `- ` lists,
    # **bold** and [links](https://example.com).
    details: str = Field(default="", max_length=10_000)
    # A PNG, JPEG or WebP, in base64.
    image: Base64Bytes | None = Field(default=None, max_length=MAX_IMAGE_BYTES)
    # Milliseconds from now. Null keeps it until the read window ages it out.
    ttl_ms: int | None = Field(default=None, gt=0)


class AnnouncementCreateResponse(BaseModel):
    id: str
    delivered_to: str
