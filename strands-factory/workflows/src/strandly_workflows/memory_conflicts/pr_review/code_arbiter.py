"""The PR review memory's arbiter: which of two conflicting rules does the repository's code follow?

The review memory's records are rules about a codebase, so its current code can settle a conflict
where text cannot (on code-settled cases, the later source date and the Decider were each wrong
about a third of the time). Two Agents (different models) read a snapshot of the repository with
``grep`` and ``read`` tools; every quote they give is checked against the files; a conflict is
settled only when both name the same rule, each with a verified quote. Measured: the two never
named opposite rules on 68 conflicts; they differed only on whether the code settles one.

The snapshot is one GitHub tarball of the commit ``ref`` points at, read into memory: two GitHub
calls a run, however many tool calls the agents make.
"""

from __future__ import annotations

import fnmatch
import io
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from strandly_workflows.memory_conflicts.core.pipeline import (
    Record,
    Ruling,
    Scope,
    new_agent,
    pair_text,
)

GITHUB_API = "https://api.github.com"
SKIP_DIRS = {".git", "node_modules", "build", "dist", "target", ".venv", "__pycache__"}
MAX_FILE_BYTES = 1_000_000
MAX_GREP_LINES = 40
MAX_READ_LINES = 150

PROMPT = (
    "You check which of two conflicting records the CURRENT code of a repository follows. {domain}\n\n"
    "Use the grep and read tools to find the code each record is about. Quote exact lines as evidence. "
    "Answer not_in_code when the code does not exist or does not decide between them; do not guess. "
    "both_scoped = the code follows each record in a different situation. Be efficient: at most ~12 tool calls."
)


class Evidence(BaseModel):
    path: str = Field(description="Repo-relative file path")
    quote: str = Field(description="An exact line copied from the file, verbatim")
    supports: Literal["R1", "R2", "both", "neither"]


class CodeVerdict(BaseModel):
    follows: Literal["R1", "R2", "both_scoped", "neither", "not_in_code"] = Field(
        description=(
            "Which record the current code follows; not_in_code if the code does not settle it"
        )
    )
    evidence: list[Evidence]
    reason: str


# --- the snapshot ----------------------------------------------------------------------------


def _headers(token: str) -> dict[str, str]:
    return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"} | (
        {"Authorization": f"Bearer {token}"} if token else {}
    )


def download(
    repo: str, ref: str, dest: Path, token: str, *, client: httpx.Client | None = None
) -> tuple[Path, str]:
    """Extract ``repo`` at the commit ``ref`` points at under ``dest``: ``(root, sha)``."""
    c = client or httpx.Client(timeout=300, follow_redirects=True)
    resp = c.get(f"{GITHUB_API}/repos/{repo}/commits/{ref}", headers=_headers(token))
    resp.raise_for_status()
    sha = str(resp.json()["sha"])  # recorded with each ruling: which code it was based on
    resp = c.get(f"{GITHUB_API}/repos/{repo}/tarball/{sha}", headers=_headers(token))
    resp.raise_for_status()
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")  # refuses absolute paths, links out of dest, devices
    roots = [p for p in dest.iterdir() if p.is_dir()]
    if len(roots) != 1:
        raise RuntimeError(
            f"expected one top-level directory in the {repo} tarball, found {len(roots)}"
        )
    return roots[0], sha


