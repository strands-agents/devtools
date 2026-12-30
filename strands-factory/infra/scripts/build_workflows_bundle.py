#!/usr/bin/env python3
"""Build the workflows runtime's code bundle, the directory WorkflowsStack ships as a code asset.

Layout (``python main.py`` from the bundle root; ``main.py`` puts ``src/`` on ``sys.path``)::

    main.py
    src/strandly_workflows/      the framework and the workflow definitions
    src/pr_review_extractor/     pr-review-refresh's pipeline
    src/strandly/                the import-light ``strandly`` package (``ops.people``, ``core.config``)
    configs/pr-review-extractor/ the extractor's repository + memory configs
    <dependencies>               ``workflows/uv.lock``, exported with hashes, installed for Linux arm64

The two sibling projects and ``strandly`` ship as source (like the agent bundle's ``src/``); only
third-party dependencies are installed, from the lock, so the bundle builds the same on any host.
``--extra-source SRC=DEST`` (repeatable) also ships a file or directory of workflows defined outside
``strandly_workflows`` (see ``WorkflowsStack.add_workflow``); ``DEST`` is relative to the bundle root
and may not replace anything the bundle already holds.

    python infra/scripts/build_workflows_bundle.py --out infra/build/workflows
"""

from __future__ import annotations

import argparse
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_AGENT = runpy.run_path(str(Path(__file__).with_name("build_agent_bundle.py")))
install_dependencies = _AGENT["install_dependencies"]
strip_local_install_metadata = _AGENT["strip_local_install_metadata"]
fix_shebangs = _AGENT["fix_shebangs"]
bundle_size = _AGENT["bundle_size"]
MAX_UNCOMPRESSED_BYTES = _AGENT["MAX_UNCOMPRESSED_BYTES"]

#: (source, destination in the bundle), relative to the repo root / bundle root.
SOURCES = (
    ("workflows/main.py", "main.py"),
    ("workflows/src/strandly_workflows", "src/strandly_workflows"),
    ("pr-review-extractor/src/pr_review_extractor", "src/pr_review_extractor"),
    ("harness/src/strandly", "src/strandly"),
    ("pr-review-extractor/configs", "configs/pr-review-extractor"),
)
#: Path dependencies of ``workflows/`` that ship as source, not from the lock.
LOCAL_PACKAGES = ("pr-review-extractor",)
#: Packages the runtime cannot start without; an export missing one is refused.
REQUIRED_PINS = ("bedrock-agentcore", "boto3", "pydantic", "httpx", "pyyaml")


def export_requirements(dest: Path) -> None:
    """``uv export --frozen`` the workflows project's runtime dependencies (pins + hashes)."""
    cmd = ["uv", "export", "--frozen", "--format", "requirements-txt", "--no-emit-project", "--no-dev",
           "-o", str(dest)]  # fmt: skip
    for package in LOCAL_PACKAGES:
        cmd += ["--no-emit-package", package]
    subprocess.run(cmd, check=True, cwd=REPO_ROOT / "workflows")
    lines = dest.read_text().splitlines()
    pinned = {line.split("==", 1)[0].strip().lower() for line in lines if "==" in line and not line.startswith(" ")}
    missing = [pkg for pkg in REQUIRED_PINS if pkg not in pinned]
    if missing:
        raise RuntimeError(f"uv export produced no pin for {missing} (is workflows/uv.lock complete?)")
    if any(line.startswith(("-e ", "./", "../", "file:")) for line in lines):
        raise RuntimeError(f"a local requirement survived in {dest}")


_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info", ".DS_Store")


def _copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dest, ignore=_IGNORE, dirs_exist_ok=True)
    elif src.is_file():
        shutil.copy2(src, dest)
    else:
        raise FileNotFoundError(f"{src} is missing")


def copy_sources(out: Path) -> None:
    for rel_src, rel_dest in SOURCES:
        _copy(REPO_ROOT / rel_src, out / rel_dest)


def parse_extra_source(value: str) -> tuple[Path, Path]:
    """``SRC=DEST`` as (an existing ``SRC``, a relative ``DEST`` inside the bundle)."""
    src, sep, dest = value.partition("=")
    rel = Path(dest)
    if not (sep and src and dest) or rel.is_absolute() or ".." in rel.parts:
        raise argparse.ArgumentTypeError(f"--extra-source {value!r}: expected SRC=DEST, DEST relative inside the bundle")
    if not Path(src).exists():
        raise argparse.ArgumentTypeError(f"--extra-source {value!r}: {src} does not exist")
    return Path(src).resolve(), rel


def copy_extra_sources(out: Path, extras: list[tuple[Path, Path]]) -> None:
    """Copy each extra source to its ``DEST``; one never replaces a path the bundle already holds."""
    for src, rel_dest in extras:
        dest = out / rel_dest
        if dest.exists():
            raise FileExistsError(f"--extra-source {src}={rel_dest}: the bundle already has {rel_dest}")
        _copy(src, dest)


def build(out: Path, extras: list[tuple[Path, Path]] | None = None) -> int:
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        requirements = Path(tmp) / "requirements.txt"
        export_requirements(requirements)
        install_dependencies(requirements, out)
    strip_local_install_metadata(out)
    fixed = fix_shebangs(out / "bin")
    copy_sources(out)
    copy_extra_sources(out, extras or [])
    for cache in out.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    size = bundle_size(out)
    print(f">> workflows bundle {out}: {size / 1024 / 1024:.1f} MiB uncompressed, {fixed} shebang(s) fixed")
    if size > MAX_UNCOMPRESSED_BYTES:
        print(f"!! bundle exceeds AgentCore's {MAX_UNCOMPRESSED_BYTES // 1024 // 1024} MB code limit", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "infra" / "build" / "workflows")
    parser.add_argument(
        "--extra-source", type=parse_extra_source, action="append", default=[], metavar="SRC=DEST",
        help="also ship SRC (a file or directory) at DEST, relative to the bundle root",
    )
    args = parser.parse_args(argv)
    return build(args.out.resolve(), args.extra_source)


if __name__ == "__main__":
    raise SystemExit(main())
