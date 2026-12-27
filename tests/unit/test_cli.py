"""Unit tests for NeuralCleave.cli — status, channels add/remove, memory clear, config edit."""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

import neuralcleave.cli as cli_module
from neuralcleave.cli import (
    _channel_detail,
    _channel_status,
    _gateway_url,
    _is_process_running,
    _pidfile_path,
    _read_pidfile,
    _set_channel_enabled,
    _try_gateway_json,
    cli,
)
from neuralcleave.config import ChannelConfig, NeuralCleaveConfig

# ---------------------------------------------------------------------------
# _channel_status / _channel_detail
# ---------------------------------------------------------------------------


def test_channel_status_not_configured_when_missing():
    assert _channel_status({}, "telegram") == "not configured"


def test_channel_status_none_dict():
    assert _channel_status(None, "telegram") == "not configured"


def test_channel_status_enabled():
    cfg = {"telegram": ChannelConfig(enabled=True)}
    assert _channel_status(cfg, "telegram") == "enabled"


def test_channel_status_disabled():
    cfg = {"telegram": ChannelConfig(enabled=False)}
    assert _channel_status(cfg, "telegram") == "disabled"


def test_channel_detail_fallback_when_missing():
    assert _channel_detail({}, "telegram", "fallback text") == "fallback text"


def test_channel_detail_redacts_secrets():
    cfg = {"telegram": ChannelConfig(enabled=True, extra={"bot_token": "secret123"})}
    detail = _channel_detail(cfg, "telegram", "fallback")
    assert "secret123" not in detail
    assert "bot_token=***" in detail


def test_channel_detail_shows_plain_values():
    cfg = {"telegram": ChannelConfig(enabled=True, extra={"chat_id": "12345"})}
    detail = _channel_detail(cfg, "telegram", "fallback")
    assert "chat_id=12345" in detail


# ---------------------------------------------------------------------------
# _set_channel_enabled
# ---------------------------------------------------------------------------


def test_set_channel_enabled_raises_if_no_config(tmp_path: Path):
    missing = tmp_path / "nope.toml"
    with pytest.raises(Exception):
        _set_channel_enabled(missing, "telegram", enabled=True)


def test_set_channel_enabled_appends_new_section(tmp_path: Path):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")

    _set_channel_enabled(config_file, "telegram", enabled=True)

    text = config_file.read_text(encoding="utf-8")
    assert "[channels.telegram]" in text
    assert "enabled = true" in text


def test_set_channel_enabled_updates_existing_section(tmp_path: Path):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[channels.telegram]\nenabled = false\nbot_token = "tok"\n',
        encoding="utf-8",
    )

    _set_channel_enabled(config_file, "telegram", enabled=True)

    text = config_file.read_text(encoding="utf-8")
    assert "enabled = true" in text
    assert "enabled = false" not in text
    assert 'bot_token = "tok"' in text  # other keys preserved


def test_set_channel_enabled_toggle_roundtrip(tmp_path: Path):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")

    _set_channel_enabled(config_file, "slack", enabled=True)
    assert "enabled = true" in config_file.read_text(encoding="utf-8")

    _set_channel_enabled(config_file, "slack", enabled=False)
    assert "enabled = false" in config_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI integration — status / channels add/remove / memory clear
# ---------------------------------------------------------------------------


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


def test_status_command_runs(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "TestBot"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "status"])

    assert result.exit_code == 0
    assert "TestBot" in result.output
    assert "Long-term memory rows" in result.output


def test_status_no_memory_db_shows_zero(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "TestBot"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "status"])

    assert result.exit_code == 0
    assert "0" in result.output


def test_channels_add_command(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "channels", "add", "discord"])

    assert result.exit_code == 0
    assert "Enabled" in result.output
    assert "enabled = true" in config_file.read_text(encoding="utf-8")


def test_channels_remove_command(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "[channels.discord]\nenabled = true\n", encoding="utf-8"
    )

    result = runner.invoke(cli, ["-c", str(config_file), "channels", "remove", "discord"])

    assert result.exit_code == 0
    assert "Disabled" in result.output
    assert "enabled = false" in config_file.read_text(encoding="utf-8")


def test_channels_add_missing_config_errors(tmp_path: Path, runner: CliRunner):
    missing = tmp_path / "nope.toml"

    result = runner.invoke(cli, ["-c", str(missing), "channels", "add", "discord"])

    assert result.exit_code != 0


def test_memory_clear_aborts_without_yes(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "clear"], input="n\n")

    assert result.exit_code == 0
    assert "Aborted" in result.output


def test_memory_clear_with_yes_flag(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(
        f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8"
    )

    from neuralcleave.memory.long_term import LongTermMemory

    async def _seed() -> None:
        lt = LongTermMemory(db_path=str(db_path))
        await lt.init_schema()
        await lt.store("s1", "remember this", 0.9)

    asyncio.run(_seed())

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "clear", "--yes"])

    assert result.exit_code == 0
    assert "Cleared 1 memory entry" in result.output


# ---------------------------------------------------------------------------
# memory edit
# ---------------------------------------------------------------------------


def _seed_single_entry(db_path: Path, content: str = "original text", importance: float = 0.5) -> None:
    from neuralcleave.memory.long_term import LongTermMemory

    async def _seed() -> None:
        lt = LongTermMemory(db_path=str(db_path))
        await lt.init_schema()
        await lt.store("s1", content, importance)

    asyncio.run(_seed())


def test_memory_edit_no_flags_errors(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_single_entry(db_path)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "edit", "1"])

    assert result.exit_code != 0
    assert "Provide --content and/or --importance" in result.output


def test_memory_edit_content(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_single_entry(db_path)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "edit", "1", "--content", "new text"])

    assert result.exit_code == 0
    assert "Updated memory entry 1" in result.output

    from neuralcleave.memory.long_term import LongTermMemory

    async def _check() -> None:
        lt = LongTermMemory(db_path=str(db_path))
        rows = await lt.get_by_session("s1")
        assert rows[0]["content"] == "new text"

    asyncio.run(_check())


