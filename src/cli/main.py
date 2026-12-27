"""Local CLI entrypoint for managing Codex x Antigravity collaboration tasks and models."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from core.desktop_projects import discover_antigravity_projects, match_antigravity_projects
from core.model_selection import ModelSelectionError, plan_to_dict
from core.models import HandoffBlockedError, RequestConflictError
from core.service import CollabService


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="collab", description="Codex x Antigravity local collaboration CLI")
    parser.add_argument("--workspace", default=".", help="Workspace path")
    parser.add_argument("--db-path", default=None, help="Optional explicit SQLite DB path")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_disc = sub.add_parser("discover-projects", help="List local Antigravity projects and folder matches")
    p_disc.add_argument("--all", action="store_true", help="List all Antigravity projects instead of only matching --workspace")

    p_init = sub.add_parser("init-task", help="Create or load a task")
    p_init.add_argument("--task-id", required=True)
    p_init.add_argument("--title", required=True)
    p_init.add_argument("--owner", required=True, choices=["codex", "antigravity"])

    p_show = sub.add_parser("show-task", help="Show task and requests")
    p_show.add_argument("--task-id", required=True)

    p_bh = sub.add_parser("begin-handoff", help="Freeze writes and initiate ownership handoff")
    p_bh.add_argument("--task-id", required=True)
    p_bh.add_argument("--from-agent", required=True, choices=["codex", "antigravity"])
    p_bh.add_argument("--to-agent", required=True, choices=["codex", "antigravity"])
    p_bh.add_argument("--baseline-ref", default=None)

    p_ch = sub.add_parser("confirm-handoff", help="Confirm ownership transfer to new owner")
    p_ch.add_argument("--task-id", required=True)
    p_ch.add_argument("--new-owner", required=True, choices=["codex", "antigravity"])
    p_ch.add_argument("--baseline-ref", default=None)

    p_get = sub.add_parser("get-request", help="Get request record and events")
    p_get.add_argument("--request-id", required=True)

    p_probe = sub.add_parser("probe-models", help="List available models and capabilities")
    p_probe.add_argument("--channel", required=True, choices=["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"])

    p_refresh = sub.add_parser("refresh-models", help="Manually refresh and cache available models and thinking levels")
    p_refresh.add_argument("--channel", default="antigravity_desktop_sidecar", choices=["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"])

    p_cached = sub.add_parser("cached-models", help="Read cached models without probing")
    p_cached.add_argument("--channel", default="antigravity_desktop_sidecar", choices=["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"])

    p_bind = sub.add_parser("bind-project", help="Bind shared project and initialize missing templates")
    p_bind.add_argument("--project-id", default=None)
    p_bind.add_argument("--no-init-templates", action="store_true")
    p_bind.add_argument("--originating-session-id", default=None)

    p_sw = sub.add_parser("set-project-switch", help="Toggle project auto-delegate switch")
    p_sw.add_argument("--auto-delegate", required=True, choices=["on", "off"])
    p_sw.add_argument("--originating-session-id", default=None)

    p_wake = sub.add_parser("wake-pending", help="Process authoritative receipts and wake originating Codex Desktop chats")
    p_wake.add_argument("--request-id", default=None)

    p_notif = sub.add_parser("pending-notifications", help="List persisted wake notifications")
    p_notif.add_argument("--status", default=None)

    p_rec = sub.add_parser("recommend-model", help="Recommend model/thinking level for a task tier")
    p_rec.add_argument("--channel", default="antigravity_desktop_sidecar", choices=["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"])
    p_rec.add_argument("--task-tier", default="standard", choices=["quick", "standard", "complex", "critical_review"])
    p_rec.add_argument("--task-id", default=None)
    p_rec.add_argument("--target-session-id", default=None)
    p_rec.add_argument("--model", default=None)
    p_rec.add_argument("--effort", default=None)
    p_rec.add_argument("--probe", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "discover-projects":
        projects = discover_antigravity_projects() if args.all else match_antigravity_projects(args.workspace)
        _print_json({"workspace": str(Path(args.workspace).resolve()), "projects": projects})
        return 0

    svc = CollabService(Path(args.workspace), db_path=args.db_path)

    if args.cmd == "init-task":
        task = svc.create_or_get_task(args.task_id, args.title, args.owner)
        _print_json({"db_path": str(svc.store.db_path), "task": asdict(task)})
        return 0

    if args.cmd == "show-task":
        task = svc.store.get_task(args.task_id)
        if task is None:
            _print_json({"error": f"Task not found: {args.task_id}"})
            return 1
        reqs = [asdict(r) for r in svc.store.list_requests(args.task_id)]
        _print_json({"db_path": str(svc.store.db_path), "task": asdict(task), "requests": reqs})
        return 0

    if args.cmd == "begin-handoff":
        task, handoff = svc.begin_handoff(
            task_id=args.task_id,
            from_agent=args.from_agent,
            to_agent=args.to_agent,
            baseline_ref=args.baseline_ref,
        )
        _print_json({"task": asdict(task), "handoff": asdict(handoff)})
        return 0

    if args.cmd == "confirm-handoff":
        try:
            task, handoff = svc.confirm_handoff(
                task_id=args.task_id,
                new_owner=args.new_owner,
                baseline_ref=args.baseline_ref,
            )
        except HandoffBlockedError as exc:
            _print_json({
                "error_code": exc.error_code,
                "error_message": str(exc),
                "blocking_request": asdict(exc.blocking_request) if exc.blocking_request else None,
            })
            return 2
        _print_json({"task": asdict(task), "handoff": asdict(handoff)})
        return 0

    if args.cmd == "get-request":
        req = svc.store.get_request(args.request_id)
        if req is None:
            _print_json({"error": f"Request not found: {args.request_id}"})
            return 1
        events = svc.store.list_events(req.task_id, req.request_id)
        _print_json({"request": asdict(req), "events": events})
        return 0

    if args.cmd == "probe-models":
        _print_json(svc.probe_channel_models(args.channel))
        return 0

    if args.cmd == "refresh-models":
        snap = svc.refresh_models(args.channel)
        _print_json(snap)
        return 2 if snap.get("last_refresh_status") == "error" else 0

    if args.cmd == "cached-models":
        _print_json(svc.get_cached_models(args.channel))
        return 0

    if args.cmd == "bind-project":
        try:
            _print_json(
                svc.bind_project(
                    project_id=args.project_id,
                    init_missing=not args.no_init_templates,
                    originating_session_id=args.originating_session_id,
                )
            )
            return 0
        except ValueError as exc:
            _print_json({"error": str(exc)})
            return 2

    if args.cmd == "set-project-switch":
        _print_json(
            svc.set_project_switch(
                auto_delegate=(args.auto_delegate == "on"),
                originating_session_id=args.originating_session_id,
            )
        )
        return 0

    if args.cmd == "wake-pending":
        req_ids = [args.request_id] if args.request_id else None
        _print_json({"notifications": svc.wake_pending(request_ids=req_ids)})
        return 0

    if args.cmd == "pending-notifications":
        _print_json({"notifications": svc.get_pending_notifications(status=args.status)})
        return 0

    if args.cmd == "recommend-model":
        try:
            plan = svc.recommend_model(
                channel=args.channel,
                task_tier=args.task_tier,
                explicit_model=args.model,
                explicit_effort=args.effort,
                task_id=args.task_id,
                target_session_id=args.target_session_id,
                probe_discovery=args.probe,
            )
        except ModelSelectionError as exc:
            _print_json({"error_code": exc.error_code, "error_message": str(exc)})
            return 2
        _print_json(plan_to_dict(plan))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
