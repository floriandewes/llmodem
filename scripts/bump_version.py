#!/usr/bin/env python3
"""Bump or validate the llmodem patch version across pyproject.toml and llmodem/__init__.py."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_REL = "llmodem/__init__.py"
PYPROJECT_REL = "pyproject.toml"

INIT_RE = re.compile(r'^(__version__\s*=\s*")(\d+\.\d+\.\d+)(")', re.MULTILINE)
PYPROJECT_RE = re.compile(r'^(version\s*=\s*")(\d+\.\d+\.\d+)(")', re.MULTILINE)


def _parse_semver(ver: str) -> tuple[int, int, int]:
    parts = ver.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"invalid X.Y.Z version: {ver!r}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def _extract(pattern: re.Pattern[str], text: str, source: str) -> str:
    m = pattern.search(text)
    if not m:
        raise ValueError(f"could not find version in {source}")
    return m.group(2)


def _read_git(rev: str, rel_path: str) -> str | None:
    res = subprocess.run(
        ["git", "show", f"{rev}:{rel_path}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def _has_head() -> bool:
    res = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def check_versions(*, staged: bool = False, require_bump: bool = False) -> int:
    if staged:
        init_txt = _read_git("", INIT_REL)
        pyp_txt = _read_git("", PYPROJECT_REL)
        if init_txt is None or pyp_txt is None:
            print(
                f"error: both {INIT_REL} and {PYPROJECT_REL} must exist in git index",
                file=sys.stderr,
            )
            return 1
    else:
        init_txt = (ROOT / INIT_REL).read_text(encoding="utf-8")
        pyp_txt = (ROOT / PYPROJECT_REL).read_text(encoding="utf-8")

    init_ver = _extract(INIT_RE, init_txt, INIT_REL)
    pyp_ver = _extract(PYPROJECT_RE, pyp_txt, PYPROJECT_REL)
    init_t = _parse_semver(init_ver)
    _parse_semver(pyp_ver)

    if init_ver != pyp_ver:
        print(
            f"error: version mismatch: {INIT_REL}={init_ver} vs {PYPROJECT_REL}={pyp_ver}",
            file=sys.stderr,
        )
        return 1

    if require_bump and _has_head():
        head_init = _read_git("HEAD", INIT_REL)
        head_pyp = _read_git("HEAD", PYPROJECT_REL)
        if head_init and head_pyp:
            head_ver = _extract(INIT_RE, head_init, f"HEAD:{INIT_REL}")
            head_t = _parse_semver(head_ver)
            if init_t <= head_t:
                print(
                    f"error: version must be bumped from HEAD ({head_ver} -> e.g. "
                    f"{head_t[0]}.{head_t[1]}.{head_t[2] + 1}).\n"
                    f"Run: python3 scripts/bump_version.py && git add {INIT_REL} {PYPROJECT_REL}",
                    file=sys.stderr,
                )
                return 1

    print(f"version ok: {init_ver}")
    return 0


def bump_patch() -> int:
    init_path = ROOT / INIT_REL
    pyp_path = ROOT / PYPROJECT_REL
    init_txt = init_path.read_text(encoding="utf-8")
    pyp_txt = pyp_path.read_text(encoding="utf-8")

    init_ver = _extract(INIT_RE, init_txt, INIT_REL)
    pyp_ver = _extract(PYPROJECT_RE, pyp_txt, PYPROJECT_REL)
    if init_ver != pyp_ver:
        print(
            f"error: version mismatch before bump: {INIT_REL}={init_ver} vs {PYPROJECT_REL}={pyp_ver}",
            file=sys.stderr,
        )
        return 1

    major, minor, patch = _parse_semver(init_ver)
    next_ver = f"{major}.{minor}.{patch + 1}"

    init_path.write_text(
        INIT_RE.sub(rf"\g<1>{next_ver}\g<3>", init_txt, count=1),
        encoding="utf-8",
    )
    pyp_path.write_text(
        PYPROJECT_RE.sub(rf"\g<1>{next_ver}\g<3>", pyp_txt, count=1),
        encoding="utf-8",
    )
    print(f"{init_ver} -> {next_ver}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate that versions match instead of bumping",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Read versions from git index instead of working tree (with --check)",
    )
    parser.add_argument(
        "--require-bump",
        action="store_true",
        help="Require version to be strictly higher than HEAD (with --check)",
    )
    args = parser.parse_args()
    if args.check:
        return check_versions(staged=args.staged, require_bump=args.require_bump)
    return bump_patch()


if __name__ == "__main__":
    raise SystemExit(main())
