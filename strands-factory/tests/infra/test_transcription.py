"""Audio attachment infrastructure: the runtime's Amazon Transcribe grants and settings, and nothing else's."""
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
from stacks.backend_stack import BackendStack  # noqa: E402
from stacks.common import Naming, transcribe_settings  # noqa: E402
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


@pytest.fixture(scope="module")
def runtime() -> Template:
    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"],
                            session_bucket=_BUCKET, env=_ENV)
    return Template.from_stack(stack)


def test_the_runtime_grants_are_scoped(runtime: Template):
    by_sid = {st["Sid"]: st for st in _statements(runtime) if st.get("Sid", "").startswith(("Transcri", "Transcripts"))}
    assert set(by_sid) == {"TranscriptsWrite", "TranscribeStart", "TranscribeJobs", "TranscribeKey"}
    assert by_sid["TranscriptsWrite"]["Action"] == "s3:PutObject"
    assert by_sid["TranscriptsWrite"]["Resource"] == [
        f"arn:aws:s3:::{_BUCKET}/uploads/*/transcript.json",
        f"arn:aws:s3:::{_BUCKET}/uploads/*/.write_access_check_file.temp",  # Transcribe's pre-flight write
    ]
    start = by_sid["TranscribeStart"]
    assert start["Action"] == "transcribe:StartTranscriptionJob"
    assert start["Condition"] == {
        "StringEquals": {"transcribe:OutputBucketName": _BUCKET},
        "StringLike": {"transcribe:OutputKey": "uploads/*/transcript.json"},
        "ArnLike": {"transcribe:OutputEncryptionKMSKeyId": "arn:aws:kms:us-west-2:111111111111:key/*"},
    }
    assert by_sid["TranscribeJobs"]["Action"] == ["transcribe:GetTranscriptionJob", "transcribe:DeleteTranscriptionJob"]
    assert by_sid["TranscribeJobs"]["Resource"] == (
        "arn:aws:transcribe:us-west-2:111111111111:transcription-job/example-agent-preview-audio-*"
    )
    key = by_sid["TranscribeKey"]
    assert key["Condition"]["StringEquals"] == {"kms:ViaService": "transcribe.us-west-2.amazonaws.com"}
    assert key["Condition"]["ForAnyValue:StringEquals"] == {"kms:ResourceAliases": _NAMING.session_key_alias}


def test_the_runtime_gets_its_settings_through_the_config_secret():
    template = json.dumps(Template.from_stack(
        BackendStack(cdk.App(), "Backend", naming=_NAMING, transcribe_languages=["en-US", "de-DE"], env=_ENV)
    ).to_json())
    assert "example-agent-preview-audio" in template and "en-US,de-DE" in template
    assert transcribe_settings(_NAMING, []) == {"STRANDLY_TRANSCRIBE_JOB_PREFIX": "example-agent-preview-audio"}
    with pytest.raises(ValueError, match="language code"):
        transcribe_settings(_NAMING, ["english"])


def test_neither_the_dashboard_nor_the_sandbox_gets_transcribe():
    dashboard = DashboardStack(cdk.App(), "Dashboard", naming=_NAMING, env=_ENV)
    sandbox = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING,
                           asset_directory=str(Path(__file__).resolve().parents[2] / "sandbox"), env=_ENV)
    for stack in (dashboard, sandbox):
        assert "transcribe" not in json.dumps(Template.from_stack(stack).to_json()).lower()