def test_memory_edit_importance(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_single_entry(db_path, importance=0.2)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "edit", "1", "--importance", "0.95"])

    assert result.exit_code == 0

    from neuralcleave.memory.long_term import LongTermMemory

    async def _check() -> None:
        lt = LongTermMemory(db_path=str(db_path))
        rows = await lt.get_by_session("s1")
        assert rows[0]["importance_score"] == pytest.approx(0.95)

    asyncio.run(_check())


def test_memory_edit_missing_id_reports_not_found(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_single_entry(db_path)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "edit", "99999", "--content", "x"])

    assert result.exit_code == 0
    assert "No memory entry found" in result.output


# ---------------------------------------------------------------------------
# memory search — --tag filter and cross-session search
# ---------------------------------------------------------------------------


def _seed_memory(db_path: Path) -> None:
    from neuralcleave.memory.long_term import LongTermMemory

    async def _seed() -> None:
        lt = LongTermMemory(db_path=str(db_path))
        await lt.init_schema()
        await lt.store("session-A", "deploying with #docker today", 0.6)
        await lt.store("session-B", "shared keyword alpha", 0.5)

    asyncio.run(_seed())


def test_memory_search_by_tag(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_memory(db_path)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "search", "", "--tag", "docker"])

    assert result.exit_code == 0
    assert "docker" in result.output
    assert "session-A" in result.output


def test_memory_search_without_session_searches_all(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_memory(db_path)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "search", "keyword alpha"])

    assert result.exit_code == 0
    assert "session-B" in result.output


# ---------------------------------------------------------------------------
# memory archive
# ---------------------------------------------------------------------------


def _patch_router_generate(monkeypatch: pytest.MonkeyPatch, summary: str = "Archived summary text.") -> None:
    from neuralcleave.models.router import ModelRouter

    class _FakeResult:
        def __init__(self, text: str) -> None:
            self.text = text

    async def _fake_generate(self, prompt, **kwargs):  # noqa: ANN001
        return _FakeResult(summary)

    monkeypatch.setattr(ModelRouter, "generate", _fake_generate)


def test_memory_archive_no_stale_sessions(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    _patch_router_generate(monkeypatch)
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "archive"])

    assert result.exit_code == 0
    assert "No sessions inactive" in result.output


def test_memory_archive_missing_session_reports_nothing(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    _patch_router_generate(monkeypatch)
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "archive", "--session", "ghost"])

    assert result.exit_code == 0
    assert "Nothing to archive" in result.output


def test_memory_archive_specific_session(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    _patch_router_generate(monkeypatch, summary="Condensed summary text.")
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_memory(db_path)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "archive", "--session", "session-A"])

    assert result.exit_code == 0
    assert "Archived session" in result.output

    from neuralcleave.memory.long_term import LongTermMemory

    async def _check() -> None:
        lt = LongTermMemory(db_path=str(db_path))
        rows = await lt.get_by_session("session-A")
        assert len(rows) == 1
        assert rows[0]["memory_type"] == "archive_summary"

    asyncio.run(_check())


# ---------------------------------------------------------------------------
# _pidfile_path / _read_pidfile / _is_process_running
# ---------------------------------------------------------------------------


def test_pidfile_path_uses_config_dir(tmp_path: Path):
    config_file = tmp_path / "sub" / "config.toml"
    assert _pidfile_path(str(config_file)) == config_file.parent / "neuralcleave.pid"


def test_pidfile_path_defaults_when_no_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli_module, "DEFAULT_CONFIG_PATH", tmp_path / "config.toml")
    assert _pidfile_path(None) == tmp_path / "neuralcleave.pid"


def test_read_pidfile_missing_returns_none(tmp_path: Path):
    assert _read_pidfile(tmp_path / "nope.pid") is None


def test_read_pidfile_corrupt_returns_none(tmp_path: Path):
    pidfile = tmp_path / "neuralcleave.pid"
    pidfile.write_text("not-a-number", encoding="utf-8")
    assert _read_pidfile(pidfile) is None


def test_read_pidfile_valid(tmp_path: Path):
    pidfile = tmp_path / "neuralcleave.pid"
    pidfile.write_text("12345", encoding="utf-8")
    assert _read_pidfile(pidfile) == 12345


def test_is_process_running_current_process_true():
    assert _is_process_running(os.getpid()) is True


def test_is_process_running_bogus_pid_false():
    assert _is_process_running(999_999_999) is False


# ---------------------------------------------------------------------------
# CLI integration — start --background / stop
# ---------------------------------------------------------------------------


