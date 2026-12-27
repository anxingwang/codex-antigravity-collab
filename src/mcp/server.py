"""Official stdio MCP server for Codex x Antigravity local desktop collaboration."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import UUID

from core.desktop_projects import desktop_project, discover_antigravity_projects
from core.model_selection import ModelSelectionError, desktop_model_matches, plan_to_dict, resolve_desktop_model
from core.models import HandoffBlockedError, RequestConflictError
from core.service import CollabService
from core.task_brief import TaskBriefValidationError, validate_and_prepare_desktop_prompt
from core.wake_companion import spawn_wake_watcher
from storage.sqlite_store import default_state_root

TOOLS: list[dict[str, Any]] = [
    {
        "name": "collab_list_antigravity_projects",
        "description": "List local Antigravity projects discovered from `~/.gemini/config/projects/*.json` with their folder paths and UUIDs so the user can bind without hunting for UUIDs.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "collab_desktop_project",
        "description": "Look up or bind the current workspace's Antigravity desktop project. Set auto_discover=true to automatically find matching local Antigravity projects for this folder, or pass antigravity_project_id to bind.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "antigravity_project_id": {"type": "string"},
                "auto_discover": {
                    "type": "boolean",
                    "description": "When unbound, scan local Antigravity projects matching this workspace folder.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_desktop_send",
        "description": (
            "Delegate a task to the bound Antigravity desktop conversation with a mandatory structured Task Brief v2. "
            "Automatically arms zero-token background auto-wake back to the originating Codex Desktop conversation (default auto_wake=true). "
            "STOP the current Codex turn immediately after receiving STOP_TURN_AND_WAIT; never poll collab_desktop_receipt in a loop."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "request_id": {"type": "string"},
                "conversation": {"type": "string", "description": "Existing registered Antigravity conversation UUID to continue."},
                "prompt": {"type": "string", "description": "Optional raw prompt or extra notes. If task_brief is omitted, prompt must include goal/context, sources/anchors, definitions/facts, and scope/constraints (>=80 chars)."},
                "task_brief": {
                    "type": "object",
                    "description": "Recommended structured Task Brief v2 object; renders all 7 sections plus anti-hallucination boundary and full-fidelity Receipt Manifest contract.",
                    "properties": {
                        "title": {"type": "string"},
                        "goal_and_context": {"type": "string", "description": "Why & What: background, prior progress, and concrete goal."},
                        "sources_and_anchors": {"type": "string", "description": "Exact file paths, literature sections/pages/tables, or code symbols/lines and source precedence."},
                        "definitions_and_facts": {"type": "string", "description": "Exact metric definitions, units, inclusion/exclusion criteria, verified facts, and rejected leads."},
                        "scope_and_constraints": {"type": "string", "description": "Allowed/forbidden paths (state read-only explicitly if analysis-only) and constraints."},
                        "deliverables": {"type": "string", "description": "Expected output structure, table columns, or artifacts."},
                        "verification_focus": {"type": "string", "description": "Dimensions Codex will independently verify (alignment only, not a self-check approval gate)."},
                    },
                    "required": ["goal_and_context", "sources_and_anchors", "definitions_and_facts", "scope_and_constraints"],
                    "additionalProperties": False,
                },
                "manual": {"type": "boolean", "description": "Set true for explicit one-off user dispatch when project auto_delegate is off."},
                "new_chat_model": {"type": "string", "description": "Gemini desktop model alias (e.g. 'Neon High', 'Hydrogen Medium') or exact Gemini composite ID for an authorized new chat."},
                "model": {"type": "string", "description": "Optional exact Gemini composite ID when switching model/effort on an existing conversation (requires allow_model_switch=true)."},
                "allow_model_switch": {"type": "boolean", "description": "Set true with `conversation` and `model` to switch model/effort via Sidecar --as-user --model."},
                "originating_thread_id": {"type": "string", "description": "Current Codex Desktop conversation UUID so the local background watcher pushes the completed receipt back automatically."},
                "auto_wake": {"type": "boolean", "description": "Default true. Launches zero-token local watcher to push full-fidelity receipt back to originating Codex Desktop thread."},
            },
            "required": ["task_id", "request_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_desktop_receipt",
        "description": "Read the desktop reply. Supply confirmed_reply_sha256 only after verifying the matching Antigravity turn has stopped.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "receipt_id": {"type": "string"},
                "confirmed_reply_sha256": {"type": "string"},
            },
            "required": ["receipt_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_init_task",
        "description": "Create or inspect a collaboration task in the isolated SQLite store.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "title": {"type": "string"},
                "owner_agent": {"type": "string", "enum": ["codex", "antigravity"]},
            },
            "required": ["task_id", "title", "owner_agent"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_send_request",
        "description": "Atomically claim and dispatch a logical request via an official backend channel (codex_app_server or antigravity_acp).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "request_id": {"type": "string"},
                "channel": {"type": "string", "enum": ["codex_app_server", "antigravity_acp"]},
                "prompt": {"type": "string"},
                "target_session_id": {"type": "string"},
                "requested_model": {"type": "string"},
                "requested_effort": {"type": "string"},
                "sandbox": {"type": "string", "enum": ["read-only", "workspace-write"]},
                "mode": {"type": "string", "enum": ["default", "accept-edits", "plan"]},
                "expected_write_epoch": {"type": "integer"},
                "reviewer_snapshot_dir": {"type": "string"},
                "auto_select_model": {"type": "boolean"},
                "task_tier": {"type": "string", "enum": ["quick", "standard", "complex", "critical_review"]},
                "strict_model_check": {"type": "boolean"},
                "originating_session_id": {"type": "string"},
            },
            "required": ["task_id", "request_id", "channel", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_begin_handoff",
        "description": "Freeze writes and initiate ownership handoff for a task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "from_agent": {"type": "string", "enum": ["codex", "antigravity"]},
                "to_agent": {"type": "string", "enum": ["codex", "antigravity"]},
                "baseline_ref": {"type": "string"},
            },
            "required": ["task_id", "from_agent", "to_agent"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_confirm_handoff",
        "description": "Confirm handoff and transfer exclusive write ownership.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "new_owner": {"type": "string", "enum": ["codex", "antigravity"]},
                "baseline_ref": {"type": "string"},
            },
            "required": ["task_id", "new_owner"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_get_request",
        "description": "Get request status, model evidence, and reply from SQLite.",
        "inputSchema": {
            "type": "object",
            "properties": {"request_id": {"type": "string"}},
            "required": ["request_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_probe_models",
        "description": "Discover available models, thinking levels, and channel capabilities.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "model_name": {"type": "string", "description": "Optional Gemini desktop alias to resolve (e.g. 'Neon High', 'Hydrogen Medium')."},
                "channel": {
                    "type": "string",
                    "enum": ["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"],
                },
            },
            "required": ["channel"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_refresh_models",
        "description": "Manually refresh and cache available Antigravity/Codex models and thinking levels; preserves previous cache on failure.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "enum": ["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"],
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_get_cached_models",
        "description": "Read cached models, thinking levels, source, and last refresh status without probing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "enum": ["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"],
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_recommend_model",
        "description": "Recommend or validate model and thinking level for a task tier using cached/live options.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "enum": ["codex_app_server", "antigravity_acp", "antigravity_desktop_sidecar"],
                },
                "task_tier": {"type": "string", "enum": ["quick", "standard", "complex", "critical_review"]},
                "task_id": {"type": "string"},
                "target_session_id": {"type": "string"},
                "requested_model": {"type": "string"},
                "requested_effort": {"type": "string"},
                "probe_discovery": {"type": "boolean"},
            },
            "required": ["channel"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_bind_project",
        "description": "Bind shared workspace/project_id and non-destructively initialize missing templates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "init_missing": {"type": "boolean"},
                "auto_delegate": {"type": "boolean"},
                "originating_session_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_set_project_switch",
        "description": "Toggle project-level auto_delegate switch and optional originating Codex session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_delegate": {"type": "boolean"},
                "originating_session_id": {"type": "string"},
                "task_id": {"type": "string"},
            },
            "required": ["auto_delegate"],
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_get_pending_notifications",
        "description": "List persisted auto-wake notifications and delivery statuses.",
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "collab_wake_pending",
        "description": "Process authoritative receipts and wake bound originating Codex Desktop chats once.",
        "inputSchema": {
            "type": "object",
            "properties": {"request_id": {"type": "string"}},
            "additionalProperties": False,
        },
    },
]


def handle_rpc(svc: CollabService | None, msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    is_req = req_id is not None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex-antigravity-collab-mcp", "version": "0.3.0"},
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}} if is_req else None

    multi_project = os.environ.get("COLLAB_MULTI_PROJECT") == "1"
    if method == "tools/list":
        available = TOOLS
        if multi_project:
            available = []
            for tool in TOOLS:
                if tool["name"] == "collab_list_antigravity_projects":
                    available.append(tool)
                    continue
                schema = tool["inputSchema"]
                available.append({
                    **tool,
                    "inputSchema": {
                        **schema,
                        "properties": {
                            **schema["properties"],
                            "workspace": {
                                "type": "string",
                                "description": "Absolute working directory of the current Codex project.",
                            },
                        },
                        "required": [*schema.get("required", []), "workspace"],
                    },
                })
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": available}}

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "collab_list_antigravity_projects":
                data: Any = {"projects": discover_antigravity_projects()}
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                        "structuredContent": data,
                    },
                }

            if multi_project:
                workspace = Path(args.get("workspace", ""))
                if not workspace.is_absolute() or not workspace.is_dir():
                    raise ValueError("Pass the absolute existing workspace of the current Codex project")
                svc = CollabService(workspace)
            assert svc is not None

            if name == "collab_desktop_project":
                bridge = os.environ.get("COLLAB_DESKTOP_BRIDGE")
                if not bridge:
                    raise ValueError("Install the Antigravity desktop bridge first (run Install.cmd)")
                data = desktop_project(
                    bridge,
                    svc.workspace_path,
                    bind_id=args.get("antigravity_project_id"),
                    auto_discover=bool(args.get("auto_discover", True)),
                )
                if data is None:
                    data = {"workspace": svc.workspace_path, "bound": False}
            elif name in ("collab_desktop_send", "collab_desktop_receipt"):
                bridge = os.environ.get("COLLAB_DESKTOP_BRIDGE")
                project = os.environ.get("COLLAB_DESKTOP_PROJECT")
                if multi_project and bridge:
                    binding = desktop_project(bridge, svc.workspace_path)
                    if binding is None or not binding.get("enabled"):
                        raise ValueError("Bind the current workspace to its Antigravity project first (run Bind-Project.cmd or collab_desktop_project)")
                    project = binding["project_id"]
                if not bridge or not project:
                    raise ValueError("Install and bind the Antigravity desktop Sidecar first")
                command = [sys.executable, bridge, project]
                if name == "collab_desktop_send":
                    evaluation = svc.evaluate_auto_delegate(args["task_id"])
                    manual_dispatch = args.get("manual") is True and evaluation["reason"] == "project_auto_delegate_disabled"
                    if not evaluation["should_auto_delegate"] and not manual_dispatch:
                        raise ValueError(f"Cannot delegate: {evaluation['reason']}")
                    prepared_prompt = validate_and_prepare_desktop_prompt(
                        prompt=args.get("prompt"),
                        task_brief=args.get("task_brief"),
                    )
                    conversation = args.get("conversation")
                    new_model = args.get("new_chat_model")
                    switch_model = args.get("model")
                    allow_model_switch = bool(args.get("allow_model_switch", False))
                    if conversation and new_model:
                        raise ValueError("Choose either an existing chat or explicit new chat creation")
                    if switch_model and not conversation:
                        raise ValueError("Use new_chat_model when starting a new chat; `model` + `allow_model_switch` is for existing conversations")
                    if not conversation and not new_model:
                        previous = svc.store.get_session_binding(args["task_id"], "antigravity", "antigravity_desktop_sidecar")
                        conversation = previous.target_session_id if previous else None
                    if not conversation and not new_model:
                        raise ValueError("No chat for this task. Choose a registered chat or explicitly request a new chat with a Gemini model ID")
                    cached_catalog = (
                        svc.get_cached_models("antigravity_desktop_sidecar").get("models")
                        or svc.get_cached_models("antigravity_acp").get("desktop_models")
                        or None
                    )
                    if new_model:
                        new_model = resolve_desktop_model(new_model, catalog=cached_catalog)
                    if switch_model:
                        switch_model = resolve_desktop_model(switch_model, catalog=cached_catalog)
                    if conversation:
                        target = ["--conversation", conversation, "--as-user"]
                        if switch_model and allow_model_switch:
                            target += ["--model", switch_model, "--allow-model-switch"]
                    else:
                        target = ["--model", new_model]
                    originating_thread = (
                        args.get("originating_thread_id")
                        or os.environ.get("CODEX_THREAD_ID")
                        or svc.get_project_config().get("originating_session_id")
                    )
                    if originating_thread:
                        originating_thread = str(UUID(str(originating_thread)))
                    command += [
                        "send",
                        *target,
                        "--task-id", args["task_id"],
                        "--request-id", args["request_id"],
                        "--workspace", svc.workspace_path,
                        "--db-path", str(svc.store.db_path),
                    ]
                    if originating_thread:
                        command += ["--originating-session-id", originating_thread]
                    command += ["--", prepared_prompt]
                else:
                    receipt_id = str(UUID(args["receipt_id"]))
                    if multi_project:
                        state = default_state_root() / "desktop" / project
                        if not any((state / folder / f"{receipt_id}.json").is_file() for folder in ("inbox", "claimed", "receipts")):
                            raise ValueError("Receipt was not found in the current project")
                    command += ["status", receipt_id]
                    if args.get("confirmed_reply_sha256"):
                        command += ["--confirm-finished", args["confirmed_reply_sha256"]]
                output = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=30)
                if output.returncode:
                    raise RuntimeError(output.stderr.strip())
                if name == "collab_desktop_send":
                    sidecar_receipt_id = output.stdout.strip()
                    auto_wake = args.get("auto_wake", True) is not False
                    wake_state = "disabled"
                    if auto_wake:
                        if originating_thread:
                            svc.wake_companion.register(
                                request_id=args["request_id"],
                                task_id=args["task_id"],
                                originating_session_id=originating_thread,
                                sidecar_receipt_id=sidecar_receipt_id,
                            )
                            spawn_wake_watcher(
                                workspace_path=svc.workspace_path,
                                db_path=svc.store.db_path,
                                request_id=args["request_id"],
                                bridge_path=bridge,
                                sidecar_project=project,
                            )
                            wake_state = "armed"
                        else:
                            wake_state = "disabled_no_originating_thread"
                    data = {
                        "receipt_id": sidecar_receipt_id,
                        "task_id": args["task_id"],
                        "request_id": args["request_id"],
                        **({"conversation": conversation} if conversation else {}),
                        **({"requested_model": new_model or switch_model} if (new_model or switch_model) else {}),
                        "auto_wake": wake_state,
                        "originating_thread_id": originating_thread,
                        "next_action": "STOP_TURN_AND_WAIT",
                        "instruction": (
                            "Dispatched to Antigravity Desktop with zero-token auto-wake armed. "
                            "Report receipt_id, conversation, and model to the user and END THIS TURN immediately. "
                            "Do NOT poll collab_desktop_receipt in a loop; the full receipt will be pushed back into this Codex Desktop thread automatically."
                            if wake_state == "armed"
                            else "Dispatched to Antigravity Desktop (no originating_thread_id provided; auto-wake disabled). Report receipt_id and end this turn without polling."
                        ),
                    }
                else:
                    data = json.loads(output.stdout)
            elif name == "collab_init_task":
                data = asdict(svc.create_or_get_task(args["task_id"], args["title"], args["owner_agent"]))
            elif name == "collab_send_request":
                data = asdict(
                    svc.send_request(
                        task_id=args["task_id"],
                        request_id=args["request_id"],
                        channel=args["channel"],
                        prompt=args["prompt"],
                        target_session_id=args.get("target_session_id"),
                        requested_model=args.get("requested_model"),
                        requested_effort=args.get("requested_effort"),
                        sandbox=args.get("sandbox") or "read-only",
                        mode=args.get("mode"),
                        expected_write_epoch=args.get("expected_write_epoch"),
                        reviewer_snapshot_dir=args.get("reviewer_snapshot_dir"),
                        auto_select_model=bool(args.get("auto_select_model", False)),
                        task_tier=args.get("task_tier") or "standard",
                        strict_model_check=bool(args.get("strict_model_check", False)),
                        originating_session_id=args.get("originating_session_id"),
                    )
                )
            elif name == "collab_begin_handoff":
                task, handoff = svc.begin_handoff(
                    task_id=args["task_id"],
                    from_agent=args["from_agent"],
                    to_agent=args["to_agent"],
                    baseline_ref=args.get("baseline_ref"),
                )
                data = {"task": asdict(task), "handoff": asdict(handoff)}
            elif name == "collab_confirm_handoff":
                task, handoff = svc.confirm_handoff(
                    task_id=args["task_id"],
                    new_owner=args["new_owner"],
                    baseline_ref=args.get("baseline_ref"),
                )
                data = {"task": asdict(task), "handoff": asdict(handoff)}
            elif name == "collab_get_request":
                req = svc.store.get_request(args["request_id"])
                if req is None:
                    raise KeyError(f"Unknown request_id: {args['request_id']}")
                data = asdict(req)
            elif name == "collab_probe_models":
                data = svc.probe_channel_models(args["channel"])
                if args.get("model_name"):
                    if args["channel"] != "antigravity_desktop_sidecar":
                        raise ValueError("model_name resolution is available for antigravity_desktop_sidecar")
                    cached_catalog = (
                        svc.get_cached_models("antigravity_desktop_sidecar").get("models")
                        or svc.get_cached_models("antigravity_acp").get("desktop_models")
                        or data.get("models")
                    )
                    matches = desktop_model_matches(args["model_name"], catalog=cached_catalog)
                    data = {
                        **data,
                        "matches": matches,
                        "resolution": {0: "unresolved", 1: "matched"}.get(len(matches), "ambiguous"),
                    }
            elif name == "collab_refresh_models":
                data = svc.refresh_models(args.get("channel") or "antigravity_desktop_sidecar")
            elif name == "collab_get_cached_models":
                data = svc.get_cached_models(args.get("channel") or "antigravity_desktop_sidecar")
            elif name == "collab_bind_project":
                data = svc.bind_project(
                    project_id=args.get("project_id"),
                    init_missing=bool(args.get("init_missing", True)),
                    auto_delegate=args.get("auto_delegate"),
                    originating_session_id=args.get("originating_session_id"),
                )
            elif name == "collab_set_project_switch":
                cfg = svc.set_project_switch(
                    auto_delegate=bool(args["auto_delegate"]),
                    originating_session_id=args.get("originating_session_id"),
                )
                data = cfg
                if args.get("task_id"):
                    data = {**cfg, "evaluation": svc.evaluate_auto_delegate(args["task_id"])}
            elif name == "collab_get_pending_notifications":
                data = {"notifications": svc.get_pending_notifications(status=args.get("status"))}
            elif name == "collab_wake_pending":
                req_ids = [args["request_id"]] if args.get("request_id") else None
                data = {"notifications": svc.wake_pending(request_ids=req_ids)}
            elif name == "collab_recommend_model":
                data = plan_to_dict(
                    svc.recommend_model(
                        channel=args["channel"],
                        task_tier=args.get("task_tier") or "standard",
                        explicit_model=args.get("requested_model"),
                        explicit_effort=args.get("requested_effort"),
                        task_id=args.get("task_id"),
                        target_session_id=args.get("target_session_id"),
                        probe_discovery=bool(args.get("probe_discovery", False)),
                    )
                )
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Unknown tool: {name}"}]},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                    "structuredContent": data,
                },
            }
        except RequestConflictError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"request_id_conflict: {exc}"}]},
            }
        except HandoffBlockedError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"{exc.error_code}: {exc}"}]},
            }
        except TaskBriefValidationError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"task_brief_incomplete: {exc}"}]},
            }
        except ModelSelectionError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"{exc.error_code}: {exc}"}]},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]},
            }

    if is_req:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="codex-antigravity-collab stdio MCP server")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args(argv)

    svc = None if os.environ.get("COLLAB_MULTI_PROJECT") == "1" else CollabService(
        Path(args.workspace), db_path=args.db_path
    )
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        resp = handle_rpc(svc, json.loads(line))
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
