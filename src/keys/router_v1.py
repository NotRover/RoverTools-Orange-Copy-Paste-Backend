"""Account key routes. All refuse with 403 `v3_disabled` until the `v3_enabled` setting is on."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src import realtime as rt
from src.database import get_db
from src.dependencies import get_current_user_id, get_redis
from src.keys import service
from src.keys.schemas_v1 import (
    AccountKeysOut,
    BundleIn,
    BundleOut,
    LookupRequest,
    MarkerIn,
    PinsIn,
    PinsOut,
    SettingsIn,
    SettingsOut,
)
from src.limiter import limiter

router = APIRouter(tags=["keys"], dependencies=[Depends(service.require_enabled)])

Db = Annotated[AsyncSession, Depends(get_db)]
Caller = Annotated[tuple[str, str], Depends(get_current_user_id)]


@router.get("/account/keys", response_model=AccountKeysOut)
async def own_keys(db: Db, current: Caller):
    k = await service.own_keys(db, current[0])
    return AccountKeysOut(
        bundle=k.bundle if k else None, marker=k.marker if k else None,
        pins_revision=k.pins_revision if k else 0, settings_revision=k.settings_revision if k else 0,
    )


@router.put("/account/keys/bundle", status_code=204)
async def set_identity(
    body: BundleIn, db: Db, current: Caller, x_umk_proof: Annotated[str | None, Header(alias="X-Umk-Proof")] = None
):
    """Publish the account's identity bundle. Repeating it is fine; a different one is
    409 `identity_exists`. Requires `X-Umk-Proof` once the account has one."""
    await service.set_identity(db, current[0], body.bundle, x_umk_proof)


@router.put("/account/keys/marker", status_code=204)
async def set_marker(body: MarkerIn, db: Db, current: Caller):
    """Record that the account has moved to v3. Its v2 pushes are refused from now on."""
    await service.set_marker(db, current[0], body.marker)


@router.get("/account/keys/pins", response_model=PinsOut)
async def get_pins(db: Db, current: Caller):
    k = await service.own_keys(db, current[0])
    return PinsOut(pins=k.pins if k else None, revision=k.pins_revision if k else 0)


@router.put("/account/keys/pins", status_code=204)
async def set_pins(body: PinsIn, db: Db, current: Caller, redis: Annotated[Redis, Depends(get_redis)]):
    """409 `pins_changed` unless this is the next revision: read, merge, try again."""
    await service.set_pins(db, current[0], body.pins)
    await rt.publish(redis, f"user:{current[0]}", "keys:pins_changed", {}, origin_device=current[1])


@router.get("/account/keys/settings", response_model=SettingsOut)
async def get_settings(db: Db, current: Caller):
    k = await service.own_keys(db, current[0])
    return SettingsOut(settings=k.settings if k else None, revision=k.settings_revision if k else 0)


@router.put("/account/keys/settings", status_code=204)
@limiter.limit("60/minute")
async def set_settings(
    request: Request, body: SettingsIn, db: Db, current: Caller, redis: Annotated[Redis, Depends(get_redis)]
):
    """409 `settings_changed` unless this is the next revision."""
    await service.set_settings(db, current[0], body.settings)
    await rt.publish(redis, f"user:{current[0]}", "keys:settings_changed", {}, origin_device=current[1])


@router.post("/identities/lookup", response_model=list[BundleOut])
@limiter.limit("60/minute")
async def lookup(request: Request, body: LookupRequest, db: Db, current: Caller):
    """Identity bundles by account id. An id with no v3 identity is left out."""
    return [BundleOut.model_validate(k) for k in await service.lookup(db, body.user_ids)]
