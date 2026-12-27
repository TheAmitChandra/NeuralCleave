"""Microsoft Teams channel adapter — Azure Bot Framework webhook receiver.

NeuralCleave acts as a Bot Framework bot. Microsoft Teams sends Activity JSON
(type="message") via HTTPS POST to this adapter's webhook endpoint.
The adapter parses the activity, fires the registered message handler,
and replies via the Bot Connector REST API.

Config keys:
    app_id          Bot Framework App ID (ENV:TEAMS_APP_ID)
    app_password    Bot Framework App Password (ENV:TEAMS_APP_PASSWORD)
    webhook_host    Address the aiohttp server listens on (default: 127.0.0.1;
                    use 0.0.0.0 in a container or behind a remote proxy)
    webhook_port    Local port for the aiohttp server (default: 7435)
    path            Webhook URL path (default: /teams/messages)
    allowed_service_hosts
                    Extra hostnames replies may be sent to, beyond the
                    Microsoft Bot Connector hosts (list or comma-separated)

Inbound:
    Every activity must carry a Bot Framework JWT, checked by
    ``channels/botframework_auth.py``; anything else gets 401. Without an
    app_id, every activity is refused.

Outbound send:
    target = a sender id from an earlier verified activity (what the agent
    runtime replies to), or "<service_url>|<conversation_id>".
    The adapter calls POST {service_url}/v3/conversations/{conv_id}/activities
    with a Bearer token obtained from the Bot Framework token endpoint, and
    only when service_url is https and is a Microsoft Bot Connector host, a
    configured extra host, or the serviceUrl of a verified activity. The
    token must never reach a host the sender chose.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlparse

from neuralcleave.background import spawn_background
from neuralcleave.channels.base import ChannelAdapter, InboundMessage
from neuralcleave.channels.botframework_auth import (
    BotFrameworkAuthError,
    BotFrameworkTokenValidator,
)

logger = logging.getLogger(__name__)

_TOKEN_URL = "https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token"
_BOT_SCOPE = "https://api.botframework.com/.default"

# Hosts the Bot Connector service uses for serviceUrl (Teams commercial and
# government clouds, and the other Bot Framework channels).
_CONNECTOR_HOSTS = frozenset({"smba.trafficmanager.net"})
_CONNECTOR_HOST_SUFFIXES = (
    ".botframework.com",
    ".botframework.azure.us",
    ".teams.microsoft.com",
    ".teams.microsoft.us",
)
# Reply routes remembered per sender; oldest are dropped beyond this.
_MAX_REPLY_ROUTES = 10_000


def _is_connector_host(host: str) -> bool:
    return host in _CONNECTOR_HOSTS or host.endswith(_CONNECTOR_HOST_SUFFIXES)


def _host_list(value: Any) -> frozenset[str]:
    items = value.split(",") if isinstance(value, str) else (value or [])
    return frozenset(str(item).strip().lower() for item in items if str(item).strip())


class TeamsAdapter(ChannelAdapter):
    """Microsoft Teams adapter via the Azure Bot Framework Activity protocol."""

    channel_id = "teams"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self._app_id: str = self._resolve(config.get("app_id", ""))
        self._app_password: str = self._resolve(config.get("app_password", ""))
        self._webhook_host: str = str(config.get("webhook_host", "127.0.0.1"))
        self._webhook_port: int = int(config.get("webhook_port", 7435))
        self._path: str = config.get("path", "/teams/messages")
        self._extra_service_hosts = _host_list(config.get("allowed_service_hosts"))
        self._validator = BotFrameworkTokenValidator(self._app_id)
        # serviceUrls seen in verified activities, and where to reply to each
        # sender (sender id -> (service_url, conversation id)).
        self._verified_service_urls: set[str] = set()
        self._reply_routes: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._runner: Any = None
        self._cached_token: str | None = None
        self._token_expiry: float = 0.0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Start the aiohttp webhook server."""
        from aiohttp import web

        app = web.Application()
        app.router.add_post(self._path, self._handle_activity)
        app.router.add_get(self._path, self._health)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._webhook_host, self._webhook_port)
        await site.start()
        logger.info(
            "teams.connected host=%s port=%d path=%s",
            self._webhook_host, self._webhook_port, self._path,
        )
        if not self._app_id or not self._app_password:
            logger.warning(
                "teams: app_id/app_password not set; every inbound activity "
                "will be rejected and no reply can be sent"
            )

    async def disconnect(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def send(
        self,
        target: str,
        text: str,
        *,
        reply_to: str | None = None,
        attachments=None,
    ) -> str | None:
        """Send a reply to a Teams conversation.

        *target* is a sender id from an earlier verified activity, or
        "<service_url>|<conversation_id>". Returns the Bot Connector activity
        ID on success, None on error or when the service URL isn't trusted.
        """
        route = self._reply_routes.get(target)
        if route is not None:
            service_url, conv_id = route
        elif "|" in target:
            service_url, conv_id = target.split("|", 1)
        else:
            logger.warning("teams.send unknown target (no verified activity from it): %s", target)
            return None

        # The request below carries the bot's access token, so it may only go
        # to Microsoft's Connector (or a host the owner configured).
        if not self._is_trusted_service_url(service_url):
            logger.warning("teams.send refused: untrusted service URL %s", service_url)
            return None

        token = await self._get_token()
        if not token:
            return None

        try:
            import httpx

            url = f"{service_url.rstrip('/')}/v3/conversations/{conv_id}/activities"
            payload: dict[str, Any] = {
                "type": "message",
                "text": text,
            }
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    url,
                    json=payload,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=15.0,
                )
                resp.raise_for_status()
                return resp.json().get("id")
        except Exception as exc:
            logger.error("teams.send failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Inbound handler
    # ------------------------------------------------------------------

    async def _handle_activity(self, request: Any) -> Any:
        from aiohttp import web

        try:
            body: dict[str, Any] = await request.json()
        except Exception:
            return web.Response(status=400, text="Invalid JSON")
        if not isinstance(body, dict):
            return web.Response(status=400, text="Invalid activity")

        service_url = str(body.get("serviceUrl") or "")
        try:
            await self._validator.validate(
                request.headers.get("Authorization", ""),
                channel_id=str(body.get("channelId") or ""),
                service_url=service_url,
            )
        except BotFrameworkAuthError as exc:
            logger.warning("teams.rejected_activity: %s", exc)
            return web.Response(status=401, text="Unauthorized")

        activity_type = body.get("type", "")
        if activity_type != "message":
            return web.Response(status=200, text="OK")

        text = (body.get("text") or "").strip()
        if not text:
            return web.Response(status=200, text="OK")

        sender = body.get("from") or {}
        sender_id = str(sender.get("id") or "unknown")
        conv_id = str((body.get("conversation") or {}).get("id") or "")
        if service_url and conv_id:
            self._remember_route(sender_id, service_url, conv_id)

        msg = InboundMessage(
            channel=self.channel_id,
            sender_id=sender_id,
            sender_name=sender.get("name", ""),
            text=text,
            thread_id=f"{service_url}|{conv_id}" if service_url and conv_id else conv_id,
            timestamp=time.time(),
            raw=body,
        )

        spawn_background(self._dispatch(msg))
        return web.Response(status=200, text="OK")

    async def _health(self, request: Any) -> Any:
        from aiohttp import web

        return web.Response(status=200, text="Teams adapter OK")

    # ------------------------------------------------------------------
    # Token acquisition (Bot Framework OAuth2)
    # ------------------------------------------------------------------

    async def _get_token(self) -> str | None:
        if not self._app_id or not self._app_password:
            return None
        # Return cached token if still valid with a 5-minute safety buffer.
        # Bot Framework tokens have a 24-hour TTL so caching avoids an OAuth2
        # round-trip on every outbound Teams message.
        if self._cached_token and time.time() < self._token_expiry - 300:
            return self._cached_token
        try:
            import httpx

            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    _TOKEN_URL,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._app_id,
                        "client_secret": self._app_password,
                        "scope": _BOT_SCOPE,
                    },
                    timeout=10.0,
                )
                resp.raise_for_status()
                data = resp.json()
                self._cached_token = data.get("access_token")
                expires_in = int(data.get("expires_in", 3600))
                self._token_expiry = time.time() + expires_in
                return self._cached_token
        except Exception as exc:
            logger.error("teams.token_error: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _remember_route(self, sender_id: str, service_url: str, conv_id: str) -> None:
        """Record where to reply to *sender_id* (called only after verification)."""
        self._verified_service_urls.add(service_url.rstrip("/"))
        self._reply_routes[sender_id] = (service_url, conv_id)
        self._reply_routes.move_to_end(sender_id)
        while len(self._reply_routes) > _MAX_REPLY_ROUTES:
            self._reply_routes.popitem(last=False)

    def _is_trusted_service_url(self, service_url: str) -> bool:
        """True if the bot's access token may be sent to *service_url*."""
        try:
            parsed = urlparse(service_url)
            host = (parsed.hostname or "").lower()
        except ValueError:
            return False
        if parsed.scheme != "https" or not host:
            return False
        if service_url.rstrip("/") in self._verified_service_urls:
            return True
        return _is_connector_host(host) or host in self._extra_service_hosts

    def _resolve(self, value: str) -> str:
        from neuralcleave.config import resolve_secret
        return resolve_secret(value)

    def get_config_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["app_id", "app_password"],
            "properties": {
                "app_id": {
                    "type": "string",
                    "description": "Azure Bot Framework App ID (ENV:TEAMS_APP_ID)",
                },
                "app_password": {
                    "type": "string",
                    "description": "App Password (ENV:TEAMS_APP_PASSWORD)",
                },
                "webhook_host": {
                    "type": "string",
                    "default": "127.0.0.1",
                    "description": "Listen address; 0.0.0.0 in a container or behind a remote proxy",
                },
                "webhook_port": {"type": "integer", "default": 7435},
                "path": {"type": "string", "default": "/teams/messages"},
                "allowed_service_hosts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "Extra hosts replies may be sent to, beyond Microsoft's Bot Connector",
                },
            },
        }
