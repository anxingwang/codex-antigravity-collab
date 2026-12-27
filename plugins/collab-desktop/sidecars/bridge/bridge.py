"""Antigravity Sidecar and local command-line client with project-pinned task authorization."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from uuid import UUID, uuid4


def _state_root() -> Path:
    env_root = os.environ.get("COLLAB_STATE_ROOT")
    if env_root:
        return Path(env_root).resolve()
    base = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else Path.home() / ".local" / "share"
    return base / "codex-antigravity-collab"


ROOT = _state_root() / "desktop"
BRAIN = Path.home() / ".gemini" / "antigravity" / "brain"
STOP_EVENTS = ROOT / "stop-events"
ACTIVE_CASCADE_STATUSES = frozenset({
    "CASCADE_RUN_STATUS_RUNNING",
    "CASCADE_RUN_STATUS_BUSY",
    "CASCADE_RUN_STATUS_CANCELING",
})
ACTIVE_STEP_STATUSES = frozenset({"RUNNING", "IN_PROGRESS", "PENDING", "WAITING"})


def record_stop(event):
    """Record an official Stop event for a pending request in this workspace."""
    if event.get("fullyIdle") is not True:
        return
    workspace_paths = [Path(item).resolve() for item in (event.get("workspacePaths") or []) if item]
    conversation = str(UUID(event["conversationId"]))
    marker = re.search(r"\[Collab bridge receipt ([a-f0-9-]{36})\]$", (event.get("lastUserInput") or "").strip())
    if marker:
        path = STOP_EVENTS / f"{UUID(marker[1])}.json"
        if not path.is_file():
            return
        pending = json.loads(path.read_text(encoding="utf-8"))
        if not any(ws == Path(pending["workspace"]).resolve() for ws in workspace_paths):
            return
        if pending.get("conversation") and pending["conversation"] != conversation:
            return
        write(path, {**pending, "conversation": conversation, "fully_idle": True})
        return
    # Fallback when agentapi sent a system message: match pending stop-event by conversation + workspace.
    if not STOP_EVENTS.is_dir():
        return
    for path in sorted(STOP_EVENTS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            pending = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if pending.get("fully_idle") is True:
            continue
        if pending.get("conversation") != conversation:
            continue
        if not any(ws == Path(pending["workspace"]).resolve() for ws in workspace_paths):
            continue
        write(path, {**pending, "conversation": conversation, "fully_idle": True, "matched_by": "conversation_workspace"})
        break


def _query_conversation_run_state(conversation_id, request_id):
    path = STOP_EVENTS / f"{UUID(request_id)}.json"
    if path.is_file():
        event = json.loads(path.read_text(encoding="utf-8"))
        if event.get("fully_idle") is True and event.get("conversation") == conversation_id:
            return "CASCADE_RUN_STATUS_IDLE"
    return None


def _resolve_src_dir(workspace: str | Path | None) -> Path:
    candidates: list[Path] = []
    env_root = os.environ.get("COLLAB_REPO_ROOT")
    if env_root:
        candidates.append(Path(env_root).resolve() / "src")
    candidates.append(_state_root() / "app" / "src")
    here = Path(__file__).resolve()
    if len(here.parents) > 4:
        candidates.append(here.parents[4] / "src")
    for cand in candidates:
        if (cand / "storage" / "sqlite_store.py").exists():
            return cand
    raise PermissionError(
        "desktop_permission_unverified: unable to locate codex-antigravity-collab src/ for task authorization"
    )


def _load_collab_store(workspace: str | Path, db_path: str | Path | None = None):
    src_dir = _resolve_src_dir(workspace)
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    from adapters.base import DispatchBlockedError
    from storage.sqlite_store import SQLiteCollabStore, default_db_path

    ws = str(Path(workspace).resolve())
    resolved_db = Path(db_path).resolve() if db_path else default_db_path(ws)
    return SQLiteCollabStore(resolved_db), ws, DispatchBlockedError


def bind_project_state(state: Path, workspace: str | Path, db_path: str | Path | None = None) -> dict:
    """Pin this Sidecar state directory strictly to one workspace and SQLite store."""
    ws_resolved = Path(workspace).resolve()
    src_dir = _resolve_src_dir(ws_resolved)
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    from storage.sqlite_store import default_db_path

    resolved_db = Path(db_path).resolve() if db_path else default_db_path(ws_resolved)
    state.mkdir(parents=True, exist_ok=True)
    binding = {
        "project_id": state.name,
        "workspace": str(ws_resolved),
        "db_path": str(resolved_db),
    }
    existing = read_project_binding(state)
    if existing and (
        Path(existing["workspace"]).resolve() != ws_resolved
        or Path(existing["db_path"]).resolve() != resolved_db
    ):
        raise ValueError("Sidecar project is already pinned to another workspace or store")
    write(state / "project_binding.json", binding)
    return binding


def read_project_binding(state: Path) -> dict | None:
    binding_file = state / "project_binding.json"
    if not binding_file.exists():
        return None
    data = json.loads(binding_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("workspace") or not data.get("db_path"):
        return None
    return data


def _authorize_task_dispatch(req, state):
    binding = read_project_binding(state)
    if binding is None:
        raise PermissionError(
            "desktop_permission_unverified: Sidecar worker has no project_binding.json; unscoped dispatch is forbidden"
        )
    bound_ws = Path(binding["workspace"]).resolve()
    bound_db = Path(binding["db_path"]).resolve()

    task_id = req.get("task_id")
    if not task_id:
        raise PermissionError(
            "desktop_permission_unverified: task_id is required; unscoped desktop Sidecar dispatch is forbidden"
        )
    req_ws = req.get("workspace")
    if not req_ws or Path(req_ws).resolve() != bound_ws:
        raise PermissionError(
            f"desktop_permission_unverified: request workspace {req_ws!r} does not match bound project {str(bound_ws)!r}"
        )
    req_db = req.get("db_path")
    if req_db and Path(req_db).resolve() != bound_db:
        raise PermissionError(
            f"desktop_permission_unverified: request db_path {req_db!r} does not match bound store {str(bound_db)!r}"
        )

    store, ws, dispatch_blocked_cls = _load_collab_store(bound_ws, bound_db)
    req_id = str(req.get("request_id") or req["id"])
    rec, action, decision = store.authorize_and_claim_dispatch(
        request_id=req_id,
        task_id=str(task_id),
        direction="codex_to_antigravity",
        channel="antigravity_desktop_sidecar",
        prompt=req["prompt"],
        workspace_path=ws,
        caller_target_session_id=req.get("conversation"),
        requested_model=req.get("model"),
        mode=req.get("mode"),
        expected_write_epoch=req.get("expected_write_epoch"),
        reviewer_snapshot_dir=req.get("reviewer_snapshot_dir"),
        desktop_readonly_verified=False,
    )
    if action == "replay_completed":
        return store, rec, "replay_completed", dispatch_blocked_cls, bound_ws, bound_db
    if action in ("blocked_inflight", "blocked_ambiguous"):
        raise PermissionError(f"duplicate_blocked: request {req_id} is {rec.status}")
    if action == "rejected" or (decision is not None and decision.error_code is not None):
        code = decision.error_code if decision else rec.error_code
        msg = decision.error_message if decision else rec.error_message
        raise PermissionError(f"{code}: {msg}")
    return store, rec, "claimed", dispatch_blocked_cls, bound_ws, bound_db


def write(path, value):
    temp = path.with_name(f".{uuid4().hex}.tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def command():
    wrapper = Path(shutil.which("agentapi") or "")
    if wrapper.suffix.lower() == ".bat":
        match = re.fullmatch(r'@echo off\s+"([^"]+)" agentapi %\*\s*', wrapper.read_text(), re.I)
        if not match:
            raise RuntimeError("Unrecognized Windows agentapi launcher")
        return [match[1], "agentapi"]
    if wrapper.is_file():
        return [str(wrapper)]
    raise RuntimeError("Sidecar host did not provide agentapi")


def steps(conversation):
    path = BRAIN / conversation / ".system_generated" / "logs" / "transcript.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        rows.append(row)
    return rows


def dispatch(req, state):
    store, claimed_rec, claim_state, dispatch_blocked_cls, bound_ws, bound_db = _authorize_task_dispatch(req, state)
    if claim_state == "replay_completed":
        return {
            "status": "reply_observed",
            "conversation": claimed_rec.target_session_id,
            "requested_model": claimed_rec.requested_model or req.get("model"),
            "actual_model": claimed_rec.actual_model,
            "reply": claimed_rec.reply_text,
            "task_id": claimed_rec.task_id,
            "request_id": claimed_rec.request_id,
            "workspace": str(bound_ws),
            "db_path": str(bound_db),
            "write_epoch": claimed_rec.write_epoch,
            "reconciled": True,
        }

    def fail_pre_send(code, msg, exc_cls=ValueError):
        store.mark_failed(
            claimed_rec.request_id,
            ambiguous=False,
            claim_token=claimed_rec.claim_token,
            error_code=code,
            error_message=msg,
        )
        raise exc_cls(msg)

    try:
        api = command()
    except RuntimeError as exc:
        fail_pre_send("sidecar_cli_missing", str(exc), RuntimeError)

    conversation = req.get("conversation")
    prompt = req.get("prompt")
    requested_effort = req.get("effort")
    if not isinstance(prompt, str) or not prompt.strip():
        fail_pre_send("invalid_prompt", "A nonempty prompt is required")
    if conversation:
        conversation = str(UUID(conversation))
        bound = state / f"chat-{conversation}.json"
        if not bound.exists():
            fail_pre_send("target_session_invalid", "Conversation was not created by this project worker")
        if requested_effort:
            fail_pre_send(
                "capability_unsupported",
                "Existing desktop conversation cannot switch effort separately; pass a composite Gemini model ID with allow_model_switch=true",
            )
        bound_model = json.loads(bound.read_text(encoding="utf-8")).get("model")
        explicit_model = req.get("model")
        allow_model_switch = bool(req.get("allow_model_switch"))
        as_user = bool(req.get("as_user"))
        if explicit_model:
            if not allow_model_switch and (not bound_model or explicit_model != bound_model):
                fail_pre_send(
                    "capability_unsupported",
                    "Existing desktop conversation cannot switch model unless allow_model_switch=true",
                )
            if not re.fullmatch(r"gemini-[a-z0-9.-]+", explicit_model):
                fail_pre_send("capability_unsupported", "Supply an exact Gemini model ID")
            model = explicit_model
        else:
            model = None
        if allow_model_switch and model:
            args = ["send-message", "--as-user", f"--model={model}", conversation]
        elif as_user:
            args = ["send-message", "--as-user", conversation]
        else:
            args = ["send-message", conversation]
        key = "sendMessage"
    else:
        if requested_effort:
            fail_pre_send(
                "capability_unsupported",
                "Desktop Sidecar new-conversation does not support separate effort override; use exact composite Gemini model ID",
            )
        model = req.get("model")
        if not isinstance(model, str) or not re.fullmatch(r"gemini-[a-z0-9.-]+", model):
            fail_pre_send("capability_unsupported", "Supply an exact Gemini model ID")
        args = ["new-conversation", f"--model={model}", f"--title=Collab {req['id']}", "--"]
        key = "newConversation"

    try:
        STOP_EVENTS.mkdir(parents=True, exist_ok=True)
        write(STOP_EVENTS / f"{UUID(req['id'])}.json", {"workspace": str(bound_ws), "conversation": conversation})
    except OSError as exc:
        fail_pre_send("sidecar_stop_registration_failed", str(exc), RuntimeError)

    try:
        store.mark_sent_awaiting_confirm(
            claimed_rec.request_id,
            claim_token=claimed_rec.claim_token,
            target_session_id=conversation,
            actual_model=None,
            evidence={"sidecar_channel": "antigravity_desktop_sidecar", "phase": "pre_send"},
            expected_write_epoch=req.get("expected_write_epoch"),
        )
    except dispatch_blocked_cls as exc:
        raise PermissionError(f"{exc.error_code}: {exc}") from exc

    try:
        marked_prompt = f"{prompt}\n\n[Collab bridge receipt {UUID(req['id'])}]"
        result = subprocess.run(api + args + [marked_prompt], capture_output=True, encoding="utf-8", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        store.mark_failed(
            claimed_rec.request_id,
            ambiguous=True,
            claim_token=claimed_rec.claim_token,
            error_code="sidecar_dispatch_ambiguous",
            error_message=str(exc),
        )
        raise

    if result.returncode:
        err = result.stderr.strip() or result.stdout.strip() or "agentapi failed"
        store.mark_failed(
            claimed_rec.request_id,
            ambiguous=True,
            claim_token=claimed_rec.claim_token,
            error_code="sidecar_dispatch_failed",
            error_message=err,
        )
        raise RuntimeError(err)

    payload = json.loads(result.stdout)["response"][key]
    conversation = str(UUID(payload["conversationId"] if key == "newConversation" else payload["recipientId"]))
    if key == "newConversation" or (bool(req.get("allow_model_switch")) and model):
        write(state / f"chat-{conversation}.json", {"model": model})
    try:
        stop_file = STOP_EVENTS / f"{UUID(req['id'])}.json"
        if stop_file.is_file():
            existing_stop = json.loads(stop_file.read_text(encoding="utf-8"))
            if not existing_stop.get("conversation"):
                write(stop_file, {**existing_stop, "conversation": conversation})
    except OSError:
        pass
    store.update_desktop_status(
        claimed_rec.request_id,
        status="sent_awaiting_confirm",
        evidence={
            "sidecar_channel": "antigravity_desktop_sidecar",
            "conversation": conversation,
            "requested_model": model,
            "originating_session_id": req.get("originating_session_id"),
        },
    )
    return {
        "status": "sent",
        "conversation": conversation,
        "requested_model": model,
        "originating_session_id": req.get("originating_session_id"),
        "task_id": claimed_rec.task_id,
        "request_id": claimed_rec.request_id,
        "claim_token": claimed_rec.claim_token,
        "workspace": str(bound_ws),
        "db_path": str(bound_db),
        "write_epoch": claimed_rec.write_epoch,
        "reconciled": False,
    }


def worker(state):
    for folder in ("inbox", "claimed", "receipts"):
        (state / folder).mkdir(parents=True, exist_ok=True)
    while True:
        write(state / "heartbeat.json", {"time": time.time()})
        for path in sorted((state / "inbox").glob("*.json")):
            claimed = state / "claimed" / path.name
            receipt = state / "receipts" / path.name
            if claimed.exists() or receipt.exists():
                continue
            try:
                path.rename(claimed)
            except (FileNotFoundError, FileExistsError):
                continue
            try:
                req = json.loads(claimed.read_text(encoding="utf-8"))
                req["id"] = claimed.stem
                result = dispatch(req, state)
            except (PermissionError, ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                result = {"status": "failed_or_unconfirmed", "error": str(error)}
            write(receipt, result)
        time.sleep(1)


def _reconcile_store_terminal(state: Path, result: dict, receipt_path: Path | None = None):
    if result.get("reconciled"):
        return result
    binding = read_project_binding(state)
    task_id = result.get("task_id")
    request_id = result.get("request_id")
    if not (binding and task_id and request_id):
        return result

    store, ws, _ = _load_collab_store(binding["workspace"], binding["db_path"])
    rec = store.get_request(request_id)
    if rec is None:
        return result

    effective_claim = result.get("claim_token") if rec.claim_token else None
    if effective_claim is None and rec.status == "failed_ambiguous":
        task = store.get_task(task_id)
        expected_epoch = result.get("write_epoch", rec.write_epoch)
        conv = result.get("conversation")
        if (
            task is None
            or task.owner_agent != "antigravity"
            or task.write_epoch != expected_epoch
            or rec.write_epoch != task.write_epoch
        ):
            result["reconciled"] = False
            result["late_settlement_rejected"] = "stale_write_epoch_or_owner"
            return result
        if rec.target_session_id and conv and str(rec.target_session_id) != str(conv):
            result["reconciled"] = False
            result["late_settlement_rejected"] = "target_session_mismatch"
            return result
        for other in store.list_requests(task_id):
            if other.request_id == request_id:
                continue
            if other.status in ("dispatching", "sent_awaiting_confirm") or (
                other.write_epoch == task.write_epoch
                and other.status == "completed"
                and other.created_at > rec.created_at
            ):
                result["reconciled"] = False
                result["late_settlement_rejected"] = "concurrent_writer_conflict"
                return result

    st = result.get("status")
    if st == "reply_observed":
        verified_model = result.get("actual_model")
        conv = result.get("conversation")
        if conv and rec.status != "completed":
            store.upsert_session_binding(
                task_id=task_id,
                agent="antigravity",
                channel="antigravity_desktop_sidecar",
                target_session_id=str(conv),
                workspace_path=ws,
                active_model=verified_model,
                write_epoch=result.get("write_epoch", rec.write_epoch),
                expected_write_epoch=result.get("write_epoch", rec.write_epoch),
                require_active_task=True,
            )
        if rec.status != "completed":
            store.mark_completed(
                request_id,
                reply_text=str(result.get("reply") or ""),
                claim_token=effective_claim,
                target_session_id=conv,
                actual_model=verified_model,
                evidence={
                    "sidecar_channel": "antigravity_desktop_sidecar",
                    "conversation": conv,
                    "requested_model": result.get("requested_model"),
                    "actual_model": verified_model,
                    "model_verified_from_transcript": bool(verified_model),
                    "settled_from_status": rec.status,
                    "completion_source": result.get("completion_source", "stop_event"),
                },
            )
        result["reconciled"] = True
    elif st == "model_mismatch":
        if rec.status in ("dispatching", "sent_awaiting_confirm", "failed_ambiguous"):
            store.mark_failed(
                request_id,
                ambiguous=True,
                claim_token=effective_claim,
                error_code="model_mismatch",
                error_message=f"Sidecar requested '{result.get('requested_model')}' but observed '{result.get('actual_model')}'.",
                target_session_id=result.get("conversation"),
                actual_model=result.get("actual_model"),
                evidence={"requested_model": result.get("requested_model"), "actual_model": result.get("actual_model")},
            )
        result["reconciled"] = True
    elif st in ("failed_or_unconfirmed", "turn_failed"):
        if rec.status in ("dispatching", "sent_awaiting_confirm"):
            store.mark_failed(
                request_id,
                ambiguous=True,
                claim_token=effective_claim,
                error_code=result.get("error_code") or "sidecar_turn_failed",
                error_message=str(result.get("error") or "Sidecar turn failed or unconfirmed"),
                target_session_id=result.get("conversation"),
            )
        result["reconciled"] = True

    if result.get("reconciled") and receipt_path is not None:
        write(receipt_path, result)
    return result


def status(state, request_id, *, confirmed_reply_sha256=None):
    receipt = state / "receipts" / f"{request_id}.json"
    if not receipt.exists():
        return {"status": "claimed_unconfirmed" if (state / "claimed" / receipt.name).exists() else "pending"}
    result = json.loads(receipt.read_text(encoding="utf-8"))
    if result.get("reconciled"):
        return result
    if "conversation" not in result:
        return _reconcile_store_terminal(state, result, receipt)
    req_file = state / "claimed" / receipt.name
    prompt = json.loads(req_file.read_text(encoding="utf-8"))["prompt"]
    turns = steps(result["conversation"])
    start = next((i for i, item in enumerate(turns)
                  if item.get("type") in ("USER_INPUT", "SYSTEM_MESSAGE") and prompt in item.get("content", "")), None)
    if start is None:
        result["reconciled"] = False
        return result

    observed_model = None
    mismatch = False
    has_active_step = False
    last_done_reply = None
    last_done_index = None
    last_error_status = None
    last_error_index = None
    for idx, item in enumerate(turns[start + 1:]):
        if item.get("type") == "USER_INPUT" or (
            item.get("type") == "SYSTEM_MESSAGE" and "[Collab request " in item.get("content", "")
        ):
            break
        if item.get("model"):
            observed_model = item["model"]
            result["actual_model"] = observed_model
            req_model = result.get("requested_model")
            if req_model and observed_model != req_model:
                mismatch = True
        if item.get("status") in ACTIVE_STEP_STATUSES:
            has_active_step = True
        if item.get("type") == "PLANNER_RESPONSE" and item.get("status") == "DONE" and item.get("content"):
            last_done_reply = item["content"]
            last_done_index = idx
        if item.get("status") in ("ERROR", "CANCELLED"):
            last_error_status = item.get("status")
            last_error_index = idx

    has_active_after_last_done = False
    if last_done_index is not None:
        for item in turns[start + 1 + last_done_index + 1:]:
            if item.get("type") == "USER_INPUT" or (
                item.get("type") == "SYSTEM_MESSAGE" and "[Collab request " in item.get("content", "")
            ):
                break
            if item.get("status") in ACTIVE_STEP_STATUSES:
                has_active_after_last_done = True
                break

    run_state = _query_conversation_run_state(result["conversation"], request_id)
    result["run_state"] = run_state
    if last_done_reply is not None:
        result["observed_reply_sha256"] = hashlib.sha256(last_done_reply.encode("utf-8")).hexdigest()
    manually_confirmed = (
        confirmed_reply_sha256 is not None
        and confirmed_reply_sha256 == result.get("observed_reply_sha256")
        and not has_active_step
        and (last_error_index is None or last_done_index > last_error_index)
        and run_state not in ACTIVE_CASCADE_STATUSES
    )
    if confirmed_reply_sha256 is not None and not manually_confirmed:
        result["confirmation_rejected"] = True

    if run_state in ACTIVE_CASCADE_STATUSES or (run_state == "CASCADE_RUN_STATUS_IDLE" and has_active_after_last_done):
        result["status"] = "running_model_mismatch" if mismatch else "running"
        result["reconciled"] = False
        if last_done_reply is not None:
            result["progress_reply"] = last_done_reply
        if last_error_status is not None:
            result["last_step_error"] = last_error_status
        return result

    if run_state != "CASCADE_RUN_STATUS_IDLE" and not manually_confirmed:
        result["status"] = (
            ("running_model_mismatch" if mismatch else "running")
            if has_active_step
            else ("unconfirmed_model_mismatch" if mismatch else "awaiting_confirm")
        )
        result["reconciled"] = False
        result["unconfirmed_reason"] = (
            "run_state_unavailable" if run_state is None else f"non_idle_run_state:{run_state}"
        )
        if last_done_reply is not None:
            result["progress_reply"] = last_done_reply
        if last_error_status is not None:
            result["last_step_error"] = last_error_status
        return result

    if last_done_reply is not None and (last_error_index is None or (last_done_index is not None and last_done_index > last_error_index)):
        result["completion_source"] = "caller_confirmed_desktop_finished" if manually_confirmed else "stop_event"
        result.pop("progress_reply", None)
        result.pop("unconfirmed_reason", None)
        result.pop("last_step_error", None)
        if mismatch:
            result.update(status="model_mismatch", reply=last_done_reply)
        else:
            result.update(status="reply_observed", reply=last_done_reply)
        return _reconcile_store_terminal(state, result, receipt)

    if last_error_status is not None:
        result.pop("unconfirmed_reason", None)
        if last_done_reply is not None:
            result["progress_reply"] = last_done_reply
        if mismatch:
            result.update(status="model_mismatch", error=f"Transcript ended with status={last_error_status}")
        else:
            result.update(status="turn_failed", error=f"Transcript ended with status={last_error_status}")
        return _reconcile_store_terminal(state, result, receipt)

    result["status"] = "unconfirmed_model_mismatch" if mismatch else "awaiting_confirm"
    result["reconciled"] = False
    result["unconfirmed_reason"] = "terminal_reply_not_observed"
    return result


def main():
    if sys.argv[1:] == ["record-stop"]:
        try:
            record_stop(json.load(sys.stdin))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Collab Stop hook: {error}", file=sys.stderr)
        print('{"decision":"allow"}')
        return
    cli = argparse.ArgumentParser()
    cli.add_argument("project", type=UUID)
    subs = cli.add_subparsers(dest="action", required=True)
    w = subs.add_parser("worker")
    w.add_argument("--workspace")
    w.add_argument("--db-path")
    b = subs.add_parser("bind")
    b.add_argument("--workspace", required=True)
    b.add_argument("--db-path")
    send = subs.add_parser("send")
    send.add_argument("prompt")
    send.add_argument("--model")
    send.add_argument("--effort")
    send.add_argument("--conversation", type=UUID)
    send.add_argument("--task-id", required=True)
    send.add_argument("--request-id")
    send.add_argument("--workspace", default=os.getcwd())
    send.add_argument("--db-path")
    send.add_argument("--mode", choices=["default", "accept-edits", "plan"])
    send.add_argument("--expected-write-epoch", type=int)
    send.add_argument("--reviewer-snapshot-dir")
    send.add_argument("--originating-session-id")
    send.add_argument("--as-user", action="store_true")
    send.add_argument("--allow-model-switch", action="store_true")
    get = subs.add_parser("status")
    get.add_argument("id", type=UUID)
    get.add_argument("--confirm-finished", metavar="REPLY_SHA256",
                     help="Attest that the matching reply is final and the desktop turn has stopped")
    args = cli.parse_args()
    state = ROOT / str(args.project)
    if args.action == "bind":
        print(json.dumps(bind_project_state(state, args.workspace, args.db_path), ensure_ascii=True))
    elif args.action == "worker":
        if args.workspace:
            bind_project_state(state, args.workspace, args.db_path)
        worker(state)
    elif args.action == "send":
        request_id = str(uuid4())
        if args.conversation:
            bound = state / f"chat-{args.conversation}.json"
            if not bound.is_file():
                cli.error("The conversation is not registered in this desktop project")
            if args.effort:
                cli.error("capability_unsupported: Existing desktop conversation cannot switch effort separately")
            if args.model:
                bound_model = json.loads(bound.read_text(encoding="utf-8")).get("model") if bound.exists() else None
                if not args.allow_model_switch and (not bound_model or args.model != bound_model):
                    cli.error("capability_unsupported: Existing desktop conversation cannot switch model unless --allow-model-switch is set")
                if not re.fullmatch(r"gemini-[a-z0-9.-]+", args.model):
                    cli.error("capability_unsupported: Supply an exact Gemini model ID")
        else:
            if args.effort:
                cli.error("capability_unsupported: Desktop Sidecar new-conversation does not support separate effort override")
            if not args.model:
                cli.error("--model is required for a new conversation")
        heartbeat = state / "heartbeat.json"
        if not heartbeat.exists() or time.time() - heartbeat.stat().st_mtime > 45:
            cli.error("Desktop Sidecar is offline")
        prompt = f"[Collab request {request_id}] {args.prompt}"
        write(state / "inbox" / f"{request_id}.json", {
            "prompt": prompt,
            "model": args.model,
            "effort": args.effort,
            "conversation": str(args.conversation) if args.conversation else None,
            "task_id": args.task_id,
            "request_id": args.request_id or request_id,
            "workspace": str(Path(args.workspace).resolve()),
            "db_path": args.db_path,
            "mode": args.mode,
            "expected_write_epoch": args.expected_write_epoch,
            "reviewer_snapshot_dir": args.reviewer_snapshot_dir,
            "originating_session_id": args.originating_session_id,
            "as_user": bool(args.as_user or args.allow_model_switch),
            "allow_model_switch": bool(args.allow_model_switch),
        })
        print(request_id)
    else:
        print(json.dumps(status(state, str(args.id), confirmed_reply_sha256=args.confirm_finished), ensure_ascii=True))


if __name__ == "__main__":
    main()
