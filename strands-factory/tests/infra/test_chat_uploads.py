"""Chat attachment infrastructure: bucket CORS and lifecycle, and IAM scoped to ``uploads/``."""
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
from stacks.common import SESSION_RETENTION_DAYS, Naming  # noqa: E402
from stacks.dashboard_stack import DashboardStack  # noqa: E402
from stacks.data_stack import DataStack  # noqa: E402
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
    ] + [
        st
        for role in t.find_resources("AWS::IAM::Role").values()
        for policy in role["Properties"].get("Policies", [])
        for st in policy["PolicyDocument"]["Statement"]
    ]


def _actions(st: dict[str, Any]) -> list[str]:
    actions = st["Action"]
    return actions if isinstance(actions, list) else [actions]


def _uploads(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [st for st in statements if "uploads/" in json.dumps(st.get("Resource"))]


@pytest.fixture(scope="module")
def dashboard() -> Template:
    stack = DashboardStack(cdk.App(), "Dashboard", naming=_NAMING, env=_ENV)
    return Template.from_stack(stack)


def test_uploads_expire_with_the_session_data():
    t = Template.from_stack(DataStack(cdk.App(), "Data", naming=_NAMING, env=_ENV))
    (bucket,) = t.find_resources("AWS::S3::Bucket", {"Properties": {"BucketName": _BUCKET}}).values()
    rules = {r["Id"]: r for r in bucket["Properties"]["LifecycleConfiguration"]["Rules"]}
    for surface, days in SESSION_RETENTION_DAYS.items():
        rule = rules[f"expire-uploads-{'default' if surface == '*' else surface}"]
        assert rule["Prefix"] == ("uploads/" if surface == "*" else f"uploads/{surface}-")
        assert rule["ExpirationInDays"] == days == rules[rule["Id"].replace("uploads", "context")]["ExpirationInDays"]
    # The bucket stays private and is not given a CORS rule by the Data stack.
    assert "CorsConfiguration" not in bucket["Properties"]
    assert bucket["Properties"]["PublicAccessBlockConfiguration"]["BlockPublicPolicy"] is True


def test_the_bucket_cors_rule_names_the_portal_origin_only(dashboard: Template):
    (cors,) = dashboard.find_resources("Custom::AWS").values()
    create = json.dumps(cors["Properties"]["Create"])
    assert "putBucketCors" in create and _BUCKET in create
    assert "PortalDistribution" in create  # the origin is the portal's own distribution
    assert '\\"AllowedMethods\\":[\\"POST\\"]' in create
    assert "localhost" not in create  # dev origins only with dev_callbacks
    delete = json.dumps(cors["Properties"]["Delete"])
    assert "deleteBucketCors" in delete
    # A bucket already gone must not leave the Dashboard stack DELETE_FAILED.
    assert '\\"ignoreErrorCodesMatching\\":\\"NoSuchBucket\\"' in delete
    cors_grants = [st for st in _statements(dashboard) if "s3:PutBucketCORS" in _actions(st)]
    assert cors_grants == [{"Action": "s3:PutBucketCORS", "Effect": "Allow", "Resource": f"arn:aws:s3:::{_BUCKET}"}]


def test_the_dashboard_may_only_put_under_uploads(dashboard: Template):
    statements = _statements(dashboard)
    puts = [st for st in statements if "s3:PutObject" in _actions(st) and _BUCKET in json.dumps(st)]
    assert puts == [{"Action": "s3:PutObject", "Effect": "Allow", "Sid": "SessionUploadsWrite",
                     "Resource": f"arn:aws:s3:::{_BUCKET}/uploads/*"}]
    (key,) = [st for st in statements if st.get("Sid") == "SessionUploadsKey"]
    assert key["Action"] == "kms:GenerateDataKey"
    assert key["Condition"]["ForAnyValue:StringEquals"]["kms:ResourceAliases"] == "alias/example-agent-preview-sessions"
    assert key["Condition"]["StringEquals"]["kms:ViaService"] == "s3.us-west-2.amazonaws.com"
    assert all("*" != st.get("Resource") for st in _uploads(statements))


def test_the_portal_may_reach_the_bucket_and_the_route_exists(dashboard: Template):
    (headers,) = dashboard.find_resources("AWS::CloudFront::ResponseHeadersPolicy").values()
    csp = headers["Properties"]["ResponseHeadersPolicyConfig"]["SecurityHeadersConfig"][
        "ContentSecurityPolicy"]["ContentSecurityPolicy"]
    assert f"https://{_BUCKET}.s3.us-west-2.amazonaws.com" in csp
    routes = {r["Properties"]["RouteKey"] for r in dashboard.find_resources("AWS::ApiGatewayV2::Route").values()}
    assert "POST /api/chat/uploads" in routes
    (fn,) = dashboard.find_resources("AWS::Lambda::Function", {"Properties": {"Handler": "handler.lambda_handler"}}).values()
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["STRANDLY_SESSION_BUCKET"] == _BUCKET
    assert env["STRANDLY_UPLOAD_KMS_KEY"] == "arn:aws:kms:us-west-2:111111111111:alias/example-agent-preview-sessions"


def test_the_runtime_may_only_read_uploads_and_write_their_transcripts():
    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"],
                            session_bucket=_BUCKET, env=_ENV)
    uploads = _uploads(_statements(Template.from_stack(stack)))
    assert uploads == [{"Action": "s3:GetObject", "Effect": "Allow", "Sid": "SessionUploadsRead",
                        "Resource": f"arn:aws:s3:::{_BUCKET}/uploads/*"},
                       {"Action": "s3:PutObject", "Effect": "Allow", "Sid": "TranscriptsWrite",
                        "Resource": [f"arn:aws:s3:::{_BUCKET}/uploads/*/transcript.json",
                                     f"arn:aws:s3:::{_BUCKET}/uploads/*/.write_access_check_file.temp"]}]


