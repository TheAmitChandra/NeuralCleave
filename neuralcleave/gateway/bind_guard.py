"""Refuse to serve the gateway on a reachable address without an API key.

With ``gateway.api_key`` empty, every REST route and every WebSocket,
including the ``/ws/terminal`` shell, is open to whoever can connect. On
127.0.0.1 that is only local processes. On ``0.0.0.0`` or a public address,
which is what the shipped Docker image, Render blueprint and Railway config
use, it is anyone who can reach the port.

:func:`check_bind_security` is called before the server starts listening
(``gateway.main.run`` and the ``start``/``tray`` CLI commands). It passes when
an API key is set or the bind address is loopback. Otherwise it raises
:class:`InsecureBindError`, unless the owner explicitly opted out with
``[gateway] allow_unauthenticated_remote = true``,
``NEURALCLEAVE_ALLOW_UNAUTHENTICATED_REMOTE=1`` or ``start --insecure-no-auth``;
in that case it logs a warning and lets the server start.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from neuralcleave.config import NeuralCleaveConfig

logger = logging.getLogger(__name__)

# Names that conventionally resolve to the loopback interface. Any other
# hostname may resolve to a reachable address, so it is treated as remote.
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})


class InsecureBindError(RuntimeError):
    """The gateway would listen on a non-loopback address with no API key."""


def is_loopback_address(host: str) -> bool:
    """Return True only when *host* can be reached from this machine alone.

    Accepts IPv4/IPv6 literals (``[::1]`` brackets allowed) and the usual
    loopback hostnames. Wildcards (``0.0.0.0``, ``::``), an empty string and
    every other hostname count as reachable from elsewhere.
    """
    candidate = host.strip().lower()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def insecure_bind_message(bind: str, port: int) -> str:
    """Explain why startup was refused and how to fix it."""
    return (
        f"Refusing to listen on {bind}:{port} without an API key: anyone who can "
        "reach that address would get the whole REST API and a shell through "
        "/ws/terminal.\n"
        "Fix it in one of these ways:\n"
        "  - set NEURALCLEAVE_API_KEY to a long random value, for example the output of\n"
        '    python -c "import secrets; print(secrets.token_urlsafe(32))"\n'
        '  - set api_key = "..." under [gateway] in config.toml\n'
        "  - bind to 127.0.0.1 instead\n"
        "To run without a key anyway, pass --insecure-no-auth or set "
        "NEURALCLEAVE_ALLOW_UNAUTHENTICATED_REMOTE=1."
    )


def check_bind_security(cfg: NeuralCleaveConfig) -> None:
    """Raise :class:`InsecureBindError` for a reachable bind with no API key."""
    gateway = cfg.gateway
    if gateway.api_key or is_loopback_address(gateway.bind):
        return
    if gateway.allow_unauthenticated_remote:
        logger.warning(
            "gateway: listening on %s:%d with NO API key because "
            "allow_unauthenticated_remote is set; anyone who can reach this "
            "address can use the REST API and the /ws/terminal shell",
            gateway.bind,
            gateway.port,
        )
        return
    raise InsecureBindError(insecure_bind_message(gateway.bind, gateway.port))
