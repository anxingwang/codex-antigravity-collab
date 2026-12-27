"""Non-destructive initialization of generic collaboration templates."""

from __future__ import annotations

from pathlib import Path
from typing import Any

GENERIC_AGENTS_MD = """# Collaboration Rules

1. Read `memory.md` and the active task sheet under `collab/tasks/` before starting work.
2. Only the active owner edits implementation files; the reviewer remains read-only until handoff completes.
3. Use official client entrypoints and user-owned accounts only; never store credentials in the repository.
4. Keep logical `request_id` stable across retries and wait for authoritative terminal settlement before continuing on the same write scope.
"""

GENERIC_MEMORY_MD = """# Collaboration Memory

- Project initialized for Codex x Antigravity collaboration.
- Shared decisions, milestones, and active ownership notes are recorded here.
"""

GENERIC_T001_MD = """# T001 Collaboration Task Sheet

- Status: initialized
- Owner: codex
- Reviewer: antigravity

## Notes

- Record task goals, baseline, changes, verification results, and handoff decisions here.
"""


def init_missing_templates(workspace_path: str | Path) -> dict[str, Any]:
    """Create missing AGENTS.md, memory.md, and collab/tasks/T001.md without modifying existing files."""
    ws = Path(workspace_path).resolve()
    targets: list[tuple[str, Path, str]] = [
        ("AGENTS.md", ws / "AGENTS.md", GENERIC_AGENTS_MD),
        ("memory.md", ws / "memory.md", GENERIC_MEMORY_MD),
        ("collab/tasks/T001.md", ws / "collab" / "tasks" / "T001.md", GENERIC_T001_MD),
    ]
    created: list[str] = []
    preserved: list[str] = []
    for rel, path, content in targets:
        if path.exists():
            preserved.append(rel)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        created.append(rel)
    return {
        "workspace_path": str(ws),
        "created": created,
        "preserved": preserved,
        "paths": {
            "agents_md": str(ws / "AGENTS.md"),
            "memory_md": str(ws / "memory.md"),
            "tasks_dir": str(ws / "collab" / "tasks"),
            "default_task": str(ws / "collab" / "tasks" / "T001.md"),
        },
    }
