import uuid
from datetime import UTC, datetime

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.announcements.models import Announcement
from src.announcements.schemas_v1 import AnnouncementCreateRequest, AnnouncementOut
from src.auth.models import Profile
from src.blobs import s3

# How far back a fresh device is told about. A first launch should arrive with
# what is current, not a changelog of every notice the service has ever posted.
LOOKBACK_MS = 30 * 24 * 60 * 60 * 1000

# Ceiling on one read, so a burst of broadcasts cannot hand a client an
# unbounded list. Newest first, so what gets cut is the least current.
MAX_RETURNED = 100


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def image_key(announcement_id: uuid.UUID) -> str:
    return f"announcements/{announcement_id}"


def _image_type(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("The picture must be a PNG, JPEG or WebP")


def to_out(row: Announcement) -> AnnouncementOut:
    return AnnouncementOut(
        id=str(row.id),
        kind=row.kind,
        title=row.title,
        body=row.body,
        data=row.data or {},
        created_at=row.created_at,
        expires_at=row.expires_at,
    )


async def list_for_user(db: AsyncSession, user_id: str, since: int | None) -> list[Announcement]:
    """Everything this account is owed: its own rows plus the broadcasts.

    ``since`` is the client's watermark, and the reason dismissing works. Rows
    are server-side records with no per-user read state, so re-reading the same
    window would resurrect anything the user had cleared; the client advances
    its watermark past what it has been handed and never asks again.
    """
    now = _now_ms()
    floor = max(since or 0, now - LOOKBACK_MS)
    stmt = (
        select(Announcement)
        .where(
            or_(Announcement.user_id == uuid.UUID(user_id), Announcement.user_id.is_(None)),
            Announcement.created_at > floor,
            or_(Announcement.expires_at.is_(None), Announcement.expires_at > now),
        )
        .order_by(Announcement.created_at.desc())
        .limit(MAX_RETURNED)
    )
    return list((await db.scalars(stmt)).all())


async def list_sent(db: AsyncSession) -> list[Announcement]:
    """The newest announcements, whoever they were for and ended or not."""
    stmt = select(Announcement).order_by(Announcement.created_at.desc()).limit(MAX_RETURNED)
    return list((await db.scalars(stmt)).all())


async def image_url(db: AsyncSession, user_id: str, announcement_id: uuid.UUID) -> str | None:
    """Where to download the picture, or None when this account has no such picture."""
    row = await db.scalar(
        select(Announcement).where(
            Announcement.id == announcement_id,
            or_(Announcement.user_id == uuid.UUID(user_id), Announcement.user_id.is_(None)),
        )
    )
    if row is None or "image" not in row.data:
        return None
    return s3.generate_presigned_get(image_key(row.id))


async def create(db: AsyncSession, body: AnnouncementCreateRequest) -> Announcement:
    """Write one announcement. Raises ``ValueError`` if it names an unknown user or
    carries a file that is not a picture."""
    target: uuid.UUID | None = None
    if body.user_id:
        try:
            target = uuid.UUID(body.user_id)
        except ValueError as exc:
            raise ValueError("user_id is not a uuid") from exc
        if not await db.scalar(select(Profile.id).where(Profile.id == target)):
            raise ValueError("No such user")

    now = _now_ms()
    announcement_id = uuid.uuid4()
    data = dict(body.data)
    if body.level != "normal":
        data["level"] = body.level
    if body.details:
        data["details"] = body.details
    if body.image:
        data["image"] = _image_type(body.image)
        await run_in_threadpool(s3.put_object, image_key(announcement_id), data["image"], body.image)
    row = Announcement(
        id=announcement_id,
        user_id=target,
        kind=body.kind,
        title=body.title,
        body=body.body,
        data=data,
        created_at=now,
        expires_at=now + body.ttl_ms if body.ttl_ms else None,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def remove(db: AsyncSession, announcement_id: str) -> bool:
    """Stop handing a row out. Devices already told keep their copy - this is
    the server forgetting, not a recall."""
    try:
        target = uuid.UUID(announcement_id)
    except ValueError:
        return False
    row = await db.scalar(select(Announcement).where(Announcement.id == target))
    if not row:
        return False
    has_image = "image" in row.data
    await db.delete(row)
    await db.commit()
    if has_image:
        await run_in_threadpool(s3.delete_object, image_key(target))
    return True
