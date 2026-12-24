"""The PR review memory's arbiter: two agents grep the repository to see which rule its code follows.

The review memory's records are rules about a codebase, so its current code can settle a conflict
that text cannot. On code-settled cases, the later source date and the Decider were each wrong
about a third of the time. Each agent gets read-only ``grep`` and ``read`` over the code and
must quote the lines it relies on. A conflict is settled only when both agents (different
models) name the same rule, each with a quote that is really in the file. On 68 conflicts the
two never named opposite rules; they differed only on whether the code settles one.

The tools are narrow on purpose. Strands' vended ``shell`` could grep, but it runs any command
in the runtime, under its AWS role, steered by text from public PR reviews.
"""

from __future__ import annotations

import fnmatch
import io
import posixpath
import re
import tarfile
from dataclasses import dataclass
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


# --- the code --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Code:
    """A repository's text files at one commit, in memory, and read-only tools over them."""

    ref: str
    files: dict[str, str]

    def grep(self, pattern: str, glob: str = "") -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"invalid regex: {e}"
        hits = [
            f"{path}:{n}:{line[:200]}"
            for path, text in self.files.items()
            if not glob
            or fnmatch.fnmatch(path, glob)
            or fnmatch.fnmatch(posixpath.basename(path), glob)
            for n, line in enumerate(text.splitlines(), 1)
            if rx.search(line)
        ]
        more = f"\n... {len(hits) - MAX_GREP_LINES} more" if len(hits) > MAX_GREP_LINES else ""
        return "\n".join(hits[:MAX_GREP_LINES]) + more if hits else "no matches"

    def read(self, path: str, start: int = 1, end: int = 120) -> str:
        if (text := self.files.get(path.removeprefix("./"))) is None:
            return f"no such file: {path}"
        lines = text.splitlines()
        start, end = max(start, 1), min(end, start + MAX_READ_LINES - 1, len(lines))
        return "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))

    def quoted(self, path: str, quote: str) -> bool:
        """``quote`` (whitespace-normalized, at least 8 characters) is in the file."""
        text, q = self.files.get(path.removeprefix("./"), ""), " ".join(quote.split())
        return len(q) >= 8 and q in " ".join(text.split())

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


def download(http: httpx.Client, repo: str) -> Code:
    """The text files of ``repo``'s default branch: one tarball, read in memory."""
    api = f"https://api.github.com/repos/{repo}"
    sha = http.get(f"{api}/commits/HEAD").raise_for_status().json()["sha"]
    tarball = http.get(f"{api}/tarball/{sha}").raise_for_status().content
    files = {}
    with tarfile.open(fileobj=io.BytesIO(tarball)) as tar:
        for member in tar:
            path = member.name.partition("/")[2]  # drop the "<owner>-<repo>-<sha>/" prefix
            if member.isfile() and not SKIP_DIRS.intersection(path.split("/")):
                data = tar.extractfile(member).read()  # type: ignore[union-attr]
                if b"\0" not in data[:4096]:  # not binary
                    files[path] = data.decode(errors="replace")
    return Code(f"{repo}@{sha}", files)


# --- the arbiter -----------------------------------------------------------------------------


class CodeArbiter:
    name = "code"

    def __init__(self, code: Code, models: tuple[Any, Any], scope: Scope) -> None:
        self.code, self.models, self.scope = code, models, scope

    def _ask(self, model: Any, text: str) -> CodeVerdict:
        agent = new_agent(model, PROMPT.format(domain=self.scope.domain), self.code.tools())
        return agent(text, structured_output_model=CodeVerdict).structured_output

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        text = f"{pair_text(a, b, self.scope.fields)}\n\nThe conflict: {why}"
        verdicts = [self._ask(m, text) for m in self.models]
        proof = [[e for e in v.evidence if self.code.quoted(e.path, e.quote)] for v in verdicts]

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
        return Ruling(keep, {"ref": self.code.ref, "passes": passes})  # type: ignore[arg-type]
