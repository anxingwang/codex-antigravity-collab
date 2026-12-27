"""Build a clean, self-contained Windows Release ZIP for GitHub Releases."""

from __future__ import annotations

import argparse
from pathlib import Path
import zipfile

INCLUDE_TOP = (
    "LICENSE",
    "README.md",
    "README.zh-CN.md",
    "pyproject.toml",
    "Install.cmd",
    "Bind-Project.cmd",
    "Doctor.cmd",
    "Uninstall.cmd",
    "packaging",
    "plugins",
    "skills",
    "src",
)

SKIP_PARTS = {"__pycache__", ".git", ".pytest_cache", "dist", "build"}


def build_zip(repo_root: Path, output_zip: Path) -> Path:
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    prefix = output_zip.stem
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in INCLUDE_TOP:
            target = repo_root / item
            if not target.exists():
                continue
            if target.is_file():
                zf.write(target, f"{prefix}/{item}")
                continue
            for file in sorted(target.rglob("*")):
                if not file.is_file():
                    continue
                rel_path = file.relative_to(repo_root)
                if any(part in SKIP_PARTS for part in rel_path.parts) or file.suffix in (".pyc", ".pyo"):
                    continue
                rel = rel_path.as_posix()
                zf.write(file, f"{prefix}/{rel}")
    return output_zip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="0.3.0")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    out = Path(args.output) if args.output else (repo_root.parent / f"codex-antigravity-collab-v{args.version}-win.zip")
    built = build_zip(repo_root, out)
    print(f"Built release archive: {built}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
