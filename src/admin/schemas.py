from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Liveness/readiness probe result for load balancers and orchestrators."""

    status: Literal["ok", "degraded"]
    db: Literal["ok", "error"]
    redis: Literal["ok", "error"]


class DiscoveryResponse(BaseModel):
    """What a desktop app needs to talk to this deployment, read from its base URL.

    Every value is public. An empty string means the deployment does not set it.
    """

    api_version: str
    service_version: str
    supabase_url: str
    supabase_anon_key: str
    reset_page_url: str
    # Limits and timings the app follows before anybody signs in. An account's own
    # values come from `GET /account`.
    settings: dict[str, int | bool | str]
