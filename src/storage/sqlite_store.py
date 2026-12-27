"""Transactional SQLite store isolated outside the target workspace."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from adapters.base import DispatchBlockedError
from core.models import (
    RETRYABLE_STATUSES,
    TERMINAL_SUCCESS_STATUSES,
    VALID_AGENTS,
    VALID_CHANNELS,
    HandoffBlockedError,
    HandoffRecord,
    RequestConflictError,
    RequestRecord,
    SessionBinding,
    TaskRecord,
)
from core.policy import DispatchDecision, evaluate_dispatch_policy, target_agent_for_channel


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def compute_payload_hash(
    *,
    task_id: str,
    direction: str,
    channel: str,
    target_session_id: str | None,
    prompt: str,
    requested_model: str | None,
    requested_effort: str | None,
) -> str:
    canonical = json.dumps(
        {
            "task_id": task_id,
            "direction": direction,
            "channel": channel,
            "target_session_id": target_session_id or "",
            "prompt": prompt,
            "requested_model": requested_model or "",
            "requested_effort": requested_effort or "",
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def default_workspace_id(workspace_path: str | Path) -> str:
    resolved = str(Path(workspace_path).resolve()).lower()
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", Path(workspace_path).resolve().name).strip("-") or "workspace"
    return f"{slug}-{digest}"


def default_state_root() -> Path:
    env_root = os.environ.get("COLLAB_STATE_ROOT")
    if env_root:
        return Path(env_root).resolve()
    base = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else Path.home() / ".local" / "share"
    return base / "codex-antigravity-collab"


def default_db_path(workspace_path: str | Path) -> Path:
    """Return per-workspace SQLite path stored outside the workspace tree."""
    env_override = os.environ.get("COLLAB_DB_PATH")
    if env_override:
        return Path(env_override).resolve()
    ws_id = default_workspace_id(workspace_path)
    return default_state_root() / "projects" / ws_id / "collab.sqlite3"


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    workspace_path TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    title TEXT NOT NULL,
    owner_agent TEXT NOT NULL,
    reviewer_agent TEXT NOT NULL,
    write_epoch INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_bindings (
    task_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    channel TEXT NOT NULL,
    target_session_id TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    active_model TEXT,
    active_effort TEXT,
    write_epoch INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (task_id, agent, channel),
    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    channel TEXT NOT NULL,
    target_session_id TEXT,
    in_reply_to TEXT,
    requested_model TEXT,
    requested_effort TEXT,
    actual_model TEXT,
    actual_effort TEXT,
    prompt TEXT NOT NULL,
    payload_hash TEXT NOT NULL DEFAULT '',
    write_epoch INTEGER NOT NULL DEFAULT 1,
    is_write INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    claim_token TEXT,
    reply_text TEXT,
    error_code TEXT,
    error_message TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_requests_task_created ON requests(task_id, created_at);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    request_id TEXT,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    from_agent TEXT NOT NULL,
    to_agent TEXT NOT NULL,
    from_epoch INTEGER NOT NULL,
    to_epoch INTEGER NOT NULL,
    baseline_ref TEXT,
    confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);
"""


