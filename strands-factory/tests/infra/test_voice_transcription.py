"""Voice message infrastructure: the dashboard API's Amazon Transcribe grants, routes and settings."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

if sys.version_info < (3, 11):
    pytest.skip("the CDK app reads uv.lock with tomllib", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra"))
from stacks.common import Naming  # noqa: E402
from stacks.dashboard_stack import DashboardStack  # noqa: E402
from stacks.runtime_iam_stack import RuntimeIamStack  # noqa: E402
from stacks.sandbox_stack import SandboxStack  # noqa: E402

_ENV = cdk.Environment(account="111111111111", region="us-west-2")
_NAMING = Naming(name="example-agent", env="preview")
_BUCKET = "example-agent-preview-sessions-111111111111"


def _statements(t: Template) -> list[dict[str, Any]]:
    return [
        st
        for policy in t.find_resources("AWS::IAM::Policy").values()
        for st in policy["Properties"]["PolicyDocument"]["Statement"]
    ]


def _dashboard(**kwargs: Any) -> Template:
    return Template.from_stack(DashboardStack(cdk.App(), "Dashboard", naming=_NAMING, env=_ENV, **kwargs))


@pytest.fixture(scope="module")
def dashboard() -> Template:
    return _dashboard()


def _by_sid(t: Template) -> dict[str, dict[str, Any]]:
    return {st["Sid"]: st for st in _statements(t) if st.get("Sid", "").startswith("Voice")}


def test_transcribe_grants_are_scoped(dashboard: Template):
    voice = _by_sid(dashboard)
    assert set(voice) == {"VoiceUploadsRead", "VoiceTranscribeStart", "VoiceTranscribeRead", "VoiceTranscribeKey"}
    assert voice["VoiceUploadsRead"]["Action"] == "s3:GetObject"
    assert voice["VoiceUploadsRead"]["Resource"] == f"arn:aws:s3:::{_BUCKET}/uploads/*"
    start = voice["VoiceTranscribeStart"]
    assert start["Action"] == "transcribe:StartTranscriptionJob"  # it has no resource type: "*" + conditions
    key_arn = {"Fn::GetAtt": [_lookup_id(dashboard), "KeyMetadata.Arn"]}
    assert start["Condition"] == {
        "StringEquals": {"transcribe:OutputBucketName": _BUCKET, "transcribe:OutputEncryptionKMSKeyId": key_arn},
        "StringLike": {"transcribe:OutputKey": "uploads/*"},
    }
    read = voice["VoiceTranscribeRead"]
    assert read["Action"] == "transcribe:GetTranscriptionJob"
    assert read["Resource"] == "arn:aws:transcribe:us-west-2:111111111111:transcription-job/example-agent-preview-voice-*"
    key = voice["VoiceTranscribeKey"]
    assert key["Action"] == ["kms:DescribeKey", "kms:Encrypt", "kms:GenerateDataKey"]
    assert key["Condition"] == {
        "ForAnyValue:StringEquals": {"kms:ResourceAliases": "alias/example-agent-preview-sessions"},
        "StringEquals": {"kms:ViaService": "transcribe.us-west-2.amazonaws.com"},
    }
    # Nothing else Transcribe: no List/Delete, no other service's jobs.
    actions = {a for st in _statements(dashboard) for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"])}
    assert {a for a in actions if a.startswith("transcribe:")} == {
        "transcribe:StartTranscriptionJob", "transcribe:GetTranscriptionJob"}


def _lookup_id(t: Template) -> str:
    (lookup,) = [i for i, r in t.find_resources("Custom::AWS").items() if "describeKey" in json.dumps(r)]
    return lookup


def test_the_session_key_arn_is_looked_up_by_its_alias(dashboard: Template):
    lookup = dashboard.find_resources("Custom::AWS")[_lookup_id(dashboard)]
    create = json.dumps(lookup["Properties"]["Create"])
    assert '\\"KeyId\\":\\"alias/example-agent-preview-sessions\\"' in create
    assert "Delete" not in lookup["Properties"]
    grants = [st for st in _statements(dashboard) if st.get("Action") == "kms:DescribeKey"]
    assert grants == [{
        "Action": "kms:DescribeKey", "Effect": "Allow", "Resource": "arn:aws:kms:us-west-2:111111111111:key/*",
        "Condition": {"ForAnyValue:StringEquals": {"kms:ResourceAliases": "alias/example-agent-preview-sessions"}},
    }]


def test_the_routes_and_environment(dashboard: Template):
    routes = {r["Properties"]["RouteKey"] for r in dashboard.find_resources("AWS::ApiGatewayV2::Route").values()}
    assert {"POST /api/chat/transcribe", "GET /api/chat/transcribe/{jobId}"} <= routes
    (fn,) = dashboard.find_resources("AWS::Lambda::Function", {"Properties": {"Handler": "handler.lambda_handler"}}).values()
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["STRANDLY_TRANSCRIBE_JOB_PREFIX"] == "example-agent-preview-voice"
    assert env["STRANDLY_UPLOAD_KMS_KEY_ARN"] == {"Fn::GetAtt": [_lookup_id(dashboard), "KeyMetadata.Arn"]}
    assert "STRANDLY_VOICE_LANGUAGES" not in env


def test_voice_languages():
    t = _dashboard(voice_languages=["en-US", "de-DE"])
    (fn,) = t.find_resources("AWS::Lambda::Function", {"Properties": {"Handler": "handler.lambda_handler"}}).values()
    assert fn["Properties"]["Environment"]["Variables"]["STRANDLY_VOICE_LANGUAGES"] == "en-US,de-DE"
    with pytest.raises(ValueError, match="language code"):
        _dashboard(voice_languages=["english"])


def test_neither_the_runtime_nor_the_sandbox_gets_transcribe():
    runtime = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"],
                              session_bucket=_BUCKET, env=_ENV)
    sandbox = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING,
                           asset_directory=str(Path(__file__).resolve().parents[2] / "sandbox"), env=_ENV)
    for stack in (runtime, sandbox):
        assert "transcribe" not in json.dumps(Template.from_stack(stack).to_json())
