"""A Lambda layer with Monty (``pydantic-monty``) pinned in ``uv.lock``, for the watcher Lambda.

Built at synth like :mod:`.lambda_sdk` (hash-checked lock pins; asset hash = digest of the pins),
but Monty is native: this installs the lock's linux aarch64 / CPython 3.12 wheels only. The ``monty``
worker binary lands in the layer's ``bin/``, i.e. :data:`MONTY_BIN` on the function.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import tomllib
from packaging.markers import Marker

from .lambda_sdk import UV_LOCK

BUILD_ROOT = UV_LOCK.parent / "infra" / "build" / "monty"
MONTY_BIN = "/opt/bin/monty"

#: Bumped when the layer's layout/install flags change, so the cached dir + asset hash roll too.
_LAYOUT_VERSION = "1"

#: The Lambda's interpreter, for the lock's fork and dependency markers.
_MARKER_ENV = {
    "python_version": "3.12", "python_full_version": "3.12.0", "implementation_name": "cpython",
    "platform_python_implementation": "CPython", "sys_platform": "linux",
    "platform_system": "Linux", "platform_machine": "aarch64", "os_name": "posix",
}
#: Accepted wheel tags (python, abi, platform): the Lambda's own, or pure Python.
_WHEEL_TAGS = ({"py3", "cp312"}, {"none", "cp312"}, {"any", "manylinux_2_28_aarch64"})


def _applies(marker: str) -> bool:
    return Marker(marker).evaluate(_MARKER_ENV)


def _wheel_fits(url: str) -> bool:
    tags = url.rsplit("/", 1)[-1].removesuffix(".whl").split("-")[-3:]
    return all(set(tag.split(".")) & ok for tag, ok in zip(tags, _WHEEL_TAGS, strict=True))


def lock_requirements(lock_path: Path = UV_LOCK, root: str = "pydantic-monty") -> str:
    """``root``'s closure for the Lambda as a ``--require-hashes`` requirements file.

    A package the lock forks per marker resolves to the version whose ``resolution-markers`` match
    the Lambda; each pin lists only the hashes of its linux aarch64 / cp312 (or pure) wheels.
    """
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    by_name: dict[str, list[dict]] = {}
    for pkg in lock.get("package", []):
        by_name.setdefault(pkg["name"], []).append(pkg)
    lines: dict[str, str] = {}
    stack: list[tuple[str, str | None]] = [(root, None)]
    while stack:
        name, version = stack.pop()
        if name in lines:
            continue
        entries = [p for p in by_name[name] if version in (None, p["version"])]
        if len(entries) > 1:
            entries = [p for p in entries if any(map(_applies, p.get("resolution-markers", [])))]
        if len(entries) != 1:
            raise RuntimeError(f"{name}: {len(entries)} lock entries apply to the Lambda")
        pkg = entries[0]
        wheels = [w for w in pkg.get("wheels") or [] if _wheel_fits(w["url"])]
        if not wheels:
            raise RuntimeError(f"{name} {pkg['version']} has no linux aarch64 / cp312 wheel")
        lines[name] = f"{name}=={pkg['version']} " + " ".join(f"--hash={w['hash']}" for w in wheels)
        stack.extend(
            (d["name"], d.get("version"))
            for d in pkg.get("dependencies", [])
            if "marker" not in d or _applies(d["marker"])
        )
    return "".join(f"{lines[n]}\n" for n in sorted(lines))


def _install_cmd(requirements: Path, target: Path) -> list[str]:
    common = ["--no-deps", "--require-hashes", "--target", str(target), "-r", str(requirements)]
    if shutil.which("uv"):
        return [
            "uv", "pip", "install", "--only-binary", ":all:", "--python-version", "3.12",
            "--python-platform", "aarch64-manylinux_2_28", *common,
        ]
    if importlib.util.find_spec("pip") is None:
        raise RuntimeError("cannot build the Monty layer: no `uv` on PATH and no importable `pip`")
    return [
        sys.executable, "-m", "pip", "install", "--no-compile", "--only-binary=:all:",
        "--python-version", "3.12", "--implementation", "cp", "--platform", "manylinux_2_28_aarch64",
        "--disable-pip-version-check", "--no-input", *common,
    ]


def monty_layer_dir(lock_path: Path = UV_LOCK, build_root: Path = BUILD_ROOT) -> tuple[Path, str]:
    """The built layer directory (``python/`` + ``bin/monty``) and its asset hash; builds it when
    absent, in a temp dir renamed into place (as :func:`.lambda_sdk.sdk_layer_dir`)."""
    requirements = lock_requirements(lock_path)
    key = hashlib.sha256(f"{_LAYOUT_VERSION}\n{requirements}".encode()).hexdigest()
    layer_dir = build_root / key[:16]
    if (layer_dir / "bin" / "monty").is_file():
        return layer_dir, key
    build_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".building-", dir=build_root))
    try:
        req_file = staging / "requirements.txt"
        req_file.write_text(requirements, encoding="utf-8")
        target = staging / "layer" / "python"
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PIP_TARGET")}
        subprocess.run(_install_cmd(req_file, target), check=True, env=env, stdout=subprocess.DEVNULL)
        # Keep only the runtime wheel's binary from <target>/bin (the console scripts' shebangs name
        # the build's Python); the layer serves it at /opt/bin.
        (staging / "layer" / "bin").mkdir()
        (target / "bin" / "monty").rename(staging / "layer" / "bin" / "monty")
        shutil.rmtree(target / "bin")
        for junk in target.rglob("__pycache__"):
            shutil.rmtree(junk, ignore_errors=True)
        (target / ".lock").unlink(missing_ok=True)
        try:
            (staging / "layer").rename(layer_dir)
        except OSError:
            if not (layer_dir / "bin" / "monty").is_file():
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return layer_dir, key
