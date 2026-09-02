"""Build and runtime provenance helpers."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import subprocess
from pathlib import Path


def runtime_provenance() -> dict[str, str | bool | None]:
    """Return provenance baked into the image and injected at deployment."""
    dirty = os.getenv("EO_BUILD_GIT_DIRTY", "unknown").lower()
    return {
        "git_commit": os.getenv("EO_BUILD_GIT_COMMIT", "unknown"),
        "git_dirty": {"true": True, "false": False}.get(dirty),
        "source_digest": os.getenv("EO_BUILD_SOURCE_DIGEST", "unknown"),
        "build_timestamp": os.getenv("EO_BUILD_TIMESTAMP", "unknown"),
        "config_digest": os.getenv("EO_CONFIG_DIGEST", "unknown"),
    }


def source_digest(root: Path) -> str:
    """Hash sorted Docker-context paths and contents independently of metadata."""
    rules = _dockerignore_rules(root / ".dockerignore")
    digest = hashlib.sha256()
    files = sorted(
        path
        for path in root.rglob("*")
        if (path.is_file() or path.is_symlink())
        and ".git" not in path.relative_to(root).parts
        and _included(path.relative_to(root).as_posix(), rules)
    )
    for path in files:
        relative = path.relative_to(root).as_posix().encode()
        content = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return f"sha256:{digest.hexdigest()}"


def source_provenance(root: Path) -> dict[str, str | bool]:
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    status = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=normal"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return {
        "git_commit": commit,
        "git_dirty": bool(status),
        "source_digest": source_digest(root),
    }


def _dockerignore_rules(path: Path) -> list[tuple[bool, str]]:
    if not path.exists():
        return []
    rules = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        included = line.startswith("!")
        pattern = line[1:] if included else line
        rules.append((included, pattern.lstrip("/")))
    return rules


def _included(relative: str, rules: list[tuple[bool, str]]) -> bool:
    included = True
    parts = relative.split("/")
    for rule_includes, raw_pattern in rules:
        directory_rule = raw_pattern.endswith("/")
        pattern = raw_pattern.rstrip("/")
        if "/" in pattern:
            matches = fnmatch.fnmatchcase(relative, pattern)
            if directory_rule:
                matches = matches or relative.startswith(f"{pattern}/")
        else:
            matches = any(fnmatch.fnmatchcase(part, pattern) for part in parts)
        if matches:
            included = rule_includes
    return included


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(source_provenance(args.source_root.resolve()), sort_keys=True))


if __name__ == "__main__":
    main()
