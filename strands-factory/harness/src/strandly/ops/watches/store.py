"""The legacy watches table (DynamoDB, ``id`` partition key), read only to convert it to check jobs."""

from __future__ import annotations

from typing import Any

from strandly.ops.watches.model import LEGACY_ACTIVE, LEGACY_MIGRATED, LegacyWatch


def _plain(value: Any) -> Any:
    from decimal import Decimal

    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


class LegacyWatchStore:
    """Lists the active legacy watches and marks one migrated (``client``: low-level boto3)."""

    def __init__(self, client: Any, table: str) -> None:
        from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

        self._client = client
        self._table = table
        self._ser, self._de = TypeSerializer(), TypeDeserializer()

    def list_active(self) -> list[LegacyWatch]:
        watches: list[LegacyWatch] = []
        kwargs: dict[str, Any] = {
            "TableName": self._table,
            "FilterExpression": "#status = :active",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {":active": self._ser.serialize(LEGACY_ACTIVE)},
            "ConsistentRead": True,
        }
        while True:
            resp = self._client.scan(**kwargs)
            for item in resp.get("Items", []):
                watches.append(LegacyWatch.from_item({k: _plain(self._de.deserialize(v)) for k, v in item.items()}))
            if not resp.get("LastEvaluatedKey"):
                return watches
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def mark_migrated(self, watch: LegacyWatch, job_id: str) -> bool:
        """``False`` if the watch changed since it was read (left for the next pass)."""
        try:
            self._client.update_item(
                TableName=self._table,
                Key={"id": self._ser.serialize(watch.id)},
                # The version bump makes a write the retired watcher started before this one fail.
                UpdateExpression="SET #status = :migrated, #job = :job, #version = #version + :one",
                ConditionExpression="#version = :version AND #status = :active",
                ExpressionAttributeNames={"#status": "status", "#job": "migrated_to", "#version": "version"},
                ExpressionAttributeValues={
                    ":migrated": self._ser.serialize(LEGACY_MIGRATED),
                    ":job": self._ser.serialize(job_id),
                    ":version": self._ser.serialize(watch.version),
                    ":active": self._ser.serialize(LEGACY_ACTIVE),
                    ":one": self._ser.serialize(1),
                },
            )
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True
