---
name: codex-antigravity-collab
description: Bind shared local projects between Codex Desktop and Antigravity Desktop, select Gemini models/thinking levels from live cache, delegate structured Task Briefs without polling, and receive full-fidelity receipts automatically back in Codex Desktop.
---

# Codex x Antigravity Collaboration (Codex Desktop Entry)

Always pass the absolute folder path of the current Codex project as `workspace` on every MCP call. Never pass the installer directory.

## 0. Delegation Granularity
- Handle tiny single-file edits, quick questions, and tightly coupled micro-fixes directly in Codex.
- Delegate medium/large modules, deep multi-document or literature extraction, and long-running analysis to Antigravity.
- Reuse the existing registered Antigravity conversation for the same task whenever possible to preserve context and prevent drift.

## 1. Zero-Friction Project Binding
1. Call `collab_desktop_project(workspace, auto_discover=true)`.
   - If already bound (`bound: true`), reuse it.
   - If unbound and `discovered_projects` returns an exact folder match, show the matched project name and UUID to the user; once confirmed (or if the user already gave the UUID), call `collab_desktop_project(workspace, antigravity_project_id=<UUID>)`.
   - You can also call `collab_list_antigravity_projects()` to show all local Antigravity projects, or tell the user they can double-click `Bind-Project.cmd` for a 1-second numbered menu.
2. Call `collab_bind_project(workspace)` if missing workspace templates need to be initialized (existing files are never overwritten).
3. Toggle project-level auto-delegation via `collab_set_project_switch(workspace, auto_delegate)`. For explicit one-off dispatch while auto-delegation is off, pass `manual=true`.

## 2. Dynamic Gemini Model & Thinking-Level Selection
- Refresh available Gemini composite IDs on demand via `collab_refresh_models(workspace, channel="antigravity_desktop_sidecar")` (reads live options from official `agy acp` and caches locally).
- For fast selection, call `collab_recommend_model(workspace, channel="antigravity_desktop_sidecar", task_tier=...)`:
  - `quick` -> `gemini-4-hydrogen-low`
  - `standard` -> `gemini-4-hydrogen-medium` / `high`
  - `complex` (multi-paper synthesis, drift-prone data extraction, large refactors) -> `gemini-4-neon-high` or `gemini-4-carbon-high` (or `gemini-pro-orchestrator-neon`)
  - `critical_review` -> `gemini-4-neon-xhigh`
- For explicit user-named models (e.g. `Neon High`, `Hydrogen Medium`), resolve via `collab_probe_models(workspace, channel="antigravity_desktop_sidecar", model_name=...)`.

## 3. Dispatch with Mandatory Task Brief v2 & Stop-Turn (Zero Polling)
1. Ensure an Antigravity-owned task exists via `collab_init_task(workspace, task_id, title, owner_agent="antigravity")`.
2. Call `collab_desktop_send` with a unique `request_id`, `originating_thread_id` (current Codex Desktop thread UUID for automatic push-back), `auto_wake=true` (default), and the structured `task_brief` object (incomplete briefs are rejected by the MCP server):
   - `title`: concise task title
   - `goal_and_context`: Why & What (full background, prior progress, concrete objective)
   - `sources_and_anchors`: exact file paths, literature sections/pages/tables, or code locations + source precedence
   - `definitions_and_facts`: exact metric definitions, units, inclusion/exclusion criteria, verified facts, and rejected leads (prevents semantic/data drift)
   - `scope_and_constraints`: allowed/forbidden paths (state read-only explicitly for analysis tasks) and constraints
   - `deliverables`: expected output format, columns, or artifacts
   - `verification_focus`: dimensions Codex will independently verify (alignment only — never a self-check approval gate)
3. Continuing an existing `conversation` keeps its model by default; to switch model/thinking level on the same conversation, explicitly pass `model=<exact_gemini_id>` and `allow_model_switch=true`.
4. **STOP IMMEDIATELY AFTER DISPATCH**: When `collab_desktop_send` returns `next_action: "STOP_TURN_AND_WAIT"`, briefly report `receipt_id`, target conversation, model, and auto-wake status to the user and **end the turn**. Never poll `collab_desktop_receipt` in a loop.

## 4. Automatic Receipt Push-Back & Independent Verification
- The local zero-token background watcher pushes the completed receipt directly back into the **originating Codex Desktop conversation** once Antigravity stops and the Codex chat is idle:
  - Replies ≤ 12 KB arrive 100% inline without truncation.
  - Replies > 12 KB arrive with the top Receipt Manifest + full local `.md` path; read that file or call `collab_desktop_receipt(workspace, receipt_id)` before verifying.
- Treat incoming wake-receipt turns strictly as verification turns — never re-delegate a receipt message.
- Always independently verify claims against original literature/data/code diffs using the receipt's Provenance and Assumptions/Flags sections.
