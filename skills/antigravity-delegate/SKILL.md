---
name: antigravity-delegate
description: Bind the current Codex Desktop workspace to its matching Antigravity Desktop project, dispatch structured Task Briefs with dynamic Gemini model selection, stop without polling, and independently verify full-fidelity auto-pushed receipts.
---

# Antigravity Desktop Delegation (`codex-antigravity-collab`)

Always pass the absolute working directory of the current Codex project as `workspace` on every `codex-antigravity-collab` MCP call.

## 0. Delegation Granularity
- **Keep in Codex**: single-file micro-edits, quick follow-up questions, tightly coupled tiny fixes.
- **Delegate to Antigravity**: multi-document / literature extraction, cross-file module implementation or refactoring, long-running analysis.
- **Continue the same conversation**: reuse the task's existing Antigravity conversation whenever possible to retain full context and reduce misunderstandings.

## 1. Project Binding (Zero UUID Hunting)
1. Call `collab_desktop_project(workspace, auto_discover=true)`.
   - If `bound: true`, reuse it immediately.
   - If unbound and `discovered_projects` finds an exact match for this folder, confirm the matched project name & UUID with the user, then call `collab_desktop_project(workspace, antigravity_project_id=<UUID>)`.
   - If the user already told you their Antigravity project UUID, pass it directly as `antigravity_project_id`.
   - Alternatively, users can double-click `Bind-Project.cmd` to pick from a numbered list of their Antigravity projects.
2. Check `enabled` and `online`. If `online` is false after binding, ask the user to restart Antigravity Desktop so the project Sidecar starts.
3. Toggle project auto-delegation via `collab_set_project_switch(workspace, auto_delegate)`. For explicit one-off user delegation while auto-delegation is off, pass `manual=true`.

## 2. Dynamic Gemini Model & Thinking-Level Selection
- Refresh the live Gemini composite catalog on demand with `collab_refresh_models(workspace, channel="antigravity_desktop_sidecar")`.
- For instant routine selection, call `collab_recommend_model(workspace, channel="antigravity_desktop_sidecar", task_tier=...)`:
  - `quick` -> `gemini-4-hydrogen-low`
  - `standard` -> `gemini-4-hydrogen-medium` / `high`
  - `complex` (multi-paper synthesis, drift-prone data extraction, complex coding) -> `gemini-4-neon-high` or `gemini-4-carbon-high` (or `gemini-pro-orchestrator-neon`)
  - `critical_review` -> `gemini-4-neon-xhigh`
- Resolve explicit names (e.g. `Neon High`, `Hydrogen Medium`) with `collab_probe_models(workspace, channel="antigravity_desktop_sidecar", model_name=...)`.

## 3. Fast 3-Step Delegation (Task Brief v2 + Zero Polling)
1. Create or reuse an Antigravity-owned task: `collab_init_task(workspace, task_id, title, owner_agent="antigravity")`.
2. Call `collab_desktop_send` with a unique `request_id`, `originating_thread_id` (current Codex Desktop thread UUID), `auto_wake=true` (default), and the structured `task_brief` object (the MCP server rejects vague prompts):
   - `title`: concise task title
   - `goal_and_context`: Why & What — full background, prior progress, and exact objective
   - `sources_and_anchors`: exact file paths, paper sections/pages/tables, or code symbols/lines + authority order
   - `definitions_and_facts`: exact metric definitions, units, inclusion/exclusion criteria, verified facts, and rejected leads
   - `scope_and_constraints`: allowed/forbidden paths (state read-only explicitly for analysis tasks) and hard constraints
   - `deliverables`: expected output format, table columns, or files
   - `verification_focus`: what Codex will independently verify (alignment only; never a self-check approval gate)
   - Note: `collab_desktop_send` automatically appends the anti-hallucination boundary (`MISSING` / `UNCERTAIN` / `CONFLICT` instead of guessing) and the full-fidelity Receipt Manifest contract (full body preserved + top manifest with provenance & uncertainties).
3. **STOP IMMEDIATELY**: When `collab_desktop_send` returns `next_action: "STOP_TURN_AND_WAIT"`, summarize the `receipt_id`, conversation, model, and auto-wake status to the user and **end your turn immediately**. Never poll `collab_desktop_receipt` in a loop.

## 4. Auto-Pushed Receipts & Independent Verification
- When Antigravity finishes and this Codex Desktop chat is idle, the local zero-token watcher automatically queues the receipt back into **this Codex Desktop conversation**:
  - ≤ 12 KB: 100% full untruncated reply inline.
  - > 12 KB: top Receipt Manifest + full local `.md` path; read the full file or call `collab_desktop_receipt(workspace, receipt_id)` before verifying.
- Never re-delegate an incoming wake receipt; treat that turn strictly as independent verification against source files/literature/diffs.
