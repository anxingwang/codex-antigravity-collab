"""Official Antigravity ACP adapter (`agy acp`)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from .base import AdapterOutcome, DispatchBlockedError, DispatchHook, JsonRpcStdioClient


def resolve_agy_binary() -> str:
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.exists():
            return str(candidate)
    found = shutil.which("agy")
    if found:
        return found
    raise FileNotFoundError("Official `agy` CLI binary not found.")


def _extract_acp_reply(events: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for ev in events:
        if ev.get("method") != "session/update":
            continue
        update = ev.get("params", {}).get("update", {})
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content", {})
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                chunks.append(content["text"])
    return "".join(chunks)


def _find_config_option(config_options: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    for item in config_options:
        if item.get("id") == key or item.get("category") == key:
            return item
    return None


class AntigravityAcpAdapter:
    """Drives Antigravity via official `agy acp` stdio JSON-RPC 2.0."""

    def __init__(self, agy_bin: str | None = None, *, extra_args: list[str] | None = None):
        self.agy_bin = agy_bin
        self.extra_args = list(extra_args or [])

    def _spawn(
        self,
        cwd: str,
        *,
        readonly: bool = False,
        denied_requests: list[str] | None = None,
    ) -> JsonRpcStdioClient:
        binary = self.agy_bin or resolve_agy_binary()

        def handler(msg: dict[str, Any]) -> dict[str, Any]:
            method = str(msg.get("method") or "")
            if readonly and denied_requests is not None:
                denied_requests.append(method)
            if method == "session/request_permission" and readonly:
                return {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            return {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32000, "message": "Read-only reviewer denied client capability"},
            }

        return JsonRpcStdioClient(
            [binary, "acp", *self.extra_args],
            cwd=cwd,
            server_request_handler=handler,
        )

    def _initialize(self, client: JsonRpcStdioClient, timeout: float = 20.0) -> dict[str, Any]:
        res, _ = client.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "codex-antigravity-collab", "version": "0.3.0"},
            },
            timeout=timeout,
        )
        if "error" in res:
            raise RuntimeError(str(res["error"]))
        return res.get("result", {})

    def probe_options(self, workspace_path: str | Path, *, timeout: float = 30.0) -> dict[str, Any]:
        cwd = str(Path(workspace_path).resolve())
        client = self._spawn(cwd)
        try:
            init = self._initialize(client, timeout=min(20.0, timeout))
            sess, _ = client.request("session/new", {"cwd": cwd, "mcpServers": []}, timeout=timeout)
            if "error" in sess:
                raise RuntimeError(str(sess["error"]))
            res = sess.get("result", {})
            return {
                "agentInfo": init.get("agentInfo"),
                "sessionId": res.get("sessionId"),
                "models": res.get("models"),
                "configOptions": res.get("configOptions", []),
            }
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
        mode: str | None = None,
        readonly: bool = False,
        timeout_sec: float = 90.0,
        on_dispatched: DispatchHook | None = None,
    ) -> AdapterOutcome:
        cwd = str(Path(workspace_path).resolve())
        denied_requests: list[str] = []
        try:
            client = self._spawn(cwd, readonly=readonly, denied_requests=denied_requests)
        except FileNotFoundError as exc:
            return AdapterOutcome(
                ok=False,
                error_code="agy_cli_not_found",
                error_message=str(exc),
                ambiguous=False,
            )

        session_id = target_session_id
        dispatched = False
        active_model: str | None = None
        active_effort: str | None = None
        phase = "initialize"

        try:
            self._initialize(client, timeout=min(20.0, timeout_sec))

            if target_session_id:
                phase = "session/resume"
                sess_res, _ = client.request(
                    "session/resume",
                    {"sessionId": target_session_id, "cwd": cwd, "mcpServers": []},
                    timeout=min(30.0, timeout_sec),
                )
                if "error" in sess_res:
                    err = sess_res["error"]
                    return AdapterOutcome(
                        ok=False,
                        target_session_id=target_session_id,
                        error_code="target_session_invalid",
                        error_message=err.get("message", str(err)),
                        ambiguous=False,
                    )
            else:
                phase = "session/new"
                sess_res, _ = client.request(
                    "session/new",
                    {"cwd": cwd, "mcpServers": []},
                    timeout=min(30.0, timeout_sec),
                )
                if "error" in sess_res:
                    err = sess_res["error"]
                    msg = str(err.get("message", err))
                    code = "auth_required" if err.get("code") == -32000 else "acp_session_init_failed"
                    return AdapterOutcome(
                        ok=False,
                        error_code=code,
                        error_message=msg,
                        ambiguous=False,
                    )

            result = sess_res.get("result", {})
            session_id = result.get("sessionId") or target_session_id
            config_options: list[dict[str, Any]] = list(result.get("configOptions", []))

            def apply_option(config_id: str, value: str) -> AdapterOutcome | None:
                nonlocal config_options
                set_res, _ = client.request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": config_id, "value": value},
                    timeout=min(20.0, timeout_sec),
                )
                if "error" in set_res:
                    err = set_res["error"]
                    return AdapterOutcome(
                        ok=False,
                        target_session_id=session_id,
                        error_code=f"{config_id}_unavailable",
                        error_message=str(err.get("message", err)),
                        ambiguous=False,
                    )
                config_options = list(set_res.get("result", {}).get("configOptions", config_options))
                opt = _find_config_option(config_options, config_id)
                if opt and opt.get("currentValue") != value:
                    return AdapterOutcome(
                        ok=False,
                        target_session_id=session_id,
                        error_code=f"{config_id}_mismatch",
                        error_message=f"Requested {config_id}={value}, server kept {opt.get('currentValue')}",
                        ambiguous=False,
                    )
                return None

            phase = "session/set_config_option"
            effective_mode = "plan" if readonly else mode
            if model:
                failure = apply_option("model", model)
                if failure is not None:
                    return failure
            if effort:
                failure = apply_option("thought_level", effort)
                if failure is not None:
                    return failure
            if effective_mode:
                failure = apply_option("mode", effective_mode)
                if failure is not None:
                    return failure

            model_opt = _find_config_option(config_options, "model")
            effort_opt = _find_config_option(config_options, "thought_level")
            active_model = model_opt.get("currentValue") if model_opt else model
            active_effort = effort_opt.get("currentValue") if effort_opt else effort

            if on_dispatched is not None:
                on_dispatched(
                    session_id,
                    active_model,
                    active_effort,
                    {"mode": effective_mode or "default", "readonly": readonly, "cwd": cwd},
                )
            dispatched = True
            phase = "session/prompt"

            prompt_res, prompt_events = client.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]},
                timeout=timeout_sec,
            )
            if "error" in prompt_res:
                err = prompt_res["error"]
                return AdapterOutcome(
                    ok=False,
                    target_session_id=session_id,
                    actual_model=active_model,
                    actual_effort=active_effort,
                    error_code="acp_prompt_failed",
                    error_message=str(err.get("message", err)),
                    ambiguous=False,
                    evidence={"sessionId": session_id, "deniedRequests": denied_requests},
                )

            pres = prompt_res.get("result", {})
            reply_text = _extract_acp_reply(prompt_events).strip()
            return AdapterOutcome(
                ok=True,
                target_session_id=session_id,
                actual_model=active_model,
                actual_effort=active_effort,
                reply_text=reply_text,
                evidence={
                    "sessionId": session_id,
                    "stopReason": pres.get("stopReason"),
                    "usage": pres.get("usage"),
                    "mode": effective_mode or "default",
                    "readonly": readonly,
                    "deniedRequests": denied_requests,
                },
            )
        except DispatchBlockedError:
            raise
        except TimeoutError as exc:
            if not dispatched and phase == "session/new":
                hint = (
                    "Timed out during agy acp session/new; check Windows keyring access "
                    "and outbound HTTPS/proxy reachability (HTTP_PROXY/HTTPS_PROXY) to daily-cloudcode-pa.googleapis.com."
                )
                return AdapterOutcome(
                    ok=False,
                    target_session_id=session_id,
                    error_code="acp_session_init_timeout",
                    error_message=f"{exc}. {hint}",
                    ambiguous=False,
                    evidence={"phase": phase},
                )
            return AdapterOutcome(
                ok=False,
                target_session_id=session_id,
                actual_model=active_model or model,
                actual_effort=active_effort or effort,
                error_code="acp_prompt_timeout" if dispatched else "acp_timeout",
                error_message=str(exc),
                ambiguous=dispatched,
                evidence={"phase": phase, "sessionId": session_id, "deniedRequests": denied_requests},
            )
        except Exception as exc:
            return AdapterOutcome(
                ok=False,
                target_session_id=session_id,
                actual_model=active_model or model,
                actual_effort=active_effort or effort,
                error_code="acp_error",
                error_message=str(exc),
                ambiguous=dispatched,
                evidence={"phase": phase, "sessionId": session_id, "deniedRequests": denied_requests},
            )
        finally:
            client.close()
