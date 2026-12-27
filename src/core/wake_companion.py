"""Local background wake companion for authoritative receipt delivery with deduplication."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

from adapters.base import AdapterOutcome
from adapters.codex_app_server import CodexAppServerAdapter
from core.models import TERMINAL_SUCCESS_STATUSES
from storage.sqlite_store import SQLiteCollabStore, utc_now_iso

AUTHORITATIVE_TERMINAL_STATUSES = TERMINAL_SUCCESS_STATUSES | frozenset({"failed_retryable"})
INLINE_RECEIPT_MAX_BYTES = 12 * 1024
MANIFEST_PREVIEW_CHARS = 3500


def _resolve_codex_command() -> list[str] | None:
    """Resolve Codex CLI bypassing Windows .cmd wrappers so multi-line UTF-8 messages never pass through cmd.exe."""
    explicit = os.environ.get("CODEX_APP_RUNTIME_CLI_PATH")
    if explicit and Path(explicit).is_file():
        return [explicit]
    exe = shutil.which("codex.exe" if sys.platform == "win32" else "codex")
    if exe and not exe.lower().endswith((".cmd", ".bat")):
        return [exe]
    found = shutil.which("codex")
    if sys.platform == "win32":
        if found and found.lower().endswith((".cmd", ".bat")):
            shim_dir = Path(found).resolve().parent
            for native in sorted((shim_dir / "node_modules" / "@openai").glob("**/codex.exe")):
                if native.is_file():
                    return [str(native)]
            js_entry = shim_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            node_exe = shim_dir / "node.exe"
            node_cmd = str(node_exe) if node_exe.is_file() else shutil.which("node.exe") or shutil.which("node")
            if js_entry.is_file() and node_cmd:
                return [node_cmd, str(js_entry)]
        bundled = _codex_home() / "plugins" / ".plugin-appserver" / "codex.exe"
        if bundled.is_file():
            return [str(bundled)]
    if found:
        return [found]
    return None


def _resolve_codex_executable() -> str | None:
    cmd = _resolve_codex_command()
    return cmd[0] if cmd else None


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).resolve()


def _codex_thread_rollout(thread_id: str, workspace_path: str | Path) -> Path | None:
    """Look up the Codex Desktop thread rollout path in ~/.codex/state_5.sqlite (read-only)."""
    database = _codex_home() / "state_5.sqlite"
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            row = db.execute("SELECT cwd, rollout_path FROM threads WHERE id = ?", (thread_id,)).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if not row or not row[0] or not row[1]:
        return None
    try:
        if not Path(workspace_path).resolve().samefile(Path(row[0])):
            return None
    except OSError:
        return None
    rollout = Path(row[1])
    return rollout if rollout.is_file() else None


def is_codex_thread_idle(thread_id: str, workspace_path: str | Path) -> bool | None:
    """Return True if the Codex Desktop thread has no active turn, False if busy, None if unknown."""
    rollout = _codex_thread_rollout(thread_id, workspace_path)
    if rollout is None:
        return None
    active_turn: str | None = None
    saw_any = False
    try:
        with rollout.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") != "event_msg":
                    continue
                data = event.get("payload") or {}
                turn = data.get("turn_id")
                if not turn:
                    continue
                ev_type = data.get("type")
                if ev_type == "task_started":
                    active_turn = turn
                    saw_any = True
                elif ev_type in ("task_complete", "turn_aborted") and turn == active_turn:
                    active_turn = None
                    saw_any = True
    except OSError:
        return None
    if not saw_any:
        return True
    return active_turn is None


def _extract_receipt_manifest(reply_text: str) -> str:
    """Extract the top Receipt Manifest section when available, else return leading preview."""
    text = reply_text.strip()
    if len(text) <= MANIFEST_PREVIEW_CHARS:
        return text
    # Try to preserve complete top section up to a major heading after the manifest.
    heading = re.search(r"\n##\s+(?!.*(回执说明|Receipt Manifest))", text[400:MANIFEST_PREVIEW_CHARS])
    if heading:
        return text[: 400 + heading.start()].strip()
    return text[:MANIFEST_PREVIEW_CHARS].rstrip() + "\n...（以上为前部回执说明预览）"


def save_full_receipt_file(
    *,
    store_dir: Path,
    request_id: str,
    task_id: str,
    status: str,
    actual_model: str | None,
    requested_model: str | None,
    conversation: str | None,
    sidecar_receipt_id: str | None,
    reply_text: str,
) -> Path:
    """Persist the 100% untruncated Antigravity reply for reliable Codex verification."""
    receipts_dir = store_dir / "full_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", request_id)
    path = receipts_dir / f"{safe_id}.md"
    header = (
        f"# Antigravity 完整交付回执 | {request_id}\n\n"
        f"- task_id: `{task_id}`\n"
        f"- receipt_id: `{sidecar_receipt_id or ''}`\n"
        f"- conversation: `{conversation or ''}`\n"
        f"- status: `{status}`\n"
        f"- requested_model: `{requested_model or ''}`\n"
        f"- actual_model: `{actual_model or ''}`\n\n"
        "---\n\n"
    )
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(header + reply_text, encoding="utf-8")
    tmp.replace(path)
    return path


def build_desktop_wake_message(
    *,
    request_id: str,
    task_id: str,
    status: str,
    actual_model: str | None,
    requested_model: str | None,
    error_code: str | None,
    error_message: str | None,
    reply_text: str | None,
    sidecar_receipt_id: str | None = None,
    conversation: str | None = None,
    full_receipt_file: Path | None = None,
    workspace_path: str | None = None,
) -> str:
    """Build full-fidelity wake prompt for Codex Desktop: <=12KB inline full text, >12KB manifest + file path."""
    body = (reply_text or error_message or "").strip()
    meta_lines = [
        "[Antigravity 交付回执｜本回合仅用于独立验收，严禁二次自动派工]",
        f"- task_id: {task_id}",
        f"- request_id: {request_id}",
    ]
    if sidecar_receipt_id:
        meta_lines.append(f"- receipt_id: {sidecar_receipt_id}")
    if conversation:
        meta_lines.append(f"- conversation: {conversation}")
    meta_lines.append(f"- status: {status}")
    if requested_model or actual_model:
        meta_lines.append(f"- model: requested={requested_model or 'keep'} / actual={actual_model or 'unknown'}")
    if error_code:
        meta_lines.append(f"- error_code: {error_code}")
    if full_receipt_file:
        meta_lines.append(f"- full_receipt_file: {full_receipt_file}")

    body_bytes = len(body.encode("utf-8"))
    if body_bytes <= INLINE_RECEIPT_MAX_BYTES:
        meta_lines.append(
            "- verification_instruction: 以下为 Antigravity 100% 完整未截断回复。请对照原始文献/数据/代码独立核验关键证据与不确定项后再向用户汇报。"
        )
        return "\n".join(meta_lines) + "\n\n--- Antigravity 完整回复 ---\n" + body

    manifest_preview = _extract_receipt_manifest(body)
    receipt_hint = (
        f"调用 collab_desktop_receipt(workspace={workspace_path!r}, receipt_id={sidecar_receipt_id!r}) 或直接读取文件 {full_receipt_file}"
        if sidecar_receipt_id and full_receipt_file
        else f"直接读取完整回执文件 {full_receipt_file}"
    )
    meta_lines.append(
        f"- verification_instruction: 完整回复共 {body_bytes} 字节（超过 12 KB），已 100% 完整落盘未截断。验收前请务必先 {receipt_hint} 阅读全文，切勿仅凭下方顶部回执说明下结论。"
    )
    return "\n".join(meta_lines) + "\n\n--- 顶部回执说明预览 ---\n" + manifest_preview


def queue_codex_receipt(*, workspace_path: str, prompt: str, target_session_id: str) -> AdapterOutcome:
    """Enqueue directly onto the originating Codex Desktop thread without acquiring a second writer."""
    try:
        thread_id = str(UUID(target_session_id))
    except ValueError:
        return AdapterOutcome(ok=False, error_code="invalid_wake_thread", error_message="Expected a Codex chat UUID")
    cmd_prefix = _resolve_codex_command()
    if not cmd_prefix:
        return AdapterOutcome(ok=False, error_code="codex_cli_missing", error_message="Native Codex CLI not found")
    # Codex CLI 0.160+ uses `codex queue --thread <UUID> --message <TEXT>` (without removed `--resume`).
    cmd = [*cmd_prefix, "queue", "--thread", thread_id, "--message", prompt]
    try:
        result = subprocess.run(
            cmd,
            cwd=workspace_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except OSError as error:
        return AdapterOutcome(ok=False, error_code="codex_queue_start_failed", error_message=str(error))
    except subprocess.TimeoutExpired:
        return AdapterOutcome(ok=False, ambiguous=True, error_code="codex_queue_timeout", error_message="Queue acceptance is unknown")
    if result.returncode:
        err_text = (result.stderr or result.stdout).strip()[-1500:]
        return AdapterOutcome(
            ok=False,
            ambiguous="unexpected argument" not in err_text and "no rollout found" not in err_text,
            error_code="codex_queue_failed",
            error_message=err_text,
        )
    return AdapterOutcome(
        ok=True,
        evidence={
            "transport": "codex_queue",
            "executable": cmd_prefix[0],
            "queue_output": result.stdout.strip()[-1500:],
            "queue_warning": result.stderr.strip()[-1500:],
        },
    )


class WakeCompanion:
    """Waits for authoritative request settlement and wakes the originating Codex Desktop chat once."""

    def __init__(
        self,
        *,
        workspace_path: str | Path,
        store: SQLiteCollabStore,
        codex_adapter: CodexAppServerAdapter | None = None,
        sidecar_status_fn: Callable[[str], dict[str, Any]] | None = None,
        check_parent_idle_fn: Callable[[str, str], bool | None] | None = None,
    ):
        self.workspace_path = str(Path(workspace_path).resolve())
        self.store = store
        self.codex = codex_adapter
        self.sidecar_status_fn = sidecar_status_fn
        self.check_parent_idle_fn = check_parent_idle_fn or is_codex_thread_idle
        self.notifications_path = self.store.db_path.parent / "wake_notifications.json"

    def _load_records(self) -> dict[str, dict[str, Any]]:
        if not self.notifications_path.exists():
            return {}
        data = json.loads(self.notifications_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def _save_records(self, records: dict[str, dict[str, Any]]) -> None:
        self.notifications_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.notifications_path.with_name(f".{self.notifications_path.name}.tmp")
        tmp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.notifications_path)

    def register(
        self,
        *,
        request_id: str,
        task_id: str,
        originating_session_id: str | None,
        sidecar_receipt_id: str | None = None,
    ) -> dict[str, Any]:
        with closing(sqlite3.connect(self.notifications_path.with_suffix(".lock.db"), timeout=60)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            return self._register(
                request_id=request_id,
                task_id=task_id,
                originating_session_id=originating_session_id,
                sidecar_receipt_id=sidecar_receipt_id,
            )

    def _register(
        self,
        *,
        request_id: str,
        task_id: str,
        originating_session_id: str | None,
        sidecar_receipt_id: str | None = None,
    ) -> dict[str, Any]:
        records = self._load_records()
        existing = records.get(request_id)
        if existing:
            return existing
        rec = {
            "request_id": request_id,
            "task_id": task_id,
            "originating_session_id": originating_session_id,
            "sidecar_receipt_id": sidecar_receipt_id,
            "status": "pending_settlement" if originating_session_id else "skipped_no_originating_session",
            "attempts": 0,
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "delivered_at": None,
            "last_error": None,
            "waiting_user_approval": False,
            "full_receipt_file": None,
            "receipt": None,
        }
        records[request_id] = rec
        self._save_records(records)
        return rec

    def list_notifications(self, *, status: str | None = None) -> list[dict[str, Any]]:
        records = self._load_records()
        items = list(records.values())
        if status:
            items = [item for item in items if item.get("status") == status]
        return sorted(items, key=lambda x: str(x.get("created_at") or ""))

    def process_once(self, *, request_ids: list[str] | None = None) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.notifications_path.with_suffix(".lock.db"), timeout=60)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            return self._process_once(request_ids=request_ids)

    def _process_once(self, *, request_ids: list[str] | None = None) -> list[dict[str, Any]]:
        records = self._load_records()
        changed = False
        results: list[dict[str, Any]] = []

        for req_id, entry in list(records.items()):
            if request_ids is not None and req_id not in request_ids:
                continue
            if entry.get("status") in ("delivered", "delivery_unconfirmed"):
                results.append(entry)
                continue
            if entry.get("status") == "dispatching":
                entry["status"] = "delivery_unconfirmed"
                entry["last_error"] = "Delivery may have started. Verify the originating chat before any resend."
                changed = True
                results.append(entry)
                continue
            target_thread = entry.get("originating_session_id")
            if not target_thread:
                entry["status"] = "skipped_no_originating_session"
                entry["updated_at"] = utc_now_iso()
                changed = True
                results.append(entry)
                continue

            sidecar_snap: dict[str, Any] | None = None
            if self.sidecar_status_fn is not None and entry.get("sidecar_receipt_id"):
                try:
                    sidecar_snap = self.sidecar_status_fn(str(entry["sidecar_receipt_id"]))
                except Exception as exc:
                    entry["last_error"] = f"sidecar_status_error: {exc}"
                    entry["updated_at"] = utc_now_iso()
                    changed = True

            if isinstance(sidecar_snap, dict):
                waiting_approval = bool(sidecar_snap.get("waiting_user_approval"))
                if entry.get("waiting_user_approval") != waiting_approval:
                    entry["waiting_user_approval"] = waiting_approval
                    entry["updated_at"] = utc_now_iso()
                    changed = True

            req = self.store.get_request(req_id)
            if req is None or req.status not in AUTHORITATIVE_TERMINAL_STATUSES:
                if entry.get("waiting_user_approval") and entry.get("status") == "pending_settlement":
                    entry["status"] = "waiting_user_approval"
                    entry["updated_at"] = utc_now_iso()
                    changed = True
                elif not entry.get("waiting_user_approval") and entry.get("status") == "waiting_user_approval":
                    entry["status"] = "pending_settlement"
                    entry["updated_at"] = utc_now_iso()
                    changed = True
                results.append(entry)
                continue

            # Wait until originating Codex Desktop chat is idle before queuing (zero collision).
            if self.codex is None:
                idle_state = self.check_parent_idle_fn(str(target_thread), self.workspace_path)
                if idle_state is False:
                    if entry.get("status") != "pending_parent_idle":
                        entry["status"] = "pending_parent_idle"
                        entry["updated_at"] = utc_now_iso()
                        changed = True
                    results.append(entry)
                    continue

            full_file = save_full_receipt_file(
                store_dir=self.store.db_path.parent,
                request_id=req.request_id,
                task_id=req.task_id,
                status=req.status,
                actual_model=req.actual_model,
                requested_model=req.requested_model,
                conversation=req.target_session_id,
                sidecar_receipt_id=entry.get("sidecar_receipt_id"),
                reply_text=req.reply_text or req.error_message or "",
            )
            entry["full_receipt_file"] = str(full_file)

            receipt_summary = {
                "request_id": req.request_id,
                "task_id": req.task_id,
                "sidecar_receipt_id": entry.get("sidecar_receipt_id"),
                "conversation": req.target_session_id,
                "status": req.status,
                "requested_model": req.requested_model,
                "actual_model": req.actual_model,
                "actual_effort": req.actual_effort,
                "error_code": req.error_code,
                "error_message": req.error_message,
                "full_receipt_file": str(full_file),
                "reply_text": req.reply_text,
            }
            entry["receipt"] = receipt_summary

            wake_prompt = build_desktop_wake_message(
                request_id=req.request_id,
                task_id=req.task_id,
                status=req.status,
                actual_model=req.actual_model,
                requested_model=req.requested_model,
                error_code=req.error_code,
                error_message=req.error_message,
                reply_text=req.reply_text,
                sidecar_receipt_id=entry.get("sidecar_receipt_id"),
                conversation=req.target_session_id,
                full_receipt_file=full_file,
                workspace_path=self.workspace_path,
            )

            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["updated_at"] = utc_now_iso()
            entry["status"] = "dispatching"
            self._save_records(records)

            if self.codex is None:
                outcome = queue_codex_receipt(
                    workspace_path=self.workspace_path,
                    target_session_id=str(target_thread),
                    prompt=wake_prompt,
                )
            else:
                outcome = self.codex.send_prompt(
                    workspace_path=self.workspace_path,
                    prompt=wake_prompt,
                    target_session_id=str(target_thread),
                    sandbox="read-only",
                    timeout_sec=30.0,
                )
            if outcome.ok:
                entry["status"] = "delivered"
                entry["delivered_at"] = utc_now_iso()
                entry["last_error"] = None
                entry["waiting_user_approval"] = False
                entry["wake_turn_id"] = outcome.evidence.get("turnId")
                entry["delivery_evidence"] = outcome.evidence
            else:
                entry["status"] = "delivery_unconfirmed" if outcome.ambiguous else "pending_retry"
                entry["last_error"] = f"{outcome.error_code}: {outcome.error_message}"
            changed = True
            results.append(entry)

        if changed:
            self._save_records(records)
        return results

    def run_loop(
        self,
        *,
        interval_sec: float = 2.0,
        max_cycles: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        cycles = 0
        last: list[dict[str, Any]] = []
        while max_cycles is None or cycles < max_cycles:
            try:
                last = self.process_once()
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                print(f"Collaboration receipt polling failed: {error}", file=sys.stderr)
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            if stop_event is not None and stop_event.wait(timeout=interval_sec):
                break
            if stop_event is None:
                time.sleep(interval_sec)
        return last


def spawn_wake_watcher(
    *,
    workspace_path: str | Path,
    db_path: str | Path,
    request_id: str,
    bridge_path: str | Path | None = None,
    sidecar_project: str | None = None,
    ttl_sec: int = 4 * 3600,
) -> bool:
    """Launch a zero-token detached local watcher for a single request_id."""
    if os.environ.get("COLLAB_DISABLE_WATCHER_SPAWN") == "1":
        return False
    cmd = [
        sys.executable,
        "-m",
        "core.wake_companion",
        "--workspace",
        str(Path(workspace_path).resolve()),
        "--db-path",
        str(Path(db_path).resolve()),
        "--request-id",
        request_id,
        "--ttl-sec",
        str(ttl_sec),
    ]
    if bridge_path and sidecar_project:
        cmd += ["--bridge-path", str(Path(bridge_path).resolve()), "--sidecar-project", str(sidecar_project)]
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[1])
    existing_pp = env.get("PYTHONPATH", "")
    if src_dir not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
    kwargs: dict[str, Any] = {
        "cwd": str(Path(workspace_path).resolve()),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)
    return True


def _make_bridge_status_fn(bridge_path: str, sidecar_project: str) -> Callable[[str], dict[str, Any]]:
    def _poll(sidecar_receipt_id: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, bridge_path, sidecar_project, "status", sidecar_receipt_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"status": "bridge_status_error", "stderr": proc.stderr.strip()[-500:]}
        return json.loads(proc.stdout)

    return _poll


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-token local watcher to push Antigravity receipts to Codex Desktop.")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--db-path", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--bridge-path", default=None)
    parser.add_argument("--sidecar-project", default=None)
    parser.add_argument("--interval-sec", type=float, default=2.5)
    parser.add_argument("--ttl-sec", type=int, default=4 * 3600)
    args = parser.parse_args(argv)

    store = SQLiteCollabStore(Path(args.db_path))
    status_fn = (
        _make_bridge_status_fn(args.bridge_path, args.sidecar_project)
        if (args.bridge_path and args.sidecar_project)
        else None
    )
    companion = WakeCompanion(workspace_path=args.workspace, store=store, sidecar_status_fn=status_fn)
    deadline = time.monotonic() + max(10, args.ttl_sec)
    while time.monotonic() < deadline:
        entries = companion.process_once(request_ids=[args.request_id])
        if not entries:
            return 0
        st = entries[0].get("status")
        if st in ("delivered", "delivery_unconfirmed", "skipped_no_originating_session"):
            return 0
        req = store.get_request(args.request_id)
        if req is not None and req.status == "failed_ambiguous":
            return 0
        time.sleep(args.interval_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
