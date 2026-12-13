"""The watches table (DynamoDB): one item per watch, keyed by ``id``.

Every write is conditional on the ``version`` the caller read, so a tick racing a cancel (or two
overlapping ticks) cannot both win. Finished watches carry a ``ttl`` and age out on their own.
"""

from __future__ import annotations

from typing import Any

from strandly.ops.watches.model import STATUS_ACTIVE, Watch


class ConflictError(Exception):
    """The watch changed (or is gone) since it was read."""


def _codec() -> tuple[Any, Any]:
    from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

    return TypeSerializer(), TypeDeserializer()


def _plain(value: Any) -> Any:
    from decimal import Decimal

    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _to_dynamo(value: Any) -> Any:
    """Floats are not DynamoDB numbers; carry them as Decimal."""
    from decimal import Decimal

    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _to_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_dynamo(v) for v in value]
    return value


def _is_conditional_failure(error: BaseException) -> bool:
    code = getattr(error, "response", {}).get("Error", {}).get("Code", "")
    return code == "ConditionalCheckFailedException"


class WatchStore:
    """DynamoDB access for watches (``client`` is a low-level boto3 client)."""

    def __init__(self, client: Any, table: str) -> None:
        self._client = client
        self._table = table
        self._ser, self._de = _codec()

    def _encode(self, item: dict[str, Any]) -> dict[str, Any]:
        return {k: self._ser.serialize(_to_dynamo(v)) for k, v in item.items()}

    def _decode(self, item: dict[str, Any]) -> dict[str, Any]:
        return {k: _plain(self._de.deserialize(v)) for k, v in item.items()}

    def get(self, watch_id: str) -> Watch | None:
        resp = self._client.get_item(
            TableName=self._table, Key=self._encode({"id": watch_id}), ConsistentRead=True
        )
        item = resp.get("Item")
        return Watch.from_item(self._decode(item)) if item else None

    def list_active(self) -> list[Watch]:
        """Every active watch (a scan; the table holds a few hundred items at most)."""
        watches: list[Watch] = []
        kwargs: dict[str, Any] = {
            "TableName": self._table,
            "FilterExpression": "#status = :active",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": self._encode({":active": STATUS_ACTIVE}),
            "ConsistentRead": True,
        }
        while True:
            resp = self._client.scan(**kwargs)
            watches.extend(Watch.from_item(self._decode(i)) for i in resp.get("Items", []))
            if not resp.get("LastEvaluatedKey"):
                return watches
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def create(self, watch: Watch) -> None:
        self._client.put_item(
            TableName=self._table,
            Item=self._encode(watch.to_item()),
            ConditionExpression="attribute_not_exists(id)",
        )

    def save(self, watch: Watch, *, expected_version: int) -> Watch:
        """Write ``watch`` as ``expected_version + 1``; ``ConflictError`` if someone else wrote first."""
        new = watch.with_changes(version=expected_version + 1)
        try:
            self._client.put_item(
                TableName=self._table,
                Item=self._encode(new.to_item()),
                ConditionExpression="#version = :expected",
                ExpressionAttributeNames={"#version": "version"},
                ExpressionAttributeValues=self._encode({":expected": expected_version}),
            )
        except Exception as error:
            if _is_conditional_failure(error):
                raise ConflictError(watch.id) from error
            raise
        return new