def test_start_background_spawns_and_writes_pidfile(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")
    monkeypatch.setattr(cli_module, "_spawn_background", lambda cmd: 4242)
    monkeypatch.setattr(cli_module, "_check_port_in_use", lambda host, port, timeout=0.3: False)

    result = runner.invoke(cli, ["-c", str(config_file), "start", "--background"])

    assert result.exit_code == 0
    assert "4242" in result.output
    pidfile = tmp_path / "neuralcleave.pid"
    assert pidfile.read_text(encoding="utf-8").strip() == "4242"


def test_start_background_already_running_is_noop(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")
    (tmp_path / "neuralcleave.pid").write_text(str(os.getpid()), encoding="utf-8")

    spawn_calls = []
    monkeypatch.setattr(cli_module, "_spawn_background", lambda cmd: spawn_calls.append(cmd) or 0)
    monkeypatch.setattr(cli_module, "_check_port_in_use", lambda host, port, timeout=0.3: False)

    result = runner.invoke(cli, ["-c", str(config_file), "start", "--background"])

    assert result.exit_code == 0
    assert "already running" in result.output
    assert spawn_calls == []


def test_start_background_forwards_bind_and_port(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    # A non-loopback bind needs an API key (gateway/bind_guard.py).
    config_file.write_text('[agent]\nname = "Bot"\n[gateway]\napi_key = "test-key"\n', encoding="utf-8")
    spawn_calls = []
    monkeypatch.setattr(cli_module, "_spawn_background", lambda cmd: spawn_calls.append(cmd) or 1)

    result = runner.invoke(
        cli, ["-c", str(config_file), "start", "--background", "--bind", "0.0.0.0", "--port", "9999"]
    )

    assert result.exit_code == 0
    assert spawn_calls
    cmd = spawn_calls[0]
    assert "--bind" in cmd
    assert cmd[cmd.index("--bind") + 1] == "0.0.0.0"
    assert "--port" in cmd
    assert cmd[cmd.index("--port") + 1] == "9999"


def test_start_foreground_applies_bind_and_port_override(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[gateway]\nbind = "127.0.0.1"\nport = 7432\napi_key = "test-key"\n', encoding="utf-8"
    )

    seen_cfg = {}

    def fake_run(cfg):
        seen_cfg["bind"] = cfg.gateway.bind
        seen_cfg["port"] = cfg.gateway.port

    monkeypatch.setattr("neuralcleave.gateway.main.run", fake_run)

    result = runner.invoke(cli, ["-c", str(config_file), "start", "--bind", "0.0.0.0", "--port", "9999"])

    assert result.exit_code == 0
    assert seen_cfg == {"bind": "0.0.0.0", "port": 9999}


@pytest.fixture
def no_gateway_key_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.delenv("NEURALCLEAVE_API_KEY", raising=False)
    monkeypatch.delenv("NEURALCLEAVE_ALLOW_UNAUTHENTICATED_REMOTE", raising=False)
    monkeypatch.delenv("NEURALCLEAVE_BIND", raising=False)
    return monkeypatch


@pytest.mark.parametrize("background", [False, True])
def test_start_refuses_unauthenticated_non_loopback_bind(
    tmp_path: Path, runner: CliRunner, no_gateway_key_env: pytest.MonkeyPatch, background: bool
):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")
    calls = []
    no_gateway_key_env.setattr("neuralcleave.gateway.main.run", lambda cfg: calls.append("run"))
    no_gateway_key_env.setattr(cli_module, "_spawn_background", lambda cmd: calls.append("spawn") or 1)
    no_gateway_key_env.setattr(cli_module, "_check_port_in_use", lambda host, port, timeout=0.3: False)

    args = ["-c", str(config_file), "start", "--bind", "0.0.0.0"] + (["--background"] if background else [])
    result = runner.invoke(cli, args)

    assert result.exit_code == 1
    assert "Refusing to listen on 0.0.0.0" in result.output
    assert "[gateway]" in result.output  # printed literally, not eaten as Rich markup
    assert calls == []
    assert not (tmp_path / "neuralcleave.pid").exists()


def test_start_insecure_no_auth_runs_and_forwards_the_flag(
    tmp_path: Path, runner: CliRunner, no_gateway_key_env: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")
    seen = {}
    no_gateway_key_env.setattr(
        "neuralcleave.gateway.main.run",
        lambda cfg: seen.update(allow=cfg.gateway.allow_unauthenticated_remote),
    )
    spawn_calls = []
    no_gateway_key_env.setattr(cli_module, "_spawn_background", lambda cmd: spawn_calls.append(cmd) or 5)
    no_gateway_key_env.setattr(cli_module, "_check_port_in_use", lambda host, port, timeout=0.3: False)

    foreground = runner.invoke(cli, ["-c", str(config_file), "start", "--bind", "0.0.0.0", "--insecure-no-auth"])
    background = runner.invoke(
        cli, ["-c", str(config_file), "start", "--background", "--bind", "0.0.0.0", "--insecure-no-auth"]
    )

    assert foreground.exit_code == 0
    assert seen == {"allow": True}
    assert background.exit_code == 0
    assert "--insecure-no-auth" in spawn_calls[0]


def test_tray_refuses_unauthenticated_non_loopback_bind(
    tmp_path: Path, runner: CliRunner, no_gateway_key_env: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[ui]\nweb_port = 3000\n", encoding="utf-8")
    spawn_calls = []
    opened = []
    no_gateway_key_env.setattr(cli_module, "_spawn_background", lambda cmd: spawn_calls.append(cmd) or 1)
    no_gateway_key_env.setattr("webbrowser.open", lambda url: opened.append(url))

    result = runner.invoke(cli, ["-c", str(config_file), "tray", "--bind", "0.0.0.0"])

    assert result.exit_code == 1
    assert "Refusing to listen" in result.output
    assert spawn_calls == []
    assert opened == []


def test_stop_no_pidfile_reports_not_tracked(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "stop"])

    assert result.exit_code == 0
    assert "is tracked" in result.output


def test_stop_stale_pidfile_cleans_up(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")
    (tmp_path / "neuralcleave.pid").write_text("999999999", encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "stop"])

    assert result.exit_code == 0
    assert "not running" in result.output
    assert not (tmp_path / "neuralcleave.pid").exists()


def test_stop_corrupt_pidfile_removed(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")
    (tmp_path / "neuralcleave.pid").write_text("garbage", encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "stop"])

    assert result.exit_code == 0
    assert "Corrupt" in result.output
    assert not (tmp_path / "neuralcleave.pid").exists()


def test_stop_running_process_terminates_and_clears_pidfile(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Bot"\n', encoding="utf-8")
    (tmp_path / "neuralcleave.pid").write_text(str(os.getpid()), encoding="utf-8")

    terminated = []
    monkeypatch.setattr(cli_module, "_terminate_process", lambda pid: terminated.append(pid))

    result = runner.invoke(cli, ["-c", str(config_file), "stop"])

    assert result.exit_code == 0
    assert "Stopped" in result.output
    assert terminated == [os.getpid()]
    assert not (tmp_path / "neuralcleave.pid").exists()


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def _patch_latest_version(monkeypatch: pytest.MonkeyPatch, version: str | None) -> None:
    import neuralcleave.update_checker as update_checker_module

    async def _fake_get_latest_version(package, timeout=5.0):  # noqa: ANN001
        return version

    monkeypatch.setattr(update_checker_module, "get_latest_version", _fake_get_latest_version)


def test_update_check_failure_reports_friendly_message(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    _patch_latest_version(monkeypatch, None)

    result = runner.invoke(cli, ["update"])

    assert result.exit_code == 0
    assert "Could not check for updates" in result.output


def test_update_already_up_to_date(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    from neuralcleave import __version__

    _patch_latest_version(monkeypatch, __version__)

    result = runner.invoke(cli, ["update"])

    assert result.exit_code == 0
    assert "up to date" in result.output


def test_update_check_flag_does_not_install(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    _patch_latest_version(monkeypatch, "99.0.0")
    install_calls = []
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **k: install_calls.append((a, k)) or MagicMock(returncode=0, stderr=""),
    )

    result = runner.invoke(cli, ["update", "--check"])

    assert result.exit_code == 0
    assert "Update available" in result.output
    assert install_calls == []


def test_update_installs_when_newer_available(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    _patch_latest_version(monkeypatch, "99.0.0")
    fake_result = MagicMock(returncode=0, stderr="")
    install_calls = []

    def _fake_run(*args, **kwargs):
        install_calls.append((args, kwargs))
        return fake_result

    monkeypatch.setattr("subprocess.run", _fake_run)

    result = runner.invoke(cli, ["update"])

    assert result.exit_code == 0
    assert "Updated to v99.0.0" in result.output
    assert len(install_calls) == 1


def test_update_reports_failure_when_pip_fails(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    _patch_latest_version(monkeypatch, "99.0.0")
    fake_result = MagicMock(returncode=1, stderr="permission denied")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: fake_result)

    result = runner.invoke(cli, ["update"])

    assert result.exit_code == 0
    assert "Update failed" in result.output
    assert "permission denied" in result.output


# ---------------------------------------------------------------------------
# voice clone
# ---------------------------------------------------------------------------


def _patch_clone_voice(monkeypatch: pytest.MonkeyPatch, voice_id: str = "cloned-id-123"):
    from neuralcleave.voice.tts import TTSEngine

    calls = []

    async def _fake_clone_voice(self, name, audio_samples, *, description=None):
        calls.append((name, audio_samples, description))
        return voice_id

    monkeypatch.setattr(TTSEngine, "clone_voice", _fake_clone_voice)
    return calls


def test_voice_clone_success(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    calls = _patch_clone_voice(monkeypatch, voice_id="abc123")
    config_file = tmp_path / "config.toml"
    config_file.write_text('[voice]\nelevenlabs_api_key = "sk-test"\n', encoding="utf-8")
    sample_file = tmp_path / "sample.mp3"
    sample_file.write_bytes(b"fake-audio-bytes")

    result = runner.invoke(cli, ["-c", str(config_file), "voice", "clone", "MyVoice", str(sample_file)])

    assert result.exit_code == 0
    assert "abc123" in result.output
    assert len(calls) == 1
    name, samples, description = calls[0]
    assert name == "MyVoice"
    assert samples == [b"fake-audio-bytes"]
    assert description is None


def test_voice_clone_multiple_files(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    calls = _patch_clone_voice(monkeypatch)
    config_file = tmp_path / "config.toml"
    config_file.write_text('[voice]\nelevenlabs_api_key = "sk-test"\n', encoding="utf-8")
    sample1 = tmp_path / "s1.mp3"
    sample2 = tmp_path / "s2.mp3"
    sample1.write_bytes(b"audio-one")
    sample2.write_bytes(b"audio-two")

    result = runner.invoke(
        cli, ["-c", str(config_file), "voice", "clone", "MyVoice", str(sample1), str(sample2)]
    )

    assert result.exit_code == 0
    _, samples, _ = calls[0]
    assert samples == [b"audio-one", b"audio-two"]


def test_voice_clone_with_description(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    calls = _patch_clone_voice(monkeypatch)
    config_file = tmp_path / "config.toml"
    config_file.write_text('[voice]\nelevenlabs_api_key = "sk-test"\n', encoding="utf-8")
    sample_file = tmp_path / "sample.mp3"
    sample_file.write_bytes(b"audio")

    result = runner.invoke(
        cli,
        ["-c", str(config_file), "voice", "clone", "MyVoice", str(sample_file), "-d", "a test voice"],
    )

    assert result.exit_code == 0
    _, _, description = calls[0]
    assert description == "a test voice"


def test_voice_clone_missing_file_errors(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    _patch_clone_voice(monkeypatch)
    config_file = tmp_path / "config.toml"
    config_file.write_text('[voice]\nelevenlabs_api_key = "sk-test"\n', encoding="utf-8")
    missing_file = tmp_path / "does_not_exist.mp3"

    result = runner.invoke(cli, ["-c", str(config_file), "voice", "clone", "MyVoice", str(missing_file)])

    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def test_init_command_delegates_to_run_wizard(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    calls = []
    monkeypatch.setattr(
        "neuralcleave.init_wizard.run_wizard",
        lambda config_dir=None, force=False, non_interactive=False: calls.append((config_dir, force)),
    )

    result = runner.invoke(cli, ["init", "--dir", str(tmp_path), "--force"])

    assert result.exit_code == 0
    assert calls == [(tmp_path, True)]


# ---------------------------------------------------------------------------
# chat
# ---------------------------------------------------------------------------


def test_chat_exits_cleanly_on_eof(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    config_file_holder = {}

    def fake_prompt(*a, **k):
        raise EOFError()

    monkeypatch.setattr("click.prompt", fake_prompt)
    result = runner.invoke(cli, ["chat"])
    _ = config_file_holder

    assert result.exit_code == 0
    assert "Goodbye" in result.output


def test_chat_exits_on_exit_keyword(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    prompts = iter(["exit"])
    monkeypatch.setattr("click.prompt", lambda *a, **k: next(prompts))

    result = runner.invoke(cli, ["chat"])

    assert result.exit_code == 0
    assert "Goodbye" in result.output


# ---------------------------------------------------------------------------
# config show
# ---------------------------------------------------------------------------


def test_config_show_prints_resolved_config(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "ShowMe"\n', encoding="utf-8")

    result = runner.invoke(cli, ["-c", str(config_file), "config", "show"])

    assert result.exit_code == 0
    assert "ShowMe" in result.output


def test_config_show_includes_security_section(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[security]\nrequire_shell_approval = true\nsecurity_mode = "full"\n', encoding="utf-8"
    )

    result = runner.invoke(cli, ["-c", str(config_file), "config", "show"])

    assert result.exit_code == 0
    assert "require_shell_approval" in result.output
    assert "full" in result.output


def _fake_urlopen_success(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode()
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class TestGatewayUrl:
    def test_uses_configured_bind_and_port(self):
        cfg = NeuralCleaveConfig()
        cfg.gateway.bind = "192.168.1.5"
        cfg.gateway.port = 9999
        assert _gateway_url(cfg, "/api/v1/x") == "http://192.168.1.5:9999/api/v1/x"

    def test_zero_bind_becomes_localhost(self):
        """0.0.0.0 means "listen on every interface" - not itself a
        connectable address for a local client."""
        cfg = NeuralCleaveConfig()
        cfg.gateway.bind = "0.0.0.0"
        cfg.gateway.port = 7432
        assert _gateway_url(cfg, "/health") == "http://127.0.0.1:7432/health"


class TestTryGatewayJson:
    def test_returns_parsed_json_on_success(self):
        cfg = NeuralCleaveConfig()
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success({"ok": True})):
            result = _try_gateway_json(cfg, "GET", "/api/v1/approvals/pending")
        assert result == {"ok": True}

    def test_returns_none_when_no_gateway_is_reachable(self):
        """The 'not running' case - callers fall back to local behavior."""
        cfg = NeuralCleaveConfig()
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = _try_gateway_json(cfg, "GET", "/api/v1/approvals/pending")
        assert result is None

    def test_raises_click_exception_on_a_real_http_error(self):
        """A gateway that IS running but returns an error (e.g. unknown
        approval id) must surface that error, not be treated as absent."""
        cfg = NeuralCleaveConfig()
        error_body = MagicMock()
        error_body.read.return_value = json.dumps({"detail": "not found"}).encode()
        http_error = urllib.error.HTTPError("url", 404, "Not Found", {}, error_body)
        with patch("urllib.request.urlopen", side_effect=http_error):
            with pytest.raises(cli_module.click.ClickException, match="not found"):
                _try_gateway_json(cfg, "POST", "/api/v1/approvals/x/approve")

    def test_sends_the_api_key_header_when_configured(self):
        cfg = NeuralCleaveConfig()
        cfg.gateway.api_key = "secret-key"
        captured = {}

        def _capture(req, timeout=None):
            captured["headers"] = dict(req.headers)
            return _fake_urlopen_success({"ok": True})

        with patch("urllib.request.urlopen", side_effect=_capture):
            _try_gateway_json(cfg, "GET", "/api/v1/approvals/pending")

        assert any(
            k.lower() == "x-api-key" and v == "secret-key" for k, v in captured["headers"].items()
        )


class TestApprovalsPendingCommand:
    def test_uses_the_gateway_queue_when_reachable(self, runner: CliRunner):
        payload = {"pending": [{"id": "abc12345", "command": "ls -la", "session_id": "s1"}]}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["approvals", "pending"])
        assert result.exit_code == 0
        assert "abc12345"[:8] in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_the_local_queue_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["approvals", "pending"])
        assert result.exit_code == 0
        assert "No gateway reachable" in result.output


class TestApprovalsApproveCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {"approved": True, "id": "abc", "always_allowed": False}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["approvals", "approve", "abc"])
        assert result.exit_code == 0
        assert "Approved." in result.output
        assert "No gateway reachable" not in result.output

    def test_reports_always_allowed_from_the_gateway_response(self, runner: CliRunner):
        payload = {"approved": True, "id": "abc", "always_allowed": True}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["approvals", "approve", "abc", "--always"])
        assert "added to allowlist" in result.output

    def test_falls_back_to_the_local_queue_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["approvals", "approve", "nonexistent"])
        assert "No gateway reachable" in result.output
        assert result.exit_code != 0  # not found in the (empty) local queue either


class TestApprovalsDenyCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {"denied": True, "id": "abc"}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["approvals", "deny", "abc"])
        assert result.exit_code == 0
        assert "Denied." in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_the_local_queue_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["approvals", "deny", "nonexistent"])
        assert "No gateway reachable" in result.output
        assert result.exit_code != 0


def _fake_urlopen_empty() -> MagicMock:
    """Simulates a 204 No Content response (empty body)."""
    resp = MagicMock()
    resp.read.return_value = b""
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class TestTryGatewayJsonEmptyBody:
    def test_empty_body_returns_empty_dict_not_none(self):
        """A 204 (e.g. DELETE /api/v1/hub/packages/{name}) must be
        distinguishable from "no gateway reachable" (None)."""
        cfg = NeuralCleaveConfig()
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_empty()):
            result = _try_gateway_json(cfg, "DELETE", "/api/v1/hub/packages/x")
        assert result == {}
        assert result is not None


class TestHubInstallCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {"name": "my-skill", "version": "1.0.0"}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["hub", "install", "https://example.com/skill.py"])
        assert result.exit_code == 0
        assert "Installed" in result.output
        assert "my-skill" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_hub_state_when_no_gateway_is_reachable(
        self, runner: CliRunner, tmp_path
    ):
        with (
            patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")),
            patch("neuralcleave.skills.writer._DEFAULT_SKILLS_DIR", tmp_path / "skills"),
            patch("neuralcleave.hub.registry._DEFAULT_REGISTRY_FILE", tmp_path / "reg.json"),
        ):
            result = runner.invoke(
                cli, ["hub", "install", "data:text/plain,def hello(): return 'hi'", "--name", "local-skill"]
            )
        assert "No gateway reachable" in result.output
        assert result.exit_code == 0
        assert "Installed" in result.output
        assert (tmp_path / "skills" / "local_skill" / "skill.py").exists()


class TestHubRemoveCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_empty()):
            result = runner.invoke(cli, ["hub", "remove", "my-skill", "--yes"])
        assert result.exit_code == 0
        assert "Uninstalled" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_hub_state_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["hub", "remove", "nonexistent", "--yes"])
        assert "No gateway reachable" in result.output
        assert result.exit_code != 0  # not found in the (empty) local registry either


class TestOrchestrateListCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {"nodes": [{
            "name": "node-a", "priority": 1, "enabled": True, "model_override": None,
            "task_types": [], "description": "",
        }]}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["orchestrate", "list"])
        assert result.exit_code == 0
        assert "node-a" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_orchestrator_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["orchestrate", "list"])
        assert result.exit_code == 0
        assert "No gateway reachable" in result.output
        assert "No nodes registered" in result.output


class TestOrchestrateAddCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {"registered": True, "node": {"name": "node-a"}}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["orchestrate", "add", "--name", "node-a"])
        assert result.exit_code == 0
        assert "Registered node" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_orchestrator_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["orchestrate", "add", "--name", "node-a"])
        assert result.exit_code == 0
        assert "No gateway reachable" in result.output
        assert "Registered node" in result.output


class TestOrchestrateRemoveCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_empty()):
            result = runner.invoke(cli, ["orchestrate", "remove", "node-a"])
        assert result.exit_code == 0
        assert "Removed node" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_orchestrator_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["orchestrate", "remove", "nonexistent"])
        assert "No gateway reachable" in result.output
        assert result.exit_code != 0  # not found in the (empty) local orchestrator either


class TestOrchestrateRouteCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {
            "node_name": "node-a", "metadata": {"model_override": None},
            "content": "the generated answer",
        }
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["orchestrate", "route", "--content", "hi"])
        assert result.exit_code == 0
        assert "node-a" in result.output
        assert "the generated answer" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_orchestrator_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["orchestrate", "route", "--content", "hi"])
        assert "No gateway reachable" in result.output
        assert result.exit_code != 0  # no nodes registered locally -> no eligible node


class TestUsageCommand:
    """Round 8 gap analysis 5.1a (2026-08-30): this command read
    usage_summary()'s module-level REGISTRY unconditionally - the CLI
    process's own, always-empty registry, never the running gateway's -
    so it could never print anything but "no generations recorded" no
    matter how much the gateway itself had processed. Fixed with the same
    _try_gateway_json proxy pattern as approvals/orchestrate status."""

    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {
            "models": {"claude-opus-4-8": {"input_tokens": 100.0, "output_tokens": 50.0, "cost_usd": 0.1642}},
            "total_cost_usd": 0.1642,
        }
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["usage"])
        assert result.exit_code == 0
        assert "claude-opus-4-8" in result.output
        assert "0.1642" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_registry_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["usage"])
        assert result.exit_code == 0
        assert "No gateway reachable" in result.output

    def test_reports_no_generations_when_gateway_has_none_recorded(self, runner: CliRunner):
        payload = {"models": {}, "total_cost_usd": 0.0}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["usage"])
        assert result.exit_code == 0
        assert "no llm generations recorded" in result.output.lower()


