"""Add, change or remove an admin, from the server's own shell.

    python -m src.admin.grant <supabase-user-id> <view|support|operate|remove> <name>

The first admin has to come from somewhere, and a shell on the server is already the
highest access there is. After that, an `operate` admin can do it through the API.
"""

import asyncio
import sys
import time
import uuid

from src.admin.access import _RANK, Actor, audit
from src.admin.models import AdminUser
from src.database import AsyncSessionLocal


async def grant(user_id: uuid.UUID, role: str, name: str) -> None:
    async with AsyncSessionLocal() as db:
        row = await db.get(AdminUser, user_id)
        before = {"role": row.role} if row else None
        if role == "remove":
            if row:
                await db.delete(row)
        elif row:
            row.role, row.name = role, name
        else:
            db.add(AdminUser(user_id=user_id, role=role, name=name, created_at=int(time.time() * 1000)))
        after = None if role == "remove" else {"role": role}
        audit(db, Actor("server shell", "operate"), "admin.grant", str(user_id), None, before, after)
        await db.commit()


if __name__ == "__main__":
    if len(sys.argv) < 4 or sys.argv[2] not in (*_RANK, "remove"):
        sys.exit(__doc__)
    asyncio.run(grant(uuid.UUID(sys.argv[1]), sys.argv[2], " ".join(sys.argv[3:])))
