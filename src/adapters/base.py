"""Shared adapter result types and stdio JSON-RPC subprocess helper."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class AdapterOutcome:
    ok: bool
    target_session_id: str | None = None
    actual_model: str | None = None
    actual_effort: str | None = None
    reply_text: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    ambiguous: bool = False
    evidence: dict[str, Any] = field(default_factory=dict)


class DispatchBlockedError(RuntimeError):
    """Raised right before remote turn/prompt execution if task write authority changed post-claim."""

    def __init__(self, message: str, *, error_code: str, request: Any):
        super().__init__(message)
        self.error_code = error_code
        self.request = request


DispatchHook = Callable[[str | None, str | None, str | None, dict[str, Any]], None]


class JsonRpcStdioClient:
    """Line-delimited JSON-RPC 2.0 client over subprocess stdin/stdout."""

    def __init__(
        self,
        cmd: list[str],
        cwd: str,
        *,
        env: dict[str, str] | None = None,
        server_request_handler: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ):
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._next_id = 1
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stderr_tail: list[str] = []
        self._server_request_handler = server_request_handler
        self._closed = False
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                self._queue.put(json.loads(line))
            except json.JSONDecodeError:
                self._append_stderr(f"[non-json stdout] {line[:200]}")

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self._append_stderr(raw.rstrip("\r\n"))

    def _append_stderr(self, line: str) -> None:
        if len(self._stderr_tail) >= 30:
            self._stderr_tail.pop(0)
        self._stderr_tail.append(line)

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

        events: list[dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timeout after {timeout:.1f}s waiting for {method}")
            try:
                msg = self._queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"Timeout after {timeout:.1f}s waiting for {method}") from exc

            if msg.get("id") == req_id:
                return msg, events

            if "id" in msg and "method" in msg:
                events.append(msg)
                reply = (
                    self._server_request_handler(msg)
                    if self._server_request_handler is not None
                    else {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32000, "message": "Interactive client request unsupported"},
                    }
                )
                if reply is not None:
                    self.proc.stdin.write(json.dumps(reply, ensure_ascii=False) + "\n")
                    self.proc.stdin.flush()
            else:
                events.append(msg)

    def next_notification(self, *, timeout: float) -> dict[str, Any]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(f"Timeout after {timeout:.1f}s waiting for notification") from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                        capture_output=True,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=2)
        self._stdout_thread.join(timeout=0.5)
        self._stderr_thread.join(timeout=0.5)
        if not self._stdout_thread.is_alive() and self.proc.stdout is not None:
            try:
                self.proc.stdout.close()
            except OSError:
                pass
        if not self._stderr_thread.is_alive() and self.proc.stderr is not None:
            try:
                self.proc.stderr.close()
            except OSError:
                pass
