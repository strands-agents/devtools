"""An in-memory DynamoDB client for the legacy watches table (the calls ``LegacyWatchStore`` makes)."""

from __future__ import annotations

import copy
from typing import Any

from boto3.dynamodb.types import TypeDeserializer

_DE = TypeDeserializer()


class _Conflict(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeDynamo:
    """``scan`` on ``status IN (...)`` and the version- and status-conditional ``update_item``."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def scan(self, **req: Any) -> dict[str, Any]:
        wanted = {_DE.deserialize(v) for v in req["ExpressionAttributeValues"].values()}
        return {"Items": [copy.deepcopy(i) for i in self.items.values() if _DE.deserialize(i["status"]) in wanted]}

    def update_item(self, **req: Any) -> None:
        key = _DE.deserialize(req["Key"]["id"])
        values = req["ExpressionAttributeValues"]
        current = self.items.get(key)
        if current is None or current["version"] != values[":version"] or current["status"] != values[":expected"]:
            raise _Conflict()
        current["status"] = values[":status"]
        current["version"] = {"N": str(int(current["version"]["N"]) + 1)}
        if ":job" in values:
            current["migrated_to"] = values[":job"]

    def tick(self, watch_id: str, **changes: Any) -> None:
        """A write by the retired watcher: its changes, and the version bump its saves made."""
        from boto3.dynamodb.types import TypeSerializer

        item = self.items[watch_id]
        for k, v in changes.items():
            item[k] = TypeSerializer().serialize(v)
        item["version"] = {"N": str(int(item["version"]["N"]) + 1)}
