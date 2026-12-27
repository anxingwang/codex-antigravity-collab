"""Official Codex App Server adapter (`codex app-server --stdio`)."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any

from .base import AdapterOutcome, DispatchBlockedError, DispatchHook, JsonRpcStdioClient

VALID_SANDBOX_MODES = frozenset({"read-only", "workspace-write"})


def _build_sandbox_policy(sandbox: str, cwd: str) -> dict[str, Any]:
    if sandbox == "read-only":
        return {"type": "readOnly", "networkAccess": False}
    if sandbox == "workspace-write":
        return {"type": "workspaceWrite", "writableRoots": [cwd], "networkAccess": False}
    raise ValueError(f"Unsupported sandbox mode: {sandbox!r}")


def _is_read_only_sandbox(server_sandbox: Any) -> bool:
    return isinstance(server_sandbox, dict) and server_sandbox.get("type") == "readOnly"


def resolve_codex_binary() -> str:
    for candidate in ("codex.cmd", "codex.exe", "codex"):
        found = shutil.which(candidate)
        if found:
            return found
    raise FileNotFoundError("Official `codex` CLI binary not found in PATH.")


class CodexAppServerAdapter:
    """Drives Codex via official `codex app-server --stdio` JSON-RPC 2.0."""

    def __init__(self, codex_bin: str | None = None):
        self.codex_bin = codex_bin

    def _spawn(self, cwd: str) -> JsonRpcStdioClient:
        binary = self.codex_bin or resolve_codex_binary()
        return JsonRpcStdioClient([binary, "app-server", "--stdio"], cwd=cwd)

    def _initialize(self, client: JsonRpcStdioClient, timeout: float = 20.0) -> dict[str, Any]:
        res, _ = client.request(
            "initialize",
            {"clientInfo": {"name": "codex-antigravity-collab", "version": "0.3.0"}},
            timeout=timeout,
        )
        if "error" in res:
            raise RuntimeError(str(res["error"]))
        client.notify("initialized")
        return res.get("result", {})

    def list_models(self, workspace_path: str | Path, *, timeout: float = 20.0) -> list[dict[str, Any]]:
        client = self._spawn(str(Path(workspace_path).resolve()))
        try:
            self._initialize(client, timeout=timeout)
            res, _ = client.request("model/list", {}, timeout=timeout)
            if "error" in res:
                raise RuntimeError(str(res["error"]))
            return list(res.get("result", {}).get("data", []))
        finally:
            client.close()

    def send_prompt(
        self,
        *,
        workspace_path: str | Path,
        prompt: str,
        target_session_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        sandbox: str = "read-only",
        timeout_sec: float = 90.0,
        on_dispatched: DispatchHook | None = None,
    ) -> AdapterOutcome:
        if sandbox not in VALID_SANDBOX_MODES:
            return AdapterOutcome(
                ok=False,
                target_session_id=target_session_id,
                error_code="invalid_sandbox_mode",
                error_message=f"Unsupported Codex sandbox mode: {sandbox!r}.",
                ambiguous=False,
            )

        cwd = str(Path(workspace_path).resolve())
        sandbox_policy = _build_sandbox_policy(sandbox, cwd)
        try:
            client = self._spawn(cwd)
        except FileNotFoundError as exc:
            return AdapterOutcome(
                ok=False,
                error_code="codex_cli_not_found",
                error_message=str(exc),
                ambiguous=False,
            )

        thread_id = target_session_id
        turn_id: str | None = None
        dispatched = False
        resumed = bool(target_session_id)
        try:
            self._initialize(client, timeout=min(20.0, timeout_sec))

            if target_session_id:
                resume_params: dict[str, Any] = {
                    "threadId": target_session_id,
                    "cwd": cwd,
                    "approvalPolicy": "never",
                    "sandbox": sandbox,
                }
                if model:
                    resume_params["model"] = model
                res, _ = client.request(
                    "thread/resume",
                    resume_params,
                    timeout=min(20.0, timeout_sec),
                )
                if "error" in res:
                    err = res["error"]
                    return AdapterOutcome(
                        ok=False,
                        target_session_id=target_session_id,
                        error_code="target_session_invalid",
                        error_message=err.get("message", str(err)),
                        ambiguous=False,
                    )
            else:
                start_params: dict[str, Any] = {
                    "cwd": cwd,
                    "approvalPolicy": "never",
                    "sandbox": sandbox,
                }
                if model:
                    start_params["model"] = model
                res, _ = client.request("thread/start", start_params, timeout=min(20.0, timeout_sec))
                if "error" in res:
                    err = res["error"]
                    return AdapterOutcome(
                        ok=False,
                        error_code="thread_start_failed",
                        error_message=err.get("message", str(err)),
                        ambiguous=False,
                    )

            result_obj = res.get("result", {})
            thread_obj = result_obj.get("thread", {})
            thread_id = thread_obj.get("id") or thread_id
            active_model = result_obj.get("model") or thread_obj.get("model") or model
            active_effort = effort or result_obj.get("reasoningEffort")
            server_sandbox = result_obj.get("sandbox")
            server_approval = result_obj.get("approvalPolicy")
            model_provider = result_obj.get("modelProvider")

            if sandbox == "read-only" and not _is_read_only_sandbox(server_sandbox):
                return AdapterOutcome(
                    ok=False,
                    target_session_id=thread_id,
                    actual_model=active_model,
                    actual_effort=active_effort,
                    error_code="read_only_enforcement_failed",
                    error_message=(
                        f"Codex server did not confirm readOnly sandbox policy (got {server_sandbox!r})."
                    ),
                    ambiguous=False,
                    evidence={
                        "threadId": thread_id,
                        "sandbox": sandbox,
                        "sandboxPolicy": sandbox_policy,
                        "serverSandbox": server_sandbox,
                        "resumed": resumed,
                    },
                )

            turn_params: dict[str, Any] = {
                "threadId": thread_id,
                "input": [{"type": "text", "text": prompt}],
                "cwd": cwd,
                "approvalPolicy": "never",
                "sandboxPolicy": sandbox_policy,
            }
            if model:
                turn_params["model"] = model
            if effort:
                turn_params["effort"] = effort

            dispatch_evidence: dict[str, Any] = {
                "sandbox": sandbox,
                "sandboxPolicy": sandbox_policy,
                "serverSandbox": server_sandbox,
                "approvalPolicy": "never",
                "serverApprovalPolicy": server_approval,
                "modelProvider": model_provider,
                "resumed": resumed,
            }
            # Persist checkpoint right before dispatching turn/start so crashes/timeouts stay non-retryable.
            if on_dispatched is not None:
                on_dispatched(thread_id, active_model, active_effort, dispatch_evidence)
            dispatched = True

            turn_res, early_events = client.request("turn/start", turn_params, timeout=min(20.0, timeout_sec))
            if "error" in turn_res:
                err = turn_res["error"]
                return AdapterOutcome(
                    ok=False,
                    target_session_id=thread_id,
                    actual_model=active_model,
                    actual_effort=active_effort,
                    error_code="turn_start_failed",
                    error_message=err.get("message", str(err)),
                    ambiguous=False,
                )
            turn_id = turn_res.get("result", {}).get("turn", {}).get("id")

            messages: list[str] = []
            deadline = time.monotonic() + timeout_sec
            pending = list(early_events)

            while True:
                if pending:
                    ev = pending.pop(0)
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Timeout after {timeout_sec:.1f}s waiting for turn/completed")
                    ev = client.next_notification(timeout=remaining)

                method = ev.get("method")
                params = ev.get("params", {})
                if method == "model/rerouted":
                    if params.get("toModel"):
                        active_model = str(params["toModel"])
                elif method == "item/completed":
                    item = params.get("item", {})
                    if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                        messages.append(item["text"])
                elif method == "turn/completed":
                    turn = params.get("turn", {})
                    if turn_id and turn.get("id") and turn.get("id") != turn_id:
                        continue
                    status = turn.get("status")
                    if status == "completed":
                        if not messages:
                            for item in turn.get("items", []):
                                if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                                    messages.append(item["text"])
                        return AdapterOutcome(
                            ok=True,
                            target_session_id=thread_id,
                            actual_model=active_model,
                            actual_effort=active_effort,
                            reply_text="\n".join(messages).strip(),
                            evidence={
                                "threadId": thread_id,
                                "turnId": turn.get("id") or turn_id,
                                "durationMs": turn.get("durationMs"),
                                "sandbox": sandbox,
                                "sandboxPolicy": sandbox_policy,
                                "serverSandbox": server_sandbox,
                                "approvalPolicy": "never",
                                "serverApprovalPolicy": server_approval,
                                "modelProvider": model_provider,
                                "resumed": resumed,
                            },
                        )

                    err_obj = turn.get("error") or {}
                    err_msg = str(err_obj.get("message") or f"Turn ended with status={status}")
                    is_model_err = "model_not_found" in err_msg or "model_not_in_accessible_catalog" in err_msg
                    return AdapterOutcome(
                        ok=False,
                        target_session_id=thread_id,
                        actual_model=active_model,
                        actual_effort=effort,
                        error_code="model_unavailable" if is_model_err else f"turn_{status or 'failed'}",
                        error_message=err_msg,
                        ambiguous=False if is_model_err else False,
                        evidence={"threadId": thread_id, "turnId": turn.get("id") or turn_id},
                    )
        except DispatchBlockedError:
            raise
        except TimeoutError as exc:
            return AdapterOutcome(
                ok=False,
                target_session_id=thread_id,
                actual_model=model,
                actual_effort=effort,
                error_code="turn_timeout" if dispatched else "session_init_timeout",
                error_message=str(exc),
                ambiguous=dispatched,
                evidence={"threadId": thread_id, "turnId": turn_id},
            )
        except Exception as exc:
            return AdapterOutcome(
                ok=False,
                target_session_id=thread_id,
                actual_model=model,
                actual_effort=effort,
                error_code="app_server_error",
                error_message=str(exc),
                ambiguous=dispatched,
                evidence={"threadId": thread_id, "turnId": turn_id},
            )
        finally:
            client.close()