def test_the_runtime_may_use_the_session_key_via_s3_and_transcribe_only():
    """A presigned GET of an SSE-KMS object decrypts as its signer, the runtime; Transcribe encrypts transcripts."""
    stack = RuntimeIamStack(cdk.App(), "RuntimeIam", naming=_NAMING, exec_role_names=["agent-role"],
                            session_bucket=_BUCKET, env=_ENV)
    kms = [st for st in _statements(Template.from_stack(stack)) if any(a.startswith("kms:") for a in _actions(st))]
    assert kms == [{
        "Action": ["kms:Decrypt", "kms:GenerateDataKey"], "Effect": "Allow", "Sid": "SessionStoreKey",
        "Resource": "arn:aws:kms:us-west-2:111111111111:key/*",
        "Condition": {"ForAnyValue:StringEquals": {"kms:ResourceAliases": _NAMING.session_key_alias},
                      "StringEquals": {"kms:ViaService": "s3.us-west-2.amazonaws.com"}},
    }, {
        "Action": ["kms:DescribeKey", "kms:Encrypt", "kms:GenerateDataKey"], "Effect": "Allow", "Sid": "TranscribeKey",
        "Resource": "arn:aws:kms:us-west-2:111111111111:key/*",
        "Condition": {"ForAnyValue:StringEquals": {"kms:ResourceAliases": _NAMING.session_key_alias},
                      "StringEquals": {"kms:ViaService": "transcribe.us-west-2.amazonaws.com"}},
    }]


def test_the_sandbox_role_gets_no_bucket_access():
    stack = SandboxStack(cdk.App(), "Sandbox", naming=_NAMING,
                         asset_directory=str(Path(__file__).resolve().parents[2] / "sandbox"), env=_ENV)
    body = json.dumps(Template.from_stack(stack).to_json())
    assert _BUCKET not in body and "uploads/" not in body
    assert "kms:" not in body  # no key grant: the presigned URL is the sandbox's only way in
    s3 = [st for st in _statements(Template.from_stack(stack)) if any(a.startswith("s3:") for a in _actions(st))]
    resources = [r for st in s3 for r in (st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]])]
    assert resources and all(r.startswith(f"arn:aws:s3:::{_NAMING.managed_prefix}-") for r in resources)


def test_the_dashboard_bundle_ships_the_upload_contract(tmp_path):
    import subprocess

    from stacks.dashboard_stack import dashboard_api_dir

    bundle = dashboard_api_dir(build_root=tmp_path)
    assert (bundle / "strandly" / "core" / "uploads.py").is_file()
    # Only the bundle and the stdlib: the handler must import as the Lambda runs it.
    code = f"import sys; sys.path.insert(0, {str(bundle)!r}); import handler; print(handler.ATTACHMENTS_KEY)"
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "attachments"
