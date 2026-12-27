"""The gateway refuses to listen on a reachable address without an API key."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from neuralcleave.config import NeuralCleaveConfig, load_config
from neuralcleave.gateway.bind_guard import (
    InsecureBindError,
    check_bind_security,
    is_loopback_address,
)


def _cfg(bind: str, api_key: str = "", allow: bool = False) -> NeuralCleaveConfig:
    cfg = NeuralCleaveConfig()
    cfg.gateway.bind = bind
    cfg.gateway.api_key = api_key
    cfg.gateway.allow_unauthenticated_remote = allow
    return cfg


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.8.9.10", "::1", "[::1]", "localhost", "LOCALHOST", " localhost "],
)
def test_loopback_addresses(host):
    assert is_loopback_address(host) is True


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "::", "[::]", "", "192.168.1.5", "10.0.0.1", "example.com", "localhost.evil.example"],
)
def test_reachable_addresses(host):
    assert is_loopback_address(host) is False


def test_loopback_without_key_is_allowed():
    check_bind_security(_cfg("127.0.0.1"))


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "192.168.1.5", "gateway.example"])
def test_reachable_bind_without_key_is_refused(bind):
    with pytest.raises(InsecureBindError) as exc_info:
        check_bind_security(_cfg(bind))
    message = str(exc_info.value)
    assert bind in message
    assert "NEURALCLEAVE_API_KEY" in message
    assert "--insecure-no-auth" in message


def test_reachable_bind_with_key_is_allowed():
    check_bind_security(_cfg("0.0.0.0", api_key="k" * 32))


def test_explicit_opt_out_is_allowed_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="neuralcleave.gateway.bind_guard"):
        check_bind_security(_cfg("0.0.0.0", allow=True))
    assert "NO API key" in caplog.text


# ---------------------------------------------------------------------------
# Config: [gateway] allow_unauthenticated_remote and its environment variable
# ---------------------------------------------------------------------------


@pytest.fixture
def no_allow_env(monkeypatch):
    monkeypatch.delenv("NEURALCLEAVE_ALLOW_UNAUTHENTICATED_REMOTE", raising=False)
    return monkeypatch


def test_opt_out_defaults_off(tmp_path, no_allow_env):
    assert load_config(tmp_path / "missing.toml").gateway.allow_unauthenticated_remote is False


def test_opt_out_reads_toml_boolean(tmp_path, no_allow_env):
    path = tmp_path / "config.toml"
    path.write_text("[gateway]\nallow_unauthenticated_remote = true\n", encoding="utf-8")
    assert load_config(path).gateway.allow_unauthenticated_remote is True


def test_opt_out_ignores_quoted_string(tmp_path, no_allow_env):
    path = tmp_path / "config.toml"
    path.write_text('[gateway]\nallow_unauthenticated_remote = "false"\n', encoding="utf-8")
    assert load_config(path).gateway.allow_unauthenticated_remote is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_opt_out_environment_truthy(tmp_path, no_allow_env, value):
    no_allow_env.setenv("NEURALCLEAVE_ALLOW_UNAUTHENTICATED_REMOTE", value)
    assert load_config(tmp_path / "missing.toml").gateway.allow_unauthenticated_remote is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "maybe"])
def test_opt_out_environment_falsy(tmp_path, no_allow_env, value):
    no_allow_env.setenv("NEURALCLEAVE_ALLOW_UNAUTHENTICATED_REMOTE", value)
    assert load_config(tmp_path / "missing.toml").gateway.allow_unauthenticated_remote is False


# ---------------------------------------------------------------------------
# gateway.main.run() enforces the guard before anything listens
# ---------------------------------------------------------------------------


def test_run_exits_before_listening_on_unsafe_bind():
    from neuralcleave.gateway import main

    with patch("uvicorn.run") as uvicorn_run, patch.object(main, "create_app") as create_app:
        with pytest.raises(SystemExit) as exc_info:
            main.run(_cfg("0.0.0.0"))
    assert "NEURALCLEAVE_API_KEY" in str(exc_info.value)
    create_app.assert_not_called()
    uvicorn_run.assert_not_called()


def test_run_starts_when_key_is_set():
    from neuralcleave.gateway import main

    cfg = _cfg("0.0.0.0", api_key="k" * 32)
    with patch("uvicorn.run") as uvicorn_run, patch.object(main, "create_app") as create_app:
        main.run(cfg)
    create_app.assert_called_once_with(cfg)
    assert uvicorn_run.call_args.kwargs["host"] == "0.0.0.0"
