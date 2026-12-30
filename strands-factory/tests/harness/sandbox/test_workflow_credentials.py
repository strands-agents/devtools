"""A memory-cleanup run's turn, and only it, gets the cleanup role's credentials, renewed in time."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from strandly.core import workflow_credentials as wc
from strandly.core.config import Config
from strandly.core.context import RuntimeContext

ROLE = "arn:aws:iam::111111111111:role/x-prod-memory-cleanup"
CLEANUP = RuntimeContext(session_id="memory-cleanup-abc", event={"triggerSource": "workflow:memory-cleanup"})


class FakeSts:
    def __init__(self, lifetime: timedelta) -> None:
        self.calls, self.lifetime = 0, lifetime

    def assume_role(self, RoleArn: str, RoleSessionName: str) -> dict[str, Any]:  # noqa: N803
        assert RoleArn == ROLE and RoleSessionName == "memory-cleanup-abc"
        self.calls += 1
        return {"Credentials": {"AccessKeyId": "AK", "SecretAccessKey": "SK", "SessionToken": f"T{self.calls}",
                                "Expiration": datetime.now(timezone.utc) + self.lifetime}}


@pytest.fixture
def sts(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(lifetime: timedelta = timedelta(hours=1)) -> FakeSts:
        fake = FakeSts(lifetime)
        monkeypatch.setattr(wc, "_session", lambda profile, region: type("S", (), {"client": lambda self, name: fake})())
        return fake
    return install


@pytest.mark.parametrize("trigger", [None, "github:@someone", "portal:chat", "message:gh-o-r-1", "workflow:other"])
def test_no_other_turn_gets_them(sts: Any, trigger: str | None) -> None:
    sts()
    ctx = RuntimeContext(event={"triggerSource": trigger} if trigger else None)
    assert wc.workflow_profiles(Config(values={"STRANDLY_MEMORY_CLEANUP_ROLE_ARN": ROLE}), ctx) is None
    assert wc.workflow_profiles(Config(values={}), CLEANUP) is None


def test_a_cleanup_turn_gets_them_and_they_are_renewed_before_they_expire(sts: Any) -> None:
    fake = sts()
    env = wc.workflow_profiles(Config(values={"STRANDLY_MEMORY_CLEANUP_ROLE_ARN": ROLE}), CLEANUP)
    assert env is not None
    assert env() == {"memory-cleanup": {"aws_access_key_id": "AK", "aws_secret_access_key": "SK",
                                        "aws_session_token": "T1"}}
    assert env()["memory-cleanup"]["aws_session_token"] == "T1" and fake.calls == 1

    short = sts(timedelta(minutes=5))
    env = wc.workflow_profiles(Config(values={"STRANDLY_MEMORY_CLEANUP_ROLE_ARN": ROLE}), CLEANUP)
    assert env is not None
    assert [env()["memory-cleanup"]["aws_session_token"] for _ in range(2)] == ["T1", "T2"] and short.calls == 2
