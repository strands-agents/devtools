"""Fake Strands models for the memory_conflicts tests: real Agents, scripted answers.

``FakeModel`` answers each Agent call through the structured-output tool the Agent offers, with
``answer(system_prompt, user_text, output_name) -> dict``. ``FakeDecider`` is a DecisionModel that
returns ``p(true)`` and reports ``Uncertain`` the way the SDK's System One models do
(confidence ``|2p - 1|`` below the question's ``min_confidence``).
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
from strands.decisions import DecisionModel, Uncertain
from strands.decisions.types import DecisionMetadata, DecisionResult
from strands.models import Model


def _text(messages: list[dict[str, Any]]) -> str:
    return "\n".join(b["text"] for m in messages if m["role"] == "user" for b in m["content"] if "text" in b)


class FakeModel(Model):
    stateful = False

    def __init__(self, answer: Callable[[str, str, str], dict[str, Any]]) -> None:
        self.answer, self.config, self.calls = answer, {}, []

    def get_config(self) -> dict[str, Any]:
        return self.config

    def update_config(self, **kwargs: Any) -> None:
        self.config.update(kwargs)

    async def structured_output(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    async def stream(self, messages: Any, tool_specs: Any = None, system_prompt: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        name = next(t["name"] for t in reversed(tool_specs or []) if t["name"] not in ("grep", "read"))
        text = _text(messages)
        self.calls.append((system_prompt or "", text))
        payload = json.dumps(self.answer(system_prompt or "", text, name))
        for ev in ({"messageStart": {"role": "assistant"}},
                   {"contentBlockStart": {"start": {"toolUse": {"name": name, "toolUseId": f"t{len(self.calls)}"}}}},
                   {"contentBlockDelta": {"delta": {"toolUse": {"input": payload}}}},
                   {"contentBlockStop": {}}, {"messageStop": {"stopReason": "tool_use"}}):
            yield ev


class FakeDecider(DecisionModel):
    def __init__(self, p: Callable[[str, str], float]) -> None:
        super().__init__()
        self.p, self.calls = p, []

    async def _ask(self, state: Any, questions: dict[str, Any], **kwargs: Any) -> DecisionResult:
        answers, probs = {}, {}
        for qid, q in questions.items():
            self.calls.append((state, q["question"]))
            p = self.p(state, q["question"])
            floor = (q.get("uncertainty") or {}).get("min_confidence", 0.5)
            answers[qid] = Uncertain() if abs(2 * p - 1) < floor else p >= 0.5
            probs[qid] = {"true": p, "false": 1 - p}
        return DecisionResult(answers=answers, metadata=DecisionMetadata(latency_ms=1, probabilities=probs))


class FakeTable:
    """Just enough of a boto3 DynamoDB Table: query by hash key (paged) and conditional put."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def query(self, **kw: Any) -> dict[str, Any]:
        scope = kw["KeyConditionExpression"]._values[1]
        items = sorted((i for (s, _), i in self.items.items() if s == scope), key=lambda i: i["id"])
        start = kw.get("ExclusiveStartKey", {}).get("id", "")
        page = [i for i in items if i["id"] > start][:2]
        return {"Items": page} | ({"LastEvaluatedKey": {"id": page[-1]["id"]}} if len(page) == 2 else {})

    def put_item(self, Item: dict[str, Any], ConditionExpression: str) -> None:  # noqa: N803
        from botocore.exceptions import ClientError

        if (Item["scope"], Item["id"]) in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[(Item["scope"], Item["id"])] = dict(Item)



def labels(text: str) -> dict[str, str]:
    """``{record id: "R<n>"}`` from a scan body (records are rendered ``R<n> ...: rule <id>``)."""
    return {m.group(2): m.group(1) for m in re.finditer(r"^(R\d+) .*: rule (\S+)$", text, re.M)}


def reading(verdict: str = "conflict", case: str = "the case") -> dict[str, Any]:
    return {"case": case, "r1_says": "x", "r2_says": "y", "verdict": verdict}


class FakeGitHub:
    """Refs, one file per (repo, branch), pulls and reviews, for an upstream repo and a bot's fork."""

    def __init__(self, base_file: str | None = None, open_pr: bool = False) -> None:
        self.refs = {("up/repo", "main"): "sha-main"}
        self.files: dict[tuple[str, str], str | None] = {("up/repo", "main"): base_file}
        self.prs: list[dict[str, Any]] = [{"number": 7, "html_url": "https://gh/pr/7"}] if open_pr else []
        if open_pr:
            self.refs[("bot/repo", "b")] = "sha-pr"
            self.files[("bot/repo", "b")] = base_file
        self.created: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.fail_reviews = 0
        self.log: list[str] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path
        self.log.append(f"{m} {path}")
        repo = "/".join(path.split("/")[2:4])
        body = json.loads(req.content) if req.content else {}
        if path.endswith("/pulls") and m == "GET":
            assert req.url.params["head"] == "bot:b"
            return httpx.Response(200, json=self.prs)
        if path.endswith("/pulls") and m == "POST":
            self.created.append(body)
            self.prs = [{"number": 8, "html_url": "https://gh/pr/8"}]
            return httpx.Response(201, json=self.prs[0])
        if path.endswith("/reviews"):
            if self.fail_reviews:
                self.fail_reviews -= 1
                return httpx.Response(403, json={"message": "secondary rate limit"})
            self.reviews.append(body)
            return httpx.Response(200, json={})
        if path.endswith("/comments") and m == "GET":
            every = [c for r in self.reviews for c in r["comments"]]
            page = int(req.url.params.get("page", "1"))
            return httpx.Response(200, json=every[(page - 1) * 100:page * 100])
        if "/pulls/" in path:
            return httpx.Response(200, json={})
        if "/git/ref/heads/" in path:
            sha = self.refs.get((repo, path.split("/git/ref/heads/", 1)[1]))
            return httpx.Response(200, json={"object": {"sha": sha}}) if sha else httpx.Response(404)
        if path.endswith("/git/refs") or "/git/refs/heads/" in path:
            assert repo == "bot/repo" and body["sha"] == "sha-main"
            self.refs[(repo, "b")] = body["sha"]
            self.files[(repo, "b")] = self.files[("up/repo", "main")]
            return httpx.Response(201, json={})
        if "/contents/" in path and m == "GET":
            text = self.files.get((repo, req.url.params["ref"]))
            return httpx.Response(404) if text is None else httpx.Response(
                200, json={"content": base64.b64encode(text.encode()).decode(), "sha": "blob"})
        if "/contents/" in path and m == "PUT":
            assert repo == "bot/repo"
            self.files[(repo, body["branch"])] = base64.b64decode(body["content"]).decode()
            return httpx.Response(200, json={})
        return httpx.Response(500)

    def file(self) -> str:
        return self.files[("bot/repo", "b")] or ""
