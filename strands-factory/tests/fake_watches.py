"""An in-memory DynamoDB client for the watches table (the calls ``WatchStore`` makes)."""

from __future__ import annotations

import copy
from typing import Any

from boto3.dynamodb.types import TypeDeserializer

_DE = TypeDeserializer()


class _Conflict(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeDynamo:
    """The three calls ``WatchStore`` makes, with its two condition expressions."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def get_item(self, **req: Any) -> dict[str, Any]:
        key = _DE.deserialize(req["Key"]["id"])
        item = self.items.get(key)
        return {"Item": copy.deepcopy(item)} if item else {}

    def scan(self, **req: Any) -> dict[str, Any]:
        want = _DE.deserialize(req["ExpressionAttributeValues"][":active"])
        return {"Items": [copy.deepcopy(i) for i in self.items.values() if _DE.deserialize(i["status"]) == want]}

    def put_item(self, **req: Any) -> None:
        key = _DE.deserialize(req["Item"]["id"])
        current = self.items.get(key)
        cond = req.get("ConditionExpression")
        if cond == "attribute_not_exists(id)" and current is not None:
            raise _Conflict()
        if cond == "#version = :expected":
            expected = _DE.deserialize(req["ExpressionAttributeValues"][":expected"])
            if current is None or _DE.deserialize(current["version"]) != expected:
                raise _Conflict()
        self.items[key] = copy.deepcopy(req["Item"])
