"""An in-memory low-level DynamoDB client covering what ``strandly.ops.authoring_feedback`` calls."""

from __future__ import annotations

from typing import Any


class TransactionCanceled(Exception):
    pass


class ConditionalCheckFailedException(Exception):  # noqa: N818 - boto3's name
    pass


class FakeDynamo:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.transactions: list[list[dict[str, Any]]] = []

    @staticmethod
    def _key(key: dict[str, Any]) -> tuple[str, str]:
        return key["repo"]["S"], key["id"]["S"]

    def query(self, **kw: Any) -> dict[str, Any]:
        repo = kw["ExpressionAttributeValues"][":r"]["S"]
        return {"Items": [item for (r, _), item in self.items.items() if r == repo]}

    def put_item(self, TableName: str, Item: dict[str, Any]) -> None:  # noqa: N803
        self.items[self._key(Item)] = Item

    def get_item(self, TableName: str, Key: dict[str, Any], **kw: Any) -> dict[str, Any]:  # noqa: N803
        item = self.items.get(self._key(Key))
        return {"Item": item} if item else {}

    def delete_item(self, TableName: str, Key: dict[str, Any]) -> None:  # noqa: N803
        self.items.pop(self._key(Key), None)

    def update_item(self, TableName: str, Key: dict[str, Any], UpdateExpression: str,  # noqa: N803
                    ExpressionAttributeValues: dict[str, Any], ConditionExpression: str | None = None) -> None:  # noqa: N803
        """Only the ``SET a = :x`` form, under ``attribute_exists(id)``, that ``mark`` writes."""
        item = self.items.get(self._key(Key))
        if ConditionExpression == "attribute_exists(id)" and item is None:
            raise ConditionalCheckFailedException("condition failed")
        item = self.items.setdefault(self._key(Key), dict(Key))
        name, value = UpdateExpression.removeprefix("SET ").split(" = ")
        item[name] = ExpressionAttributeValues[value]

    def _holds(self, put: dict[str, Any]) -> bool:
        """The two conditions the module puts the cursor under."""
        cond, item = put.get("ConditionExpression"), self.items.get(self._key(put["Item"]))
        if cond == "attribute_not_exists(id)":
            return item is None
        if cond == "#u = :prev":
            name = put["ExpressionAttributeNames"]["#u"]
            return item is not None and item.get(name) == put["ExpressionAttributeValues"][":prev"]
        return cond is None

    def transact_write_items(self, TransactItems: list[dict[str, Any]]) -> None:  # noqa: N803
        for t in TransactItems:
            if "Put" in t and not self._holds(t["Put"]):
                raise TransactionCanceled("condition failed")
        self.transactions.append(TransactItems)
        for t in TransactItems:
            if "Put" in t:
                self.items[self._key(t["Put"]["Item"])] = t["Put"]["Item"]
            elif "Update" in t:  # only the "SET a = :x, b = :y" form the module writes
                u = t["Update"]
                item = self.items.setdefault(self._key(u["Key"]), dict(u["Key"]))
                for clause in u["UpdateExpression"].removeprefix("SET ").split(", "):
                    name, value = clause.split(" = ")
                    item[name] = u["ExpressionAttributeValues"][value]
            else:
                self.items.pop(self._key(t["Delete"]["Key"]), None)


def put_cursor(client: FakeDynamo, repo: str, until: str) -> None:
    """The cursor row as Strandly writes it from the shell."""
    client.put_item(TableName="findings", Item={"repo": {"S": repo}, "id": {"S": "cursor"}, "until": {"S": until}})


def put_entry(client: FakeDynamo, repo: str, eid: str, evidence: list[dict[str, Any]]) -> None:
    """An entry row as Strandly writes it from the shell."""
    import json

    client.put_item(TableName="findings", Item={
        "repo": {"S": repo}, "id": {"S": eid}, "pattern": {"S": f"pattern {eid}"}, "evidence": {"S": json.dumps(evidence)},
        "evidence_count": {"N": str(len(evidence))}, "last_seen": {"S": max(e["at"] for e in evidence)}})


def window_end(prompt: str) -> str:
    """The window's end the authoring-feedback task gives, which the run must move the cursor to."""
    import re

    match = re.search(r"- window: from `[^`]+` to `([^`]+)`", prompt)
    assert match, prompt
    return match.group(1)
