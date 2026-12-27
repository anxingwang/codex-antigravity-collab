"""One-click Windows installer, interactive project binder, health checker, and uninstaller."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

MARKET = "codex-antigravity-collab-local"
PLUGIN_NAME = "codex-antigravity-collab"
PLUGIN = f"{PLUGIN_NAME}@{MARKET}"
HOOK_KEY = "codex-antigravity-collab"


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".collab-tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _find_package_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent, here):
        if (cand / "src" / "mcp" / "server.py").is_file():
            return cand
    raise RuntimeError("Could not locate package root containing src/mcp/server.py")


def _paths() -> dict[str, Path]:
    state_env = os.environ.get("COLLAB_STATE_ROOT")
    state_root = (
        Path(state_env).resolve()
        if state_env
        else (Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local" / "share"))) / "codex-antigravity-collab")
    )
    gemini_env = os.environ.get("ANTIGRAVITY_CONFIG_DIR")
    gemini_dir = Path(gemini_env).resolve() if gemini_env else (Path.home() / ".gemini" / "config")
    codex_env = os.environ.get("CODEX_HOME")
    codex_home = Path(codex_env).resolve() if codex_env else (Path.home() / ".codex")
    desktop_plugin = gemini_dir / "plugins" / "collab-desktop"
    return {
        "state_root": state_root,
        "app": state_root / "app",
        "record": state_root / "app" / "installation.json",
        "gemini": gemini_dir,
        "gemini_config": gemini_dir / "config.json",
        "gemini_hooks": gemini_dir / "hooks.json",
        "desktop_plugin": desktop_plugin,
        "bridge": desktop_plugin / "sidecars" / "bridge" / "bridge.py",
        "codex_home": codex_home,
        "codex_skill": codex_home / "skills" / "antigravity-delegate" / "SKILL.md",
    }


def _resolve_codex() -> list[str] | None:
    explicit = os.environ.get("CODEX_APP_RUNTIME_CLI_PATH")
    if explicit and Path(explicit).is_file():
        return [explicit]
    exe = shutil.which("codex.exe")
    if exe:
        return [exe]
    found = shutil.which("codex")
    if sys.platform == "win32":
        if found and found.lower().endswith((".cmd", ".bat")):
            shim_dir = Path(found).resolve().parent
            for native in sorted((shim_dir / "node_modules" / "@openai").glob("**/codex.exe")):
                if native.is_file():
                    return [str(native)]
            js_entry = shim_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            node_exe = shim_dir / "node.exe"
            node_cmd = str(node_exe) if node_exe.is_file() else shutil.which("node.exe") or shutil.which("node")
            if js_entry.is_file() and node_cmd:
                return [node_cmd, str(js_entry)]
        bundled = Path.home() / ".codex" / "plugins" / ".plugin-appserver" / "codex.exe"
        if bundled.is_file():
            return [str(bundled)]
    return [found] if found else None


def _ensure_src_on_path(p: dict[str, Path], source: Path) -> None:
    for cand in (p["app"] / "src", source / "src"):
        if cand.is_dir() and str(cand) not in sys.path:
            sys.path.insert(0, str(cand))


def install(source: Path, p: dict[str, Path]) -> int:
    if sys.version_info < (3, 11):
        print("[ERROR] Python 3.11+ is required.", file=sys.stderr)
        return 1
    codex = _resolve_codex()
    skip_cli = os.environ.get("COLLAB_SKIP_CODEX_PLUGIN_CLI") == "1"
    if not codex and not skip_cli:
        print("[ERROR] codex.exe not found on PATH. Install Codex Desktop / CLI first.", file=sys.stderr)
        return 1

    app = p["app"]
    plugin_dst = app / "plugins" / "collab-codex"
    desktop_dst = p["desktop_plugin"]
    bridge_dst = p["bridge"]

    print(f"[1/5] Copying core runtime to {app / 'src'} ...")
    shutil.copytree(source / "src", app / "src", dirs_exist_ok=True)
    shutil.copytree(source / "plugins" / "collab-codex", plugin_dst, dirs_exist_ok=True)

    _write_json(plugin_dst / ".mcp.json", {
        "mcpServers": {
            PLUGIN_NAME: {
                "command": sys.executable,
                "args": ["-m", "mcp.server"],
                "env": {
                    "PYTHONPATH": str(app / "src"),
                    "PYTHONUTF8": "1",
                    "COLLAB_DESKTOP_BRIDGE": str(bridge_dst),
                    "COLLAB_MULTI_PROJECT": "1",
                },
            }
        }
    })
    _write_json(app / ".agents" / "plugins" / "marketplace.json", {
        "name": MARKET,
        "interface": {"displayName": "Codex x Antigravity Collab (Local)"},
        "plugins": [{
            "name": PLUGIN_NAME,
            "source": {"source": "local", "path": "./plugins/collab-codex"},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
        }],
    })

    print("[2/5] Registering Codex MCP plugin and user-level skill ...")
    if not skip_cli:
        assert codex is not None
        # Remove prior local registration if upgrading so re-runs are idempotent.
        subprocess.run([*codex, "plugin", "remove", PLUGIN], check=False, capture_output=True)
        subprocess.run([*codex, "plugin", "marketplace", "remove", MARKET], check=False, capture_output=True)
        subprocess.run([*codex, "plugin", "marketplace", "add", str(app), "--json"], check=True)
        subprocess.run([*codex, "plugin", "add", PLUGIN, "--json"], check=True)
        # Also sync Codex cached plugin skill if present so upgrades take effect immediately.
        cache_skill = p["codex_home"] / "plugins" / "cache" / MARKET / PLUGIN_NAME / "0.3.0" / "skills" / "collab" / "SKILL.md"
        if cache_skill.parent.is_dir():
            shutil.copy2(source / "plugins" / "collab-codex" / "skills" / "collab" / "SKILL.md", cache_skill)

    user_skill_src = source / "skills" / "antigravity-delegate" / "SKILL.md"
    user_skill_dst = p["codex_skill"]
    had_user_skill = user_skill_dst.is_file()
    if had_user_skill and not (app / "backups" / "antigravity-delegate-SKILL.md").is_file():
        (app / "backups").mkdir(parents=True, exist_ok=True)
        shutil.copy2(user_skill_dst, app / "backups" / "antigravity-delegate-SKILL.md")
    user_skill_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(user_skill_src, user_skill_dst)

    print(f"[3/5] Installing Antigravity Sidecar to {desktop_dst} ...")
    previous = _read_json(p["record"])
    sidecar_backups = list(previous.get("sidecar_backups") or [])
    if not previous:
        for rel in ("plugin.json", "sidecars/bridge/bridge.py"):
            old = desktop_dst / rel
            if old.is_file():
                bpath = app / "backups" / "collab-desktop" / rel
                bpath.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(old, bpath)
                sidecar_backups.append(rel)
    shutil.copytree(source / "plugins" / "collab-desktop", desktop_dst, dirs_exist_ok=True)

    print(f"[4/5] Merging Antigravity Stop Hook into {p['gemini_hooks']} ...")
    hooks = _read_json(p["gemini_hooks"])
    if p["gemini_hooks"].is_file():
        bak_dir = app / "backups"
        bak_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p["gemini_hooks"], bak_dir / f"hooks-{int(time.time())}.json")
    py_exe = sys.executable.replace("\\", "/")
    br_path = str(bridge_dst).replace("\\", "/")
    hooks[HOOK_KEY] = {
        "Stop": [{
            "type": "command",
            "command": f'"{py_exe}" "{br_path}" record-stop',
        }]
    }
    _write_json(p["gemini_hooks"], hooks)

    _write_json(p["record"], {
        "version": "0.3.0",
        "installed_at": int(time.time()),
        "hook_key": HOOK_KEY,
        "had_user_skill": had_user_skill,
        "sidecar_backups": sidecar_backups,
    })

    print("[5/5] Running health check (--doctor) ...")
    doctor(source, p)
    print("\n=== Installation Complete ===")
    print("Next steps:")
    print("  1. Restart both Codex Desktop and Antigravity Desktop.")
    print("  2. Run Bind-Project.cmd (or `python packaging/install.py --bind`) to pair your project folder in 1 step.")
    return 0


def uninstall(p: dict[str, Path]) -> int:
    record = _read_json(p["record"])
    if not record:
        print("[WARN] No managed codex-antigravity-collab installation record found.")
        return 1

    codex = _resolve_codex()
    skip_cli = os.environ.get("COLLAB_SKIP_CODEX_PLUGIN_CLI") == "1"
    if codex and not skip_cli:
        subprocess.run([*codex, "plugin", "remove", PLUGIN], check=False)
        subprocess.run([*codex, "plugin", "marketplace", "remove", MARKET], check=False)

    # Remove only our Stop hook entry, preserving all other user hooks.
    if p["gemini_hooks"].is_file():
        hooks = _read_json(p["gemini_hooks"])
        if HOOK_KEY in hooks:
            hooks.pop(HOOK_KEY, None)
            _write_json(p["gemini_hooks"], hooks)

    # Remove managed project sidecar registrations from ~/.gemini/config/config.json.
    if p["gemini_config"].is_file():
        cfg = _read_json(p["gemini_config"])
        sidecars = cfg.get("sidecars")
        if isinstance(sidecars, dict):
            for key in tuple(sidecars):
                entry = sidecars[key]
                project = entry.get("projectId") if isinstance(entry, dict) else None
                if project and key == f"collab-desktop/project-{project}":
                    sidecars.pop(key, None)
            _write_json(p["gemini_config"], cfg)

    # Restore backed-up Sidecar files or remove installed ones.
    desktop_dst = p["desktop_plugin"]
    backups = set(record.get("sidecar_backups") or [])
    for rel in ("plugin.json", "sidecars/bridge/bridge.py"):
        bpath = p["app"] / "backups" / "collab-desktop" / rel
        target = desktop_dst / rel
        if rel in backups and bpath.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bpath, target)
        else:
            target.unlink(missing_ok=True)

    # Restore or remove user-level skill.
    skill_bak = p["app"] / "backups" / "antigravity-delegate-SKILL.md"
    if record.get("had_user_skill") and skill_bak.is_file():
        shutil.copy2(skill_bak, p["codex_skill"])
    else:
        p["codex_skill"].unlink(missing_ok=True)

    p["record"].unlink(missing_ok=True)
    print("Uninstalled codex-antigravity-collab cleanly. Your workspaces and collaboration history were preserved.")
    return 0


def bind_interactive(source: Path, p: dict[str, Path], folder_arg: str | None = None, project_uuid: str | None = None) -> int:
    _ensure_src_on_path(p, source)
    from core.desktop_projects import desktop_project, discover_antigravity_projects, match_antigravity_projects
    from core.service import CollabService

    bridge = p["bridge"]
    if not bridge.is_file():
        print("[ERROR] Desktop Sidecar is not installed yet. Run Install.cmd first.", file=sys.stderr)
        return 1

    if folder_arg and project_uuid:
        ws = Path(folder_arg).resolve()
        res = desktop_project(bridge, ws, bind_id=project_uuid)
        CollabService(ws).bind_project(init_missing=False)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        print("\nBound! Restart Antigravity Desktop if `online` is false.")
        return 0

    if folder_arg:
        ws = Path(folder_arg).resolve()
        matches = match_antigravity_projects(ws, gemini_config_dir=p["gemini"])
        if len(matches) == 1:
            chosen = matches[0]
            res = desktop_project(bridge, ws, bind_id=chosen["project_id"])
            CollabService(ws).bind_project(init_missing=False)
            print(f"Auto-matched Antigravity project: {chosen['name']} ({chosen['project_id']})")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            print("\nBound! Restart Antigravity Desktop if `online` is false.")
            return 0
        if len(matches) == 0:
            print(f"[ERROR] No Antigravity project found for folder: {ws}")
            print("In Antigravity Desktop, click Add Project -> Add Folder and select that exact folder first.")
            return 1
        projects = matches
    else:
        projects = discover_antigravity_projects(p["gemini"])

    if not projects:
        print("No local Antigravity projects were found under:", p["gemini"] / "projects")
        print("Open Antigravity Desktop, add a folder via Add Project -> Add Folder, then run Bind-Project.cmd again.")
        return 1

    print("\nDiscovered Antigravity Desktop Projects:")
    print("-" * 72)
    valid_entries: list[tuple[dict[str, Any], str]] = []
    for proj in projects:
        folder = proj["folders"][0] if proj["folders"] else ""
        if not folder or not Path(folder).is_dir():
            continue
        existing = desktop_project(bridge, folder)
        status = "BOUND (online)" if (existing and existing.get("online")) else ("BOUND (restart Antigravity)" if existing else "not bound")
        idx = len(valid_entries) + 1
        valid_entries.append((proj, folder))
        print(f"  [{idx}] {proj['name']}")
        print(f"      Folder : {folder}")
        print(f"      UUID   : {proj['project_id']}   [{status}]")
    print("-" * 72)

    if not valid_entries:
        print("No Antigravity projects with existing local folders were found.")
        return 1

    choice = input("\nEnter the number to bind (or press Enter to cancel): ").strip()
    if not choice:
        print("Cancelled.")
        return 0
    if not choice.isdigit() or not (1 <= int(choice) <= len(valid_entries)):
        print("[ERROR] Invalid selection.")
        return 1

    chosen_proj, chosen_folder = valid_entries[int(choice) - 1]
    res = desktop_project(bridge, chosen_folder, bind_id=chosen_proj["project_id"])
    CollabService(chosen_folder).bind_project(init_missing=False)
    print("\nSuccessfully paired:")
    print(f"  Project : {chosen_proj['name']}")
    print(f"  Folder  : {chosen_folder}")
    print(f"  UUID    : {chosen_proj['project_id']}")
    print(f"  Online  : {res.get('online') if res else False}")
    if not (res and res.get("online")):
        print("\nNext step: Restart Antigravity Desktop so the Sidecar worker comes online.")
    return 0


def doctor(source: Path, p: dict[str, Path]) -> int:
    _ensure_src_on_path(p, source)
    from core.desktop_projects import desktop_project, discover_antigravity_projects

    codex = _resolve_codex()
    agy = shutil.which("agy") or (
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe")
        if (Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe").is_file()
        else None
    )
    hooks = _read_json(p["gemini_hooks"])
    hook_ok = HOOK_KEY in hooks and bool(hooks[HOOK_KEY].get("Stop"))

    checks = [
        ("Python >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0]),
        ("Codex CLI (`codex.exe`)", bool(codex), " ".join(codex) if codex else "not found"),
        ("Antigravity CLI (`agy`)", bool(agy), agy or "optional for live model refresh"),
        ("Installed runtime (`app/src`)", (p["app"] / "src" / "mcp" / "server.py").is_file(), str(p["app"] / "src")),
        ("User Codex skill (`antigravity-delegate`)", p["codex_skill"].is_file(), str(p["codex_skill"])),
        ("Antigravity Sidecar (`bridge.py`)", p["bridge"].is_file(), str(p["bridge"])),
        ("Antigravity Stop Hook (`hooks.json`)", hook_ok, str(p["gemini_hooks"])),
    ]
    print("\n=== codex-antigravity-collab Doctor ===")
    all_ok = True
    for label, ok, detail in checks:
        tag = "OK  " if ok else "WARN"
        if not ok and label != "Antigravity CLI (`agy`)":
            all_ok = False
        print(f"  [{tag}] {label}: {detail}")

    if p["bridge"].is_file():
        projects = discover_antigravity_projects(p["gemini"])
        bound_count = 0
        for proj in projects:
            for folder in proj["folders"]:
                if Path(folder).is_dir():
                    b = desktop_project(p["bridge"], folder)
                    if b:
                        bound_count += 1
                        print(f"  [BIND] {proj['name']} -> {folder} (online={b['online']})")
        if bound_count == 0:
            print("  [INFO] No bound projects yet. Run Bind-Project.cmd to pair your first project.")
    return 0 if all_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uninstall", action="store_true", help="Remove managed plugin, hook, and sidecar cleanly")
    parser.add_argument("--doctor", action="store_true", help="Run installation and binding health checks")
    parser.add_argument("--bind", nargs="?", const="", default=None, metavar="FOLDER", help="Bind a workspace folder (interactive menu when omitted)")
    parser.add_argument("--project-id", default=None, help="Explicit Antigravity project UUID (optional with --bind FOLDER)")
    args = parser.parse_args(argv)

    source = _find_package_root()
    p = _paths()

    if args.uninstall:
        return uninstall(p)
    if args.doctor:
        return doctor(source, p)
    if args.bind is not None:
        return bind_interactive(source, p, folder_arg=args.bind or None, project_uuid=args.project_id)
    return install(source, p)


if __name__ == "__main__":
    raise SystemExit(main())
