"""Unit tests for NeuralCleave.channels.sms — SMSAdapter."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from neuralcleave.channels.sms import SMSAdapter, twilio_signature

# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def test_channel_id():
    assert SMSAdapter({}).channel_id == "sms"


def test_default_port():
    a = SMSAdapter({})
    assert a._webhook_port == 7434


def test_config_schema_required_fields():
    schema = SMSAdapter({}).get_config_schema()
    assert "account_sid" in schema["required"]
    assert "auth_token" in schema["required"]
    assert "from_number" in schema["required"]


def test_resolve_env(monkeypatch):
    monkeypatch.setenv("TWILIO_SID", "AC123")
    a = SMSAdapter({"account_sid": "ENV:TWILIO_SID"})
    assert a._account_sid == "AC123"


# ---------------------------------------------------------------------------
# send() — Twilio not installed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_returns_none_when_twilio_not_installed(monkeypatch):
    import sys
    # Ensure twilio is not importable
    monkeypatch.setitem(sys.modules, "twilio", None)
    monkeypatch.setitem(sys.modules, "twilio.rest", None)

    a = SMSAdapter({
        "account_sid": "AC123",
        "auth_token": "token",
        "from_number": "+15551234567",
    })
    result = await a.send("+14155559999", "hello")
    assert result is None


# ---------------------------------------------------------------------------
# _handle_inbound — parses TwiML POST
# ---------------------------------------------------------------------------


def _mock_aiohttp_web_module() -> MagicMock:
    mock_aiohttp = MagicMock()
    mock_aiohttp.web.Response = MagicMock(return_value=MagicMock())
    return mock_aiohttp


TOKEN = "twilio-auth-token"
PUBLIC_URL = "https://sms.example.com/sms/inbound"


def signed_request(form: dict, *, url: str = PUBLIC_URL, token: str = TOKEN,
                   signature: str | None = None, headers: dict | None = None,
                   signed_url: str | None = None) -> MagicMock:
    """A fake aiohttp request carrying Twilio's signature for *form*."""
    from yarl import URL

    request = MagicMock()
    request.url = URL(url)
    if signature is None:
        signature = twilio_signature(token, signed_url or url, form.items())
    request.headers = {"X-Twilio-Signature": signature, **(headers or {})} if signature else dict(headers or {})
    request.post = AsyncMock(return_value=form)
    return request


@pytest.mark.asyncio
async def test_handle_inbound_dispatches_handler():
    import asyncio

    a = SMSAdapter({"from_number": "+1555", "auth_token": TOKEN})
    received = []

    async def _handler(msg):
        received.append(msg)

    a.on_message(_handler)

    request = signed_request({
        "From": "+14155559999",
        "Body": "Hello SMS",
        "SmsSid": "SM123",
    })

    # monkeypatch.setitem (not direct sys.modules mutation) so the real,
    # installed aiohttp package is restored after this test — a later
    # test in this file exercises connect() against the real aiohttp.web.
    with patch.dict("sys.modules", {"aiohttp": _mock_aiohttp_web_module()}):
        await a._handle_inbound(request)
        await asyncio.sleep(0)

    assert len(received) == 1
    assert received[0].sender_id == "+14155559999"
    assert received[0].text == "Hello SMS"
    assert received[0].channel == "sms"


@pytest.mark.asyncio
async def test_handle_inbound_empty_body_no_dispatch():
    import asyncio

    a = SMSAdapter({"auth_token": TOKEN})
    dispatched = []

    async def _handler(msg):
        dispatched.append(msg)

    a.on_message(_handler)

    request = signed_request({"From": "+1555", "Body": "", "SmsSid": "SM0"})

    with patch.dict("sys.modules", {"aiohttp": _mock_aiohttp_web_module()}):
        await a._handle_inbound(request)
        await asyncio.sleep(0)

    assert dispatched == []


# ---------------------------------------------------------------------------
# connect() / disconnect()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_raises_if_aiohttp_not_installed():
    a = SMSAdapter({})
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "aiohttp":
            raise ImportError("No module named 'aiohttp'")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        with pytest.raises(RuntimeError, match="pip install aiohttp"):
            await a.connect()


@pytest.mark.asyncio
async def test_connect_binds_real_aiohttp_site_and_disconnect_cleans_up():
    # Uses the real, installed aiohttp — webhook_port=0 lets the OS assign
    # an ephemeral free port so this never collides with anything running.
    a = SMSAdapter({"webhook_port": 0, "webhook_host": "127.0.0.1"})

    await a.connect()
    try:
        assert a._runner is not None
        assert a._site is not None
    finally:
        await a.disconnect()

    assert a._runner is None
    assert a._site is None  # regression: disconnect must clear _site


@pytest.mark.asyncio
async def test_disconnect_with_no_runner_is_noop():
    a = SMSAdapter({})
    await a.disconnect()  # should not raise


