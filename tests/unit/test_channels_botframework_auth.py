"""Bot Framework JWT validation for inbound Teams activities."""

from __future__ import annotations

import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from neuralcleave.channels.botframework_auth import (
    BOT_FRAMEWORK_ISSUER,
    KEY_CACHE_TTL_S,
    MIN_REFRESH_INTERVAL_S,
    OPENID_METADATA_URL,
    BotFrameworkAuthError,
    BotFrameworkTokenValidator,
)

APP_ID = "app-id-test"
SERVICE_URL = "https://smba.trafficmanager.net/amer/"
JWKS_URI = "https://login.botframework.com/v1/.well-known/keys"


def _rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _rsa_key()
OTHER_KEY = _rsa_key()


def _jwk(private_key, kid: str = "k1", endorsements=("msteams",)) -> dict:
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "endorsements": list(endorsements)})
    return jwk


def _token(private_key=SIGNING_KEY, kid: str = "k1", **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": BOT_FRAMEWORK_ISSUER,
        "aud": APP_ID,
        "exp": now + 3600,
        "nbf": now - 60,
        "serviceurl": SERVICE_URL,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


class FakeKeyServer:
    def __init__(self, keys=None, jwks_uri: str = JWKS_URI) -> None:
        self.keys = keys if keys is not None else [_jwk(SIGNING_KEY)]
        self.jwks_uri = jwks_uri
        self.calls: list[str] = []
        self.fail = False

    async def __call__(self, url: str) -> dict:
        self.calls.append(url)
        if self.fail:
            raise RuntimeError("network down")
        if url == OPENID_METADATA_URL:
            return {"issuer": BOT_FRAMEWORK_ISSUER, "jwks_uri": self.jwks_uri}
        if url == self.jwks_uri:
            return {"keys": self.keys}
        raise AssertionError(f"unexpected fetch {url}")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def _validator(server=None, clock=None, app_id: str = APP_ID) -> BotFrameworkTokenValidator:
    return BotFrameworkTokenValidator(app_id, fetch_json=server or FakeKeyServer(), clock=clock or FakeClock())


async def _validate(validator, token: str, channel_id: str = "msteams", service_url: str = SERVICE_URL):
    return await validator.validate(f"Bearer {token}", channel_id=channel_id, service_url=service_url)


@pytest.mark.asyncio
async def test_valid_token_returns_claims():
    claims = await _validate(_validator(), _token())
    assert claims["aud"] == APP_ID
    assert claims["serviceurl"] == SERVICE_URL


@pytest.mark.asyncio
async def test_service_url_trailing_slash_is_ignored():
    await _validate(_validator(), _token(), service_url=SERVICE_URL.rstrip("/"))


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["", "Bearer", "Bearer   ", "Basic abc", "abc.def.ghi"])
async def test_missing_or_non_bearer_header_is_rejected(header):
    with pytest.raises(BotFrameworkAuthError, match="Bearer"):
        await _validator().validate(header, channel_id="msteams", service_url=SERVICE_URL)


@pytest.mark.asyncio
async def test_malformed_token_is_rejected():
    with pytest.raises(BotFrameworkAuthError, match="malformed"):
        await _validate(_validator(), "not-a-jwt")


@pytest.mark.asyncio
async def test_without_app_id_everything_is_rejected():
    with pytest.raises(BotFrameworkAuthError, match="app_id"):
        await _validate(_validator(app_id=""), _token())


@pytest.mark.asyncio
async def test_wrong_audience_is_rejected():
    with pytest.raises(BotFrameworkAuthError, match="token rejected"):
        await _validate(_validator(), _token(aud="some-other-bot"))


@pytest.mark.asyncio
async def test_wrong_issuer_is_rejected():
    with pytest.raises(BotFrameworkAuthError, match="token rejected"):
        await _validate(_validator(), _token(iss="https://attacker.example"))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["exp", "iss", "aud"])
async def test_required_claims_must_be_present(missing):
    with pytest.raises(BotFrameworkAuthError):
        await _validate(_validator(), _token(**{missing: None}))


@pytest.mark.asyncio
async def test_expired_beyond_clock_skew_is_rejected():
    with pytest.raises(BotFrameworkAuthError, match="token rejected"):
        await _validate(_validator(), _token(exp=int(time.time()) - 600))


@pytest.mark.asyncio
async def test_expired_within_clock_skew_is_accepted():
    await _validate(_validator(), _token(exp=int(time.time()) - 60))


