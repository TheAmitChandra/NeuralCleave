"""Unit tests for NeuralCleave.gateway.main — create_app(), lifespan, run()."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from neuralcleave import __version__
from neuralcleave.agent.runtime import AgentRuntime
from neuralcleave.config import NeuralCleaveConfig
from neuralcleave.gateway.main import create_app, run
from neuralcleave.gateway.routes import (
    get_hub_installer,
    get_init_phase,
    get_orchestrator,
    get_plugin_registry,
    get_runtime,
    set_hub_installer,
    set_orchestrator,
    set_plugin_registry,
    set_runtime,
)


@pytest.fixture(autouse=True)
def reset_singletons():
    set_runtime(None)
    set_plugin_registry(None)
    set_hub_installer(None)
    set_orchestrator(None)
    yield
    set_runtime(None)
    set_plugin_registry(None)
    set_hub_installer(None)
    set_orchestrator(None)


def make_fake_runtime() -> MagicMock:
    runtime = MagicMock()
    runtime.start = AsyncMock()
    runtime.stop = AsyncMock()
    return runtime


# ---------------------------------------------------------------------------
# create_app() — basic construction
# ---------------------------------------------------------------------------


def test_create_app_returns_fastapi_instance():
    app = create_app(NeuralCleaveConfig())
    assert app.title == "NeuralCleave Gateway"
    assert app.version == __version__


def test_create_app_uses_default_config_when_none_given():
    app = create_app()  # exercises load_config() default path
    assert app.title == "NeuralCleave Gateway"


def test_cors_allows_tauri_desktop_app_origins():
    """The packaged desktop app's webview is a different origin than the
    Next.js dev server — without it in allow_origins, every REST call from
    the installed app gets silently dropped by the browser's CORS check
    even though the gateway itself returns 200 (see PR description for the
    full failure mode: this is what caused the desktop app to show
    "Connecting…" forever despite the gateway logging successful requests).

    Tauri v2 Windows uses the app identifier as a WebView2 virtual host:
    https://com.neuralcleave.desktop (identifier: "com.neuralcleave.desktop").
    macOS/Linux use tauri://localhost.
    """
    app = create_app(NeuralCleaveConfig())
    client = TestClient(app)

    for origin in (
        "https://com.neuralcleave.desktop",  # Tauri v2 Windows (WebView2 virtual host)
        "https://tauri.localhost",            # Tauri v1/v2 Windows fallback
        "tauri://localhost",                  # Tauri v2 macOS/Linux
    ):
        resp = client.get("/health", headers={"Origin": origin})
        assert resp.headers.get("access-control-allow-origin") == origin, (
            f"CORS header missing for origin {origin!r}"
        )


def test_cors_still_allows_dev_server_origins():
    cfg = NeuralCleaveConfig()
    app = create_app(cfg)
    client = TestClient(app)

    origin = f"http://localhost:{cfg.ui.web_port}"
    resp = client.get("/health", headers={"Origin": origin})
    assert resp.headers.get("access-control-allow-origin") == origin


def test_create_app_populates_the_websocket_origin_allow_list():
    """Regression guard: CORSMiddleware never applies to WebSocket scope at
    all, so neuralcleave.gateway.origin_check.is_allowed_origin() is the
    only real origin restriction any /ws/* route gets - create_app() must
    actually populate it, not just configure CORSMiddleware."""
    from neuralcleave.gateway.origin_check import is_allowed_origin

    cfg = NeuralCleaveConfig()
    cfg.ui.web_port = 4321
    create_app(cfg)

    assert is_allowed_origin("http://localhost:4321") is True
    assert is_allowed_origin("https://evil.example.com") is False


def test_health_endpoint_without_lifespan():
    app = create_app(NeuralCleaveConfig())
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    assert "sessions" in body


# ---------------------------------------------------------------------------
# Lifespan — runtime startup succeeds
# ---------------------------------------------------------------------------


def test_lifespan_runtime_success_sets_state_and_runtime():
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()

    with patch.object(AgentRuntime, "from_config", return_value=fake_runtime):
        with TestClient(app) as client:
            resp = client.get("/health")
            assert resp.status_code == 200
            assert client.app.state.runtime is fake_runtime
            assert get_runtime() is fake_runtime

    fake_runtime.start.assert_awaited_once()
    fake_runtime.stop.assert_awaited_once()
    assert get_runtime() is None


# ---------------------------------------------------------------------------
# Lifespan — runtime startup fails, gateway still serves
# ---------------------------------------------------------------------------


def test_lifespan_runtime_failure_serves_without_agent():
    app = create_app(NeuralCleaveConfig())

    with patch.object(AgentRuntime, "from_config", side_effect=RuntimeError("bad config")):
        with TestClient(app) as client:
            resp = client.get("/health")
            assert resp.status_code == 200
            assert client.app.state.runtime is None
            assert get_runtime() is None


# ---------------------------------------------------------------------------
# Lifespan — runtime.stop() raising on shutdown doesn't propagate
# ---------------------------------------------------------------------------


def test_lifespan_swallows_runtime_stop_exception():
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_runtime.stop = AsyncMock(side_effect=Exception("shutdown error"))

    with patch.object(AgentRuntime, "from_config", return_value=fake_runtime):
        with TestClient(app) as client:
            client.get("/health")
        # exiting the `with` block triggers shutdown; must not raise

    fake_runtime.stop.assert_awaited_once()


# ---------------------------------------------------------------------------
# Lifespan — runtime.start() raising is treated like from_config failing
# ---------------------------------------------------------------------------


def test_lifespan_runtime_start_failure_serves_without_agent():
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_runtime.start = AsyncMock(side_effect=RuntimeError("channel connect failed"))

    with patch.object(AgentRuntime, "from_config", return_value=fake_runtime):
        with TestClient(app) as client:
            resp = client.get("/health")
            assert resp.status_code == 200
            assert client.app.state.runtime is None


# ---------------------------------------------------------------------------
# run()
# ---------------------------------------------------------------------------


def test_run_calls_uvicorn_with_config_bind_and_port():
    cfg = NeuralCleaveConfig()
    cfg.gateway.bind = "0.0.0.0"
    cfg.gateway.port = 9999
    cfg.gateway.api_key = "test-key"  # a 0.0.0.0 bind needs one (gateway/bind_guard.py)

    with patch("uvicorn.run") as mock_uvicorn_run:
        run(cfg)

    mock_uvicorn_run.assert_called_once()
    call_kwargs = mock_uvicorn_run.call_args[1]
    assert call_kwargs["host"] == "0.0.0.0"
    assert call_kwargs["port"] == 9999


def test_run_uses_default_config_when_none_given():
    with patch("uvicorn.run") as mock_uvicorn_run:
        run()

    mock_uvicorn_run.assert_called_once()


# ---------------------------------------------------------------------------
# Lifespan — PluginRegistry and HubInstaller wiring
# ---------------------------------------------------------------------------


def _make_fake_plugin_registry() -> MagicMock:
    pr = MagicMock()
    pr.discover = MagicMock(return_value=[])
    pr.load_all = AsyncMock(return_value=0)
    return pr


def _make_fake_hub_installer() -> MagicMock:
    return MagicMock()


def test_lifespan_wires_plugin_registry_on_startup():
    """PluginRegistry must be injected into routes during lifespan startup."""
    app = create_app(NeuralCleaveConfig())
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", return_value=make_fake_runtime()),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            assert get_plugin_registry() is fake_pr

    assert get_plugin_registry() is None  # cleared on shutdown


def test_lifespan_passes_runtime_tool_registry_to_plugin_registry():
    """Regression guard: PluginRegistry must share the running agent's own
    ToolRegistry. register() alone doesn't wire a plugin's tools into it —
    only PluginRegistry.load_all()/reload_plugin() do, and those only wire
    anything when self._tool_registry is not None. Without this, hub-
    installed and self-written-skill tools never actually become callable
    by the LLM despite "successfully" registering."""
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_tool_registry = MagicMock()
    fake_runtime._pipeline._tool_registry = fake_tool_registry
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", return_value=fake_runtime),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr) as mock_pr_cls,
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            pass

    mock_pr_cls.assert_called_once_with(fake_tool_registry)


def test_lifespan_passes_runtime_router_to_orchestrator():
    """Regression guard: AgentOrchestrator must share the running agent's
    own ModelRouter. Without this, route() falls back to its
    placeholder-only mode regardless of how many nodes are registered
    (round 5 P4 remainder, closed 2026-08-29)."""
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_router = MagicMock()
    fake_runtime._pipeline._router = fake_router
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", return_value=fake_runtime),
        patch("neuralcleave.orchestrator.orchestrator.AgentOrchestrator") as mock_orch_cls,
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            pass

    assert mock_orch_cls.call_count == 1
    assert mock_orch_cls.call_args.kwargs["router"] is fake_router
    assert mock_orch_cls.call_args.kwargs["executor"].template is fake_runtime._pipeline


def test_lifespan_orchestrator_gets_none_router_when_runtime_startup_failed():
    app = create_app(NeuralCleaveConfig())
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", side_effect=RuntimeError("boom")),
        patch("neuralcleave.orchestrator.orchestrator.AgentOrchestrator") as mock_orch_cls,
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            pass

    mock_orch_cls.assert_called_once_with(router=None, executor=None)


def test_lifespan_real_orchestrator_is_registered_and_usable():
    """End-to-end-ish: with no mocking of AgentOrchestrator itself, the real
    instance registered via set_orchestrator() must expose the runtime's
    router (not None) when startup succeeds."""
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_router = MagicMock()
    fake_runtime._pipeline._router = fake_router
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", return_value=fake_runtime),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            orch = get_orchestrator()
            assert orch is not None
            assert orch._router is fake_router


def test_lifespan_registers_memory_archival_scheduler_task():
    """Round 5 gap analysis P2 (2026-08-21): HeartbeatScheduler ran with an
    empty task dict in every gateway boot - add_task() had zero real call
    sites anywhere. This is the first (and currently only) real job."""
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_runtime._long_term = MagicMock()
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", return_value=fake_runtime),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app) as client:
            task = client.app.state.scheduler.get_task("memory_archival")

    assert task is not None
    assert task.cron == "0 3 * * *"


def test_lifespan_skips_scheduler_task_when_no_long_term():
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_runtime._long_term = None
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", return_value=fake_runtime),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app) as client:
            task = client.app.state.scheduler.get_task("memory_archival")

    assert task is None


def test_lifespan_skips_scheduler_task_when_runtime_construction_failed():
    app = create_app(NeuralCleaveConfig())

    with patch.object(AgentRuntime, "from_config", side_effect=RuntimeError("boom")):
        with TestClient(app) as client:
            task = client.app.state.scheduler.get_task("memory_archival")

    assert task is None


def test_lifespan_plugin_registry_gets_none_when_runtime_startup_failed():
    """If AgentRuntime.from_config() itself raised, PluginRegistry must still
    be constructed (with tool_registry=None) rather than crashing plugin
    startup too."""
    app = create_app(NeuralCleaveConfig())
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", side_effect=RuntimeError("boom")),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr) as mock_pr_cls,
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            assert get_plugin_registry() is fake_pr

    mock_pr_cls.assert_called_once_with(None)


def test_lifespan_reports_runtime_failed_phase_when_from_config_raises():
    """Regression guard (round 4, 2026-08-21 gap analysis P1): before this,
    init_phase flipped to "ready" unconditionally regardless of whether
    AgentRuntime.from_config() actually succeeded, so /ready reported
    ready=true for a gateway with no working pipeline at all."""
    app = create_app(NeuralCleaveConfig())
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", side_effect=RuntimeError("boom")),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            assert get_init_phase() == "runtime_failed"


class TestConfigReloadAppliesSecurity:
    """Round 4 (2026-08-21 gap analysis) P0 follow-up: _on_config_reload was
    a pure log statement claiming to apply settings it never touched. It
    now genuinely applies [security] live (the same mutation the
    POST /api/v1/approvals/policy route already does) - model/API-key
    settings still need a restart, that part of the old claim was fixed by
    being removed rather than by being made true."""

    @pytest.fixture(autouse=True)
    def restore_policy(self):
        from neuralcleave.tools.approval_policy import POLICY

        original_security, original_ask = POLICY.security, POLICY.ask
        yield
        POLICY.security, POLICY.ask = original_security, original_ask

    def test_reload_applies_security_and_ask_mode(self):
        import asyncio

        from neuralcleave.tools.approval_policy import POLICY

        app = create_app(NeuralCleaveConfig())
        with patch.object(AgentRuntime, "from_config", return_value=make_fake_runtime()):
            with TestClient(app):
                fresh_cfg = NeuralCleaveConfig()
                fresh_cfg.security.security_mode = "full"
                fresh_cfg.security.ask_mode = "always"

                asyncio.run(app.state.config_watcher._on_reload(fresh_cfg))

                assert POLICY.security == "full"
                assert POLICY.ask == "always"

    def test_reload_toggles_require_shell_approval_on_the_live_shell_tool(self):
        import asyncio

        runtime = make_fake_runtime()
        runtime._pipeline = MagicMock()
        shell_tool = MagicMock(_require_approval=False)
        runtime._pipeline._tool_registry.get.return_value = shell_tool

        app = create_app(NeuralCleaveConfig())
        with patch.object(AgentRuntime, "from_config", return_value=runtime):
            with TestClient(app):
                fresh_cfg = NeuralCleaveConfig()
                fresh_cfg.security.require_shell_approval = True

                asyncio.run(app.state.config_watcher._on_reload(fresh_cfg))

                assert shell_tool._require_approval is True


def test_lifespan_reports_ready_phase_when_runtime_construction_succeeds():
    app = create_app(NeuralCleaveConfig())
    fake_pr = _make_fake_plugin_registry()

    with (
        patch.object(AgentRuntime, "from_config", return_value=make_fake_runtime()),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            assert get_init_phase() == "ready"


def test_lifespan_wires_hub_installer_on_startup():
    """HubInstaller must be injected into routes during lifespan startup."""
    app = create_app(NeuralCleaveConfig())
    fake_pr = _make_fake_plugin_registry()
    fake_hi = _make_fake_hub_installer()

    with (
        patch.object(AgentRuntime, "from_config", return_value=make_fake_runtime()),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=fake_hi),
    ):
        with TestClient(app):
            assert get_hub_installer() is fake_hi

    assert get_hub_installer() is None  # cleared on shutdown


def test_lifespan_plugin_startup_failure_does_not_crash_gateway():
    """A broken plugin setup must not prevent the gateway from serving."""
    app = create_app(NeuralCleaveConfig())

    with (
        patch.object(AgentRuntime, "from_config", return_value=make_fake_runtime()),
        patch(
            "neuralcleave.plugins.registry.PluginRegistry",
            side_effect=RuntimeError("plugin import error"),
        ),
    ):
        with TestClient(app) as client:
            resp = client.get("/health")
            assert resp.status_code == 200
            # Registry not set — plugins unavailable but gateway still up
            assert get_plugin_registry() is None
            assert get_hub_installer() is None


def test_lifespan_plugins_cleared_on_shutdown_even_after_error():
    """set_plugin_registry(None) must be called even if runtime.stop() raises."""
    app = create_app(NeuralCleaveConfig())
    fake_pr = _make_fake_plugin_registry()
    fake_runtime = make_fake_runtime()
    fake_runtime.stop = AsyncMock(side_effect=Exception("stop error"))

    with (
        patch.object(AgentRuntime, "from_config", return_value=fake_runtime),
        patch("neuralcleave.plugins.registry.PluginRegistry", return_value=fake_pr),
        patch("neuralcleave.hub.installer.HubInstaller", return_value=_make_fake_hub_installer()),
    ):
        with TestClient(app):
            pass  # entering/exiting triggers lifespan

    assert get_plugin_registry() is None
    assert get_hub_installer() is None


# ---------------------------------------------------------------------------
# Canvas renderer wiring in lifespan
# ---------------------------------------------------------------------------


def test_lifespan_canvas_renderer_wired_on_startup():
    """gateway lifespan must set the canvas.routes renderer to a CanvasRenderer."""
    from neuralcleave.canvas.routes import get_canvas_renderer, set_canvas_renderer

    set_canvas_renderer(None)  # ensure clean state
    app = create_app(NeuralCleaveConfig())

    with patch.object(AgentRuntime, "from_config", return_value=make_fake_runtime()):
        with TestClient(app):
            renderer = get_canvas_renderer()
            assert renderer is not None

    # Renderer must be cleared after shutdown
    assert get_canvas_renderer() is None


def test_lifespan_canvas_renderer_cleared_on_shutdown():
    """Canvas renderer is None after lifespan exits even if runtime.stop() raises."""
    from neuralcleave.canvas.routes import get_canvas_renderer, set_canvas_renderer

    set_canvas_renderer(None)
    app = create_app(NeuralCleaveConfig())
    fake_runtime = make_fake_runtime()
    fake_runtime.stop = AsyncMock(side_effect=Exception("boom"))

    with patch.object(AgentRuntime, "from_config", return_value=fake_runtime):
        with TestClient(app):
            pass

    assert get_canvas_renderer() is None


def test_canvas_status_endpoint_available_after_startup():
    """GET /api/v1/canvas/status must return available=True during lifespan."""
    app = create_app(NeuralCleaveConfig())

    with patch.object(AgentRuntime, "from_config", return_value=make_fake_runtime()):
        with TestClient(app) as client:
            resp = client.get("/api/v1/canvas/status")
            assert resp.status_code == 200
            data = resp.json()
            assert data["available"] is True
            assert data["block_count"] == 0