class TestOrchestrateStatusCommand:
    def test_uses_the_gateway_when_reachable(self, runner: CliRunner):
        payload = {"total_routed": 3, "node_count": 2, "has_fallback": True}
        with patch("urllib.request.urlopen", return_value=_fake_urlopen_success(payload)):
            result = runner.invoke(cli, ["orchestrate", "status"])
        assert result.exit_code == 0
        assert "3" in result.output
        assert "No gateway reachable" not in result.output

    def test_falls_back_to_local_orchestrator_when_no_gateway_is_reachable(self, runner: CliRunner):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            result = runner.invoke(cli, ["orchestrate", "status"])
        assert result.exit_code == 0
        assert "No gateway reachable" in result.output


def test_orchestrate_group_help_warns_route_is_not_wired_to_a_live_agent(runner: CliRunner):
    """Regression guard: route()/the matching REST route select a node and
    return a placeholder - they never run the task through a real
    CognitivePipeline (round 5 gap analysis, 2026-08-21 finding 5.2).
    Surfaced in --help so a user doesn't assume registering a node here
    makes it reachable from an actual conversation."""
    result = runner.invoke(cli, ["orchestrate", "--help"])
    assert result.exit_code == 0
    assert "placeholder" in result.output
    assert "CognitivePipeline" in result.output


