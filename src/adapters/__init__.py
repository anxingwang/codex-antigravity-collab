"""Official client adapters for codex-antigravity-collab."""

from .antigravity_acp import AntigravityAcpAdapter
from .base import AdapterOutcome, DispatchBlockedError, JsonRpcStdioClient
from .codex_app_server import CodexAppServerAdapter

__all__ = [
    "AdapterOutcome",
    "AntigravityAcpAdapter",
    "CodexAppServerAdapter",
    "DispatchBlockedError",
    "JsonRpcStdioClient",
]