class Snapshot:
    """The text files of a repository at ``root``, held in memory."""

    def __init__(self, root: Path, *, ref: str = "") -> None:
        self.ref = ref
        self.files: dict[str, str] = {}
        root = root.resolve()
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            if (
                p.is_file()
                and not SKIP_DIRS.intersection(rel.parts)
                and p.stat().st_size <= MAX_FILE_BYTES
            ):
                raw = p.read_bytes()
                if b"\0" not in raw[:4096]:
                    self.files[rel.as_posix()] = raw.decode("utf-8", errors="replace")
        self._flat: dict[str, str] = {}

    def grep(self, pattern: str, glob: str = "") -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"invalid regex: {e}"
        hits = [
            f"{path}:{n}:{line[:200]}"
            for path, text in self.files.items()
            if not glob or fnmatch.fnmatch(path, glob) or fnmatch.fnmatch(Path(path).name, glob)
            for n, line in enumerate(text.splitlines(), 1)
            if rx.search(line)
        ]
        more = f"\n... {len(hits) - MAX_GREP_LINES} more" if len(hits) > MAX_GREP_LINES else ""
        return "\n".join(hits[:MAX_GREP_LINES]) + more if hits else "no matches"

    def read(self, path: str, start: int = 1, end: int = 120) -> str:
        text = self.files.get(Path(path).as_posix().removeprefix("./"))
        if text is None:
            return f"no such text file: {path}"
        lines = text.splitlines()
        start = max(start, 1)
        end = min(end, start + MAX_READ_LINES - 1, len(lines))
        return "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))

    def has_quote(self, path: str, quote: str) -> bool:
        """``quote`` (whitespace-normalized, at least 8 characters) appears in ``path``."""
        key = Path(path).as_posix().removeprefix("./")
        if key not in self.files:
            return False
        flat = self._flat.setdefault(key, " ".join(self.files[key].split()))
        q = " ".join(quote.split())
        return len(q) >= 8 and q in flat

    def tools(self) -> list[Any]:
        from strands import tool

        snap = self

        @tool
        def grep(pattern: str, glob: str = "") -> str:
            """Search the repository (Python regex). Returns up to 40 matching lines as path:line:text.

            Args:
                pattern: Regular expression to search for.
                glob: Optional file glob filter, e.g. "*.py" or "strands-ts/*".
            """
            return snap.grep(pattern, glob)

        @tool
        def read(path: str, start: int = 1, end: int = 120) -> str:
            """Read lines start..end (1-based, at most 150 lines) of a repository file.

            Args:
                path: Repo-relative file path.
                start: First line.
                end: Last line.
            """
            return snap.read(path, start, end)

        return [grep, read]


# --- the arbiter -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Pass:
    """One agent's reading of the code, its quotes checked against the snapshot."""

    follows: str
    reason: str
    evidence: list[dict[str, Any]]  # path, quote, supports, verified

    def supported(self) -> bool:
        """``follows`` names one record and a verified quote supports it."""
        return self.follows in ("R1", "R2") and any(
            e["verified"] and e["supports"] == self.follows for e in self.evidence
        )


class CodeArbiter:
    name = "code"

    def __init__(self, snapshot: Snapshot, models: tuple[Any, Any], scope: Scope) -> None:
        self.snapshot, self.models, self.scope = snapshot, models, scope

    def read_code(self, model: Any, a: Record, b: Record, why: str) -> Pass:
        agent = new_agent(model, PROMPT.format(domain=self.scope.domain), self.snapshot.tools())
        text = f"{pair_text(a, b, self.scope.fields)}\n\nThe conflict: {why}"
        v: CodeVerdict = agent(text, structured_output_model=CodeVerdict).structured_output
        return Pass(
            v.follows,
            v.reason,
            [
                e.model_dump() | {"verified": self.snapshot.has_quote(e.path, e.quote)}
                for e in v.evidence
            ],
        )

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        first, second = (self.read_code(m, a, b, why) for m in self.models)
        details = {
            "ref": self.snapshot.ref,
            "passes": [
                {
                    "follows": p.follows,
                    "reason": p.reason,
                    "evidence": [e for e in p.evidence if e["verified"]][:5],
                }
                for p in (first, second)
            ],
        }
        agree = first.supported() and second.supported() and first.follows == second.follows
        return Ruling({"R1": "r1", "R2": "r2"}[first.follows] if agree else None, details)  # type: ignore[arg-type]
