"""Fetch a repository snapshot from GitHub: the tarball of one commit, extracted to a directory."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import httpx

API = "https://api.github.com"


def _headers(token: str) -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    return h | ({"Authorization": f"Bearer {token}"} if token else {})


def resolve_ref(repo: str, ref: str, token: str, *, client: httpx.Client | None = None) -> str:
    """The commit sha ``ref`` (a branch, tag or sha) points at."""
    c = client or httpx.Client(timeout=30)
    resp = c.get(f"{API}/repos/{repo}/commits/{ref}", headers=_headers(token))
    resp.raise_for_status()
    return str(resp.json()["sha"])


def download(repo: str, sha: str, dest: Path, token: str, *, client: httpx.Client | None = None) -> Path:
    """Extract ``repo`` at commit ``sha`` under ``dest``; returns the snapshot's root directory."""
    c = client or httpx.Client(timeout=300, follow_redirects=True)
    resp = c.get(f"{API}/repos/{repo}/tarball/{sha}", headers=_headers(token))
    resp.raise_for_status()
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")  # refuses absolute paths, links out of dest, devices
    roots = [p for p in dest.iterdir() if p.is_dir()]
    if len(roots) != 1:
        raise RuntimeError(f"expected one top-level directory in the {repo} tarball, found {len(roots)}")
    return roots[0]
