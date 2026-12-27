"""Core collaboration orchestration service."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from adapters.antigravity_acp import AntigravityAcpAdapter
from adapters.base import AdapterOutcome, DispatchBlockedError
from adapters.codex_app_server import CodexAppServerAdapter
from core.model_selection import (
    ModelSelectionPlan,
    discover_channel_options,
    recommend_model_selection,
)
from core.models import DispatchResult, HandoffRecord, TaskRecord
from core.policy import direction_for_channel, target_agent_for_channel
from core.templates import init_missing_templates
from core.wake_companion import WakeCompanion
from storage.sqlite_store import SQLiteCollabStore, default_db_path, default_workspace_id, utc_now_iso


class CollabService:
    """Transactional coordinator over SQLite store and official client adapters."""

    def __init__(
        self,
        workspace_path: str | Path,
        *,
        db_path: str | Path | None = None,
        codex_adapter: CodexAppServerAdapter | None = None,
        acp_adapter: AntigravityAcpAdapter | None = None,
    ):
        self.workspace_path = str(Path(workspace_path).resolve())
        resolved_db = Path(db_path).resolve() if db_path else default_db_path(self.workspace_path)
        self.store = SQLiteCollabStore(resolved_db)
        self.codex = codex_adapter or CodexAppServerAdapter()
        self.acp = acp_adapter or AntigravityAcpAdapter()
        self.wake_companion = WakeCompanion(
            workspace_path=self.workspace_path,
            store=self.store,
            codex_adapter=codex_adapter,
        )

    def _project_config_path(self) -> Path:
        return self.store.db_path.parent / "project_config.json"

    def get_project_config(self) -> dict[str, Any]:
        expected_id = default_workspace_id(self.workspace_path)
        path = self._project_config_path()
        base: dict[str, Any] = {
            "project_id": expected_id,
            "workspace_path": self.workspace_path,
            "db_path": str(self.store.db_path),
            "auto_delegate": False,
            "originating_session_id": None,
        }
        if path.exists():
            stored = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                base.update(stored)
        return base

    def _save_project_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        path = self._project_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return cfg

    def bind_project(
        self,
        *,
        project_id: str | None = None,
        init_missing: bool = True,
        auto_delegate: bool | None = None,
        originating_session_id: str | None = None,
    ) -> dict[str, Any]:
        expected_id = default_workspace_id(self.workspace_path)
        if project_id and project_id != expected_id:
            raise ValueError(
                f"project_id_mismatch: expected '{expected_id}' for '{self.workspace_path}', got '{project_id}'"
            )
        cfg = self.get_project_config()
        cfg["project_id"] = expected_id
        cfg["workspace_path"] = self.workspace_path
        cfg["db_path"] = str(self.store.db_path)
        if auto_delegate is not None:
            cfg["auto_delegate"] = bool(auto_delegate)
        if originating_session_id is not None:
            cfg["originating_session_id"] = originating_session_id
        self._save_project_config(cfg)
        templates = init_missing_templates(self.workspace_path) if init_missing else None
        return {**cfg, "templates": templates}

    def set_project_switch(
        self,
        *,
        auto_delegate: bool,
        originating_session_id: str | None = None,
    ) -> dict[str, Any]:
        cfg = self.get_project_config()
        cfg["auto_delegate"] = bool(auto_delegate)
        if originating_session_id is not None:
            cfg["originating_session_id"] = originating_session_id
        return self._save_project_config(cfg)

    def evaluate_auto_delegate(self, task_id: str) -> dict[str, Any]:
        cfg = self.get_project_config()
        reqs = self.store.list_requests(task_id)
        inflight = [r.request_id for r in reqs if r.is_write and r.status in ("dispatching", "sent_awaiting_confirm")]
        ambiguous = [r.request_id for r in reqs if r.is_write and r.status == "failed_ambiguous"]
        if inflight or ambiguous:
            return {
                "auto_delegate": bool(cfg.get("auto_delegate", False)),
                "should_auto_delegate": False,
                "codex_can_continue_write_scope": False,
                "inflight_requests": inflight,
                "ambiguous_requests": ambiguous,
                "reason": "existing_inflight_or_unconfirmed_write",
            }
        if not cfg.get("auto_delegate", False):
            return {
                "auto_delegate": False,
                "should_auto_delegate": False,
                "codex_can_continue_write_scope": True,
                "inflight_requests": [],
                "ambiguous_requests": [],
                "reason": "project_auto_delegate_disabled",
            }
        return {
            "auto_delegate": True,
            "should_auto_delegate": True,
            "codex_can_continue_write_scope": True,
            "inflight_requests": [],
            "ambiguous_requests": [],
            "reason": "project_auto_delegate_enabled",
        }

    def wake_pending(self, *, request_ids: list[str] | None = None) -> list[dict[str, Any]]:
        return self.wake_companion.process_once(request_ids=request_ids)

    def get_pending_notifications(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return self.wake_companion.list_notifications(status=status)

    def probe_channel_models(self, channel: str) -> dict[str, Any]:
        return discover_channel_options(
            channel,
            self.workspace_path,
            codex_adapter=self.codex,
            acp_adapter=self.acp,
        )

    def _model_cache_path(self, channel: str) -> Path:
        return self.store.db_path.parent / f"model_cache_{channel}.json"

    def get_cached_models(self, channel: str = "antigravity_desktop_sidecar") -> dict[str, Any]:
        path = self._model_cache_path(channel)
        if not path.exists():
            return {
                "channel": channel,
                "status": "empty",
                "last_refresh_status": "never",
                "last_refresh_error": None,
                "refreshed_at": None,
                "source": None,
                "models": [],
                "efforts": [],
            }
        return json.loads(path.read_text(encoding="utf-8"))

    def refresh_models(self, channel: str = "antigravity_desktop_sidecar") -> dict[str, Any]:
        path = self._model_cache_path(channel)
        prev = self.get_cached_models(channel)
        now_iso = utc_now_iso()
        try:
            probed = self.probe_channel_models(channel)
            models = list(probed.get("models") or [])
            gemini_models = [m for m in models if str(m.get("id") or "").startswith("gemini-")]
            snapshot = {
                "channel": channel,
                "source": probed.get("source", f"{channel}_probe"),
                "refreshed_at": now_iso,
                "refreshed_at_epoch": int(time.time()),
                "last_refresh_attempt_at": now_iso,
                "status": "ok",
                "last_refresh_status": "ok",
                "last_refresh_error": None,
                "catalog_status": probed.get("catalog_status", "available" if models else "empty"),
                "catalog_message": probed.get("catalog_message"),
                "agentInfo": probed.get("agentInfo"),
                "models": models,
                "gemini_models": gemini_models,
                "desktop_models": list(probed.get("desktop_models") or (gemini_models if channel == "antigravity_desktop_sidecar" else [])),
                "efforts": list(probed.get("efforts") or []),
                "capabilities": probed.get("capabilities"),
            }
        except Exception as exc:
            snapshot = {
                **prev,
                "channel": channel,
                "last_refresh_attempt_at": now_iso,
                "last_refresh_status": "error",
                "last_refresh_error": str(exc),
                "status": "stale_cached" if prev.get("models") else "error",
            }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return snapshot

    def recommend_model(
        self,
        *,
        channel: str,
        task_tier: str = "standard",
        explicit_model: str | None = None,
        explicit_effort: str | None = None,
        task_id: str | None = None,
        target_session_id: str | None = None,
        probe_discovery: bool = True,
        use_cache: bool = False,
    ) -> ModelSelectionPlan:
        discovered: dict[str, Any] | None = None
        if probe_discovery and channel in ("codex_app_server", "antigravity_acp"):
            discovered = self.probe_channel_models(channel)
        elif channel == "antigravity_desktop_sidecar":
            cached_ds = self.get_cached_models("antigravity_desktop_sidecar")
            cached_acp = self.get_cached_models("antigravity_acp")
            desktop_list = cached_ds.get("models") or cached_acp.get("desktop_models") or []
            if desktop_list:
                discovered = {
                    "channel": channel,
                    "probed": True,
                    "source": "cache",
                    "refreshed_at": cached_ds.get("refreshed_at") or cached_acp.get("refreshed_at"),
                    "models": desktop_list,
                    "efforts": cached_ds.get("efforts") or cached_acp.get("efforts") or [],
                }
            elif probe_discovery:
                try:
                    discovered = self.probe_channel_models("antigravity_desktop_sidecar")
                except Exception:
                    discovered = None
        elif use_cache:
            cached = self.get_cached_models(channel)
            if cached.get("models"):
                discovered = {
                    "channel": channel,
                    "probed": True,
                    "source": "cache",
                    "refreshed_at": cached.get("refreshed_at"),
                    "models": cached.get("models") or [],
                    "efforts": cached.get("efforts") or [],
                }

        existing_session_id = target_session_id
        existing_model: str | None = None
        if task_id and channel in ("codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"):
            agent = target_agent_for_channel(channel)
            binding = self.store.get_session_binding(task_id, agent, channel)
            if target_session_id is None:
                if binding and binding.status == "active":
                    existing_session_id = binding.target_session_id
                    existing_model = binding.active_model
            elif binding and binding.status == "active" and binding.target_session_id == target_session_id:
                existing_model = binding.active_model
            else:
                existing_model = self.store.get_session_actual_model(task_id, target_session_id)

        return recommend_model_selection(
            channel=channel,
            task_tier=task_tier,
            discovered=discovered,
            explicit_model=explicit_model,
            explicit_effort=explicit_effort,
            existing_session_id=existing_session_id,
            existing_session_model=existing_model,
        )

    def create_or_get_task(self, task_id: str, title: str, owner_agent: str) -> TaskRecord:
        return self.store.create_or_get_task(task_id, self.workspace_path, title, owner_agent)

    def begin_handoff(
        self,
        *,
        task_id: str,
        from_agent: str,
        to_agent: str,
        baseline_ref: str | None = None,
    ) -> tuple[TaskRecord, HandoffRecord]:
        return self.store.begin_handoff(
            task_id=task_id,
            from_agent=from_agent,
            to_agent=to_agent,
            baseline_ref=baseline_ref,
        )

    def confirm_handoff(
        self,
        *,
        task_id: str,
        new_owner: str,
        baseline_ref: str | None = None,
    ) -> tuple[TaskRecord, HandoffRecord]:
        return self.store.confirm_handoff(
            task_id=task_id,
            new_owner=new_owner,
            baseline_ref=baseline_ref,
        )

    def send_request(
        self,
        *,
        task_id: str,
        request_id: str,
        channel: str,
        prompt: str,
        target_session_id: str | None = None,
        in_reply_to: str | None = None,
        requested_model: str | None = None,
        requested_effort: str | None = None,
        sandbox: str = "read-only",
        mode: str | None = None,
        expected_write_epoch: int | None = None,
        reviewer_snapshot_dir: str | Path | None = None,
        timeout_sec: float = 90.0,
        auto_select_model: bool = False,
        task_tier: str = "standard",
        strict_model_check: bool = False,
        originating_session_id: str | None = None,
    ) -> DispatchResult:
        target_agent = target_agent_for_channel(channel)
        direction = direction_for_channel(channel)

        selection_meta: dict[str, Any] | None = None
        if auto_select_model or strict_model_check:
            cached = self.get_cached_models(channel) if (auto_select_model and not strict_model_check) else None
            has_cache = bool(cached and cached.get("models"))
            plan = self.recommend_model(
                channel=channel,
                task_tier=task_tier,
                explicit_model=requested_model,
                explicit_effort=requested_effort,
                task_id=task_id,
                target_session_id=target_session_id,
                probe_discovery=strict_model_check or (requested_model is None and not has_cache),
                use_cache=has_cache,
            )
            requested_model = plan.requested_model
            requested_effort = plan.requested_effort
            selection_meta = {
                "selection_mode": plan.selection_mode,
                "selection_reason": plan.selection_reason,
                "requested_model": plan.requested_model,
                "requested_effort": plan.requested_effort,
                "pool_used": plan.pool_used,
            }

        rec, action, decision = self.store.authorize_and_claim_dispatch(
            request_id=request_id,
            task_id=task_id,
            direction=direction,
            channel=channel,
            prompt=prompt,
            workspace_path=self.workspace_path,
            caller_target_session_id=target_session_id,
            in_reply_to=in_reply_to,
            requested_model=requested_model,
            requested_effort=requested_effort,
            sandbox=sandbox,
            mode=mode,
            expected_write_epoch=expected_write_epoch,
            reviewer_snapshot_dir=reviewer_snapshot_dir,
            desktop_readonly_verified=False,
        )
        if action == "replay_completed":
            return DispatchResult(request=rec, idempotent_replay=True)
        if action in ("blocked_inflight", "blocked_ambiguous"):
            return DispatchResult(request=rec, duplicate_blocked=True)
        if action == "rejected":
            return DispatchResult(request=rec)

        assert decision is not None
        eff_originating = originating_session_id
        if eff_originating is None and channel in ("antigravity_acp", "antigravity_desktop_sidecar"):
            eff_originating = self.get_project_config().get("originating_session_id")
        if eff_originating:
            self.wake_companion.register(
                request_id=request_id,
                task_id=task_id,
                originating_session_id=str(eff_originating),
            )
        claim_token = rec.claim_token

        def on_dispatched(
            session_id: str | None,
            actual_model: str | None,
            actual_effort: str | None,
            evidence: dict[str, Any],
        ) -> None:
            merged_evidence = dict(evidence)
            if selection_meta:
                merged_evidence["model_selection"] = selection_meta
            self.store.mark_sent_awaiting_confirm(
                request_id,
                claim_token=claim_token,
                target_session_id=session_id,
                actual_model=actual_model,
                actual_effort=actual_effort,
                evidence=merged_evidence,
                expected_write_epoch=expected_write_epoch,
            )

        if channel == "codex_app_server":
            try:
                outcome = self.codex.send_prompt(
                    workspace_path=self.workspace_path,
                    prompt=prompt,
                    target_session_id=decision.effective_target_session_id,
                    model=requested_model,
                    effort=requested_effort,
                    sandbox=decision.effective_sandbox,
                    timeout_sec=timeout_sec,
                    on_dispatched=on_dispatched,
                )
            except DispatchBlockedError as exc:
                return DispatchResult(request=exc.request)
            if selection_meta:
                outcome.evidence["model_selection"] = selection_meta
            return self._finalize_backend_outcome(
                task_id, request_id, target_agent, channel, claim_token, rec.write_epoch, outcome
            )

        if channel == "antigravity_acp":
            try:
                outcome = self.acp.send_prompt(
                    workspace_path=decision.execution_cwd,
                    prompt=prompt,
                    target_session_id=decision.effective_target_session_id,
                    model=requested_model,
                    effort=requested_effort,
                    mode=decision.effective_mode,
                    readonly=decision.readonly,
                    timeout_sec=timeout_sec,
                    on_dispatched=on_dispatched,
                )
            except DispatchBlockedError as exc:
                return DispatchResult(request=exc.request)
            if selection_meta:
                outcome.evidence["model_selection"] = selection_meta
            return self._finalize_backend_outcome(
                task_id, request_id, target_agent, channel, claim_token, rec.write_epoch, outcome
            )

        raise ValueError(f"Unsupported channel: {channel}")

    def _finalize_backend_outcome(
        self,
        task_id: str,
        request_id: str,
        target_agent: str,
        channel: str,
        claim_token: str | None,
        request_write_epoch: int,
        outcome: AdapterOutcome,
    ) -> DispatchResult:
        if "model_selection" in outcome.evidence and isinstance(outcome.evidence["model_selection"], dict):
            outcome.evidence["model_selection"] = {
                **outcome.evidence["model_selection"],
                "actual_model": outcome.actual_model,
                "actual_effort": outcome.actual_effort,
            }
        if outcome.ok:
            if outcome.target_session_id:
                self.store.upsert_session_binding(
                    task_id=task_id,
                    agent=target_agent,
                    channel=channel,
                    target_session_id=outcome.target_session_id,
                    workspace_path=self.workspace_path,
                    active_model=outcome.actual_model,
                    active_effort=outcome.actual_effort,
                    write_epoch=request_write_epoch,
                    expected_write_epoch=request_write_epoch,
                    require_active_task=True,
                )
            completed = self.store.mark_completed(
                request_id,
                reply_text=outcome.reply_text or "",
                claim_token=claim_token,
                target_session_id=outcome.target_session_id,
                actual_model=outcome.actual_model,
                actual_effort=outcome.actual_effort,
                evidence=outcome.evidence,
            )
            return DispatchResult(request=completed)

        failed = self.store.mark_failed(
            request_id,
            ambiguous=outcome.ambiguous,
            claim_token=claim_token,
            error_code=outcome.error_code or "adapter_failed",
            error_message=outcome.error_message or "Adapter execution failed.",
            target_session_id=outcome.target_session_id,
            actual_model=outcome.actual_model,
            actual_effort=outcome.actual_effort,
            evidence=outcome.evidence,
        )
        return DispatchResult(request=failed)