def test_approvals_group_help_warns_about_cross_process_limitation(runner: CliRunner):
    """Regression guard: `pending`/`approve`/`deny` read/write this CLI
    process's own in-memory ApprovalQueue, not a separately running
    gateway's — undocumented before, now surfaced in --help so a user
    doesn't assume these reach a running `neuralcleave gateway start`."""
    result = runner.invoke(cli, ["approvals", "--help"])

    assert result.exit_code == 0
    assert "this CLI process" in result.output
    assert "channel-forwarded" in result.output


# ---------------------------------------------------------------------------
# config init
# ---------------------------------------------------------------------------


def test_config_init_writes_starter_config(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli_module.Path, "home", classmethod(lambda cls: tmp_path))

    result = runner.invoke(cli, ["config", "init"])

    assert result.exit_code == 0
    target = tmp_path / ".neuralcleave" / "config.toml"
    assert target.exists()
    assert "NeuralCleave" in target.read_text(encoding="utf-8")


def test_config_init_starter_config_includes_security_section(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    """Regression guard: the [security] section (require_shell_approval)
    added in the round 4 (2026-08-21 gap analysis) P0 fix must be
    discoverable from a fresh config, not only from the docs."""
    monkeypatch.setattr(cli_module.Path, "home", classmethod(lambda cls: tmp_path))

    runner.invoke(cli, ["config", "init"])

    target = tmp_path / ".neuralcleave" / "config.toml"
    content = target.read_text(encoding="utf-8")
    assert "[security]" in content
    assert "require_shell_approval" in content


def test_config_init_does_not_overwrite_existing(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli_module.Path, "home", classmethod(lambda cls: tmp_path))
    target = tmp_path / ".neuralcleave" / "config.toml"
    target.parent.mkdir(parents=True)
    target.write_text("existing content", encoding="utf-8")

    result = runner.invoke(cli, ["config", "init"])

    assert result.exit_code == 0
    assert "already exists" in result.output
    assert target.read_text(encoding="utf-8") == "existing content"


# ---------------------------------------------------------------------------
# channels list
# ---------------------------------------------------------------------------


def test_channels_list_shows_builtin_and_configured_channels(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[channels.telegram]\nenabled = true\nbot_token = "secret-tok"\n', encoding="utf-8"
    )

    result = runner.invoke(cli, ["-c", str(config_file), "channels", "list"])

    assert result.exit_code == 0
    assert "telegram" in result.output
    assert "enabled" in result.output
    assert "secret-tok" not in result.output  # redacted
    assert "bot_token=***" in result.output


# ---------------------------------------------------------------------------
# tools list
# ---------------------------------------------------------------------------


def test_tools_list_shows_registered_tools(runner: CliRunner):
    result = runner.invoke(cli, ["tools", "list"])

    assert result.exit_code == 0
    assert "web_search" in result.output
    assert "file_ops" in result.output


# ---------------------------------------------------------------------------
# memory prune
# ---------------------------------------------------------------------------


def test_memory_prune_reports_results(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_single_entry(db_path, importance=0.05)

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "prune", "--threshold", "0.2"])

    assert result.exit_code == 0
    assert "Memory Prune Results" in result.output


