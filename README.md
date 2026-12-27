# codex-antigravity-collab

**English** | [简体中文](README.zh-CN.md)

A **zero-dependency, local desktop-to-desktop collaboration bridge** connecting **Codex Desktop** and **Antigravity Desktop** through official local entrypoints (MCP + Antigravity Sidecar + Stop Hook + `codex queue`).

Use **Codex Desktop** as your orchestrator and independent reviewer, and delegate heavy coding, multi-file refactoring, or deep literature/data analysis to **Antigravity Desktop** — with **zero API keys, zero proxies, zero polling loops, and automatic full-fidelity receipt push-back directly into your original Codex Desktop conversation**.

---

## Why This Project?

Most multi-agent frameworks require pay-per-token API keys and run opaque headless loops. When you already use **Codex Desktop** and **Antigravity Desktop** side by side, three real pain points show up immediately:

1. **Vague delegation causes drift**: Hand-wavy prompts cause the worker agent to guess definitions, hallucinate missing literature values, or modify out-of-scope files.
2. **Polling burns tokens & context**: Having Codex poll for completion wastes tokens and pollutes its context window.
3. **Truncated summaries cause misinterpretation**: Blindly summarizing or truncating worker replies causes the reviewer to miss critical details or accept subtle errors.

`codex-antigravity-collab` solves all three directly at the protocol layer:

| Feature | How It Works |
| --- | --- |
| **Official Desktop-to-Desktop Native Sessions** | Reuses your signed-in Codex Desktop and Antigravity Desktop accounts. No API keys, no model proxies, no credential forwarding. |
| **Mandatory Structured Task Brief v2 (Hard Gate)** | `collab_desktop_send` validates required fields (`goal_and_context`, `sources_and_anchors`, `definitions_and_facts`, `scope_and_constraints`) and rejects vague prompts before dispatch. Automatically injects anti-hallucination boundaries (`MISSING` / `UNCERTAIN` / `CONFLICT`) and requires provenance citations without a rubber-stamp self-check gate. |
| **Zero-Polling + Automatic Push-Back to Codex Desktop** | After dispatch, Codex receives `STOP_TURN_AND_WAIT` and ends its turn immediately (0 polling tokens). A detached local Python watcher waits for Antigravity's official `Stop` Hook, waits until your original Codex Desktop chat is idle, and enqueues the receipt directly back into **your original Codex Desktop conversation** via `codex queue`. |
| **Full-Fidelity Receipts (Never Silently Truncated)** | Replies ≤ 12 KB are pushed 100% inline. Replies > 12 KB are persisted in full to a local `.md` file and delivered with the top **Receipt Manifest** + exact file path / `collab_desktop_receipt` pointer so Codex always verifies the full output. |
| **Dynamic Antigravity Gemini Model & Thinking-Level Selection** | Dynamically discovers live Gemini composite model IDs (`Neon`, `Carbon`, `Helium`, `Hydrogen`, `Orchestrator` + `low`/`medium`/`high`/`xhigh`) via official `agy acp`, caches locally for instant dispatch, and supports switching model/thinking level on existing chats (`--as-user --model`). |
| **Zero External Dependencies** | Pure Python 3.11+ standard library. No `pip install`, no Node runtime required. |

---

## Architecture

```mermaid
sequenceDiagram
    participant U as User
    participant C as Codex Desktop (Original Chat)
    participant MCP as codex-antigravity-collab MCP
    participant SC as Antigravity Sidecar
    participant AGY as Antigravity Desktop
    participant W as Local Watcher (0 Token)

    U->>C: Give complex task / literature analysis
    C->>MCP: 1. Recommend or select Gemini model + thinking level
    C->>MCP: 2. collab_desktop_send(task_brief, originating_thread_id)
    Note over MCP: Hard gate validates Task Brief v2<br/>Injects anti-hallucination & Receipt Manifest contract
    MCP->>SC: Enqueue into project Sidecar inbox
    MCP->>W: Register & spawn detached local watcher
    MCP-->>C: Return receipt_id + STOP_TURN_AND_WAIT
    C-->>U: Brief dispatch summary & end turn (0 polling)

    SC->>AGY: agentapi new-conversation / send-message (--as-user --model)
    AGY-->>SC: Turn finishes -> Official Stop Hook fires (fullyIdle=true)
    W->>W: Reconcile terminal state & save 100% full receipt
    W->>W: Wait until original Codex Desktop thread is idle
    W->>C: codex queue --thread <UUID> --message <full receipt / manifest+path>
    C->>C: Independently verify against source files / literature & report to user
```

---

## Requirements

- **Windows 10 / 11**
- **Python 3.11+** (`python` or `py -3` on `PATH`)
- **Codex Desktop** (with `codex.exe` on `PATH`)
- **Antigravity Desktop** (with official `agy` CLI installed for live model discovery)

---

## 3-Minute One-Click Installation

### Option 1: From GitHub Release ZIP (Recommended)

1. Download and extract `codex-antigravity-collab-v0.3.0-win.zip` from Releases.
2. Close **Codex Desktop** and **Antigravity Desktop**.
3. Double-click **`Install.cmd`** (or run `python packaging/install.py` in a terminal).
4. Restart both **Codex Desktop** and **Antigravity Desktop**.

### Option 2: From Source (`git clone`)

```powershell
git clone https://github.com/anxingwang/codex-antigravity-collab.git
cd codex-antigravity-collab
python packaging/install.py
```