@pytest.mark.asyncio
async def test_service_url_claim_must_match_the_activity():
    with pytest.raises(BotFrameworkAuthError, match="serviceurl"):
        await _validate(_validator(), _token(), service_url="https://attacker.example/")


@pytest.mark.asyncio
async def test_service_url_claim_is_required():
    with pytest.raises(BotFrameworkAuthError, match="serviceurl"):
        await _validate(_validator(), _token(serviceurl=None))


@pytest.mark.asyncio
async def test_key_must_endorse_the_activity_channel():
    with pytest.raises(BotFrameworkAuthError, match="endorse"):
        await _validate(_validator(), _token(), channel_id="skype")
    with pytest.raises(BotFrameworkAuthError, match="endorse"):
        await _validate(_validator(), _token(), channel_id="")


@pytest.mark.asyncio
async def test_signature_from_a_different_key_is_rejected():
    # Same kid as the published key, signed by a key the attacker controls.
    with pytest.raises(BotFrameworkAuthError, match="token rejected"):
        await _validate(_validator(), _token(private_key=OTHER_KEY))


@pytest.mark.asyncio
async def test_unsigned_alg_none_token_is_rejected():
    token = jwt.encode(
        {"iss": BOT_FRAMEWORK_ISSUER, "aud": APP_ID, "exp": int(time.time()) + 60, "serviceurl": SERVICE_URL},
        key=None,
        algorithm="none",
        headers={"kid": "k1"},
    )
    with pytest.raises(BotFrameworkAuthError, match="algorithm"):
        await _validate(_validator(), token)


@pytest.mark.asyncio
async def test_hs256_token_is_rejected_before_any_key_lookup():
    server = FakeKeyServer()
    token = jwt.encode(
        {"iss": BOT_FRAMEWORK_ISSUER, "aud": APP_ID, "exp": int(time.time()) + 60, "serviceurl": SERVICE_URL},
        key="shared-secret-that-is-long-enough-for-hs256",
        algorithm="HS256",
        headers={"kid": "k1"},
    )
    with pytest.raises(BotFrameworkAuthError, match="algorithm"):
        await _validate(_validator(server), token)
    assert server.calls == []


@pytest.mark.asyncio
async def test_unknown_key_id_is_rejected_and_refetches_are_rate_limited():
    server = FakeKeyServer()
    clock = FakeClock()
    validator = _validator(server, clock)
    await _validate(validator, _token())
    assert len(server.calls) == 2  # metadata + key set

    for _ in range(3):
        with pytest.raises(BotFrameworkAuthError, match="unknown signing key"):
            await _validate(validator, _token(kid="rotated"))
    assert len(server.calls) == 2  # inside the minimum refresh interval

    clock.now += MIN_REFRESH_INTERVAL_S
    server.keys.append(_jwk(OTHER_KEY, kid="rotated"))
    await _validate(validator, _token(private_key=OTHER_KEY, kid="rotated"))
    assert len(server.calls) == 4


@pytest.mark.asyncio
async def test_keys_are_cached_and_refreshed_after_the_ttl():
    server = FakeKeyServer()
    clock = FakeClock()
    validator = _validator(server, clock)
    await _validate(validator, _token())
    await _validate(validator, _token())
    assert len(server.calls) == 2

    clock.now += KEY_CACHE_TTL_S + 1
    await _validate(validator, _token())
    assert len(server.calls) == 4


@pytest.mark.asyncio
async def test_fetch_failure_keeps_cached_keys():
    server = FakeKeyServer()
    clock = FakeClock()
    validator = _validator(server, clock)
    await _validate(validator, _token())

    server.fail = True
    clock.now += KEY_CACHE_TTL_S + 1
    await _validate(validator, _token())  # stale but still the published key


@pytest.mark.asyncio
async def test_fetch_failure_with_no_cached_keys_rejects():
    server = FakeKeyServer()
    server.fail = True
    with pytest.raises(BotFrameworkAuthError, match="unknown signing key"):
        await _validate(_validator(server), _token())


@pytest.mark.asyncio
async def test_non_https_jwks_uri_is_not_trusted():
    server = FakeKeyServer(jwks_uri="http://login.botframework.com/keys")
    with pytest.raises(BotFrameworkAuthError, match="unknown signing key"):
        await _validate(_validator(server), _token())