# ---------------------------------------------------------------------------
# send() — Twilio success / failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_success_returns_message_sid():
    a = SMSAdapter({
        "account_sid": "AC123",
        "auth_token": "token",
        "from_number": "+15551234567",
    })

    mock_message = MagicMock()
    mock_message.sid = "SM999"
    mock_client_instance = MagicMock()
    mock_client_instance.messages.create = MagicMock(return_value=mock_message)

    mock_twilio_rest = MagicMock()
    mock_twilio_rest.Client = MagicMock(return_value=mock_client_instance)

    with patch.dict("sys.modules", {"twilio": MagicMock(), "twilio.rest": mock_twilio_rest}):
        result = await a.send("+14155559999", "hello")

    assert result == "SM999"
    mock_client_instance.messages.create.assert_called_once_with(
        body="hello", from_="+15551234567", to="+14155559999",
    )


@pytest.mark.asyncio
async def test_send_twilio_exception_returns_none():
    a = SMSAdapter({
        "account_sid": "AC123",
        "auth_token": "token",
        "from_number": "+15551234567",
    })

    mock_client_instance = MagicMock()
    mock_client_instance.messages.create = MagicMock(side_effect=Exception("Twilio API error"))

    mock_twilio_rest = MagicMock()
    mock_twilio_rest.Client = MagicMock(return_value=mock_client_instance)

    with patch.dict("sys.modules", {"twilio": MagicMock(), "twilio.rest": mock_twilio_rest}):
        result = await a.send("+14155559999", "hello")

    assert result is None


# ---------------------------------------------------------------------------
# X-Twilio-Signature verification
# ---------------------------------------------------------------------------

FORM = {"From": "+14155559999", "Body": "Hello SMS", "SmsSid": "SM123"}


def test_twilio_signature_matches_twilios_reference_implementation():
    # Expected value computed with twilio.request_validator.RequestValidator.
    params = {
        "CallSid": "CA1234567890ABCDE", "Caller": "+12349013030", "Digits": "1234",
        "From": "+12349013030", "To": "+18005551212", "Body": "hé llo",
    }
    url = "https://mycompany.com/myapp.php?foo=1&bar=2"
    assert twilio_signature("12345", url, params.items()) == "tvTSokMAKIW0eHk4jEdEA15OMkk="


async def _inbound(adapter: SMSAdapter, request: MagicMock) -> tuple[int, list]:
    import asyncio

    received: list = []

    async def _handler(msg):
        received.append(msg)

    adapter.on_message(_handler)
    response = await adapter._handle_inbound(request)
    await asyncio.sleep(0)
    return response.status, received


@pytest.mark.asyncio
async def test_valid_signature_is_accepted():
    status, received = await _inbound(SMSAdapter({"auth_token": TOKEN}), signed_request(FORM))
    assert status == 200
    assert [m.text for m in received] == ["Hello SMS"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"signature": ""},  # header missing
        {"signature": "bm90LWEtcmVhbC1zaWduYXR1cmU="},
        {"token": "some-other-token"},  # signed with the wrong key
        {"signature": "nön-ascii"},
    ],
)
async def test_missing_or_bad_signature_is_rejected(request_kwargs):
    status, received = await _inbound(SMSAdapter({"auth_token": TOKEN}), signed_request(FORM, **request_kwargs))
    assert status == 403
    assert received == []


@pytest.mark.asyncio
async def test_tampered_body_is_rejected():
    request = signed_request(FORM)
    request.post = AsyncMock(return_value={**FORM, "From": "+19999999999"})
    status, received = await _inbound(SMSAdapter({"auth_token": TOKEN}), request)
    assert status == 403
    assert received == []


@pytest.mark.asyncio
async def test_without_auth_token_everything_is_rejected():
    status, received = await _inbound(SMSAdapter({}), signed_request(FORM, token=""))
    assert status == 403
    assert received == []


@pytest.mark.asyncio
async def test_public_url_is_used_behind_a_proxy():
    adapter = SMSAdapter({"auth_token": TOKEN, "public_url": PUBLIC_URL})
    # Received on the local listener, signed by Twilio for the public URL.
    request = signed_request(FORM, url="http://127.0.0.1:7434/sms/inbound", signed_url=PUBLIC_URL)
    status, received = await _inbound(adapter, request)
    assert status == 200
    assert len(received) == 1


@pytest.mark.asyncio
async def test_public_url_must_match_exactly():
    adapter = SMSAdapter({"auth_token": TOKEN, "public_url": PUBLIC_URL})
    request = signed_request(FORM, url="http://127.0.0.1:7434/sms/inbound")  # signed for the local URL
    status, _ = await _inbound(adapter, request)
    assert status == 403


@pytest.mark.asyncio
async def test_forwarded_proto_variant_is_accepted_without_public_url():
    request = signed_request(
        FORM,
        url="http://sms.example.com/sms/inbound",
        signed_url=PUBLIC_URL,
        headers={"X-Forwarded-Proto": "https"},
    )
    status, received = await _inbound(SMSAdapter({"auth_token": TOKEN}), request)
    assert status == 200
    assert len(received) == 1


def test_config_schema_documents_public_url():
    assert "public_url" in SMSAdapter({}).get_config_schema()["properties"]
