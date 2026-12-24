"""Cloudflare Access: who signed in, from the token Cloudflare adds to each request.

The dashboard is reached only through a Cloudflare tunnel with Access in front. Access
signs every request it lets through with a `Cf-Access-Jwt-Assertion` header. This checks
that header against the team's public keys, the issuer and the application's AUD tag, so
a request Access did not let through, or one meant for another application, gets nothing.
"""

from functools import lru_cache

import jwt
from fastapi import HTTPException, status
from jwt import PyJWKClient
from starlette.concurrency import run_in_threadpool

from src.config import settings


def team_url() -> str:
    """`https://<team>.cloudflareaccess.com`, from a team name or a full address."""
    team = settings.cloudflare_access_team.strip().removeprefix("https://").strip("/")
    return f"https://{team if '.' in team else team + '.cloudflareaccess.com'}"


@lru_cache(maxsize=1)
def _keys(url: str) -> PyJWKClient:
    # Cloudflare rotates its keys every 6 weeks and keeps the old one valid for 7 days, so
    # a cached set picks up a new key by itself.
    return PyJWKClient(f"{url}/cdn-cgi/access/certs", cache_keys=True, lifespan=300, timeout=5)


def _check(token: str) -> str | None:
    url = team_url()
    try:
        key = _keys(url).get_signing_key_from_jwt(token).key
    except jwt.PyJWKClientConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="access_unreachable") from exc
    except jwt.PyJWTError:
        return None
    try:
        claims = jwt.decode(
            token, key, algorithms=["RS256"], audience=settings.cloudflare_access_aud, issuer=url,
            options={"require": ["exp", "iat", "aud", "iss"]}, leeway=30,
        )
    except jwt.PyJWTError:
        return None
    email = claims.get("email")
    return str(email).strip().lower() if email else None


def set_up() -> bool:
    return bool(settings.cloudflare_access_team.strip() and settings.cloudflare_access_aud.strip())


async def verified_email(token: str) -> str | None:
    """The email Access signed in, or None when the token is not a good one."""
    if not set_up():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="access_not_set_up")
    return await run_in_threadpool(_check, token)