# ---------------------------------------------------------------------------
# memory search — no results
# ---------------------------------------------------------------------------


def test_memory_search_no_results(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_single_entry(db_path, content="something else entirely")

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "search", "nomatch_xyz"])

    assert result.exit_code == 0
    assert "No results for" in result.output


# ---------------------------------------------------------------------------
# version
# ---------------------------------------------------------------------------


def test_version_command_prints_version(runner: CliRunner):
    from neuralcleave import __version__

    result = runner.invoke(cli, ["version"])

    assert result.exit_code == 0
    assert __version__ in result.output


# ---------------------------------------------------------------------------
# status — _count_memory_rows branches
# ---------------------------------------------------------------------------


def test_status_missing_db_file_shows_zero(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    missing_db = tmp_path / "does-not-exist.db"
    config_file.write_text(
        f'[agent]\nname = "Bot"\n\n[memory]\nsqlite_path = "{missing_db.as_posix()}"\n',
        encoding="utf-8",
    )

    result = runner.invoke(cli, ["-c", str(config_file), "status"])

    assert result.exit_code == 0
    assert "0" in result.output


def test_status_existing_db_shows_real_row_count(tmp_path: Path, runner: CliRunner):
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(
        f'[agent]\nname = "Bot"\n\n[memory]\nsqlite_path = "{db_path.as_posix()}"\n',
        encoding="utf-8",
    )
    _seed_single_entry(db_path)
    _seed_single_entry(db_path, content="second entry")

    result = runner.invoke(cli, ["-c", str(config_file), "status"])

    assert result.exit_code == 0
    assert "2" in result.output


# ---------------------------------------------------------------------------
# memory archive — batch success message (multiple stale sessions)
# ---------------------------------------------------------------------------


def test_memory_archive_batch_reports_archived_sessions(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    import sqlite3

    _patch_router_generate(monkeypatch, summary="Condensed.")
    config_file = tmp_path / "config.toml"
    db_path = tmp_path / "memory.db"
    config_file.write_text(f'[memory]\nsqlite_path = "{db_path.as_posix()}"\n', encoding="utf-8")
    _seed_single_entry(db_path, content="old stuff")

    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE memory_entries SET last_accessed_at = datetime('now', '-60 days')")
    conn.commit()
    conn.close()

    result = runner.invoke(cli, ["-c", str(config_file), "memory", "archive", "--days", "30"])

    assert result.exit_code == 0
    assert "Archived 1 session(s)" in result.output


# ---------------------------------------------------------------------------
# neuralcleave open
# ---------------------------------------------------------------------------


def test_open_cmd_calls_webbrowser(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[ui]\nweb_port = 4321\n", encoding="utf-8")

    opened_urls = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url))

    result = runner.invoke(cli, ["-c", str(config_file), "open"])

    assert result.exit_code == 0
    assert opened_urls == ["http://localhost:4321"]
    assert "4321" in result.output


def test_open_cmd_respects_port_override(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[ui]\nweb_port = 3000\n", encoding="utf-8")

    opened_urls = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url))

    result = runner.invoke(cli, ["-c", str(config_file), "open", "--port", "9090"])

    assert result.exit_code == 0
    assert opened_urls == ["http://localhost:9090"]


def test_open_cmd_respects_bind_override(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[ui]\nweb_port = 3000\n", encoding="utf-8")

    opened_urls = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url))

    result = runner.invoke(cli, ["-c", str(config_file), "open", "--bind", "0.0.0.0"])

    assert result.exit_code == 0
    assert opened_urls == ["http://0.0.0.0:3000"]


# ---------------------------------------------------------------------------
# neuralcleave tray
# ---------------------------------------------------------------------------


def test_tray_starts_backend_and_opens_browser(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[ui]\nweb_port = 3000\n", encoding="utf-8")

    monkeypatch.setattr(cli_module, "_spawn_background", lambda cmd: 7777)
    monkeypatch.setattr("time.sleep", lambda s: None)

    opened_urls = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url))

    result = runner.invoke(cli, ["-c", str(config_file), "tray"])

    assert result.exit_code == 0
    assert "7777" in result.output
    assert opened_urls == ["http://localhost:3000"]
    pidfile = tmp_path / "neuralcleave.pid"
    assert pidfile.read_text(encoding="utf-8").strip() == "7777"


