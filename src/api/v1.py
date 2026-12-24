"""Everything in version 1 of the API, in one place.

What v1 changes: nothing, it is the first version.

Files that define the API carry its version: `router_v1.py` holds routes, `schemas_v1.py`
what they take and return. The logic and the tables are shared by every version.

A change that would break an existing app gets a new file beside the old one, such as
`src/groups/router_v2.py`, and a `v2.py` here that mounts it along with every `_v1` router
that did not change. Both versions run while people update. Each new file opens with what it
changes from the version before.
"""

from fastapi import APIRouter

from src.accounts.router_v1 import router as accounts_router
from src.admin.router_v1 import router as admin_router
from src.announcements.router_v1 import router as announcements_router
from src.auth.router_v1 import router as auth_router
from src.blobs.router_v1 import router as blobs_router
from src.keys.router_v1 import router as keys_router
from src.groups.invites_router_v1 import router as invites_router
from src.groups.router_v1 import router as groups_router
from src.sync.router_v1 import router as sync_router
from src.tracing.router_v1 import router as tracing_router
from src.user_settings.router_v1 import router as user_settings_router
from src.version import API_PREFIX

router = APIRouter()

for part in (
    auth_router,
    sync_router,
    tracing_router,
    user_settings_router,
    accounts_router,
    blobs_router,
    groups_router,
    keys_router,
    invites_router,
    announcements_router,
):
    router.include_router(part, prefix=API_PREFIX)

# Carries its own prefix, `/internal/v1`.
router.include_router(admin_router)
