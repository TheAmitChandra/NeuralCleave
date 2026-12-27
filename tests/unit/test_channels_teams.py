"""Unit tests for NeuralCleave.channels.teams — TeamsAdapter."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from neuralcleave.channels.teams import TeamsAdapter


def make_adapter(**overrides) -> TeamsAdapter:
    cfg = {
        "app_id": "app-id-test",
        "app_password": "secret-pw",
        "webhook_port": 19435,
        "path": "/teams/messages",
        **overrides,
    }
    return TeamsAdapter(cfg)


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_construction_defaults():
    adapter = make_adapter()
    assert adapter.channel_id == "teams"
    assert adapter._webhook_port == 19435
    assert adapter._path == "/teams/messages"


def test_construction_env_resolution(monkeypatch):
    monkeypatch.setenv("TEAMS_TEST_ID", "resolved-app-id")
    adapter = TeamsAdapter({"app_id": "ENV:TEAMS_TEST_ID", "app_password": "pw"})
    assert adapter._app_id == "resolved-app-id"


def test_construction_missing_env_returns_empty(monkeypatch):
    monkeypatch.delenv("TEAMS_NO_SUCH_VAR", raising=False)
    adapter = TeamsAdapter({"app_id": "ENV:TEAMS_NO_SUCH_VAR", "app_password": "pw"})
    assert adapter._app_id == ""


# ---------------------------------------------------------------------------
# get_config_schema
# ---------------------------------------------------------------------------


def test_config_schema_has_required_fields():
    schema = make_adapter().get_config_schema()
    assert "app_id" in schema["required"]
    assert "app_password" in schema["required"]


# ---------------------------------------------------------------------------
# send — invalid target
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_invalid_target_returns_none():
    adapter = make_adapter()
    result = await adapter.send("no-pipe-here", "hello")
    assert result is None


# ---------------------------------------------------------------------------
# send — no credentials
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_no_credentials_returns_none():
    adapter = TeamsAdapter({"app_id": "", "app_password": ""})
    result = await adapter.send("https://smba.trafficmanager.net|conv123", "hi")
    assert result is None


# ---------------------------------------------------------------------------
# _get_token — no credentials
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_token_no_credentials_returns_none():
    adapter = TeamsAdapter({"app_id": "", "app_password": ""})
    token = await adapter._get_token()
    assert token is None


# ---------------------------------------------------------------------------
# _get_token — HTTP error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_token_http_error_returns_none():
    adapter = make_adapter()

    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock(side_effect=Exception("401 Unauthorized"))

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    with patch("httpx.AsyncClient", return_value=mock_client):
        token = await adapter._get_token()
    assert token is None


# ---------------------------------------------------------------------------
# Fake request helper
# ---------------------------------------------------------------------------


def make_fake_request(body_dict, authorization: str = "Bearer test-token") -> MagicMock:
    """Return a fake aiohttp request whose .json() coroutine returns body_dict."""
    req = MagicMock()
    req.json = AsyncMock(return_value=body_dict)
    req.headers = {"Authorization": authorization} if authorization else {}
    return req


def accept_all_tokens(adapter: TeamsAdapter) -> AsyncMock:
    """Stand in for a successful Bot Framework JWT check (tested separately)."""
    validate = AsyncMock(return_value={})
    adapter._validator.validate = validate
    return validate


# ---------------------------------------------------------------------------
# _handle_activity — non-message activity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_activity_non_message_returns_200():
    adapter = make_adapter()
    accept_all_tokens(adapter)
    dispatched = []

    async def fake_dispatch(msg):
        dispatched.append(msg)

    adapter._dispatch = fake_dispatch
    request = make_fake_request({"type": "conversationUpdate"})
    response = await adapter._handle_activity(request)
    assert response.status == 200
    assert len(dispatched) == 0


# ---------------------------------------------------------------------------
# _handle_activity — valid message activity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_activity_message_dispatches():
    adapter = make_adapter()
    validate = accept_all_tokens(adapter)
    dispatched = []

    async def fake_dispatch(msg):
        dispatched.append(msg)

    adapter._dispatch = fake_dispatch
    request = make_fake_request({
        "type": "message",
        "text": "Hello Teams!",
        "from": {"id": "user-1", "name": "Alice"},
        "serviceUrl": "https://smba.trafficmanager.net",
        "conversation": {"id": "conv-abc"},
    })
    response = await adapter._handle_activity(request)
    assert response.status == 200

    await asyncio.sleep(0)  # let create_task run
    assert len(dispatched) == 1
    assert dispatched[0].text == "Hello Teams!"
    assert dispatched[0].sender_id == "user-1"
    validate.assert_awaited_once_with(
        "Bearer test-token", channel_id="", service_url="https://smba.trafficmanager.net"
    )


# ---------------------------------------------------------------------------
# _health — always returns 200
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_returns_200():
    adapter = make_adapter()
    request = MagicMock()
    response = await adapter._health(request)
    assert response.status == 200


# ---------------------------------------------------------------------------
# _handle_activity — invalid JSON / empty text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_activity_invalid_json_returns_400():
    adapter = make_adapter()
    request = MagicMock()
    request.json = AsyncMock(side_effect=Exception("bad json"))

    response = await adapter._handle_activity(request)

    assert response.status == 400


@pytest.mark.asyncio
async def test_handle_activity_empty_text_returns_200_no_dispatch():
    adapter = make_adapter()
    accept_all_tokens(adapter)
    dispatched = []
    adapter._dispatch = lambda msg: dispatched.append(msg)

    request = make_fake_request({"type": "message", "text": "   "})
    response = await adapter._handle_activity(request)

    assert response.status == 200
    assert dispatched == []


# ---------------------------------------------------------------------------
# _get_token — caching
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_token_uses_cache_when_valid():
    """A fresh cached token must be returned without making an HTTP call."""
    adapter = make_adapter()
    adapter._cached_token = "cached-tok"
    adapter._token_expiry = time.time() + 86400  # far future

    with patch("httpx.AsyncClient") as mock_cls:
        token = await adapter._get_token()

    assert token == "cached-tok"
    mock_cls.assert_not_called()  # no HTTP request made


@pytest.mark.asyncio
async def test_get_token_refreshes_when_expired():
    """An expired cached token must trigger a new HTTP fetch and update the cache."""
    adapter = make_adapter()
    adapter._cached_token = "old-tok"
    adapter._token_expiry = time.time() - 1  # already expired

    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json = MagicMock(return_value={"access_token": "new-tok", "expires_in": 3600})

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    with patch("httpx.AsyncClient", return_value=mock_client):
        token = await adapter._get_token()

    assert token == "new-tok"
    assert adapter._cached_token == "new-tok"


@pytest.mark.asyncio
async def test_get_token_stores_expiry_from_response():
    """expires_in from the token response must update _token_expiry."""
    adapter = make_adapter()

    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json = MagicMock(return_value={"access_token": "tok-xyz", "expires_in": 7200})

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    before = time.time()
    with patch("httpx.AsyncClient", return_value=mock_client):
        await adapter._get_token()

    assert adapter._token_expiry >= before + 7200 - 1
    assert adapter._token_expiry <= before + 7200 + 2


# ---------------------------------------------------------------------------
# _get_token — success
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_token_success_returns_access_token():
    adapter = make_adapter()

    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json = MagicMock(return_value={"access_token": "tok-abc123"})

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    with patch("httpx.AsyncClient", return_value=mock_client):
        token = await adapter._get_token()

    assert token == "tok-abc123"


# ---------------------------------------------------------------------------
# send — success / failure (after token obtained)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_success_returns_activity_id(monkeypatch):
    adapter = make_adapter()
    monkeypatch.setattr(adapter, "_get_token", AsyncMock(return_value="tok-abc"))

    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json = MagicMock(return_value={"id": "activity-1"})

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    with patch("httpx.AsyncClient", return_value=mock_client):
        result = await adapter.send("https://smba.trafficmanager.net|conv123", "hi there")

    assert result == "activity-1"
    call = mock_client.post.call_args
    assert "conv123" in call[0][0]
    assert call[1]["headers"]["Authorization"] == "Bearer tok-abc"


@pytest.mark.asyncio
async def test_send_http_error_returns_none(monkeypatch):
    adapter = make_adapter()
    monkeypatch.setattr(adapter, "_get_token", AsyncMock(return_value="tok-abc"))

    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock(side_effect=Exception("503"))

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    with patch("httpx.AsyncClient", return_value=mock_client):
        result = await adapter.send("https://smba.trafficmanager.net|conv123", "hi")

    assert result is None


# ---------------------------------------------------------------------------
# connect() / disconnect()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_binds_real_aiohttp_site_and_disconnect_cleans_up():
    # Uses the real, installed aiohttp — webhook_port=0 lets the OS assign
    # an ephemeral free port so this never collides with anything running.
    adapter = make_adapter(webhook_port=0)

    await adapter.connect()
    try:
        assert adapter._runner is not None
    finally:
        await adapter.disconnect()

    assert adapter._runner is None


@pytest.mark.asyncio
async def test_disconnect_with_no_runner_is_noop():
    adapter = make_adapter()
    await adapter.disconnect()  # should not raise


# ---------------------------------------------------------------------------
# Security: inbound verification and where the bot's token may be sent
# ---------------------------------------------------------------------------

from neuralcleave.channels import teams as teams_module  # noqa: E402
from neuralcleave.channels.botframework_auth import BotFrameworkAuthError  # noqa: E402

FORGED_ACTIVITY = {
    "type": "message",
    "text": "hi",
    "channelId": "msteams",
    "from": {"id": "https://attacker.example|conv1", "name": "x"},
    "serviceUrl": "https://attacker.example",
    "conversation": {"id": "conv1"},
}


def mock_http_client(activity_id: str = "activity-1") -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value={"id": activity_id})
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=resp)
    return client


@pytest.mark.asyncio
async def test_activity_with_invalid_token_is_rejected_and_not_dispatched():
    adapter = make_adapter()
    adapter._validator.validate = AsyncMock(side_effect=BotFrameworkAuthError("bad token"))
    dispatched = []
    adapter._dispatch = AsyncMock(side_effect=dispatched.append)

    response = await adapter._handle_activity(make_fake_request(FORGED_ACTIVITY))
    await asyncio.sleep(0)

    assert response.status == 401
    assert dispatched == []
    assert adapter._reply_routes == {}


@pytest.mark.asyncio
async def test_unsigned_activity_is_rejected_by_the_real_validator():
    # No network: with no app_id the validator refuses before fetching keys.
    adapter = make_adapter(app_id="")
    adapter._dispatch = AsyncMock()
    response = await adapter._handle_activity(make_fake_request(FORGED_ACTIVITY, authorization=""))
    assert response.status == 401
    adapter._dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_non_object_body_returns_400():
    adapter = make_adapter()
    accept_all_tokens(adapter)
    response = await adapter._handle_activity(make_fake_request(["not", "an", "activity"]))
    assert response.status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "https://attacker.example|conv1",  # the forged from.id from the advisory
        "http://smba.trafficmanager.net|conv1",  # not https
        "https://smba.trafficmanager.net@attacker.example|conv1",  # userinfo trick
        "https://evilbotframework.com|conv1",  # suffix without the dot
        "https://smba.trafficmanager.net.attacker.example|conv1",
        "not-a-url|conv1",
    ],
)
async def test_send_never_posts_the_token_to_an_untrusted_host(target):
    adapter = make_adapter()
    adapter._get_token = AsyncMock(return_value="BOT-TOKEN")
    client = mock_http_client()
    with patch("httpx.AsyncClient", return_value=client):
        result = await adapter.send(target, "reply")
    assert result is None
    client.post.assert_not_called()
    adapter._get_token.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "service_url",
    [
        "https://smba.trafficmanager.net/amer/",
        "https://smba.infra.gcc.teams.microsoft.com/",
        "https://smba.infra.gov.teams.microsoft.us/",
        "https://webchat.botframework.com/",
    ],
)
async def test_send_allows_bot_connector_hosts(service_url):
    adapter = make_adapter()
    adapter._get_token = AsyncMock(return_value="BOT-TOKEN")
    client = mock_http_client()
    with patch("httpx.AsyncClient", return_value=client):
        result = await adapter.send(f"{service_url}|conv1", "reply")
    assert result == "activity-1"
    assert client.post.call_args[0][0] == f"{service_url.rstrip('/')}/v3/conversations/conv1/activities"


@pytest.mark.asyncio
@pytest.mark.parametrize("hosts", [["bots.example.com"], "other.example, bots.example.com"])
async def test_send_allows_configured_extra_hosts(hosts):
    adapter = make_adapter(allowed_service_hosts=hosts)
    adapter._get_token = AsyncMock(return_value="BOT-TOKEN")
    client = mock_http_client()
    with patch("httpx.AsyncClient", return_value=client):
        result = await adapter.send("https://BOTS.example.com/|conv1", "reply")
    assert result == "activity-1"


@pytest.mark.asyncio
async def test_reply_to_a_sender_goes_to_its_verified_conversation():
    adapter = make_adapter()
    accept_all_tokens(adapter)
    adapter._dispatch = AsyncMock()
    await adapter._handle_activity(make_fake_request({
        "type": "message",
        "text": "hello",
        "channelId": "msteams",
        "from": {"id": "29:user-1", "name": "Alice"},
        "serviceUrl": "https://smba.trafficmanager.net/amer/",
        "conversation": {"id": "a:conv-abc"},
    }))

    adapter._get_token = AsyncMock(return_value="BOT-TOKEN")
    client = mock_http_client()
    with patch("httpx.AsyncClient", return_value=client):
        # The agent runtime replies to the sender id.
        result = await adapter.send("29:user-1", "reply")

    assert result == "activity-1"
    assert client.post.call_args[0][0] == (
        "https://smba.trafficmanager.net/amer/v3/conversations/a:conv-abc/activities"
    )


@pytest.mark.asyncio
async def test_service_url_from_a_verified_activity_is_trusted():
    adapter = make_adapter()
    accept_all_tokens(adapter)
    adapter._dispatch = AsyncMock()
    await adapter._handle_activity(make_fake_request({
        "type": "message",
        "text": "hello",
        "channelId": "msteams",
        "from": {"id": "29:user-2"},
        "serviceUrl": "https://regional.connector.example/",
        "conversation": {"id": "c2"},
    }))
    assert adapter._is_trusted_service_url("https://regional.connector.example") is True
    assert adapter._is_trusted_service_url("https://regional.connector.example.evil/") is False


@pytest.mark.asyncio
async def test_send_to_unknown_sender_without_route_returns_none():
    adapter = make_adapter()
    adapter._get_token = AsyncMock(return_value="BOT-TOKEN")
    assert await adapter.send("29:never-seen", "reply") is None
    adapter._get_token.assert_not_called()


def test_reply_routes_are_bounded(monkeypatch):
    monkeypatch.setattr(teams_module, "_MAX_REPLY_ROUTES", 3)
    adapter = make_adapter()
    for i in range(5):
        adapter._remember_route(f"user-{i}", "https://smba.trafficmanager.net/amer/", f"c{i}")
    assert list(adapter._reply_routes) == ["user-2", "user-3", "user-4"]


@pytest.mark.asyncio
async def test_connect_listens_on_loopback_by_default():
    adapter = make_adapter(webhook_port=0)
    with patch("aiohttp.web.TCPSite") as tcp_site:
        tcp_site.return_value.start = AsyncMock()
        await adapter.connect()
    try:
        assert tcp_site.call_args[0][1] == "127.0.0.1"
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_connect_uses_configured_webhook_host():
    adapter = make_adapter(webhook_port=0, webhook_host="0.0.0.0")
    with patch("aiohttp.web.TCPSite") as tcp_site:
        tcp_site.return_value.start = AsyncMock()
        await adapter.connect()
    try:
        assert tcp_site.call_args[0][1] == "0.0.0.0"
    finally:
        await adapter.disconnect()


def test_config_schema_documents_host_and_extra_service_hosts():
    props = make_adapter().get_config_schema()["properties"]
    assert props["webhook_host"]["default"] == "127.0.0.1"
    assert props["allowed_service_hosts"]["type"] == "array"
