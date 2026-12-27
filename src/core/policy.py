"""Pure dispatch authorization and write-isolation policy helpers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core.models import RequestRecord, SessionBinding, TaskRecord


def target_agent_for_channel(channel: str) -> str:
    if channel == "codex_app_server":
        return "codex"
    if channel in ("antigravity_acp", "antigravity_mcp_app", "antigravity_desktop_sidecar"):
        return "antigravity"
    raise ValueError(f"Unsupported channel: {channel}")


def direction_for_channel(channel: str) -> str:
    if channel == "codex_app_server":
        return "antigravity_to_codex"
    if channel in ("antigravity_acp", "antigravity_mcp_app", "antigravity_desktop_sidecar"):
        return "codex_to_antigravity"
    raise ValueError(f"Unsupported channel: {channel}")


def is_outside_workspace(candidate: Path, workspace: Path) -> bool:
    c = candidate.resolve()
    w = workspace.resolve()
    return c != w and not c.is_relative_to(w)


@dataclass(frozen=True)
class DispatchDecision:
    error_code: str | None
    error_message: str | None
    effective_sandbox: str
    effective_mode: str | None
    readonly: bool
    execution_cwd: Path
    is_write: bool
    effective_target_session_id: str | None


def resolve_target_binding(
    *,
    caller_target_session_id: str | None,
    binding: SessionBinding | None,
    task: TaskRecord,
    prior_epoch_session_used: bool = False,
) -> tuple[str | None, bool]:
    """Resolve effective target_session_id and whether caller supplied a revoked/stale session."""
    effective_target = caller_target_session_id
    binding_revoked_or_stale = False

    if effective_target is None and binding is not None:
        if binding.status == "active" and binding.write_epoch == task.write_epoch:
            effective_target = binding.target_session_id
        else:
            effective_target = None
    elif effective_target is not None:
        if binding is not None and binding.target_session_id == effective_target:
            if binding.status != "active" or binding.write_epoch != task.write_epoch:
                binding_revoked_or_stale = True
        elif prior_epoch_session_used:
            binding_revoked_or_stale = True

    return effective_target, binding_revoked_or_stale


def evaluate_dispatch_policy(
    *,
    task: TaskRecord,
    workspace_path: str | Path,
    channel: str,
    sandbox: str = "read-only",
    mode: str | None = None,
    expected_write_epoch: int | None = None,
    reviewer_snapshot_dir: str | Path | None = None,
    caller_target_session_id: str | None = None,
    binding: SessionBinding | None = None,
    prior_epoch_session_used: bool = False,
    blocking_write: RequestRecord | None = None,
    desktop_readonly_verified: bool = False,
) -> DispatchDecision:
    """Evaluate role, write_epoch, handoff freeze, session authority, and active-writer exclusivity."""
    ws = Path(workspace_path).resolve()
    target_agent = target_agent_for_channel(channel)
    is_owner = target_agent == task.owner_agent
    is_desktop = channel in ("antigravity_mcp_app", "antigravity_desktop_sidecar")

    effective_target, binding_revoked_or_stale = resolve_target_binding(
        caller_target_session_id=caller_target_session_id,
        binding=binding,
        task=task,
        prior_epoch_session_used=prior_epoch_session_used,
    )

    if channel == "codex_app_server":
        if sandbox not in ("read-only", "workspace-write"):
            return DispatchDecision(
                error_code="invalid_sandbox_mode",
                error_message=f"Unsupported Codex sandbox mode: {sandbox!r}.",
                effective_sandbox=sandbox,
                effective_mode=mode,
                readonly=True,
                execution_cwd=ws,
                is_write=False,
                effective_target_session_id=effective_target,
            )
        wants_write = sandbox != "read-only"
    elif channel == "antigravity_acp":
        wants_write = mode in ("accept-edits", "default") or (is_owner and mode != "plan")
    elif is_desktop:
        # Desktop chat/sidecar runs with full desktop session permissions unless read-only isolation is verified.
        wants_write = mode in ("accept-edits", "default") or not (mode == "plan" and desktop_readonly_verified)
    else:
        wants_write = False

    if expected_write_epoch is not None and expected_write_epoch != task.write_epoch:
        return DispatchDecision(
            error_code="stale_write_epoch",
            error_message=(
                f"Stale write_epoch={expected_write_epoch}; task {task.task_id} is at write_epoch={task.write_epoch}."
            ),
            effective_sandbox=sandbox,
            effective_mode=mode,
            readonly=not wants_write,
            execution_cwd=ws,
            is_write=wants_write,
            effective_target_session_id=effective_target,
        )

    if task.status == "handoff_pending" and wants_write:
        return DispatchDecision(
            error_code="handoff_write_frozen",
            error_message=(
                f"Task {task.task_id} is in handoff_pending (write_epoch={task.write_epoch}); writes are frozen."
            ),
            effective_sandbox=sandbox,
            effective_mode=mode,
            readonly=False,
            execution_cwd=ws,
            is_write=True,
            effective_target_session_id=effective_target,
        )

    if not is_owner:
        if channel == "codex_app_server" and sandbox != "read-only":
            return DispatchDecision(
                error_code="write_permission_denied",
                error_message=(
                    f"Agent '{target_agent}' is reviewer (owner='{task.owner_agent}', "
                    f"write_epoch={task.write_epoch}); sandbox='{sandbox}' is forbidden."
                ),
                effective_sandbox=sandbox,
                effective_mode=mode,
                readonly=True,
                execution_cwd=ws,
                is_write=True,
                effective_target_session_id=effective_target,
            )
        if channel == "antigravity_acp" or is_desktop:
            if mode in ("accept-edits", "default"):
                return DispatchDecision(
                    error_code="write_permission_denied",
                    error_message=(
                        f"Agent '{target_agent}' is reviewer (owner='{task.owner_agent}', "
                        f"write_epoch={task.write_epoch}); mode='{mode}' is forbidden."
                    ),
                    effective_sandbox=sandbox,
                    effective_mode=mode,
                    readonly=True,
                    execution_cwd=ws,
                    is_write=True,
                    effective_target_session_id=effective_target,
                )
            if is_desktop and not desktop_readonly_verified:
                return DispatchDecision(
                    error_code="desktop_permission_unverified",
                    error_message=(
                        f"Desktop channel '{channel}' runs with writable host session permissions and "
                        "cannot guarantee read-only reviewer isolation."
                    ),
                    effective_sandbox=sandbox,
                    effective_mode="plan",
                    readonly=True,
                    execution_cwd=ws,
                    is_write=False,
                    effective_target_session_id=effective_target,
                )
            if reviewer_snapshot_dir is None:
                return DispatchDecision(
                    error_code="reviewer_isolation_required",
                    error_message=(
                        f"Channel '{channel}' lacks OS-level read-only sandboxing on this host; "
                        "provide an isolated reviewer_snapshot_dir outside the implementation workspace."
                    ),
                    effective_sandbox=sandbox,
                    effective_mode="plan",
                    readonly=True,
                    execution_cwd=ws,
                    is_write=False,
                    effective_target_session_id=effective_target,
                )
            snap_path = Path(reviewer_snapshot_dir).resolve()
            if not snap_path.exists() or not is_outside_workspace(snap_path, ws):
                return DispatchDecision(
                    error_code="reviewer_isolation_required",
                    error_message=(
                        f"reviewer_snapshot_dir '{snap_path}' must exist strictly outside "
                        f"implementation workspace '{ws}'."
                    ),
                    effective_sandbox=sandbox,
                    effective_mode="plan",
                    readonly=True,
                    execution_cwd=ws,
                    is_write=False,
                    effective_target_session_id=effective_target,
                )
            return DispatchDecision(
                error_code=None,
                error_message=None,
                effective_sandbox="read-only",
                effective_mode="plan",
                readonly=True,
                execution_cwd=snap_path,
                is_write=False,
                effective_target_session_id=effective_target,
            )

        return DispatchDecision(
            error_code=None,
            error_message=None,
            effective_sandbox="read-only",
            effective_mode=mode,
            readonly=True,
            execution_cwd=ws,
            is_write=False,
            effective_target_session_id=effective_target,
        )

    # Owner role
    if is_desktop and mode == "plan" and not desktop_readonly_verified:
        return DispatchDecision(
            error_code="desktop_permission_unverified",
            error_message=(
                f"Desktop channel '{channel}' cannot guarantee read-only 'plan' execution without "
                "verified host read-only isolation."
            ),
            effective_sandbox=sandbox,
            effective_mode=mode,
            readonly=True,
            execution_cwd=ws,
            is_write=False,
            effective_target_session_id=effective_target,
        )
    if wants_write:
        if task.status != "active":
            return DispatchDecision(
                error_code="handoff_write_frozen" if task.status == "handoff_pending" else "task_not_active",
                error_message=f"Task {task.task_id} is in status='{task.status}'; write dispatch is forbidden.",
                effective_sandbox=sandbox,
                effective_mode=mode,
                readonly=False,
                execution_cwd=ws,
                is_write=True,
                effective_target_session_id=effective_target,
            )
        if binding_revoked_or_stale:
            return DispatchDecision(
                error_code="session_authority_revoked",
                error_message=(
                    f"Target session binding was revoked or belongs to an older write_epoch "
                    f"(current={task.write_epoch}); re-bind or start a fresh owner session."
                ),
                effective_sandbox=sandbox,
                effective_mode=mode,
                readonly=False,
                execution_cwd=ws,
                is_write=True,
                effective_target_session_id=effective_target,
            )
        if blocking_write is not None:
            if blocking_write.status in ("dispatching", "sent_awaiting_confirm"):
                return DispatchDecision(
                    error_code="write_turn_in_progress",
                    error_message=(
                        f"Cannot start write request on task {task.task_id}: write request "
                        f"'{blocking_write.request_id}' (epoch={blocking_write.write_epoch}) is still "
                        f"'{blocking_write.status}'."
                    ),
                    effective_sandbox=sandbox,
                    effective_mode=mode,
                    readonly=False,
                    execution_cwd=ws,
                    is_write=True,
                    effective_target_session_id=effective_target,
                )
            return DispatchDecision(
                error_code="unconfirmed_prior_write",
                error_message=(
                    f"Cannot start write request on task {task.task_id}: prior write request "
                    f"'{blocking_write.request_id}' (epoch={blocking_write.write_epoch}) is in "
                    f"'{blocking_write.status}' and completion cannot be confirmed."
                ),
                effective_sandbox=sandbox,
                effective_mode=mode,
                readonly=False,
                execution_cwd=ws,
                is_write=True,
                effective_target_session_id=effective_target,
            )

    eff_readonly = (channel == "codex_app_server" and sandbox == "read-only") or (
        channel == "antigravity_acp" and mode == "plan"
    )
    return DispatchDecision(
        error_code=None,
        error_message=None,
        effective_sandbox=sandbox,
        effective_mode=mode,
        readonly=eff_readonly,
        execution_cwd=ws,
        is_write=wants_write,
        effective_target_session_id=effective_target,
    )
