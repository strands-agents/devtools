"""An in-memory DynamoDB client for the legacy watches table (the calls ``LegacyWatchStore`` makes)."""

from __future__ import annotations

import copy
from typing import Any

from boto3.dynamodb.types import TypeDeserializer

_DE = TypeDeserializer()


class _Conflict(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeDynamo:
    """``scan`` on ``status`` and the conditional ``update_item`` that marks a watch migrated."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def scan(self, **req: Any) -> dict[str, Any]:
        want = _DE.deserialize(req["ExpressionAttributeValues"][":active"])
        return {"Items": [copy.deepcopy(i) for i in self.items.values() if _DE.deserialize(i["status"]) == want]}

    def update_item(self, **req: Any) -> None:
        key = _DE.deserialize(req["Key"]["id"])
        values = req["ExpressionAttributeValues"]
        current = self.items.get(key)
        if current is None or current["version"] != values[":version"] or current["status"] != values[":active"]:
            raise _Conflict()
        current["status"] = values[":migrated"]
        current["migrated_to"] = values[":job"]
        current["version"] = {"N": str(int(current["version"]["N"]) + 1)}
