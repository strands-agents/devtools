"""Versioned portal records. A turn and its conversation advance in one transaction."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Protocol

Record = dict[str, Any]


class Conflict(Exception):
    """A concurrent writer changed one of the expected revisions."""


class Records(Protocol):
    def get(self, group: str, key: str) -> Record | None: ...
    def page(self, group: str, after: str = "", *, index: str = "bucket") -> list[Record]: ...
    def save(self, *rows: Record) -> None: ...


class DynamoRecords:
    def __init__(self, table: Any):
        self.table = table

    def get(self, group: str, key: str) -> Record | None:
        return self.table.get_item(Key={"bucket": group, "id": key}, ConsistentRead=True).get(
            "Item"
        )

    def page(self, group: str, after: str = "", *, index: str = "bucket") -> list[Record]:
        from boto3.dynamodb.conditions import Key

        condition = Key(index).eq(group)
        if after:
            condition &= Key("id").gt(after)
        opts = {} if index == "bucket" else {"IndexName": index}
        return self.table.query(KeyConditionExpression=condition, Limit=50, **opts).get("Items", [])

    def save(self, *rows: Record) -> None:
        from botocore.exceptions import ClientError

        # The Table resource's client serializes native Python values for transactions.
        writes = []
        for row in rows:
            version = row["version"]
            put = {
                "TableName": self.table.name,
                "Item": row,
                "ConditionExpression": "attribute_not_exists(#attr)"
                if version == 1
                else "#attr = :v",
                "ExpressionAttributeNames": {"#attr": "id" if version == 1 else "version"},
            }
            if version != 1:
                put["ExpressionAttributeValues"] = {":v": version - 1}
            writes.append({"Put": put})
        try:
            self.table.meta.client.transact_write_items(TransactItems=writes)
        except ClientError as exc:
            if any(
                r.get("Code") == "ConditionalCheckFailed"
                for r in exc.response.get("CancellationReasons", [])
            ):
                raise Conflict from exc
            raise


class SQLiteRecords:
    def __init__(self, database: Path):
        self.database = database
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS records (
                    bucket TEXT, id TEXT, version INTEGER, mine TEXT, team TEXT, doc TEXT,
                    PRIMARY KEY (bucket, id));
                CREATE INDEX IF NOT EXISTS mine_idx ON records(mine, id);
                CREATE INDEX IF NOT EXISTS team_idx ON records(team, id);
            """)

    def get(self, group: str, key: str) -> Record | None:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute(
                "SELECT doc FROM records WHERE bucket=? AND id=?", (group, key)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def page(self, group: str, after: str = "", *, index: str = "bucket") -> list[Record]:
        if index not in ("bucket", "mine", "team"):
            raise ValueError("unknown index")
        with closing(sqlite3.connect(self.database)) as db:
            return [
                json.loads(row[0])
                for row in db.execute(
                    f"SELECT doc FROM records WHERE {index}=? AND id>? ORDER BY id LIMIT 50",
                    (group, after),
                )
            ]

    def save(self, *rows: Record) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for row in rows:
                key = (row["bucket"], row["id"])
                current = db.execute(
                    "SELECT version FROM records WHERE bucket=? AND id=?", key
                ).fetchone()
                if row["version"] != (current[0] if current else 0) + 1:
                    raise Conflict
                db.execute(
                    "INSERT OR REPLACE INTO records VALUES(?, ?, ?, ?, ?, ?)",
                    (*key, row["version"], row.get("mine"), row.get("team"), json.dumps(row)),
                )