def test_tray_skips_spawn_when_backend_already_running(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[ui]\nweb_port = 3000\n", encoding="utf-8")
    (tmp_path / "neuralcleave.pid").write_text(str(os.getpid()), encoding="utf-8")

    spawn_calls = []
    monkeypatch.setattr(cli_module, "_spawn_background", lambda cmd: spawn_calls.append(cmd) or 0)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("webbrowser.open", lambda url: None)

    result = runner.invoke(cli, ["-c", str(config_file), "tray"])

    assert result.exit_code == 0
    assert "already running" in result.output
    assert spawn_calls == []


def test_tray_respects_ui_port_override(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    config_file.write_text("[ui]\nweb_port = 3000\n", encoding="utf-8")

    monkeypatch.setattr(cli_module, "_spawn_background", lambda cmd: 1234)
    monkeypatch.setattr("time.sleep", lambda s: None)

    opened_urls = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url))

    result = runner.invoke(cli, ["-c", str(config_file), "tray", "--ui-port", "8080"])

    assert result.exit_code == 0
    assert opened_urls == ["http://localhost:8080"]


def test_tray_forwards_bind_and_port_to_backend(
    tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    config_file = tmp_path / "config.toml"
    # A non-loopback bind needs an API key (gateway/bind_guard.py).
    config_file.write_text('[agent]\nname = "Bot"\n[gateway]\napi_key = "test-key"\n', encoding="utf-8")

    spawn_calls = []
    monkeypatch.setattr(cli_module, "_spawn_background", lambda cmd: spawn_calls.append(cmd) or 555)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("webbrowser.open", lambda url: None)

    result = runner.invoke(cli, ["-c", str(config_file), "tray", "--bind", "0.0.0.0", "--port", "9000"])

    assert result.exit_code == 0
    assert spawn_calls
    cmd = spawn_calls[0]
    assert "--bind" in cmd
    assert cmd[cmd.index("--bind") + 1] == "0.0.0.0"
    assert "--port" in cmd
    assert cmd[cmd.index("--port") + 1] == "9000"


# ---------------------------------------------------------------------------
# _spawn_background — real (trivial, instant-exit) subprocess
# ---------------------------------------------------------------------------


def test_spawn_background_returns_a_real_pid():
    import sys

    pid = cli_module._spawn_background([sys.executable, "-c", "pass"])

    assert isinstance(pid, int)
    assert pid > 0


# ---------------------------------------------------------------------------
# chat — a real prompt then exit
# ---------------------------------------------------------------------------


def test_chat_generates_reply_then_exits(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    from neuralcleave.models.router import ModelRouter

    prompts = iter(["hello there", "exit"])
    monkeypatch.setattr("click.prompt", lambda *a, **k: next(prompts))

    async def fake_generate(self, prompt, **kwargs):
        result = MagicMock()
        result.text = "AI reply"
        result.model = "fake-model"
        return result

    monkeypatch.setattr(ModelRouter, "generate", fake_generate)

    result = runner.invoke(cli, ["chat"])

    assert result.exit_code == 0
    assert "AI reply" in result.output
    assert "Goodbye" in result.output


# ---------------------------------------------------------------------------
# config edit
# ---------------------------------------------------------------------------


def test_config_edit_opens_existing_file(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[agent]\nname = "Existing"\n', encoding="utf-8")

    opened = []
    monkeypatch.setattr("click.edit", lambda filename=None, **k: opened.append(filename))

    result = runner.invoke(cli, ["-c", str(config_file), "config", "edit"])

    assert result.exit_code == 0
    assert opened == [str(config_file)]
    assert config_file.read_text(encoding="utf-8") == '[agent]\nname = "Existing"\n'


def test_config_edit_creates_missing_file_first(tmp_path: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    config_file = tmp_path / "subdir" / "config.toml"

    opened = []
    monkeypatch.setattr("click.edit", lambda filename=None, **k: opened.append(filename))

    result = runner.invoke(cli, ["-c", str(config_file), "config", "edit"])

    assert result.exit_code == 0
    assert config_file.exists()
    assert "Created config at" in result.output


# ---------------------------------------------------------------------------
# _channel_detail — configured but no extra data
# ---------------------------------------------------------------------------


def test_channel_detail_configured_with_no_extra_uses_fallback():
    cfg = {"telegram": ChannelConfig(enabled=True, extra={})}
    assert _channel_detail(cfg, "telegram", "fallback text") == "fallback text"


# ---------------------------------------------------------------------------
# _set_channel_enabled — section exists without an existing enabled line
# ---------------------------------------------------------------------------


def test_set_channel_enabled_inserts_into_section_without_enabled_line(tmp_path: Path):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[channels.telegram]\nbot_token = "tok"\n', encoding="utf-8")

    _set_channel_enabled(config_file, "telegram", enabled=True)

    text = config_file.read_text(encoding="utf-8")
    assert "enabled = true" in text
    assert 'bot_token = "tok"' in text


# ---------------------------------------------------------------------------
# tools list — registry/name inconsistency is skipped, not crashed on
# ---------------------------------------------------------------------------


def test_tools_list_skips_names_with_no_tool(runner: CliRunner, monkeypatch: pytest.MonkeyPatch):
    fake_registry = MagicMock()
    fake_registry.names = ["ghost", "web_search"]

    from neuralcleave.tools.registry import ToolRegistry

    def fake_get(self, name):
        if name == "ghost":
            return None
        tool = MagicMock()
        tool.permissions = []
        tool.description = "Search the web"
        return tool

    monkeypatch.setattr(ToolRegistry, "default", classmethod(lambda cls: fake_registry))
    fake_registry.get = lambda name: fake_get(fake_registry, name)

    result = runner.invoke(cli, ["tools", "list"])

    assert result.exit_code == 0
    assert "ghost" not in result.output
    assert "web_search" in result.output
