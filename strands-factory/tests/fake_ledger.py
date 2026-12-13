"""The run ledger's ``recent`` GSI and its session-title rows, in memory."""

from __future__ import annotations

from typing import Any


class FakeLedger:
    """The run ledger's ``recent`` GSI, newest first, honouring a session_id equality filter."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = sorted(rows, key=lambda r: r["started_at"], reverse=True)
        self.limits: list[int] = []

    def query(self, **kw: Any) -> dict[str, Any]:
        assert kw["IndexName"] == "recent" and kw["ScanIndexForward"] is False
        self.limits.append(kw["Limit"])
        start = kw.get("ExclusiveStartKey", {}).get("i", 0)
        page = self.rows[start:start + kw["Limit"]]
        want = kw["FilterExpression"].get_expression()["values"][1] if "FilterExpression" in kw else None
        resp: dict[str, Any] = {
            "Items": [r for r in page if want is None or r.get("session_id") == want],
            "ScannedCount": len(page),
        }
        if start + kw["Limit"] < len(self.rows):
            resp["LastEvaluatedKey"] = {"i": start + kw["Limit"]}
        return resp


class FakeTitles:
    def __init__(self, titles: dict[str, str]) -> None:
        self.titles_by_key = {f"session-title#{k}": v for k, v in titles.items()}

    def batch_get_item(self, RequestItems: dict[str, Any]) -> dict[str, Any]:  # noqa: N803
        ((table, req),) = RequestItems.items()
        found = [{"task_id": k["task_id"], "title": self.titles_by_key[k["task_id"]]}
                 for k in req["Keys"] if k["task_id"] in self.titles_by_key]
        return {"Responses": {table: found}}