### What the Installer Sets Up Automatically

- Copies the isolated Python runtime to `%LOCALAPPDATA%\codex-antigravity-collab\app\src`
- Registers the local MCP plugin (`codex-antigravity-collab`) in Codex
- Installs the user-level Codex skill to `%USERPROFILE%\.codex\skills\antigravity-delegate\SKILL.md`
- Installs the Antigravity Sidecar plugin to `%USERPROFILE%\.gemini\config\plugins\collab-desktop\`
- Safely merges the official Antigravity `Stop` Hook into `%USERPROFILE%\.gemini\config\hooks.json` (creates a timestamped backup and preserves all existing user hooks)
- Runs a built-in health check (`--doctor`)

---

## Binding a Project Between Codex Desktop & Antigravity Desktop

Both apps must point to the **exact same local folder**. Make sure the folder is already added as a project in Antigravity Desktop (`Add Project → Add Folder`).

Choose whichever of the 3 binding methods you prefer:

### Method 1: One-Click Interactive Menu (Fastest — No UUID Hunting!)

1. Double-click **`Bind-Project.cmd`** (or run `python packaging/install.py --bind`).
2. The tool automatically scans `%USERPROFILE%\.gemini\config\projects\*.json` and prints a numbered list of all your Antigravity projects with their folder paths and UUIDs:
   ```text
   Discovered Antigravity Desktop Projects:
     [1] MyResearchProject
         Folder : D:\Projects\MyResearchProject
         UUID   : 12345678-1234-4123-8123-123456789abc   [not bound]
   Enter the number to bind: 1
   ```
3. Type the number and press Enter.
4. Restart **Antigravity Desktop** so the project's Sidecar worker comes online.

You can also bind a specific folder directly from the terminal:

```powershell
python packaging/install.py --bind "D:\Projects\MyResearchProject"
```

### Method 2: Auto-Discover Inside Codex Desktop Chat

Open the same folder in **Codex Desktop** and simply say:

> *"Bind this project to Antigravity."*

Codex calls `collab_desktop_project(workspace, auto_discover=true)`, finds the matching Antigravity project automatically, shows you the project name and UUID for confirmation, and binds it.

### Method 3: Tell Codex the Antigravity Project UUID Directly

If you already know your Antigravity project UUID (visible in `%USERPROFILE%\.gemini\config\projects\*.json` under `"id"`), simply tell Codex:

> *"Bind this project to Antigravity project UUID `<your-uuid>`."*

---

## Daily Usage

Once installed and bound:

1. **Refresh Antigravity Models (optional, on demand)**:
   Ask Codex: *"Refresh Antigravity models."*
   Codex caches all available Gemini composite IDs (e.g., `gemini-4-neon-high`, `gemini-4-carbon-high`, `gemini-4-hydrogen-medium`, `gemini-pro-orchestrator-neon`).
2. **Delegate a Task**:
   Ask Codex to delegate a complex implementation or deep literature analysis to Antigravity (e.g., *"Delegate this paper data extraction to Antigravity using Neon High"* or *"Delegate the parser refactor to Antigravity"*).
   - Codex fills the 7-section **Task Brief v2** (background, source anchors, exact definitions/units/criteria, boundaries, deliverables, verification focus).
   - Codex dispatches via `collab_desktop_send` and **immediately ends its turn** without polling.
   - Antigravity executes visibly inside your Antigravity Desktop project.
   - When Antigravity finishes, the local zero-token watcher automatically pushes the complete receipt right back into your **Codex Desktop conversation** for independent verification.

### Recommended Model Selection Tiers (Gemini Only)

| Task Tier | Typical Work | Default Recommended ID |
| --- | --- | --- |
| `quick` | Formatting, simple lookups, small isolated tasks | `gemini-4-hydrogen-low` |
| `standard` | Routine coding, single-document extraction, unit tests | `gemini-4-hydrogen-medium` / `high` |
| `complex` | Multi-paper synthesis, drift-prone data verification, major refactors | `gemini-4-neon-high` or `gemini-4-carbon-high` (or `gemini-pro-orchestrator-neon`) |
| `critical_review` | Deep root-cause debugging, high-stakes critical verification | `gemini-4-neon-xhigh` |

---

## Health Check, Building a Release ZIP & Uninstalling

- **Health Check**: Double-click **`Doctor.cmd`** (or run `python packaging/install.py --doctor`) to verify Python, Codex CLI, installed MCP runtime, Sidecar, `Stop` Hook, and bound projects.
- **Uninstall Cleanly**: Close both desktop apps and double-click **`Uninstall.cmd`** (or run `python packaging/install.py --uninstall`). Removes only managed plugin, skill, sidecar, and hook entries while restoring backups and keeping all your project files and collaboration history intact.
- **Build Release ZIP**:
  ```powershell
  python packaging/build_release.py --version 0.3.0
  ```
- **Run Automated Tests**:
  ```powershell
  python -m unittest discover -s tests -v
  ```

---

## Security & Official Boundaries

- Uses **only** official local client entrypoints (Codex MCP + `codex queue`, Antigravity Sidecar `agentapi`, `agy acp`, official `Stop` Hook).
- Never stores, reads, or forwards API keys, tokens, or account credentials.
- All state, SQLite databases, and full receipts remain 100% local under `%LOCALAPPDATA%\codex-antigravity-collab\`.

---

## License

Released under the [MIT License](LICENSE).
