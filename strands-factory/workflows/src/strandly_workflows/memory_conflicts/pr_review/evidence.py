"""The code arbiter: which record does the current code follow? For memories of rules about a codebase.

Agents with grep/read tools over a repository snapshot.

Text alone cannot pick the winner of a conflict (on code-settled cases the later source date and the
Decider were each wrong about a third of the time); the current code can. Every quote the agent
gives is checked against the files, and two independent passes (different models) must name the
same record for a conflict to be resolved without a person (two passes never named opposite records
on the 68 conflicts measured; they differed only on whether the code settles it).
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from strandly_workflows.memory_conflicts.core.arbiter import AUTO, HUMAN, Arbitration
from strandly_workflows.memory_conflicts.core.records import DEFAULT_VIEW, Record, View

Follows = Literal["R1", "R2", "both_scoped", "neither", "not_in_code"]
SKIP_DIRS = {".git", "node_modules", "build", "dist", "target", ".venv", "__pycache__"}
MAX_FILE_BYTES = 1_000_000
MAX_GREP_LINES = 40
MAX_READ_LINES = 150

EVIDENCE_PROMPT = (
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
    follows: Follows = Field(description="Which record the current code follows; not_in_code if the code does not settle it")
    evidence: list[Evidence]
    reason: str


class Snapshot:
    """A repository checked out (or extracted) at ``root``, its text files held in memory."""

    def __init__(self, root: Path, *, ref: str = "") -> None:
        self.root, self.ref = root.resolve(), ref
        self.files: dict[str, str] = {}
        for p in sorted(self.root.rglob("*")):
            rel = p.relative_to(self.root)
            if p.is_file() and not SKIP_DIRS.intersection(rel.parts) and p.stat().st_size <= MAX_FILE_BYTES:
                raw = p.read_bytes()
                if b"\0" not in raw[:4096]:
                    self.files[rel.as_posix()] = raw.decode("utf-8", errors="replace")
        self._normalized: dict[str, str] = {}

    def grep(self, pattern: str, glob: str = "") -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"invalid regex: {e}"
        hits: list[str] = []
        for path, text in self.files.items():
            if glob and not (fnmatch.fnmatch(path, glob) or fnmatch.fnmatch(Path(path).name, glob)):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{path}:{n}:{line[:200]}")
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
        if key not in self._normalized:
            self._normalized[key] = " ".join(self.files[key].split())
        q = " ".join(quote.split())
        return len(q) >= 8 and q in self._normalized[key]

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


@dataclass(frozen=True)
class CodeFinding:
    follows: str
    reason: str
    evidence: list[dict[str, Any]]  # path, quote, supports, verified

    def supported(self) -> bool:
        """``follows`` names one record and a verified quote supports it."""
        return self.follows in ("R1", "R2") and any(e["verified"] and e["supports"] == self.follows for e in self.evidence)


#: ``(system_prompt, text, snapshot) -> CodeVerdict``: one evidence pass; injectable for tests.
EvidenceFn = Callable[[str, str, Snapshot], CodeVerdict]


def agent_evidence(model: Any) -> EvidenceFn:
    def run(system_prompt: str, text: str, snapshot: Snapshot) -> CodeVerdict:
        from strands import Agent

        agent = Agent(model=model, tools=snapshot.tools(), system_prompt=system_prompt, callback_handler=None)
        return agent(text, structured_output_model=CodeVerdict).structured_output

    return run


def find(
    a: Record, b: Record, why: str, *, domain: str, snapshot: Snapshot, run: EvidenceFn, view: View = DEFAULT_VIEW
) -> CodeFinding:
    text = f"{view.render(1, a)}\n{view.render(2, b)}\n\nThe conflict: {why}"
    for attempt in range(2):  # once more on a failure (e.g. a stalled stream), then give up on this pass
        try:
            v = run(EVIDENCE_PROMPT.format(domain=domain), text, snapshot)
            break
        except Exception as e:  # noqa: BLE001 - one failed pass routes the pair to a person, not the run to failure
            if attempt:
                return CodeFinding("error", f"{type(e).__name__}: {str(e)[:300]}", [])
    evidence = [e.model_dump() | {"verified": snapshot.has_quote(e.path, e.quote)} for e in v.evidence]
    return CodeFinding(v.follows, v.reason, evidence)


def agree(first: CodeFinding, second: CodeFinding) -> bool:
    """Both passes name the same record, each with a verified supporting quote."""
    return first.supported() and second.supported() and first.follows == second.follows


class CodeArbiter:
    """``auto`` when two independent passes (e.g. different models) agree on the record the code follows."""

    name = "code"

    def __init__(
        self, snapshot: Snapshot, passes: tuple[EvidenceFn, EvidenceFn], *, domain: str, view: View = DEFAULT_VIEW
    ) -> None:
        self.snapshot, self.passes, self.domain, self.view = snapshot, passes, domain, view

    def arbitrate(self, a: Record, b: Record, why: str) -> Arbitration:
        first, second = (find(a, b, why, domain=self.domain, snapshot=self.snapshot, run=fn, view=self.view)
                         for fn in self.passes)
        details = {"ref": self.snapshot.ref, "passes": [
            {"follows": f.follows, "reason": f.reason, "evidence": [e for e in f.evidence if e["verified"]][:5]}
            for f in (first, second)]}
        if agree(first, second):
            return Arbitration(AUTO, {"R1": "keep_r1", "R2": "keep_r2"}[first.follows], details)  # type: ignore[arg-type]
        return Arbitration(HUMAN, None, details)
