"""The PR review memory's arbiter: two agents grep the repository to see which rule its code follows.

The review memory's records are rules about a codebase, so its current code can settle a conflict
that text cannot. On code-settled cases, the later source date and the Decider were each wrong
about a third of the time. Each agent gets read-only ``grep`` and ``read`` over a checkout and
must quote the lines it relies on. A conflict is settled only when both agents (different
models) name the same rule, each with a quote that is really in the file. On 68 conflicts the
two never named opposite rules; they differed only on whether the code settles one.

The tools are narrow on purpose. Strands' vended ``shell`` could grep, but it runs any command
in the runtime, under its AWS role, steered by text from public PR reviews.
"""

from __future__ import annotations

import fnmatch
import functools
import io
import re
import tarfile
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

SKIP_DIRS = {".git", "node_modules", "build", "dist", "target", ".venv", "__pycache__"}
MAX_GREP_LINES = 40
MAX_READ_LINES = 150

PROMPT = (
    "You check which of two conflicting records the CURRENT code of a repository follows. "
    "{domain}\n\n"
    "Use the grep and read tools to find the code each record is about. Quote exact lines as "
    "evidence. Answer not_in_code when the code does not exist or does not decide between them; "
    "do not guess. both_scoped = the code follows each record in a different situation. Be "
    "efficient: at most ~12 tool calls."
)


class Evidence(BaseModel):
    path: str = Field(description="Repo-relative file path")
    quote: str = Field(description="An exact line copied from the file, verbatim")
    supports: Literal["R1", "R2", "both", "neither"]


class CodeVerdict(BaseModel):
    follows: Literal["R1", "R2", "both_scoped", "neither", "not_in_code"] = Field(
        description="Which record the current code follows; not_in_code if the code does not "
        "settle it"
    )
    evidence: list[Evidence]
    reason: str


# --- the checkout ----------------------------------------------------------------------------


class Checkout:
    """A repository's files at one commit, on disk, and read-only tools over them."""

    def __init__(self, root: Path, ref: str = "") -> None:
        self.root, self.ref = root.resolve(), ref

    def _text(self, rel: str) -> str | None:
        """A file's text; None outside the checkout or when absent."""
        p = (self.root / rel).resolve()
        if not (p.is_relative_to(self.root) and p.is_file()):
            return None
        return p.read_text(errors="replace")

    @functools.cached_property
    def _files(self) -> dict[str, str]:
        """Every text file, read once (a grep over the whole repository is then milliseconds)."""
        out = {}
        for p in sorted(self.root.rglob("*")):
            rel = p.relative_to(self.root)
            if p.is_file() and not SKIP_DIRS.intersection(rel.parts):
                text = p.read_text(errors="replace")
                if "\0" not in text[:4096]:  # not binary
                    out[rel.as_posix()] = text
        return out

    def grep(self, pattern: str, glob: str = "") -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"invalid regex: {e}"
        hits = []
        for rel, text in self._files.items():
            if glob and not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(Path(rel).name, glob)):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{n}:{line[:200]}")
        if not hits:
            return "no matches"
        more = f"\n... {len(hits) - MAX_GREP_LINES} more" if len(hits) > MAX_GREP_LINES else ""
        return "\n".join(hits[:MAX_GREP_LINES]) + more

    def read(self, path: str, start: int = 1, end: int = 120) -> str:
        text = self._text(path)
        if text is None:
            return f"no such file: {path}"
        lines = text.splitlines()
        start = max(start, 1)
        end = min(end, start + MAX_READ_LINES - 1, len(lines))
        return "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))

    def quoted(self, path: str, quote: str) -> bool:
        """``quote`` (whitespace-normalized, at least 8 characters) is in the file."""
        text, q = self._text(path), " ".join(quote.split())
        return text is not None and len(q) >= 8 and q in " ".join(text.split())

    def tools(self) -> list[Any]:
        from strands import tool

        @tool
        def grep(pattern: str, glob: str = "") -> str:
            """Search the repository (Python regex). Returns up to 40 lines as path:line:text.

            Args:
                pattern: Regular expression to search for.
                glob: Optional file glob filter, e.g. "*.py" or "strands-ts/*".
            """
            return self.grep(pattern, glob)

        @tool
        def read(path: str, start: int = 1, end: int = 120) -> str:
            """Read lines start..end (1-based, at most 150 lines) of a repository file.

            Args:
                path: Repo-relative file path.
                start: First line.
                end: Last line.
            """
            return self.read(path, start, end)

        return [grep, read]


def download(
    repo: str, ref: str, dest: Path, token: str, *, client: httpx.Client | None = None
) -> Checkout:
    """``repo`` at the commit ``ref`` points at, extracted under ``dest`` (one tarball)."""
    c = client or httpx.Client(timeout=300, follow_redirects=True)
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = c.get(f"https://api.github.com/repos/{repo}/commits/{ref}", headers=headers)
    resp.raise_for_status()
    sha = str(resp.json()["sha"])  # recorded with each ruling: which code it was based on
    resp = c.get(f"https://api.github.com/repos/{repo}/tarball/{sha}", headers=headers)
    resp.raise_for_status()
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")  # refuses absolute paths, links out of dest, devices
    roots = [p for p in dest.iterdir() if p.is_dir()]
    if len(roots) != 1:
        raise RuntimeError(f"expected one top-level directory in the {repo} tarball")
    return Checkout(roots[0], ref=f"{repo}@{sha}")


# --- the arbiter -----------------------------------------------------------------------------


class CodeArbiter:
    name = "code"

    def __init__(self, checkout: Checkout, models: tuple[Any, Any], scope: Scope) -> None:
        self.checkout, self.models, self.scope = checkout, models, scope

    def _ask(self, model: Any, text: str) -> CodeVerdict:
        agent = new_agent(model, PROMPT.format(domain=self.scope.domain), self.checkout.tools())
        return agent(text, structured_output_model=CodeVerdict).structured_output

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        text = f"{pair_text(a, b, self.scope.fields)}\n\nThe conflict: {why}"
        verdicts = [self._ask(m, text) for m in self.models]
        proof = [[e for e in v.evidence if self.checkout.quoted(e.path, e.quote)] for v in verdicts]

        # Settled: every agent names the same one rule, with a real quote supporting it.
        named = {v.follows for v in verdicts}
        settled = (
            len(named) == 1
            and named <= {"R1", "R2"}
            and all(
                any(e.supports == v.follows for e in p)
                for v, p in zip(verdicts, proof, strict=True)
            )
        )

        passes = [
            {"follows": v.follows, "reason": v.reason, "evidence": [e.model_dump() for e in p][:5]}
            for v, p in zip(verdicts, proof, strict=True)
        ]
        keep = verdicts[0].follows.lower() if settled else None
        return Ruling(keep, {"ref": self.checkout.ref, "passes": passes})  # type: ignore[arg-type]
