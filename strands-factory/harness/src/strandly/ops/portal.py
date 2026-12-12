"""Conversation ownership, personal Strandlys and tracked tasks shared by both portal hosts."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from strandly.core.uploads import check_attachments
from strandly.ops.portal_store import Conflict, Record, Records

PREFIX = "desk-"
EFFORTS = ("auto", "low", "medium", "high", "xhigh", "max")
VOICES = {
    "deployment": "",
    "Jarvis": "Speak with measured precision and dry wit.",
    "Chill": "Use relaxed, conversational language.",
    "Terse": "Use short, direct sentences.",
    "Hype": "Speak with energetic encouragement.",
}
DEFAULT = {
    "id": "default",
    "version": 1,
    "name": "Strandly",
    "instructions": "",
    "mode": "append",
    "personality": "deployment",
    "voice": "",
    "model": "",
    "effort": "",
    "location": "cloud",
    "appearance": {"version": 1, "dimension": "2D", "color": "Sprout", "accessory": "none"},
}


class PortalError(ValueError):
    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status


def string(value: Any, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise PortalError(
            400, f"Expected {'nonempty ' if required else ''}text up to {limit} characters"
        )
    return value.strip()


def one(value: Any, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise PortalError(400, "Choose one of " + ", ".join(choices))
    return str(value)


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise PortalError(400, "A 32-character request ID is required")
    return value


def session_id(owner: str, request_id: Any) -> str:
    return PREFIX + hashlib.sha256(f"{owner}:{identifier(request_id)}".encode()).hexdigest()[:40]


def settings(body: Record, defaults: Record) -> Record:
    return {
        "model": string(body.get("model", defaults["model"]), 256),
        "effort": one(body.get("effort", defaults["effort"]), ("", *EFFORTS)),
    }


def profile(body: Record, host: str) -> Record:
    look = body.get("appearance", DEFAULT["appearance"])
    if not isinstance(look, dict):
        raise PortalError(400, "Invalid frog appearance")
    personality = one(body.get("personality", "deployment"), (*VOICES, "custom"))
    return {
        "name": string(body.get("name"), 80, required=True),
        "mode": one(body.get("mode", "append"), ("append", "replace")),
        "instructions": string(body.get("instructions", ""), 8000),
        "personality": personality,
        "voiceRevision": 1,
        "voice": string(body.get("voice", ""), 2000, required=True)
        if personality == "custom"
        else VOICES[personality],
        "location": one(body.get("location", host), ("cloud", "local")),
        **settings(body, DEFAULT),
        "appearance": {
            "version": 1,
            "dimension": one(look.get("dimension"), ("2D", "3D")),
            "color": one(look.get("color"), ("Sprout", "Iris", "Lagoon", "Peach")),
            "accessory": one(
                look.get("accessory"), ("none", "glasses", "headphones", "crown", "scarf")
            ),
        },
    }


class Portal:
    """The authenticated host supplies identity, storage and execution, never the browser."""

    def __init__(
        self,
        records: Records,
        owner: str,
        host: str,
        runtime: Any,
        legacy_history: Callable[[str], list[Record]] | None = None,
    ):
        self.legacy_history = legacy_history
        self.db, self.owner, self.host, self.runtime = records, owner, host, runtime

    def conversation(self, sid: str) -> Record:
        row = self.db.get("sessions", sid)
        if (
            row is None
            and self.legacy_history
            and re.fullmatch(r"portal-[A-Za-z0-9_-]{1,150}", sid)
        ):
            messages = self.legacy_history(sid)
            first = next((m for m in messages if m.get("role") == "user" and m.get("text")), None)
            if first:
                row = {
                    "bucket": "sessions",
                    "id": sid,
                    "version": 0,
                    "origin": "legacy",
                    "owner": self.owner,
                    "mine": self.owner,
                    "team": "team",
                    "audience": "team",
                    "title": first["text"].splitlines()[0][:120],
                    "firstMessage": first["text"][:16000],
                    "created": first.get("timestamp") or "",
                    "updated": messages[-1].get("timestamp") or "",
                    "historyEnd": messages[-1]["id"],
                    "persona": DEFAULT,
                    "location": "cloud",
                    "workspace": "",
                    "task": False,
                    "model": "",
                    "effort": "",
                    "effective": settings({}, DEFAULT),
                }
        if not row or (row["owner"] != self.owner and row["audience"] != "team"):
            raise PortalError(404, "Conversation not found")
        return row

    def preset(self, key: str) -> Record:
        if key == "default":
            return {**DEFAULT, "location": self.host}
        row = self.db.get("profiles#" + self.owner, identifier(key))
        if not row:
            raise PortalError(404, "Strandly not found")
        return {**DEFAULT, **row, **({"voice": ""} if not row.get("personality") else {})}

    def run_state(self, sid: str, rid: str, created: str) -> Record:
        state = self.runtime.state(sid, rid)
        if self.host == "cloud" and not state and created:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(created)).total_seconds()
            if age > 180:
                return {
                    "status": "Needs review",
                    "reason": "No launch receipt. Review before resuming.",
                    "interrupted": True,
                }
        return state

    def summary(self, row: Record) -> Record:
        result = dict(row)
        for field in ("bucket", "mine", "team", "owner"):
            result.pop(field, None)
        if row["owner"] != self.owner:
            result["persona"] = {
                k: v for k, v in row["persona"].items() if k not in ("voice", "instructions")
            }
        if row.get("lastRun"):
            state = self.run_state(row["id"], row["lastRun"], row["updated"])
            result.update(
                status=state.get("status", "In progress"), reason=state.get("reason", "Starting…")
            )
        return result

    def page(self, group: str, after: str, *, index: str = "bucket", tasks: bool = False) -> Record:
        rows = self.db.page(group, after, index=index)
        items = [
            self.summary(r) if index != "bucket" else r for r in rows if not tasks or r.get("task")
        ]
        return {"items": items, "next": rows[-1]["id"] if rows else None}

    def submit(self, body: Record, sid: str | None, action: str) -> Record:
        rid = identifier(body.get("requestId"))
        creating = sid is None
        sid = sid or session_id(self.owner, rid)
        existing = self.db.get("sessions", sid)
        row = self.conversation(sid) if existing or not creating else None
        if action == "track" and row and row.get("task") and row["trackRequest"] != rid:
            return self.summary(row)
        group = "turn#" + sid
        prior = self.db.get(group, rid)
        if prior:
            if prior["author"] != self.owner:
                raise PortalError(409, "Request ID already used")
            return self.summary(self.conversation(sid))
        if creating and row:
            raise PortalError(409, "Conversation exists")
        message = string(body.get("message"), 16000, required=True)
        now = datetime.now(timezone.utc).isoformat()
        if row is None:
            persona = self.preset(body.get("profileId", "default"))
            portable = body.get("launchProfile")
            if portable is not None:
                if not isinstance(portable, dict) or persona["id"] != "default":
                    raise PortalError(400, "Choose one Strandly for this launch")
                revision = portable.get("version", 1)
                if type(revision) is not int or revision < 1:
                    raise PortalError(400, "Invalid Strandly revision")
                # A portable assignment has only editable personal fields and no authority on the destination.
                persona = {**profile(portable, self.host), "id": "portable", "version": revision}
            location = one(body.get("location", persona["location"]), ("cloud", "local"))
            if location != self.host:
                raise PortalError(409, f"Connect the {location} location to start work there")
            audience = one(body.get("audience", "private"), ("private", "team"))
            if audience == "team" and (action != "task" or location == "local"):
                raise PortalError(400, "Only cloud tasks can have a team audience")
            row = {
                "bucket": "sessions",
                "id": sid,
                "owner": self.owner,
                "mine": self.owner,
                "audience": audience,
                "created": now,
                "version": 0,
                "origin": "portal",
                "title": message.splitlines()[0][:120],
                "firstMessage": message,
                "persona": {k: v for k, v in persona.items() if k != "bucket"},
                "location": location,
                "workspace": self.runtime.workspace,
                "task": False,
                **settings(body, persona),
            }
            if audience == "team":
                row["team"] = "team"
        if action in ("task", "track"):
            if row["owner"] != self.owner:
                raise PortalError(403, "Only the owner can track this conversation")
            limit = body.get("attempts", 3)
            if type(limit) is not int or limit not in (1, 2, 3, 5):
                raise PortalError(400, "Choose one, two, three or five attempts")
            row.update(
                task=True,
                trackRequest=rid,
                brief=message,
                goal=string(body.get("goal", ""), 4000),
                attempts=limit,
            )
        choice = settings(body, row)
        if row.get("effective") and "model" not in body and "effort" not in body:
            choice = row["effective"]
        attachments = check_attachments(body.get("attachments"), sid) or []
        effective = self.runtime.validate(choice, sid)
        if action in ("task", "track"):
            row["assignmentModel"] = effective
        row.update(effective=effective)
        row.update(**choice, updated=now, lastRun=rid, version=row["version"] + 1)
        turn = {
            "bucket": group,
            "id": rid,
            "version": 1,
            "author": self.owner,
            "created": now,
            "message": message,
            "attachments": attachments,
            "effective": effective,
            **choice,
        }
        self.db.save(row, turn)
        self.runtime.launch(row, turn)
        return self.summary(row)

    def dispatch(self, method: str, path: list[str], body: Record, q: Record) -> Record:
        after = string(q.get("after", ""), 128)
        if path == ["conversations", "prepare"] and method == "POST":
            return {"id": session_id(self.owner, body.get("requestId"))}
        if path == ["capabilities"] and method == "GET":
            return {**self.runtime.capabilities(), "owner": self.owner}
        if path[:1] == ["profiles"]:
            group = "profiles#" + self.owner
            if path == ["profiles"] and method == "GET":
                return self.page(group, after)
            if len(path) == 2 and method == "GET":
                return self.preset(path[1])
            if (len(path), method) in ((1, "POST"), (2, "PUT")):
                key = identifier(body.get("requestId") if len(path) == 1 else path[1])
                expected = 0 if method == "POST" else body.get("version")
                if type(expected) is not int or expected < 0:
                    raise PortalError(400, "A profile revision is required")
                row = {
                    **profile(body, self.host),
                    "id": key,
                    "bucket": group,
                    "version": expected + 1,
                }
                self.runtime.validate(row, session_id(self.owner, key))
                self.db.save(row)
                return row
        if path[:1] in (["tasks"], ["conversations"]):
            tasks = path[0] == "tasks"
            if len(path) == 1:
                if method == "POST":
                    return self.submit(body, None, "task" if tasks else "chat")
                if method == "GET":
                    team = one(q.get("view", "mine"), ("mine", "team")) == "team"
                    return self.page(
                        "team" if team else self.owner,
                        after,
                        index="team" if team else "mine",
                        tasks=tasks,
                    )
            elif len(path) >= 2:
                sid = path[1]
                row = self.conversation(sid)
                if tasks and not row["task"]:
                    raise PortalError(404, "Task not found")
                more = path[2:]
                if (
                    more == ["history"]
                    and method == "GET"
                    and row.get("historyEnd")
                    and self.legacy_history
                ):
                    prior = self.legacy_history(sid)
                    stop = next(
                        (i + 1 for i, m in enumerate(prior) if m["id"] == row["historyEnd"]), None
                    )
                    if stop is None:
                        raise PortalError(
                            409,
                            "The historical transcript changed. Open it in the shared session view.",
                        )
                    start = int(after or 0)
                    if start < 0:
                        raise PortalError(400, "Invalid history offset")
                    return {
                        "items": prior[start : min(start + 50, stop)],
                        "next": str(start + 50) if start + 50 < stop else None,
                    }
                if more == ["settings"] and method == "POST":
                    choice = settings(body, row["persona"])
                    effective = self.runtime.validate(choice, sid)
                    row.update(**choice, effective=effective, version=row["version"] + 1)
                    self.db.save(row)
                    return self.summary(row)
                if not more and method == "GET":
                    return self.summary(row)
                if more in (["track"], ["turns"]) and method == "POST":
                    return self.submit(body, sid, more[0])
                if more == ["turns"] and method == "GET":
                    page = self.page("turn#" + sid, after)
                    for item in page["items"]:
                        item.update(self.run_state(sid, item["id"], item["created"]))
                    return page
                if len(more) >= 2 and more[0] == "runs":
                    rid = identifier(more[1])
                    if not self.db.get("turn#" + sid, rid):
                        raise PortalError(404, "Run not found")
                    if len(more) == 2 and method == "GET":
                        return self.runtime.poll(sid, rid, max(0, int(q.get("since", 0))))
                    if more[2:] == ["cancel"] and method == "POST":
                        return self.runtime.cancel(sid, rid)
                    if more[2:] == ["resume"] and method == "POST" and row["lastRun"] == rid:
                        turn = self.db.get("turn#" + sid, rid)
                        if turn is None or not self.run_state(sid, rid, turn["created"]).get(
                            "interrupted"
                        ):
                            raise PortalError(409, "Only an interrupted run can resume")
                        return self.runtime.resume(row, turn)
                if more[:1] == ["artifacts"] and method == "GET":
                    return self.runtime.artifacts(sid, more[1:], q)
        raise PortalError(404, "Not found")

    def handle(
        self, method: str, path: list[str], body: Record, query: Record
    ) -> tuple[int, Record]:
        try:
            return 200, self.dispatch(method, path, body, query)
        except Conflict:
            return 409, {"error": "The record changed. Reload or retry the original request."}
        except ValueError as exc:
            return getattr(exc, "status", 400), {"error": str(exc)}


def runtime_payload(row: Record, turn: Record) -> Record:
    return {
        "sessionId": row["id"],
        "resultId": turn["id"],
        "triggerSource": "portal:chat",
        "prompt": turn["message"],
        **turn["effective"],
        "attachments": turn["attachments"],
        "portalAssignment": {
            "persona": row["persona"],
            "goal": row.get("goal", ""),
            "attempts": row.get("attempts", 3),
        },
    }


def artifact_routes(
    sid: str,
    parts: list[str],
    query: Record,
    *,
    keys: Callable[..., Any],
    read: Callable[..., Any],
    download: Callable[..., Any],
) -> Record:
    prefix = f"session/{sid}/outputs/"
    if not parts:
        items = [read(k) for k in keys(prefix) if k.endswith(".json")]
        return {"items": sorted(items, key=lambda item: item["created"], reverse=True)}
    aid = identifier(parts[0])
    item = read(prefix + aid + ".json")
    if not item:
        raise PortalError(404, "Output not found")
    if len(parts) == 1:
        return item
    if parts[1:] == ["download"]:
        return download(prefix + aid + ".data", item)
    raise PortalError(404, "Not found")
