"""TOML-based configuration management for NeuralCleave v2.

Config file location: ~/.neuralcleave/config.toml

Minimal working config (3 lines):
    [agent]
    [channels.telegram]
    bot_token = "ENV:TELEGRAM_BOT_TOKEN"
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / ".neuralcleave" / "config.toml"


@dataclass
class AgentConfig:
    name: str = "My Assistant"
    model: str = "auto"


@dataclass
class ModelsConfig:
    primary: str = "claude-opus-4-8"
    fallback: str = "gemini-2.5-flash"
    fast: str = "gemini-2.5-flash"
    local: str = "ollama/llama3.2:1b"
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    deepseek_api_key: str = ""
    openai_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434"
    web_search_enabled: bool = False
    mistral_api_key: str = ""
    xai_api_key: str = ""
    cohere_api_key: str = ""
    moonshot_api_key: str = ""
    zhipuai_api_key: str = ""
    dashscope_api_key: str = ""
    qianfan_api_key: str = ""
    ark_api_key: str = ""
    openrouter_api_key: str = ""
    azure_api_key: str = ""
    azure_endpoint: str = ""
    bedrock_region: str = "us-east-1"
    groq_api_key: str = ""
    together_api_key: str = ""
    fireworks_api_key: str = ""


@dataclass
class MemoryConfig:
    short_term_ttl: int = 3600
    long_term_days: int = 90
    redis_url: str = "redis://localhost:6379"
    qdrant_url: str = "http://localhost:6333"
    sqlite_path: str = "~/.neuralcleave/memory.db"


@dataclass
class VoiceConfig:
    stt: str = "none"
    tts: str = "none"
    tts_voice: str = "Rachel"
    stt_model: str = "base"
    stt_device: str = "cpu"
    tts_engine: str = "none"
    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = ""
    language: str = ""
    wake_word: str = ""
    wake_word_model_path: str = ""
    wake_word_threshold: float = 0.5
    continuous_voice_enabled: bool = False
    vad_backend: str = "energy"
    vad_aggressiveness: int = 2
    vad_silence_threshold: float = 300.0
    vad_silence_duration_s: float = 0.8
    wake_handoff_duration_s: float = 10.0
    ptt_max_duration_s: float = 30.0
    voice_session_idle_s: float = 300.0
    input_device: str = ""
    output_device: str = ""


@dataclass
class GatewayConfig:
    port: int = 7432
    bind: str = "127.0.0.1"
    api_key: str = ""
    # Explicit opt-out for gateway/bind_guard.py: lets the gateway listen on a
    # non-loopback address with no api_key. Off by default because that
    # exposes the REST API and the /ws/terminal shell to the network.
    allow_unauthenticated_remote: bool = False


@dataclass
class SecurityConfig:
    """Exec-approval gate settings, consulted by ShellTool/BrowserAutomationTool.

    ``require_shell_approval`` defaults to ``False`` — the approval gate
    (and the policy modes below) is opt-in, matching every prior default in
    this file. Before this config existed, ``ToolRegistry.default()`` had no
    way to enable the gate at all, so ``ApprovalPolicy``/``ApprovalQueue``
    were fully built but unreachable from the live gateway/CLI chat path.
    """

    require_shell_approval: bool = False
    security_mode: str = "allowlist"
    ask_mode: str = "on-miss"


@dataclass
class UIConfig:
    web_port: int = 3000


@dataclass
class ChannelConfig:
    enabled: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.extra.get(key, default)


@dataclass
class NeuralCleaveConfig:
    agent: AgentConfig = field(default_factory=AgentConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    channels: dict[str, ChannelConfig] = field(default_factory=dict)
    # The file this config was actually loaded from, set by load_config() -
    # None for an all-defaults config (no file found). gateway/config_watcher.py
    # uses this instead of re-guessing a path, so hot-reload watches the file
    # that was really loaded (e.g. via `-c custom.toml`), not just the two
    # hard-coded default candidates (round 7 gap analysis 5.2, 2026-08-30).
    config_path: Path | None = None


def resolve_secret(value: str) -> str:
    """Resolve a secret reference to its actual value.

    Recognized prefixes:
        "ENV:VAR_NAME"            -> os.environ["VAR_NAME"], or "" if unset.
        "op://vault/item/field"   -> resolved via the 1Password CLI
                                      (`op read`). Unlike the ENV: case,
                                      failure raises RuntimeError rather than
                                      returning "" — a broken 1Password
                                      reference (op not installed, not
                                      signed in, item not found) is almost
                                      always a misconfiguration worth
                                      surfacing loudly, not a value that's
                                      simply absent.
        anything else             -> returned unchanged, except falsy
                                      values (None, "") which normalize to
                                      "" to match this function's -> str
                                      contract.

    This is the single resolver every channel adapter's own ``_resolve``
    delegates to — previously each of the 19 channel adapters duplicated
    the ENV: logic independently, so a new prefix (like op://) would only
    have worked for [models] provider keys, not channel tokens, without
    this consolidation.
    """
    if not isinstance(value, str) or not value:
        return value or ""
    if value.startswith("ENV:"):
        return os.getenv(value[4:], "")
    if value.startswith("op://"):
        return _resolve_onepassword(value)
    return value


def _resolve_onepassword(ref: str) -> str:
    """Resolve a 1Password secret reference via the `op` CLI (`op read <ref>`)."""
    import subprocess

    try:
        result = subprocess.run(
            ["op", "read", ref],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "1Password CLI ('op') not found on PATH. Install it from "
            "https://developer.1password.com/docs/cli/get-started/ and run 'op signin', "
            f"or remove the op:// reference: {ref!r}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"1Password CLI timed out resolving {ref!r} — is 'op' signed in? "
            "Run 'op signin' and try again."
        ) from exc

    if result.returncode != 0:
        raise RuntimeError(f"1Password CLI failed to resolve {ref!r}: {result.stderr.strip()}")
    return result.stdout.strip()


def load_config(path: Path | str | None = None) -> NeuralCleaveConfig:
    """Load NeuralCleave config from a TOML file.

    Falls back to an all-defaults config if the file does not exist.
    """
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not config_path.exists():
        return _apply_environment(NeuralCleaveConfig())

    try:
        import tomllib  # Python 3.11+
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError as exc:
            raise RuntimeError(
                "tomllib (Python 3.11+) or tomli package required to load config"
            ) from exc

    with open(config_path, "rb") as f:
        raw: dict[str, Any] = tomllib.load(f)

    cfg = _parse_config(raw)
    cfg.config_path = config_path
    return _apply_environment(cfg)


def _apply_environment(cfg: NeuralCleaveConfig) -> NeuralCleaveConfig:
    """Apply non-empty deployment overrides, including without a TOML file.

    Environment values take precedence; empty Compose substitutions leave
    saved configuration intact.
    """
    for variable, target, field_name in (
        ("REDIS_URL", cfg.memory, "redis_url"),
        ("QDRANT_URL", cfg.memory, "qdrant_url"),
        ("NEURALCLEAVE_API_KEY", cfg.gateway, "api_key"),
    ):
        value = os.environ.get(variable)
        if value:
            setattr(target, field_name, value)

    # Container manifests set the listen address through the environment.
    # The mixed-case names are legacy spellings kept as fallbacks; env var
    # names are case-sensitive on Linux/macOS.
    bind = os.environ.get("NEURALCLEAVE_BIND") or os.environ.get("NeuralCleave_BIND")
    if bind:
        cfg.gateway.bind = bind
    allow_remote = os.environ.get("NEURALCLEAVE_ALLOW_UNAUTHENTICATED_REMOTE", "")
    if allow_remote.strip().lower() in {"1", "true", "yes", "on"}:
        cfg.gateway.allow_unauthenticated_remote = True
    port = os.environ.get("NEURALCLEAVE_PORT") or os.environ.get("NeuralCleave_PORT")
    if port:
        try:
            port_value = int(port)
        except ValueError:
            port_value = -1
        if 1 <= port_value <= 65535:
            cfg.gateway.port = port_value
        else:
            logger.warning("Ignoring invalid NEURALCLEAVE_PORT=%r", port)
    return cfg


def _parse_config(raw: dict[str, Any]) -> NeuralCleaveConfig:
    cfg = NeuralCleaveConfig()

    if agent := raw.get("agent"):
        cfg.agent = AgentConfig(
            name=agent.get("name", "My Assistant"),
            model=agent.get("model", "auto"),
        )

    if models := raw.get("models"):
        cfg.models = ModelsConfig(
            primary=models.get("primary", "claude-opus-4-8"),
            fallback=models.get("fallback", "gemini-2.5-flash"),
            fast=models.get("fast", "gemini-2.5-flash"),
            local=models.get("local", "ollama/llama3.2:1b"),
            anthropic_api_key=resolve_secret(models.get("anthropic_api_key", "")),
            gemini_api_key=resolve_secret(models.get("gemini_api_key", "")),
            deepseek_api_key=resolve_secret(models.get("deepseek_api_key", "")),
            openai_api_key=resolve_secret(models.get("openai_api_key", "")),
            ollama_base_url=models.get("ollama_base_url", "http://localhost:11434"),
            mistral_api_key=resolve_secret(models.get("mistral_api_key", "")),
            xai_api_key=resolve_secret(models.get("xai_api_key", "")),
            cohere_api_key=resolve_secret(models.get("cohere_api_key", "")),
            moonshot_api_key=resolve_secret(models.get("moonshot_api_key", "")),
            zhipuai_api_key=resolve_secret(models.get("zhipuai_api_key", "")),
            dashscope_api_key=resolve_secret(models.get("dashscope_api_key", "")),
            qianfan_api_key=resolve_secret(models.get("qianfan_api_key", "")),
            ark_api_key=resolve_secret(models.get("ark_api_key", "")),
            openrouter_api_key=resolve_secret(models.get("openrouter_api_key", "")),
            azure_api_key=resolve_secret(models.get("azure_api_key", "")),
            azure_endpoint=models.get("azure_endpoint", ""),
            bedrock_region=models.get("bedrock_region", "us-east-1"),
            groq_api_key=resolve_secret(models.get("groq_api_key", "")),
            together_api_key=resolve_secret(models.get("together_api_key", "")),
            fireworks_api_key=resolve_secret(models.get("fireworks_api_key", "")),
        )

    if memory := raw.get("memory"):
        cfg.memory = MemoryConfig(
            short_term_ttl=int(memory.get("short_term_ttl", 3600)),
            long_term_days=int(memory.get("long_term_days", 90)),
            redis_url=memory.get("redis_url", "redis://localhost:6379"),
            qdrant_url=memory.get("qdrant_url", "http://localhost:6333"),
            sqlite_path=memory.get("sqlite_path", "~/.neuralcleave/memory.db"),
        )

    if voice := raw.get("voice"):
        cfg.voice = VoiceConfig(
            stt=voice.get("stt", "none"),
            tts=voice.get("tts", "none"),
            tts_voice=voice.get("tts_voice", "Rachel"),
            stt_model=voice.get("stt_model", "base"),
            stt_device=voice.get("stt_device", "cpu"),
            tts_engine=voice.get("tts_engine", "none"),
            elevenlabs_api_key=resolve_secret(voice.get("elevenlabs_api_key", "")),
            elevenlabs_voice_id=voice.get("elevenlabs_voice_id", ""),
            language=voice.get("language", ""),
            wake_word=voice.get("wake_word", ""),
            wake_word_model_path=voice.get("wake_word_model_path", ""),
            wake_word_threshold=float(voice.get("wake_word_threshold", 0.5)),
            continuous_voice_enabled=bool(voice.get("continuous_voice_enabled", False)),
            vad_backend=str(voice.get("vad_backend", "energy")),
            vad_aggressiveness=int(voice.get("vad_aggressiveness", 2)),
            vad_silence_threshold=float(voice.get("vad_silence_threshold", 300.0)),
            vad_silence_duration_s=float(voice.get("vad_silence_duration_s", 0.8)),
            wake_handoff_duration_s=float(voice.get("wake_handoff_duration_s", 10.0)),
            ptt_max_duration_s=float(voice.get("ptt_max_duration_s", 30.0)),
            voice_session_idle_s=float(voice.get("voice_session_idle_s", 300.0)),
        )

    if gateway := raw.get("gateway"):
        cfg.gateway = GatewayConfig(
            port=int(gateway.get("port", 7432)),
            bind=gateway.get("bind", "127.0.0.1"),
            api_key=resolve_secret(gateway.get("api_key", "")),
            allow_unauthenticated_remote=gateway.get("allow_unauthenticated_remote", False) is True,
        )

    if security := raw.get("security"):
        cfg.security = SecurityConfig(
            require_shell_approval=bool(security.get("require_shell_approval", False)),
            security_mode=security.get("security_mode", "allowlist"),
            ask_mode=security.get("ask_mode", "on-miss"),
        )

    if ui := raw.get("ui"):
        cfg.ui = UIConfig(web_port=int(ui.get("web_port", 3000)))

    for ch_name, ch_raw in raw.get("channels", {}).items():
        if isinstance(ch_raw, dict):
            ch_copy = dict(ch_raw)
            enabled = bool(ch_copy.pop("enabled", False))
            cfg.channels[ch_name] = ChannelConfig(enabled=enabled, extra=ch_copy)

    return cfg
