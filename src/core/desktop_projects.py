"""Resolve and bind Antigravity Sidecars by pinned workspace, with automatic project discovery."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import unquote, urlparse
from uuid import UUID

from storage.sqlite_store import default_db_path, default_state_root


PREFIX = "collab-desktop/"


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        json.dump(value, file, ensure_ascii=False, indent=2)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _gemini_config_dir(gemini_config_dir: Path | None = None) -> Path:
    if gemini_config_dir is not None:
        return Path(gemini_config_dir).resolve()
    env_dir = os.environ.get("ANTIGRAVITY_CONFIG_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".gemini" / "config").resolve()


def _parse_folder_uri(uri: str) -> Path | None:
    if not isinstance(uri, str) or not uri.strip():
        return None
    raw = uri.strip()
    if raw.lower().startswith("file://"):
        parsed = urlparse(raw)
        path_str = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path_str = f"//{parsed.netloc}{path_str}"
        elif sys.platform == "win32" and len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
        if not path_str:
            return None
        try:
            return Path(path_str).resolve()
        except OSError:
            return Path(path_str)
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def discover_antigravity_projects(gemini_config_dir: Path | None = None) -> list[dict[str, Any]]:
    """Scan local Antigravity project definitions (`~/.gemini/config/projects/*.json`)."""
    projects_dir = _gemini_config_dir(gemini_config_dir) / "projects"
    if not projects_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for file in sorted(projects_dir.glob("*.json")):
        try:
            data = read_json(file)
        except (OSError, json.JSONDecodeError):
            continue
        project_id = data.get("id")
        if not isinstance(project_id, str):
            continue
        try:
            project_id = str(UUID(project_id))
        except ValueError:
            continue
        resources = ((data.get("projectResources") or {}).get("resources")) or []
        folders: list[str] = []
        for item in resources:
            if not isinstance(item, dict):
                continue
            parsed = _parse_folder_uri(item.get("folderUri") or "")
            if parsed is not None:
                folder_str = str(parsed)
                if folder_str not in folders:
                    folders.append(folder_str)
        found.append({
            "project_id": project_id,
            "name": str(data.get("name") or file.stem),
            "folders": folders,
            "source_file": str(file),
        })
    return found


def match_antigravity_projects(
    workspace: str | Path,
    *,
    gemini_config_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Return Antigravity projects whose folderUri matches the given local workspace folder."""
    ws = Path(workspace).resolve()
    matches: list[dict[str, Any]] = []
    for project in discover_antigravity_projects(gemini_config_dir):
        for folder in project["folders"]:
            try:
                if Path(folder).resolve() == ws:
                    matches.append(project)
                    break
            except OSError:
                continue
    return matches


def _bindings(config: dict[str, Any], plugin: Path):
    for key, entry in config.get("sidecars", {}).items():
        name = key.removeprefix(PREFIX)
        project_id = entry.get("projectId") if isinstance(entry, dict) else None
        if not key.startswith(PREFIX) or not isinstance(project_id, str):
            continue
        try:
            if str(UUID(project_id)) != project_id or name not in ("bridge", f"project-{project_id}"):
                continue
        except ValueError:
            continue
        manifest = read_json(plugin / "sidecars" / name / "sidecar.json")
        args = manifest.get("args", [])
        if not isinstance(args, list) or "--workspace" not in args[:-1] or args[1:3] != [project_id, "worker"]:
            continue
        workspace = Path(args[args.index("--workspace") + 1])
        if workspace.is_absolute():
            yield key, project_id, workspace.resolve(), entry


def desktop_project(
    bridge: str | Path,
    workspace: str | Path,
    *,
    bind_id: str | None = None,
    auto_discover: bool = False,
) -> dict[str, Any] | None:
    bridge = Path(bridge).resolve(strict=True)
    workspace = Path(workspace).resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("Workspace must be an existing shared directory")
    plugin = bridge.parents[2]
    gemini_config_dir = plugin.parents[1]
    config_path = gemini_config_dir / "config.json"
    root = default_state_root()

    if bind_id is None:
        for key, project_id, path, entry in _bindings(read_json(config_path), plugin):
            if path == workspace:
                return _result(root, key, project_id, path, entry)
        if auto_discover:
            candidates = match_antigravity_projects(workspace, gemini_config_dir=gemini_config_dir)
            return {
                "workspace": str(workspace),
                "bound": False,
                "discovered_projects": candidates,
                "hint": (
                    f"Found exact Antigravity match: {candidates[0]['name']} ({candidates[0]['project_id']}). Confirm with user and call collab_desktop_project(workspace=..., antigravity_project_id={candidates[0]['project_id']!r})."
                    if len(candidates) == 1
                    else (
                        "Multiple Antigravity projects match this folder. Ask the user which project_id to bind."
                        if len(candidates) > 1
                        else "No Antigravity project found for this folder. In Antigravity Desktop, open Add Project -> Add Folder and select this exact folder first."
                    )
                ),
            }
        return None

    project_id = str(UUID(bind_id))
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "desktop-bindings.sqlite3", timeout=10)) as lock, lock:
        lock.execute("BEGIN IMMEDIATE")
        config = read_json(config_path)
        for key, current, path, entry in _bindings(config, plugin):
            if path == workspace and current == project_id:
                if entry.get("enabled") is not True:
                    entry["enabled"] = True
                    write_json(config_path, config)
                return _result(root, key, current, path, entry)
            if path == workspace or current == project_id:
                raise ValueError("The workspace or Antigravity project is already paired with another project")

        state = read_json(root / "desktop" / project_id / "project_binding.json")
        if state and (
            Path(state["workspace"]).resolve() != workspace
            or Path(state["db_path"]).resolve() != default_db_path(workspace).resolve()
        ):
            raise ValueError("The Sidecar has existing state for a different workspace or store")
        name = f"project-{project_id}"
        key = PREFIX + name
        sidecars = config.setdefault("sidecars", {})
        if key in sidecars or any(
            isinstance(entry, dict) and entry.get("projectId") == project_id and other.startswith(PREFIX)
            for other, entry in sidecars.items()
        ):
            raise ValueError("An existing Sidecar entry for this project requires manual repair")
        entry = {"enabled": True, "projectId": project_id, "schemaVersion": 1}
        write_json(plugin / "sidecars" / name / "sidecar.json", {
            "command": sys.executable,
            "args": [str(bridge), project_id, "worker", "--workspace", str(workspace)],
            "description": "Codex-Antigravity Collaboration project worker",
            "restart_policy": "always",
        })
        sidecars[key] = entry
        write_json(config_path, config)
        return _result(root, key, project_id, workspace, entry)


def _result(root: Path, key: str, project_id: str, workspace: Path, entry: dict[str, Any]) -> dict[str, Any]:
    heartbeat = root / "desktop" / project_id / "heartbeat.json"
    online = entry.get("enabled") is True and heartbeat.is_file() and time.time() - heartbeat.stat().st_mtime <= 45
    return {
        "project_id": project_id,
        "workspace": str(workspace),
        "sidecar": key,
        "enabled": entry.get("enabled") is True,
        "online": online,
        "bound": True,
    }
