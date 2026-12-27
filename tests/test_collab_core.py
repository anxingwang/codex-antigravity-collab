"""Self-contained automated test suite for codex-antigravity-collab."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from core.desktop_projects import desktop_project, discover_antigravity_projects, match_antigravity_projects
from core.model_selection import ModelSelectionError, desktop_models_from_available, resolve_desktop_model
from core.service import CollabService
from core.task_brief import TaskBriefValidationError, validate_and_prepare_desktop_prompt
from core.wake_companion import INLINE_RECEIPT_MAX_BYTES, WakeCompanion, queue_codex_receipt
from mcp.server import handle_rpc

SAMPLE_AVAILABLE_MODELS = [
    {"modelId": "gemini-4-neon-low", "name": "Gemini Neon (Low)"},
    {"modelId": "gemini-4-neon-medium", "name": "Gemini Neon (Medium)"},
    {"modelId": "gemini-4-neon-high", "name": "Gemini Neon (High)"},
    {"modelId": "gemini-4-neon-xhigh", "name": "Gemini Neon (XHigh)"},
    {"modelId": "gemini-4-carbon-high", "name": "Gemini Carbon (High)"},
    {"modelId": "gemini-helium-medium", "name": "Gemini Helium (Medium)"},
    {"modelId": "gemini-4-hydrogen-low", "name": "Gemini Hydrogen (Low)"},
    {"modelId": "gemini-4-hydrogen-medium", "name": "Gemini Hydrogen (Medium)"},
    {"modelId": "gemini-4-hydrogen-high", "name": "Gemini Hydrogen (High)"},
    {"modelId": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
    {"modelId": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
]


class _FakeAcpAdapter:
    def __init__(self) -> None:
        self.probe_count = 0

    def probe_options(self, workspace_path: str | Path, *, timeout: float = 30.0) -> dict:
        self.probe_count += 1
        return {
            "agentInfo": {"name": "Antigravity ACP Server", "version": "1.6.3"},
            "sessionId": "fake-acp-session",
            "models": {"availableModels": SAMPLE_AVAILABLE_MODELS, "currentModelId": "gemini-4-neon-high"},
            "configOptions": [
                {
                    "id": "model",
                    "category": "model",
                    "currentValue": "gemini-4-neon",
                    "options": [
                        {"value": "gemini-4-neon", "name": "Gemini Neon"},
                        {"value": "gemini-4-carbon", "name": "Gemini Carbon"},
                        {"value": "gemini-4-hydrogen", "name": "Gemini Hydrogen"},
                    ],
                },
                {
                    "id": "thought_level",
                    "category": "thought_level",
                    "currentValue": "high",
                    "options": [
                        {"value": "low", "name": "Low"},
                        {"value": "medium", "name": "Medium"},
                        {"value": "high", "name": "High"},
                        {"value": "xhigh", "name": "Extra"},
                    ],
                },
            ],
        }


class CodexAntigravityCollabTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.workspace = self.tmp_dir / "sample-project"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.db_path = self.tmp_dir / "state" / "collab.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_project_auto_discovery_and_binding(self) -> None:
        gemini_cfg = self.tmp_dir / "gemini_config"
        projects_dir = gemini_cfg / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        proj_uuid = "11111111-1111-4111-8111-111111111111"
        ws_uri = self.workspace.resolve().as_uri()
        (projects_dir / f"{proj_uuid}.json").write_text(
            json.dumps({
                "id": proj_uuid,
                "name": "SampleProject",
                "projectResources": {"resources": [{"folderUri": ws_uri}]},
            }),
            encoding="utf-8",
        )
        all_projects = discover_antigravity_projects(gemini_cfg)
        self.assertEqual(len(all_projects), 1)
        self.assertEqual(all_projects[0]["project_id"], proj_uuid)

        matches = match_antigravity_projects(self.workspace, gemini_config_dir=gemini_cfg)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["name"], "SampleProject")

        bridge = gemini_cfg / "plugins" / "collab-desktop" / "sidecars" / "bridge" / "bridge.py"
        bridge.parent.mkdir(parents=True, exist_ok=True)
        bridge.write_text("# stub\n", encoding="utf-8")

        with patch.dict(os.environ, {"COLLAB_STATE_ROOT": str(self.tmp_dir / "state")}, clear=False):
            disc = desktop_project(bridge, self.workspace, auto_discover=True)
            assert disc is not None
            self.assertFalse(disc["bound"])
            self.assertEqual(len(disc["discovered_projects"]), 1)
            self.assertEqual(disc["discovered_projects"][0]["project_id"], proj_uuid)

            bound = desktop_project(bridge, self.workspace, bind_id=proj_uuid)
            assert bound is not None
            self.assertTrue(bound["bound"])
            self.assertTrue(bound["enabled"])
            self.assertEqual(bound["project_id"], proj_uuid)

    def test_dynamic_gemini_catalog_and_tier_selection_without_quota(self) -> None:
        derived = desktop_models_from_available(SAMPLE_AVAILABLE_MODELS)
        ids = [m["id"] for m in derived]
        self.assertIn("gemini-4-neon-high", ids)
        self.assertFalse(any(mid.startswith("claude-") for mid in ids))
        self.assertEqual(resolve_desktop_model("Neon High", catalog=derived), "gemini-4-neon-high")
        self.assertEqual(resolve_desktop_model("Hydrogen Medium", catalog=derived), "gemini-4-hydrogen-medium")

        acp = _FakeAcpAdapter()
        svc = CollabService(self.workspace, db_path=self.db_path, acp_adapter=acp)
        refreshed = svc.refresh_models("antigravity_desktop_sidecar")
        self.assertEqual(refreshed["status"], "ok")
        self.assertEqual(acp.probe_count, 1)

        self.assertEqual(
            svc.recommend_model(channel="antigravity_desktop_sidecar", task_tier="quick", probe_discovery=False).requested_model,
            "gemini-4-hydrogen-low",
        )
        self.assertEqual(
            svc.recommend_model(channel="antigravity_desktop_sidecar", task_tier="standard", probe_discovery=False).requested_model,
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(
            svc.recommend_model(channel="antigravity_desktop_sidecar", task_tier="complex", probe_discovery=False).requested_model,
            "gemini-4-neon-high",
        )
        self.assertEqual(
            svc.recommend_model(channel="antigravity_desktop_sidecar", task_tier="critical_review", probe_discovery=False).requested_model,
            "gemini-4-neon-xhigh",
        )
        self.assertEqual(acp.probe_count, 1)

        with self.assertRaises(ModelSelectionError) as ctx:
            svc.recommend_model(channel="antigravity_desktop_sidecar", explicit_model="claude-opus-5-5-high", probe_discovery=False)
        self.assertEqual(ctx.exception.error_code, "capability_unsupported")

    def test_task_brief_v2_hard_gate_and_mcp_stop_turn(self) -> None:
        with self.assertRaises(TaskBriefValidationError):
            validate_and_prepare_desktop_prompt(prompt="check this paper")

        rendered = validate_and_prepare_desktop_prompt(
            task_brief={
                "title": "Verify Table 2 metrics",
                "goal_and_context": "Extract efficiency metrics from Table 2 without mixing transient runs.",
                "sources_and_anchors": "docs/paper.pdf p.4 Table 2; Table 2 values take precedence over text summaries.",
                "definitions_and_facts": "Efficiency reported in %; steady-state only; baseline control is 8.2%.",
                "scope_and_constraints": "Read-only analysis; do not edit code or interpolate missing values.",
            }
        )
        self.assertIn("UNCERTAIN", rendered)
        self.assertIn("Receipt Manifest", rendered)

        svc = CollabService(self.workspace, db_path=self.db_path)
        svc.create_or_get_task("T-1", "Brief Test", "antigravity")
        svc.set_project_switch(auto_delegate=True)

        fake_bridge = self.tmp_dir / "fake_bridge.py"
        fake_bridge.write_text("print('22222222-2222-4222-8222-222222222222')\n", encoding="utf-8")
        parent_thread = "33333333-3333-4333-8333-333333333333"

        env_patch = {
            "COLLAB_DESKTOP_BRIDGE": str(fake_bridge),
            "COLLAB_DESKTOP_PROJECT": "44444444-4444-4444-8444-444444444444",
            "COLLAB_DISABLE_WATCHER_SPAWN": "1",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            bad = handle_rpc(
                svc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "collab_desktop_send",
                        "arguments": {
                            "task_id": "T-1",
                            "request_id": "REQ-BAD",
                            "new_chat_model": "Neon High",
                            "prompt": "fix it",
                        },
                    },
                },
            )
            assert bad is not None
            self.assertTrue(bad["result"].get("isError"))
            self.assertIn("task_brief_incomplete", bad["result"]["content"][0]["text"])

            ok = handle_rpc(
                svc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "collab_desktop_send",
                        "arguments": {
                            "task_id": "T-1",
                            "request_id": "REQ-OK",
                            "new_chat_model": "Neon High",
                            "originating_thread_id": parent_thread,
                            "task_brief": {
                                "title": "Verify paper metrics",
                                "goal_and_context": "Verify all Table 2 values against the appendix definitions.",
                                "sources_and_anchors": "docs/paper.pdf Table 2 & Appendix A.",
                                "definitions_and_facts": "Efficiency in %, steady-state only, control=8.2%.",
                                "scope_and_constraints": "Read-only analysis; never modify repository source files.",
                            },
                        },
                    },
                },
            )
            assert ok is not None
            self.assertFalse(ok["result"].get("isError", False))
            sc = ok["result"]["structuredContent"]
            self.assertEqual(sc["next_action"], "STOP_TURN_AND_WAIT")
            self.assertEqual(sc["auto_wake"], "armed")
            self.assertEqual(sc["requested_model"], "gemini-4-neon-high")

    def test_wake_companion_full_fidelity_and_idle_gate(self) -> None:
        captured: list[list[str]] = []

        class _FakeProc:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def _fake_run(cmd, **kwargs):
            captured.append(list(cmd))
            return _FakeProc()

        parent_thread = "55555555-5555-4555-8555-555555555555"
        with patch("core.wake_companion._resolve_codex_command", return_value=["codex.exe"]), \
             patch("core.wake_companion.subprocess.run", side_effect=_fake_run):
            out = queue_codex_receipt(workspace_path=str(self.workspace), prompt="hello", target_session_id=parent_thread)
        self.assertTrue(out.ok)
        self.assertEqual(captured[0], ["codex.exe", "queue", "--thread", parent_thread, "--message", "hello"])

        svc = CollabService(self.workspace, db_path=self.db_path)
        svc.create_or_get_task("T-WAKE", "Wake Test", "antigravity")
        rec, _, _ = svc.store.authorize_and_claim_dispatch(
            request_id="REQ-BIG",
            task_id="T-WAKE",
            direction="codex_to_antigravity",
            channel="antigravity_desktop_sidecar",
            prompt="p",
            workspace_path=str(self.workspace),
            requested_model="gemini-4-neon-high",
        )
        big_reply = "## Receipt Manifest\n- Status: COMPLETED\n\n## Details\n" + ("X" * (INLINE_RECEIPT_MAX_BYTES + 1024))
        svc.store.mark_completed("REQ-BIG", reply_text=big_reply, claim_token=rec.claim_token, actual_model="gemini-4-neon-high")

        idle_flag = {"idle": False}
        pushed: list[str] = []

        def _capture_msg(cmd, **kwargs):
            pushed.append(cmd[cmd.index("--message") + 1])
            return _FakeProc()

        comp = WakeCompanion(workspace_path=self.workspace, store=svc.store, check_parent_idle_fn=lambda t, w: idle_flag["idle"])
        comp.register(request_id="REQ-BIG", task_id="T-WAKE", originating_session_id=parent_thread, sidecar_receipt_id="66666666-6666-4666-8666-666666666666")
        with patch("core.wake_companion._resolve_codex_command", return_value=["codex.exe"]), \
             patch("core.wake_companion.subprocess.run", side_effect=_capture_msg):
            r_busy = comp.process_once(request_ids=["REQ-BIG"])
            self.assertEqual(r_busy[0]["status"], "pending_parent_idle")
            self.assertEqual(len(pushed), 0)

            idle_flag["idle"] = True
            r_done = comp.process_once(request_ids=["REQ-BIG"])
            self.assertEqual(r_done[0]["status"], "delivered")
            self.assertEqual(len(pushed), 1)
            full_path = Path(r_done[0]["full_receipt_file"])
            self.assertIn(big_reply, full_path.read_text(encoding="utf-8"))
            self.assertIn(str(full_path), pushed[0])

    def test_bridge_stop_fallback_and_isolated_installer_lifecycle(self) -> None:
        # 1. Verify bridge.py Stop hook fallback
        bridge_path = ROOT / "plugins" / "collab-desktop" / "sidecars" / "bridge" / "bridge.py"
        spec = importlib.util.spec_from_file_location("oss_bridge", bridge_path)
        assert spec is not None and spec.loader is not None
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)

        stop_dir = self.tmp_dir / "stop_events"
        stop_dir.mkdir(parents=True, exist_ok=True)
        req_id = "77777777-7777-4777-8777-777777777777"
        conv_id = "88888888-8888-4888-8888-888888888888"
        (stop_dir / f"{req_id}.json").write_text(json.dumps({"workspace": str(self.workspace), "conversation": conv_id}), encoding="utf-8")
        with patch.object(bridge, "STOP_EVENTS", stop_dir):
            bridge.record_stop({
                "fullyIdle": True,
                "conversationId": conv_id,
                "workspacePaths": [str(self.workspace)],
                "lastUserInput": "unrelated prior text",
            })
            self.assertEqual(bridge._query_conversation_run_state(conv_id, req_id), "CASCADE_RUN_STATUS_IDLE")

        # 2. Verify isolated install -> bind -> doctor -> uninstall preserves existing user hooks!
        inst_spec = importlib.util.spec_from_file_location("oss_installer", ROOT / "packaging" / "install.py")
        assert inst_spec is not None and inst_spec.loader is not None
        installer = importlib.util.module_from_spec(inst_spec)
        inst_spec.loader.exec_module(installer)

        sandbox_state = self.tmp_dir / "sandbox_state"
        sandbox_gemini = self.tmp_dir / "sandbox_gemini"
        sandbox_codex = self.tmp_dir / "sandbox_codex"
        (sandbox_gemini / "projects").mkdir(parents=True, exist_ok=True)
        (sandbox_gemini / "hooks.json").write_text(json.dumps({"existing_user_hook": {"Stop": [{"type": "command", "command": "echo keep"}]}}), encoding="utf-8")
        proj_uuid = "99999999-9999-4999-8999-999999999999"
        (sandbox_gemini / "projects" / f"{proj_uuid}.json").write_text(
            json.dumps({"id": proj_uuid, "name": "DemoApp", "projectResources": {"resources": [{"folderUri": self.workspace.resolve().as_uri()}]}}),
            encoding="utf-8",
        )

        env = {
            "COLLAB_STATE_ROOT": str(sandbox_state),
            "ANTIGRAVITY_CONFIG_DIR": str(sandbox_gemini),
            "CODEX_HOME": str(sandbox_codex),
            "COLLAB_SKIP_CODEX_PLUGIN_CLI": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(installer.main([]), 0)
            hooks_after = json.loads((sandbox_gemini / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("existing_user_hook", hooks_after)
            self.assertIn("codex-antigravity-collab", hooks_after)
            self.assertTrue((sandbox_codex / "skills" / "antigravity-delegate" / "SKILL.md").is_file())

            # Auto-match bind by folder (no UUID required!)
            self.assertEqual(installer.main(["--bind", str(self.workspace)]), 0)
            self.assertEqual(installer.main(["--doctor"]), 0)

            # Uninstall cleans only our entries and preserves existing user hook
            self.assertEqual(installer.main(["--uninstall"]), 0)
            hooks_clean = json.loads((sandbox_gemini / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("existing_user_hook", hooks_clean)
            self.assertNotIn("codex-antigravity-collab", hooks_clean)
            self.assertFalse((sandbox_codex / "skills" / "antigravity-delegate" / "SKILL.md").exists())


if __name__ == "__main__":
    unittest.main()
