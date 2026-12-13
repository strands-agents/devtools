"""The legacy watches table (DynamoDB, ``id`` partition key), read only to convert it to check jobs."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from strandly.ops.watches.model import LEGACY_ACTIVE, LEGACY_MIGRATED, LEGACY_MIGRATING, LegacyWatch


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
    """Lists the legacy watches still to convert, and claims and marks them (``client``: low-level
    boto3). Every write is conditional on the version read."""

    def __init__(self, client: Any, table: str) -> None:
        from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

        self._client = client
        self._table = table
        self._ser, self._de = TypeSerializer(), TypeDeserializer()

    def list_pending(self) -> list[LegacyWatch]:
        """The watches still to convert: active ones, and ones a pass claimed but didn't finish."""
        watches: list[LegacyWatch] = []
        kwargs: dict[str, Any] = {
            "TableName": self._table,
            "FilterExpression": "#status IN (:active, :migrating)",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":active": self._ser.serialize(LEGACY_ACTIVE),
                ":migrating": self._ser.serialize(LEGACY_MIGRATING),
            },
            "ConsistentRead": True,
        }
        while True:
            resp = self._client.scan(**kwargs)
            for item in resp.get("Items", []):
                watches.append(LegacyWatch.from_item({k: _plain(self._de.deserialize(v)) for k, v in item.items()}))
            if not resp.get("LastEvaluatedKey"):
                return watches
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def claim(self, watch: LegacyWatch) -> LegacyWatch | None:
        """Take an active watch for conversion (``migrating``), bumping its version so a write the
        retired watcher started earlier fails and its scan skips the watch from now on. ``None``
        if the watch changed since it was read (a tick, its end, a cancel): the next pass re-reads."""
        ok = self._set(watch, LEGACY_ACTIVE, LEGACY_MIGRATING)
        return replace(watch, status=LEGACY_MIGRATING, version=watch.version + 1) if ok else None

    def finish(self, watch: LegacyWatch, job_id: str) -> bool:
        """Mark a claimed watch ``migrated`` to ``job_id``."""
        return self._set(watch, LEGACY_MIGRATING, LEGACY_MIGRATED, job_id=job_id)

    def _set(self, watch: LegacyWatch, expected: str, status: str, job_id: str | None = None) -> bool:
        update = "SET #status = :status, #version = #version + :one"
        values = {
            ":status": self._ser.serialize(status),
            ":expected": self._ser.serialize(expected),
            ":version": self._ser.serialize(watch.version),
            ":one": self._ser.serialize(1),
        }
        names = {"#status": "status", "#version": "version"}
        if job_id:
            update += ", #job = :job"
            values[":job"] = self._ser.serialize(job_id)
            names["#job"] = "migrated_to"
        try:
            self._client.update_item(
                TableName=self._table,
                Key={"id": self._ser.serialize(watch.id)},
                UpdateExpression=update,
                ConditionExpression="#version = :version AND #status = :expected",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True
