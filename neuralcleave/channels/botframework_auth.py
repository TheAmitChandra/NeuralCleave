"""Verify the JWT the Bot Framework Connector attaches to every activity.

Microsoft lists the checks a bot must make before trusting a request
(https://learn.microsoft.com/azure/bot-service/rest-api/bot-framework-rest-connector-authentication):

1. The request carries ``Authorization: Bearer <JWT>``.
2. The token is signed (RS256) with a key published in the Bot Framework
   OpenID metadata, and that key endorses the activity's ``channelId``.
3. ``iss`` is ``https://api.botframework.com``.
4. ``aud`` is the bot's Microsoft App ID.
5. The token is within its validity period (5 minutes of clock skew allowed).
6. The token's ``serviceurl`` claim matches the activity's ``serviceUrl``.

Without them, anyone who can reach the webhook can post activities as any
user and pick the ``serviceUrl`` the bot then sends its own access token to.

Only Connector-issued tokens are accepted. Tokens from the Bot Framework
Emulator or Azure AD-issued channel tokens use other issuers and are refused.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import jwt

logger = logging.getLogger(__name__)

OPENID_METADATA_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
BOT_FRAMEWORK_ISSUER = "https://api.botframework.com"
CLOCK_SKEW_S = 300
# Signing keys rotate rarely; refetch once a day.
KEY_CACHE_TTL_S = 24 * 3600
# Minimum gap between fetch attempts, so tokens naming unknown key ids (or a
# metadata outage) can't trigger a fetch on every request.
MIN_REFRESH_INTERVAL_S = 300

FetchJson = Callable[[str], Awaitable[dict[str, Any]]]


class BotFrameworkAuthError(Exception):
    """The request is not a verifiable Bot Framework activity."""


async def _fetch_json(url: str) -> dict[str, Any]:
    import httpx

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.json()


class BotFrameworkTokenValidator:
    """Checks inbound activity tokens for one bot (one Microsoft App ID)."""

    def __init__(
        self,
        app_id: str,
        *,
        metadata_url: str = OPENID_METADATA_URL,
        fetch_json: FetchJson | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._app_id = app_id
        self._metadata_url = metadata_url
        self._fetch_json = fetch_json or _fetch_json
        self._clock = clock
        self._keys: dict[str, dict[str, Any]] = {}
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None
        self._lock = asyncio.Lock()

    async def validate(
        self, authorization: str, *, channel_id: str, service_url: str
    ) -> dict[str, Any]:
        """Return the token's claims, or raise :class:`BotFrameworkAuthError`."""
        if not self._app_id:
            raise BotFrameworkAuthError("no app_id configured, so the token audience can't be checked")
        scheme, _, token = authorization.strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise BotFrameworkAuthError("missing Bearer token")

        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise BotFrameworkAuthError(f"malformed token: {exc}") from None
        # Pin the algorithm before touching any key: never let the token
        # choose it (alg=none / HS256-with-public-key confusion).
        if header.get("alg") != "RS256":
            raise BotFrameworkAuthError(f"unexpected signing algorithm {header.get('alg')!r}")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise BotFrameworkAuthError("token names no signing key")

        jwk = await self._signing_key(kid)
        endorsements = jwk.get("endorsements") or []
        if not channel_id or channel_id not in endorsements:
            raise BotFrameworkAuthError(f"signing key does not endorse channel {channel_id!r}")

        try:
            key = jwt.PyJWK(jwk, algorithm="RS256").key
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=self._app_id,
                issuer=BOT_FRAMEWORK_ISSUER,
                leeway=CLOCK_SKEW_S,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise BotFrameworkAuthError(f"token rejected: {exc}") from None

        claimed = claims.get("serviceurl") or claims.get("serviceUrl") or ""
        if not isinstance(claimed, str) or not claimed or claimed.rstrip("/") != service_url.rstrip("/"):
            raise BotFrameworkAuthError("token serviceurl claim does not match the activity's serviceUrl")
        return claims

    async def _signing_key(self, kid: str) -> dict[str, Any]:
        async with self._lock:
            now = self._clock()
            expired = self._fetched_at is None or now - self._fetched_at > KEY_CACHE_TTL_S
            may_fetch = self._last_attempt is None or now - self._last_attempt >= MIN_REFRESH_INTERVAL_S
            if (expired or kid not in self._keys) and may_fetch:
                self._last_attempt = now
                try:
                    self._keys = await self._load_keys()
                    self._fetched_at = now
                except Exception as exc:
                    # Keep any keys already cached; a 401 makes the Connector retry.
                    logger.warning("botframework: could not refresh signing keys: %s", exc)
        jwk = self._keys.get(kid)
        if jwk is None:
            raise BotFrameworkAuthError(f"unknown signing key {kid!r}")
        return jwk

    async def _load_keys(self) -> dict[str, dict[str, Any]]:
        metadata = await self._fetch_json(self._metadata_url)
        jwks_uri = metadata.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri.startswith("https://"):
            raise ValueError(f"OpenID metadata has no https jwks_uri: {jwks_uri!r}")
        jwks = await self._fetch_json(jwks_uri)
        keys = {
            jwk["kid"]: jwk
            for jwk in jwks.get("keys", [])
            if isinstance(jwk, dict) and isinstance(jwk.get("kid"), str)
        }
        if not keys:
            raise ValueError("signing key set is empty")
        return keys
