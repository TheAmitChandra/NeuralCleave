"""SMS channel adapter via Twilio.

Receives inbound SMS via Twilio webhook (TwiML) and sends replies via
Twilio's Messaging API.

Setup:
    pip install twilio>=8.0.0

    Required config:
        channels.sms.account_sid    = "ENV:TWILIO_ACCOUNT_SID"
        channels.sms.auth_token     = "ENV:TWILIO_AUTH_TOKEN"
        channels.sms.from_number    = "+15005550006"   # your Twilio number
        channels.sms.webhook_port   = 7434             # port for Twilio webhook
        channels.sms.webhook_path   = "/sms/inbound"

    Recommended:
        channels.sms.public_url     = "https://sms.example.com/sms/inbound"

    In Twilio console, set the webhook URL to the public URL Twilio can reach
    (usually an HTTPS tunnel or reverse proxy in front of
    http://127.0.0.1:7434/sms/inbound), and put the same URL in public_url.

Inbound requests must carry a valid X-Twilio-Signature (HMAC-SHA1 of the
URL Twilio called plus the sorted form parameters, keyed with auth_token);
anything else gets 403. The signature covers the exact URL Twilio used, so
behind a proxy or tunnel set public_url. Without it the adapter tries the URL
it received and, if X-Forwarded-Proto is present, the same URL with that
scheme.

Usage::

    adapter = SMSAdapter({
        "account_sid": "AC...",
        "auth_token": "...",
        "from_number": "+15005550006",
    })
    adapter.on_message(my_handler)
    await adapter.connect()
    # Send to a phone number
    await adapter.send("+14155551234", "Hello from NeuralCleave!")
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
from collections.abc import Iterable
from typing import Any

from neuralcleave.background import spawn_background
from neuralcleave.channels.base import ChannelAdapter, InboundMessage

logger = logging.getLogger(__name__)


def twilio_signature(auth_token: str, url: str, params: Iterable[tuple[str, str]]) -> str:
    """Compute the X-Twilio-Signature Twilio sends for *url* and form *params*.

    Twilio appends every parameter name and value, sorted by name and then
    value with duplicates removed, to the full URL, then takes base64 of the
    HMAC-SHA1 keyed with the account's auth token.
    """
    payload = url + "".join(name + value for name, value in sorted(set(params)))
    digest = hmac.new(auth_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


class SMSAdapter(ChannelAdapter):
    """Twilio SMS adapter — receive via webhook, send via REST API.

    Inbound messages come from Twilio's webhook (POST to your server).
    Outbound messages are sent via the Twilio Messaging API.
    """

    channel_id = "sms"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self._account_sid = self._resolve(config.get("account_sid", ""))
        self._auth_token = self._resolve(config.get("auth_token", ""))
        self._from_number = str(config.get("from_number", ""))
        self._webhook_port = int(config.get("webhook_port", 7434))
        self._webhook_path = str(config.get("webhook_path", "/sms/inbound"))
        self._webhook_host = str(config.get("webhook_host", "127.0.0.1"))
        self._public_url = str(config.get("public_url", "")).strip()
        self._runner: Any | None = None
        self._site: Any | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        try:
            from aiohttp import web  # type: ignore[import]
        except ImportError:
            raise RuntimeError("pip install aiohttp>=3.9")

        app = web.Application()
        app.router.add_post(self._webhook_path, self._handle_inbound)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._webhook_host, self._webhook_port)
        await self._site.start()
        logger.info(
            "sms.connected host=%s port=%d path=%s",
            self._webhook_host,
            self._webhook_port,
            self._webhook_path,
        )
        if not self._auth_token:
            logger.warning("sms: auth_token not set; every inbound webhook will be rejected")

    async def disconnect(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        logger.info("sms.disconnected")

    async def send(
        self,
        target: str,
        text: str,
        *,
        reply_to: str | None = None,
        attachments: list | None = None,
    ) -> str | None:
        """Send an SMS to *target* (E.164 phone number, e.g. '+14155551234')."""
        try:
            from twilio.rest import Client  # type: ignore[import]
        except ImportError:
            logger.error("sms.send failed: pip install twilio")
            return None

        try:
            # Twilio client is synchronous; run in thread to avoid blocking event loop
            client = Client(self._account_sid, self._auth_token)
            loop = asyncio.get_running_loop()
            message = await loop.run_in_executor(
                None,
                lambda: client.messages.create(
                    body=text,
                    from_=self._from_number,
                    to=target,
                ),
            )
            logger.info("sms.sent to=%s sid=%s", target, message.sid)
            return message.sid
        except Exception as exc:
            logger.error("sms.send failed to=%s: %s", target, exc)
            return None

    def get_config_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["account_sid", "auth_token", "from_number"],
            "properties": {
                "account_sid": {"type": "string", "description": "Twilio Account SID (ENV:TWILIO_ACCOUNT_SID)."},
                "auth_token": {"type": "string", "description": "Twilio Auth Token (ENV:TWILIO_AUTH_TOKEN)."},
                "from_number": {"type": "string", "description": "Your Twilio phone number in E.164 format."},
                "webhook_port": {"type": "integer", "default": 7434},
                "webhook_path": {"type": "string", "default": "/sms/inbound"},
                "public_url": {
                    "type": "string",
                    "description": "The webhook URL exactly as configured in Twilio; used to check X-Twilio-Signature.",
                },
            },
        }

    # ------------------------------------------------------------------
    # Webhook handler
    # ------------------------------------------------------------------

    async def _handle_inbound(self, request: Any) -> Any:
        """Handle Twilio webhook POST — parse TwiML form data."""
        from aiohttp import web  # type: ignore[import]

        data = await request.post()
        if not self._signature_is_valid(request, data):
            logger.warning("sms.rejected: missing or invalid X-Twilio-Signature")
            return web.Response(status=403, text="Forbidden")

        sender_id = str(data.get("From", "unknown"))
        body = str(data.get("Body", "")).strip()
        sms_sid = str(data.get("SmsSid", ""))

        if not body:
            return web.Response(text="<Response/>", content_type="application/xml")

        msg = InboundMessage(
            channel=self.channel_id,
            sender_id=sender_id,
            sender_name=sender_id,  # phone number as display name
            text=body,
            raw=dict(data),
        )

        if self._handler:
            spawn_background(self._handler(msg))

        logger.info("sms.received from=%s sid=%s len=%d", sender_id, sms_sid, len(body))
        # Return empty TwiML — replies are sent separately via send()
        return web.Response(text="<Response/>", content_type="application/xml")

    def _signature_is_valid(self, request: Any, data: Any) -> bool:
        provided = str(request.headers.get("X-Twilio-Signature", "")).encode("utf-8")
        if not provided or not self._auth_token:
            return False
        params = [(str(name), str(value)) for name, value in data.items()]
        return any(
            hmac.compare_digest(twilio_signature(self._auth_token, url, params).encode("ascii"), provided)
            for url in self._signature_urls(request)
        )

    def _signature_urls(self, request: Any) -> list[str]:
        """URLs Twilio may have signed: public_url if configured, else the
        received URL, plus the X-Forwarded-Proto variant behind a proxy."""
        if self._public_url:
            return [self._public_url]
        url = request.url
        candidates = [str(url)]
        proto = str(request.headers.get("X-Forwarded-Proto", "")).split(",")[0].strip().lower()
        if proto in {"http", "https"} and proto != url.scheme:
            candidates.append(str(url.with_scheme(proto)))
        return candidates

    @staticmethod
    def _resolve(value: str) -> str:
        from neuralcleave.config import resolve_secret
        return resolve_secret(value)
