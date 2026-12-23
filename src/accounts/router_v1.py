from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from src import operating_settings
from src.accounts import service
from src.accounts.schemas_v1 import AccountOut, PlanOut
from src.database import get_db
from src.dependencies import get_current_user_id

router = APIRouter(prefix="/account", tags=["account"])


@router.get("", response_model=AccountOut)
async def account(
    db: AsyncSession = Depends(get_db),
    current: tuple[str, str] = Depends(get_current_user_id),
):
    """The account's plan, and the settings the app should follow for it.

    Requires: Bearer token + X-Device-Id header. Ask again on a `config:changed` event.
    """
    s = await service.standing(db, current[0])
    return AccountOut(
        plan=PlanOut(key=s.plan, name=s.plan_name, until=s.plan_until, in_grace=s.in_grace),
        settings={**operating_settings.public_values(), **s.limits},
    )