def _row_to_task(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        task_id=row["task_id"],
        workspace_path=row["workspace_path"],
        workspace_id=row["workspace_id"],
        title=row["title"],
        owner_agent=row["owner_agent"],
        reviewer_agent=row["reviewer_agent"],
        write_epoch=int(row["write_epoch"]),
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_binding(row: sqlite3.Row) -> SessionBinding:
    return SessionBinding(
        task_id=row["task_id"],
        agent=row["agent"],
        channel=row["channel"],
        target_session_id=row["target_session_id"],
        workspace_path=row["workspace_path"],
        active_model=row["active_model"],
        active_effort=row["active_effort"],
        write_epoch=int(row["write_epoch"]),
        status=row["status"],
        updated_at=row["updated_at"],
    )


def _row_to_handoff(row: sqlite3.Row) -> HandoffRecord:
    return HandoffRecord(
        handoff_id=int(row["handoff_id"]),
        task_id=row["task_id"],
        from_agent=row["from_agent"],
        to_agent=row["to_agent"],
        from_epoch=int(row["from_epoch"]),
        to_epoch=int(row["to_epoch"]),
        baseline_ref=row["baseline_ref"],
        confirmed=bool(row["confirmed"]),
        created_at=row["created_at"],
    )


def _row_to_request(row: sqlite3.Row) -> RequestRecord:
    return RequestRecord(
        request_id=row["request_id"],
        task_id=row["task_id"],
        direction=row["direction"],
        channel=row["channel"],
        target_session_id=row["target_session_id"],
        in_reply_to=row["in_reply_to"],
        requested_model=row["requested_model"],
        requested_effort=row["requested_effort"],
        actual_model=row["actual_model"],
        actual_effort=row["actual_effort"],
        prompt=row["prompt"],
        payload_hash=row["payload_hash"],
        write_epoch=int(row["write_epoch"]),
        status=row["status"],
        claim_token=row["claim_token"],
        reply_text=row["reply_text"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        evidence=json.loads(row["evidence_json"] or "{}"),
        attempt_count=int(row["attempt_count"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        is_write=bool(row["is_write"]),
    )


class SQLiteCollabStore:
    """WAL-mode SQLite persistence with immediate transactions and atomic dispatch claims."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(_SCHEMA_SQL)
            self._migrate_columns(conn)
        finally:
            conn.close()

    def _migrate_columns(self, conn: sqlite3.Connection) -> None:
        """Add P1-M16/M21 columns cleanly when opening an existing database."""
        req_cols = {r["name"] for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if "payload_hash" not in req_cols:
            conn.execute("ALTER TABLE requests ADD COLUMN payload_hash TEXT NOT NULL DEFAULT ''")
        if "write_epoch" not in req_cols:
            conn.execute("ALTER TABLE requests ADD COLUMN write_epoch INTEGER NOT NULL DEFAULT 1")
        if "is_write" not in req_cols:
            conn.execute("ALTER TABLE requests ADD COLUMN is_write INTEGER NOT NULL DEFAULT 0")
        if "claim_token" not in req_cols:
            conn.execute("ALTER TABLE requests ADD COLUMN claim_token TEXT")

        bind_cols = {r["name"] for r in conn.execute("PRAGMA table_info(session_bindings)").fetchall()}
        if "write_epoch" not in bind_cols:
            conn.execute("ALTER TABLE session_bindings ADD COLUMN write_epoch INTEGER NOT NULL DEFAULT 1")

    def _append_event(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        kind: str,
        detail: dict[str, Any],
        request_id: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO events (task_id, request_id, kind, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, request_id, kind, json.dumps(detail, ensure_ascii=False), utc_now_iso()),
        )

    def create_or_get_task(
        self,
        task_id: str,
        workspace_path: str | Path,
        title: str,
        owner_agent: str,
    ) -> TaskRecord:
        if owner_agent not in VALID_AGENTS:
            raise ValueError(f"Unsupported owner_agent: {owner_agent}")
        reviewer = "codex" if owner_agent == "antigravity" else "antigravity"
        ws_resolved = str(Path(workspace_path).resolve())
        ws_id = default_workspace_id(ws_resolved)
        now = utc_now_iso()

        with self._tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is not None:
                return _row_to_task(row)
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, workspace_path, workspace_id, title,
                    owner_agent, reviewer_agent, write_epoch, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, 'active', ?, ?)
                """,
                (task_id, ws_resolved, ws_id, title, owner_agent, reviewer, now, now),
            )
            self._append_event(
                conn,
                task_id,
                "task_created",
                {"owner_agent": owner_agent, "reviewer_agent": reviewer, "workspace_id": ws_id},
            )
            created = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert created is not None
            return _row_to_task(created)

    def get_task(self, task_id: str) -> TaskRecord | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return _row_to_task(row) if row is not None else None
        finally:
            conn.close()

    def list_tasks(self) -> list[TaskRecord]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC").fetchall()
            return [_row_to_task(r) for r in rows]
        finally:
            conn.close()

    def upsert_session_binding(
        self,
        task_id: str,
        agent: str,
        channel: str,
        target_session_id: str,
        workspace_path: str | Path,
        active_model: str | None = None,
        active_effort: str | None = None,
        write_epoch: int | None = None,
        status: str = "active",
        expected_write_epoch: int | None = None,
        require_active_task: bool = False,
    ) -> SessionBinding | None:
        if agent not in VALID_AGENTS:
            raise ValueError(f"Unsupported agent: {agent}")
        if channel not in VALID_CHANNELS:
            raise ValueError(f"Unsupported channel: {channel}")
        now = utc_now_iso()
        ws_resolved = str(Path(workspace_path).resolve())
        with self._tx() as conn:
            task_row = conn.execute("SELECT status, write_epoch FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task_row is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            current_epoch = int(task_row["write_epoch"])
            if require_active_task and task_row["status"] != "active":
                return None
            if expected_write_epoch is not None and current_epoch != expected_write_epoch:
                return None
            epoch = write_epoch if write_epoch is not None else current_epoch
            conn.execute(
                """
                INSERT INTO session_bindings (
                    task_id, agent, channel, target_session_id, workspace_path,
                    active_model, active_effort, write_epoch, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, agent, channel) DO UPDATE SET
                    target_session_id = excluded.target_session_id,
                    workspace_path = excluded.workspace_path,
                    active_model = COALESCE(excluded.active_model, session_bindings.active_model),
                    active_effort = COALESCE(excluded.active_effort, session_bindings.active_effort),
                    write_epoch = excluded.write_epoch,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (task_id, agent, channel, target_session_id, ws_resolved, active_model, active_effort, epoch, status, now),
            )
            self._append_event(
                conn,
                task_id,
                "session_bound",
                {
                    "agent": agent,
                    "channel": channel,
                    "target_session_id": target_session_id,
                    "write_epoch": epoch,
                    "status": status,
                },
            )
            row = conn.execute(
                "SELECT * FROM session_bindings WHERE task_id = ? AND agent = ? AND channel = ?",
                (task_id, agent, channel),
            ).fetchone()
            assert row is not None
            return _row_to_binding(row)

    def get_session_binding(self, task_id: str, agent: str, channel: str) -> SessionBinding | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM session_bindings WHERE task_id = ? AND agent = ? AND channel = ?",
                (task_id, agent, channel),
            ).fetchone()
            return _row_to_binding(row) if row is not None else None
        finally:
            conn.close()

    def get_session_actual_model(self, task_id: str, target_session_id: str) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT actual_model FROM requests
                WHERE task_id = ? AND target_session_id = ? AND status = 'completed' AND actual_model IS NOT NULL
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (task_id, target_session_id),
            ).fetchone()
            return str(row["actual_model"]) if row is not None else None
        finally:
            conn.close()

    def begin_handoff(
        self,
        *,
        task_id: str,
        from_agent: str,
        to_agent: str,
        baseline_ref: str | None = None,
    ) -> tuple[TaskRecord, HandoffRecord]:
        """Freeze writes and revoke old owner's session bindings before transferring ownership."""
        if from_agent not in VALID_AGENTS or to_agent not in VALID_AGENTS or from_agent == to_agent:
            raise ValueError(f"Invalid handoff agents: {from_agent} -> {to_agent}")
        now = utc_now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            task = _row_to_task(row)
            if task.status != "active":
                raise ValueError(f"Task {task_id} cannot start handoff from status={task.status}")
            if task.owner_agent != from_agent:
                raise ValueError(f"Current owner is {task.owner_agent}, not {from_agent}")

            next_epoch = task.write_epoch + 1
            conn.execute(
                "UPDATE tasks SET status = 'handoff_pending', write_epoch = ?, updated_at = ? WHERE task_id = ?",
                (next_epoch, now, task_id),
            )
            conn.execute(
                "UPDATE session_bindings SET status = 'revoked_for_handoff', updated_at = ? WHERE task_id = ? AND agent = ?",
                (now, task_id, from_agent),
            )
            cur = conn.execute(
                """
                INSERT INTO handoffs (task_id, from_agent, to_agent, from_epoch, to_epoch, baseline_ref, confirmed, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (task_id, from_agent, to_agent, task.write_epoch, next_epoch + 1, baseline_ref, now),
            )
            handoff_id = cur.lastrowid
            active_writes = [
                r["request_id"]
                for r in conn.execute(
                    """
                    SELECT request_id FROM requests
                    WHERE task_id = ? AND is_write = 1 AND status IN ('dispatching', 'sent_awaiting_confirm', 'failed_ambiguous')
                    """,
                    (task_id,),
                ).fetchall()
            ]
            self._append_event(
                conn,
                task_id,
                "handoff_started",
                {
                    "from_agent": from_agent,
                    "to_agent": to_agent,
                    "frozen_epoch": next_epoch,
                    "baseline_ref": baseline_ref,
                    "active_write_request_ids": active_writes,
                },
            )
            t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            h_row = conn.execute("SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)).fetchone()
            assert t_row is not None and h_row is not None
            return _row_to_task(t_row), _row_to_handoff(h_row)

    def confirm_handoff(
        self,
        *,
        task_id: str,
        new_owner: str,
        baseline_ref: str | None = None,
    ) -> tuple[TaskRecord, HandoffRecord]:
        """Confirm handoff and transfer exclusive write ownership at a new write_epoch."""
        if new_owner not in VALID_AGENTS:
            raise ValueError(f"Invalid new_owner: {new_owner}")
        now = utc_now_iso()
        blocked_info: tuple[str, str, RequestRecord] | None = None
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            task = _row_to_task(row)
            if task.status != "handoff_pending":
                raise ValueError(f"Task {task_id} is not in handoff_pending (status={task.status})")

            h_row = conn.execute(
                "SELECT * FROM handoffs WHERE task_id = ? AND confirmed = 0 ORDER BY handoff_id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if h_row is None:
                raise ValueError(f"No pending handoff found for task {task_id}")
            handoff = _row_to_handoff(h_row)
            if handoff.to_agent != new_owner:
                raise ValueError(f"Pending handoff target is {handoff.to_agent}, not {new_owner}")
            if handoff.baseline_ref and baseline_ref and handoff.baseline_ref != baseline_ref:
                raise ValueError(f"Baseline mismatch: expected {handoff.baseline_ref}, got {baseline_ref}")

            blocking_row = conn.execute(
                """
                SELECT * FROM requests
                WHERE task_id = ?
                  AND is_write = 1
                  AND status IN ('dispatching', 'sent_awaiting_confirm', 'failed_ambiguous')
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            if blocking_row is not None:
                blocking = _row_to_request(blocking_row)
                if blocking.status in ("dispatching", "sent_awaiting_confirm"):
                    err_code = "handoff_blocked_active_write"
                    err_msg = (
                        f"Cannot confirm handoff for task {task_id}: old write request "
                        f"'{blocking.request_id}' (epoch={blocking.write_epoch}) is still '{blocking.status}'."
                    )
                else:
                    err_code = "handoff_blocked_unconfirmed_write"
                    err_msg = (
                        f"Cannot confirm handoff for task {task_id}: old write request "
                        f"'{blocking.request_id}' (epoch={blocking.write_epoch}) is '{blocking.status}' "
                        "and completion cannot be confirmed."
                    )
                self._append_event(
                    conn,
                    task_id,
                    "handoff_confirm_blocked",
                    {
                        "error_code": err_code,
                        "blocking_request_id": blocking.request_id,
                        "blocking_status": blocking.status,
                        "blocking_write_epoch": blocking.write_epoch,
                        "new_owner": new_owner,
                    },
                    request_id=blocking.request_id,
                )
                blocked_info = (err_code, err_msg, blocking)
            else:
                old_owner = handoff.from_agent
                final_epoch = max(task.write_epoch + 1, handoff.to_epoch)
                conn.execute(
                    """
                    UPDATE tasks
                    SET owner_agent = ?, reviewer_agent = ?, write_epoch = ?, status = 'active', updated_at = ?
                    WHERE task_id = ?
                    """,
                    (new_owner, old_owner, final_epoch, now, task_id),
                )
                conn.execute(
                    "UPDATE handoffs SET confirmed = 1, to_epoch = ? WHERE handoff_id = ?",
                    (final_epoch, handoff.handoff_id),
                )
                self._append_event(
                    conn,
                    task_id,
                    "handoff_confirmed",
                    {"new_owner": new_owner, "new_reviewer": old_owner, "write_epoch": final_epoch},
                )
                t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                h_done = conn.execute("SELECT * FROM handoffs WHERE handoff_id = ?", (handoff.handoff_id,)).fetchone()
                assert t_row is not None and h_done is not None
                return _row_to_task(t_row), _row_to_handoff(h_done)

        assert blocked_info is not None
        err_code, err_msg, blocking = blocked_info
        raise HandoffBlockedError(err_msg, error_code=err_code, blocking_request=blocking)

    def authorize_and_claim_dispatch(
        self,
        *,
        request_id: str,
        task_id: str,
        direction: str,
        channel: str,
        prompt: str,
        workspace_path: str | Path,
        caller_target_session_id: str | None = None,
        in_reply_to: str | None = None,
        requested_model: str | None = None,
        requested_effort: str | None = None,
        sandbox: str = "read-only",
        mode: str | None = None,
        expected_write_epoch: int | None = None,
        reviewer_snapshot_dir: str | Path | None = None,
        desktop_readonly_verified: bool = False,
    ) -> tuple[RequestRecord, str, DispatchDecision | None]:
        """Atomically evaluate dispatch policy and claim or reject execution in one transaction."""
        return self._claim_in_tx(
            request_id=request_id,
            task_id=task_id,
            direction=direction,
            channel=channel,
            prompt=prompt,
            workspace_path=workspace_path,
            caller_target_session_id=caller_target_session_id,
            explicit_target_session_id=caller_target_session_id,
            in_reply_to=in_reply_to,
            requested_model=requested_model,
            requested_effort=requested_effort,
            sandbox=sandbox,
            mode=mode,
            expected_write_epoch=expected_write_epoch,
            reviewer_snapshot_dir=reviewer_snapshot_dir,
            enforce_full_policy=True,
            desktop_readonly_verified=desktop_readonly_verified,
        )

    def claim_request_for_dispatch(
        self,
        *,
        request_id: str,
        task_id: str,
        direction: str,
        channel: str,
        prompt: str,
        target_session_id: str | None = None,
        caller_target_session_id: str | None = None,
        in_reply_to: str | None = None,
        requested_model: str | None = None,
        requested_effort: str | None = None,
        write_epoch: int | None = None,
        is_write: bool = False,
    ) -> tuple[RequestRecord, str]:
        """Atomically claim execution ownership for a logical request_id."""
        sandbox = "workspace-write" if (is_write and channel == "codex_app_server") else "read-only"
        mode = "accept-edits" if (is_write and channel == "antigravity_acp") else None
        rec, action, _ = self._claim_in_tx(
            request_id=request_id,
            task_id=task_id,
            direction=direction,
            channel=channel,
            prompt=prompt,
            workspace_path=None,
            caller_target_session_id=caller_target_session_id,
            explicit_target_session_id=target_session_id,
            in_reply_to=in_reply_to,
            requested_model=requested_model,
            requested_effort=requested_effort,
            sandbox=sandbox,
            mode=mode,
            expected_write_epoch=write_epoch,
            reviewer_snapshot_dir=None,
            enforce_full_policy=False,
            forced_is_write=is_write,
        )
        return rec, action

    def _claim_in_tx(
        self,
        *,
        request_id: str,
        task_id: str,
        direction: str,
        channel: str,
        prompt: str,
        workspace_path: str | Path | None,
        caller_target_session_id: str | None,
        explicit_target_session_id: str | None,
        in_reply_to: str | None,
        requested_model: str | None,
        requested_effort: str | None,
        sandbox: str,
        mode: str | None,
        expected_write_epoch: int | None,
        reviewer_snapshot_dir: str | Path | None,
        enforce_full_policy: bool,
        forced_is_write: bool = False,
        desktop_readonly_verified: bool = False,
    ) -> tuple[RequestRecord, str, DispatchDecision | None]:
        """Shared BEGIN IMMEDIATE claim + policy transaction."""
        if channel not in VALID_CHANNELS:
            raise ValueError(f"Unsupported channel: {channel}")
        now = utc_now_iso()
        payload_hash = compute_payload_hash(
            task_id=task_id,
            direction=direction,
            channel=channel,
            target_session_id=caller_target_session_id,
            prompt=prompt,
            requested_model=requested_model,
            requested_effort=requested_effort,
        )

        with self._tx() as conn:
            task_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task_row is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            task = _row_to_task(task_row)
            target_agent = target_agent_for_channel(channel)

            existing = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            if existing is not None:
                rec = _row_to_request(existing)
                expected_hash = rec.payload_hash or compute_payload_hash(
                    task_id=rec.task_id,
                    direction=rec.direction,
                    channel=rec.channel,
                    target_session_id=rec.target_session_id,
                    prompt=rec.prompt,
                    requested_model=rec.requested_model,
                    requested_effort=rec.requested_effort,
                )
                if rec.task_id != task_id:
                    raise RequestConflictError(
                        f"request_id '{request_id}' already belongs to task '{rec.task_id}', cannot reuse in '{task_id}'.",
                        rec,
                    )
                if expected_hash != payload_hash:
                    raise RequestConflictError(
                        f"request_id '{request_id}' payload/target mismatch with existing record.",
                        rec,
                    )

                if rec.status in TERMINAL_SUCCESS_STATUSES:
                    return rec, "replay_completed", None
                if rec.status == "dispatching":
                    return rec, "blocked_inflight", None
                if rec.status not in RETRYABLE_STATUSES:
                    return rec, "blocked_ambiguous", None

            decision: DispatchDecision | None = None
            if enforce_full_policy:
                b_row = conn.execute(
                    "SELECT * FROM session_bindings WHERE task_id = ? AND agent = ? AND channel = ?",
                    (task_id, target_agent, channel),
                ).fetchone()
                binding = _row_to_binding(b_row) if b_row is not None else None
                prior_used = False
                if caller_target_session_id is not None:
                    prior_row = conn.execute(
                        """
                        SELECT 1 FROM requests
                        WHERE task_id = ?
                          AND target_session_id = ?
                          AND write_epoch < ?
                          AND status IN ('dispatching', 'sent_awaiting_confirm', 'completed', 'failed_ambiguous')
                        LIMIT 1
                        """,
                        (task_id, caller_target_session_id, task.write_epoch),
                    ).fetchone()
                    prior_used = prior_row is not None

                blocking_row = conn.execute(
                    """
                    SELECT * FROM requests
                    WHERE task_id = ?
                      AND request_id != ?
                      AND is_write = 1
                      AND status IN ('dispatching', 'sent_awaiting_confirm', 'failed_ambiguous')
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (task_id, request_id),
                ).fetchone()
                blocking_write = _row_to_request(blocking_row) if blocking_row is not None else None

                decision = evaluate_dispatch_policy(
                    task=task,
                    workspace_path=workspace_path or task.workspace_path,
                    channel=channel,
                    sandbox=sandbox,
                    mode=mode,
                    expected_write_epoch=expected_write_epoch,
                    reviewer_snapshot_dir=reviewer_snapshot_dir,
                    caller_target_session_id=caller_target_session_id,
                    binding=binding,
                    prior_epoch_session_used=prior_used,
                    blocking_write=blocking_write,
                    desktop_readonly_verified=desktop_readonly_verified,
                )
                effective_target = decision.effective_target_session_id
                effective_is_write = decision.is_write
                effective_epoch = task.write_epoch
            else:
                effective_target = explicit_target_session_id
                effective_is_write = forced_is_write
                effective_epoch = expected_write_epoch if expected_write_epoch is not None else task.write_epoch

            if existing is not None:
                rec = _row_to_request(existing)
                if rec.is_write != effective_is_write and rec.status != "failed_retryable":
                    raise RequestConflictError(
                        f"request_id '{request_id}' write mode mismatch with existing record.",
                        rec,
                    )

                if decision is not None and decision.error_code is not None:
                    conn.execute(
                        """
                        UPDATE requests
                        SET status = 'failed_retryable',
                            claim_token = NULL,
                            write_epoch = ?,
                            is_write = ?,
                            target_session_id = ?,
                            error_code = ?,
                            error_message = ?,
                            updated_at = ?
                        WHERE request_id = ? AND status IN ('pending', 'failed_retryable')
                        """,
                        (
                            effective_epoch,
                            int(effective_is_write),
                            effective_target,
                            decision.error_code,
                            decision.error_message,
                            now,
                            request_id,
                        ),
                    )
                    self._append_event(
                        conn,
                        task_id,
                        "request_failed_retryable",
                        {"error_code": decision.error_code, "error_message": decision.error_message},
                        request_id=request_id,
                    )
                    rejected = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
                    assert rejected is not None
                    return _row_to_request(rejected), "rejected", decision

                claim_token = uuid.uuid4().hex
                conn.execute(
                    """
                    UPDATE requests
                    SET status = 'dispatching',
                        claim_token = ?,
                        write_epoch = ?,
                        is_write = ?,
                        target_session_id = COALESCE(?, target_session_id),
                        attempt_count = attempt_count + 1,
                        error_code = NULL,
                        error_message = NULL,
                        updated_at = ?
                    WHERE request_id = ? AND status IN ('pending', 'failed_retryable')
                    """,
                    (claim_token, effective_epoch, int(effective_is_write), effective_target, now, request_id),
                )
                self._append_event(
                    conn,
                    task_id,
                    "request_dispatch_claimed",
                    {
                        "attempt_count": rec.attempt_count + 1,
                        "previous_status": rec.status,
                        "write_epoch": effective_epoch,
                        "is_write": effective_is_write,
                    },
                    request_id=request_id,
                )
                updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
                assert updated is not None
                return _row_to_request(updated), "dispatch", decision

            if decision is not None and decision.error_code is not None:
                conn.execute(
                    """
                    INSERT INTO requests (
                        request_id, task_id, direction, channel, target_session_id,
                        in_reply_to, requested_model, requested_effort, prompt, payload_hash,
                        write_epoch, is_write, status, claim_token, error_code, error_message,
                        attempt_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'failed_retryable', NULL, ?, ?, 0, ?, ?)
                    """,
                    (
                        request_id,
                        task_id,
                        direction,
                        channel,
                        effective_target,
                        in_reply_to,
                        requested_model,
                        requested_effort,
                        prompt,
                        payload_hash,
                        effective_epoch,
                        int(effective_is_write),
                        decision.error_code,
                        decision.error_message,
                        now,
                        now,
                    ),
                )
                self._append_event(
                    conn,
                    task_id,
                    "request_failed_retryable",
                    {"error_code": decision.error_code, "error_message": decision.error_message},
                    request_id=request_id,
                )
                rejected = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
                assert rejected is not None
                return _row_to_request(rejected), "rejected", decision

            claim_token = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO requests (
                    request_id, task_id, direction, channel, target_session_id,
                    in_reply_to, requested_model, requested_effort, prompt, payload_hash,
                    write_epoch, is_write, status, claim_token, attempt_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'dispatching', ?, 1, ?, ?)
                """,
                (
                    request_id,
                    task_id,
                    direction,
                    channel,
                    effective_target,
                    in_reply_to,
                    requested_model,
                    requested_effort,
                    prompt,
                    payload_hash,
                    effective_epoch,
                    int(effective_is_write),
                    claim_token,
                    now,
                    now,
                ),
            )
            self._append_event(
                conn,
                task_id,
                "request_created_and_claimed",
                {
                    "direction": direction,
                    "channel": channel,
                    "target_session_id": effective_target,
                    "requested_model": requested_model,
                    "requested_effort": requested_effort,
                    "write_epoch": effective_epoch,
                    "is_write": effective_is_write,
                },
                request_id=request_id,
            )
            created = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            assert created is not None
            return _row_to_request(created), "dispatch", decision

    def recover_stale_requests(self, *, stale_after_sec: float = 300.0) -> list[RequestRecord]:
        """Recover stuck requests on restart: pre-dispatch -> failed_retryable; sent -> failed_ambiguous."""
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=stale_after_sec)
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        now = utc_now_iso()
        recovered: list[RequestRecord] = []

        with self._tx() as conn:
            stale_pre = conn.execute(
                "SELECT * FROM requests WHERE status = 'dispatching' AND updated_at <= ?",
                (cutoff,),
            ).fetchall()
            for row in stale_pre:
                rec = _row_to_request(row)
                conn.execute(
                    """
                    UPDATE requests
                    SET status = 'failed_retryable',
                        claim_token = NULL,
                        error_code = 'stale_dispatch_recovered',
                        error_message = 'Pre-dispatch claim expired after crash/restart; safe to retry.',
                        updated_at = ?
                    WHERE request_id = ? AND status = 'dispatching'
                    """,
                    (now, rec.request_id),
                )
                self._append_event(
                    conn,
                    rec.task_id,
                    "stale_dispatch_recovered",
                    {"previous_status": "dispatching"},
                    request_id=rec.request_id,
                )
                updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (rec.request_id,)).fetchone()
                if updated is not None:
                    recovered.append(_row_to_request(updated))

            stale_sent = conn.execute(
                "SELECT * FROM requests WHERE status = 'sent_awaiting_confirm' AND updated_at <= ?",
                (cutoff,),
            ).fetchall()
            for row in stale_sent:
                rec = _row_to_request(row)
                conn.execute(
                    """
                    UPDATE requests
                    SET status = 'failed_ambiguous',
                        claim_token = NULL,
                        error_code = 'stale_sent_unconfirmed',
                        error_message = 'Sent request did not confirm before restart/timeout; blocked from blind retry.',
                        updated_at = ?
                    WHERE request_id = ? AND status = 'sent_awaiting_confirm'
                    """,
                    (now, rec.request_id),
                )
                self._append_event(
                    conn,
                    rec.task_id,
                    "stale_sent_marked_ambiguous",
                    {"previous_status": "sent_awaiting_confirm"},
                    request_id=rec.request_id,
                )
                updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (rec.request_id,)).fetchone()
                if updated is not None:
                    recovered.append(_row_to_request(updated))

        return recovered

    def mark_sent_awaiting_confirm(
        self,
        request_id: str,
        *,
        claim_token: str | None = None,
        target_session_id: str | None = None,
        actual_model: str | None = None,
        actual_effort: str | None = None,
        evidence: dict[str, Any] | None = None,
        expected_write_epoch: int | None = None,
    ) -> RequestRecord:
        """Persist in-flight dispatch checkpoint BEFORE waiting on the remote reply."""
        now = utc_now_iso()
        aborted: tuple[str, str, RequestRecord] | None = None
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown request_id: {request_id}")
            rec = _row_to_request(row)
            if claim_token and rec.claim_token != claim_token:
                raise ValueError(f"Stale claim_token for request {request_id}")

            task_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (rec.task_id,)).fetchone()
            if task_row is None:
                raise KeyError(f"Unknown task_id: {rec.task_id}")
            task = _row_to_task(task_row)

            abort_code: str | None = None
            abort_msg: str | None = None
            if expected_write_epoch is not None and task.write_epoch != expected_write_epoch:
                abort_code = "stale_write_epoch"
                abort_msg = (
                    f"Stale write_epoch={expected_write_epoch}; task {task.task_id} moved to "
                    f"write_epoch={task.write_epoch} before dispatch."
                )
            elif rec.is_write:
                target_agent = target_agent_for_channel(rec.channel)
                if task.status == "handoff_pending":
                    abort_code = "handoff_write_frozen"
                    abort_msg = (
                        f"Task {task.task_id} entered handoff_pending (write_epoch={task.write_epoch}) "
                        "before dispatch; write aborted."
                    )
                elif task.status != "active":
                    abort_code = "task_not_active"
                    abort_msg = f"Task {task.task_id} is in status='{task.status}'; write aborted."
                elif task.write_epoch != rec.write_epoch:
                    abort_code = "stale_write_epoch"
                    abort_msg = (
                        f"Task {task.task_id} write_epoch changed ({rec.write_epoch} -> {task.write_epoch}) "
                        "before dispatch; write aborted."
                    )
                elif target_agent != task.owner_agent:
                    abort_code = "write_permission_denied"
                    abort_msg = (
                        f"Agent '{target_agent}' is no longer owner (owner='{task.owner_agent}') "
                        "before dispatch; write aborted."
                    )
                else:
                    blocking_row = conn.execute(
                        """
                        SELECT * FROM requests
                        WHERE task_id = ?
                          AND request_id != ?
                          AND is_write = 1
                          AND status IN ('sent_awaiting_confirm', 'failed_ambiguous')
                        ORDER BY created_at ASC
                        LIMIT 1
                        """,
                        (rec.task_id, rec.request_id),
                    ).fetchone()
                    if blocking_row is not None:
                        blocking = _row_to_request(blocking_row)
                        if blocking.status == "sent_awaiting_confirm":
                            abort_code = "write_turn_in_progress"
                            abort_msg = (
                                f"Write request '{blocking.request_id}' is already active; "
                                f"aborted dispatch of '{rec.request_id}'."
                            )
                        else:
                            abort_code = "unconfirmed_prior_write"
                            abort_msg = (
                                f"Prior write request '{blocking.request_id}' is '{blocking.status}'; "
                                f"aborted dispatch of '{rec.request_id}'."
                            )

            if abort_code is not None:
                assert abort_msg is not None
                conn.execute(
                    """
                    UPDATE requests
                    SET status = 'failed_retryable',
                        claim_token = NULL,
                        error_code = ?,
                        error_message = ?,
                        updated_at = ?
                    WHERE request_id = ?
                    """,
                    (abort_code, abort_msg, now, request_id),
                )
                self._append_event(
                    conn,
                    rec.task_id,
                    "request_dispatch_aborted",
                    {
                        "error_code": abort_code,
                        "error_message": abort_msg,
                        "task_write_epoch": task.write_epoch,
                        "request_write_epoch": rec.write_epoch,
                    },
                    request_id=request_id,
                )
                aborted_row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
                assert aborted_row is not None
                aborted = (abort_code, abort_msg, _row_to_request(aborted_row))
            else:
                merged_ev = {**rec.evidence, **(evidence or {})}
                conn.execute(
                    """
                    UPDATE requests
                    SET status = 'sent_awaiting_confirm',
                        target_session_id = COALESCE(?, target_session_id),
                        actual_model = COALESCE(?, actual_model),
                        actual_effort = COALESCE(?, actual_effort),
                        evidence_json = ?,
                        updated_at = ?
                    WHERE request_id = ?
                    """,
                    (
                        target_session_id,
                        actual_model,
                        actual_effort,
                        json.dumps(merged_ev, ensure_ascii=False),
                        now,
                        request_id,
                    ),
                )
                self._append_event(
                    conn,
                    rec.task_id,
                    "request_sent_awaiting_confirm",
                    {"target_session_id": target_session_id, "actual_model": actual_model},
                    request_id=request_id,
                )
                updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
                assert updated is not None
                return _row_to_request(updated)

        assert aborted is not None
        abort_code, abort_msg, aborted_rec = aborted
        raise DispatchBlockedError(abort_msg, error_code=abort_code, request=aborted_rec)

    def mark_completed(
        self,
        request_id: str,
        *,
        reply_text: str,
        claim_token: str | None = None,
        target_session_id: str | None = None,
        actual_model: str | None = None,
        actual_effort: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> RequestRecord:
        now = utc_now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown request_id: {request_id}")
            rec = _row_to_request(row)
            if rec.status == "completed":
                return rec
            if claim_token and rec.claim_token != claim_token:
                raise ValueError(f"Stale claim_token for request {request_id}")
            merged_ev = {**rec.evidence, **(evidence or {})}
            conn.execute(
                """
                UPDATE requests
                SET status = 'completed',
                    claim_token = NULL,
                    reply_text = ?,
                    target_session_id = COALESCE(?, target_session_id),
                    actual_model = COALESCE(?, actual_model),
                    actual_effort = COALESCE(?, actual_effort),
                    error_code = NULL,
                    error_message = NULL,
                    evidence_json = ?,
                    updated_at = ?
                WHERE request_id = ?
                """,
                (
                    reply_text,
                    target_session_id,
                    actual_model,
                    actual_effort,
                    json.dumps(merged_ev, ensure_ascii=False),
                    now,
                    request_id,
                ),
            )
            self._append_event(
                conn,
                rec.task_id,
                "request_completed",
                {"actual_model": actual_model, "actual_effort": actual_effort},
                request_id=request_id,
            )
            updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            assert updated is not None
            return _row_to_request(updated)

    def mark_failed(
        self,
        request_id: str,
        *,
        ambiguous: bool,
        error_code: str,
        error_message: str,
        claim_token: str | None = None,
        target_session_id: str | None = None,
        actual_model: str | None = None,
        actual_effort: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> RequestRecord:
        now = utc_now_iso()
        new_status = "failed_ambiguous" if ambiguous else "failed_retryable"
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown request_id: {request_id}")
            rec = _row_to_request(row)
            if claim_token and rec.claim_token != claim_token:
                raise ValueError(f"Stale claim_token for request {request_id}")
            merged_ev = {**rec.evidence, **(evidence or {})}
            conn.execute(
                """
                UPDATE requests
                SET status = ?,
                    claim_token = NULL,
                    target_session_id = COALESCE(?, target_session_id),
                    actual_model = COALESCE(?, actual_model),
                    actual_effort = COALESCE(?, actual_effort),
                    error_code = ?,
                    error_message = ?,
                    evidence_json = ?,
                    updated_at = ?
                WHERE request_id = ?
                """,
                (
                    new_status,
                    target_session_id,
                    actual_model,
                    actual_effort,
                    error_code,
                    error_message,
                    json.dumps(merged_ev, ensure_ascii=False),
                    now,
                    request_id,
                ),
            )
            self._append_event(
                conn,
                rec.task_id,
                f"request_{new_status}",
                {"error_code": error_code, "error_message": error_message},
                request_id=request_id,
            )
            updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            assert updated is not None
            return _row_to_request(updated)

    def update_desktop_status(
        self,
        request_id: str,
        *,
        status: str,
        evidence: dict[str, Any] | None = None,
    ) -> RequestRecord:
        """Persist intermediate desktop MCP App milestones without erasing completion."""
        now = utc_now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown request_id: {request_id}")
            rec = _row_to_request(row)
            if rec.status == "completed":
                return rec
            merged_ev = {**rec.evidence, **(evidence or {})}
            conn.execute(
                "UPDATE requests SET status = ?, evidence_json = ?, updated_at = ? WHERE request_id = ?",
                (status, json.dumps(merged_ev, ensure_ascii=False), now, request_id),
            )
            self._append_event(conn, rec.task_id, f"desktop_{status}", evidence or {}, request_id=request_id)
            updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            assert updated is not None
            return _row_to_request(updated)

    def get_request(self, request_id: str) -> RequestRecord | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
            return _row_to_request(row) if row is not None else None
        finally:
            conn.close()

    def list_requests(self, task_id: str | None = None) -> list[RequestRecord]:
        conn = self._connect()
        try:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM requests WHERE task_id = ? ORDER BY created_at ASC",
                    (task_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM requests ORDER BY created_at ASC").fetchall()
            return [_row_to_request(r) for r in rows]
        finally:
            conn.close()

    def list_events(self, task_id: str, request_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if request_id:
                rows = conn.execute(
                    "SELECT * FROM events WHERE task_id = ? AND request_id = ? ORDER BY event_id ASC",
                    (task_id, request_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE task_id = ? ORDER BY event_id ASC",
                    (task_id,),
                ).fetchall()
            return [
                {
                    "event_id": r["event_id"],
                    "task_id": r["task_id"],
                    "request_id": r["request_id"],
                    "kind": r["kind"],
                    "detail": json.loads(r["detail_json"] or "{}"),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        finally:
            conn.close()
