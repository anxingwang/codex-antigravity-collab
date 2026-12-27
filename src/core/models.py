"""Typed records and status constants for the collaboration bridge."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

RETRYABLE_STATUSES = frozenset({"pending", "failed_retryable"})
AMBIGUOUS_OR_INFLIGHT_STATUSES = frozenset({"dispatching", "sent_awaiting_confirm", "failed_ambiguous"})
TERMINAL_SUCCESS_STATUSES = frozenset({"completed"})
DESKTOP_PROGRESS_STATUSES = frozenset({"received_by_view", "sent_to_chat_auto", "sent_to_chat_click"})

VALID_AGENTS = frozenset({"codex", "antigravity"})
VALID_CHANNELS = frozenset(
    {"codex_app_server", "antigravity_acp", "antigravity_mcp_app", "antigravity_desktop_sidecar"}
)


class RequestConflictError(ValueError):
    """Raised when an existing request_id is reused with mismatched task, target, or payload."""

    def __init__(self, message: str, existing: RequestRecord):
        super().__init__(message)
        self.existing = existing


class HandoffBlockedError(ValueError):
    """Raised when handoff confirmation is blocked because an old write turn has not confirmed end."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        blocking_request: RequestRecord | None = None,
    ):
        super().__init__(message)
        self.error_code = error_code
        self.blocking_request = blocking_request


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    workspace_path: str
    workspace_id: str
    title: str
    owner_agent: str
    reviewer_agent: str
    write_epoch: int
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SessionBinding:
    task_id: str
    agent: str
    channel: str
    target_session_id: str
    workspace_path: str
    active_model: str | None
    active_effort: str | None
    write_epoch: int
    status: str
    updated_at: str


@dataclass(frozen=True)
class HandoffRecord:
    handoff_id: int
    task_id: str
    from_agent: str
    to_agent: str
    from_epoch: int
    to_epoch: int
    baseline_ref: str | None
    confirmed: bool
    created_at: str


@dataclass(frozen=True)
class RequestRecord:
    request_id: str
    task_id: str
    direction: str
    channel: str
    target_session_id: str | None
    in_reply_to: str | None
    requested_model: str | None
    requested_effort: str | None
    actual_model: str | None
    actual_effort: str | None
    prompt: str
    payload_hash: str
    write_epoch: int
    status: str
    claim_token: str | None
    reply_text: str | None
    error_code: str | None
    error_message: str | None
    evidence: dict[str, Any] = field(default_factory=dict)
    attempt_count: int = 0
    created_at: str = ""
    updated_at: str = ""
    is_write: bool = False


@dataclass(frozen=True)
class DispatchResult:
    request: RequestRecord
    idempotent_replay: bool = False
    duplicate_blocked: bool = False
