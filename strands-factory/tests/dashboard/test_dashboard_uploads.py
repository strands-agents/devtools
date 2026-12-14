"""POST /api/chat/uploads (presigned attachment uploads) and a chat launch's ``attachments``."""

from __future__ import annotations

import base64
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_API_DIR = Path(__file__).resolve().parents[2] / "dashboard" / "api"
sys.path.insert(0, str(_API_DIR))
handler = importlib.import_module("handler")

from strandly.core import uploads  # noqa: E402

SID = "portal-alice-20300101-abcdef"
UID = "0123456789abcdef0123456789abcdef"
SUB = "12345678-1234-1234-1234-123456789abc"


@pytest.fixture(autouse=True)
def _pool(monkeypatch):
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "pool")
    monkeypatch.setenv("AWS_REGION", "us-west-2")


def _claims() -> dict[str, Any]:
    return {"sub": SUB, "token_use": "access", "iss": "https://cognito-idp.us-west-2.amazonaws.com/pool"}


def _post(path: str, body: dict, claims: dict | None = None) -> dict[str, Any]:
    ctx: dict[str, Any] = {"http": {"method": "POST", "path": path}}
    if claims is not None:
        ctx["authorizer"] = {"jwt": {"claims": claims}}
    return {"rawPath": path, "requestContext": ctx, "body": json.dumps(body)}


class FakeSigner:
    def __init__(self):
        self.calls: list[tuple[str, str, int]] = []

    def presign(self, key: str, content_type: str, size: int) -> dict[str, Any]:
        self.calls.append((key, content_type, size))
        return {"url": "https://b.s3.us-west-2.amazonaws.com/", "fields": {"key": key}}


def _upload(body: dict, claims: dict | None = None, signer: FakeSigner | None = None):
    signer = signer if signer is not None else FakeSigner()
    status, out = handler.route(_post("/api/chat/uploads", body, claims), None, uploads=signer)
    return status, out, signer


def test_presign_names_the_sessions_prefix_and_a_sanitized_name():
    status, out, signer = _upload(
        {"session_id": SID, "name": "../secret/../a b.txt", "size": 12, "contentType": "text/plain"}, _claims()
    )
    assert status == 200
    assert out["name"] == "a b.txt"
    assert out["key"] == f"uploads/{SID}/{out['uploadId']}/a b.txt"
    assert len(out["uploadId"]) == 32
    assert out["url"].startswith("https://") and out["fields"] == {"key": out["key"]}
    assert out["expiresIn"] == uploads.UPLOAD_URL_TTL_SECONDS
    assert signer.calls == [(out["key"], "text/plain", 12)]


def test_presign_defaults_an_unknown_type_and_accepts_camel_case_session():
    status, out, _ = _upload({"sessionId": SID, "name": "blob", "size": 1}, _claims())
    assert status == 200 and out["contentType"] == "application/octet-stream"


@pytest.mark.parametrize("claims", [None, {}, {**_claims(), "token_use": "id"}, {**_claims(), "iss": "forged"}])
def test_presign_requires_a_verified_cognito_user(claims):
    status, _, signer = _upload({"session_id": SID, "name": "a", "size": 1}, claims)
    assert status == 401 and signer.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"name": "a", "size": 1},
        {"session_id": "acp-" + "0" * 32, "name": "a", "size": 1},
        {"session_id": "..", "name": "a", "size": 1},
        {"session_id": SID, "size": 1},
        {"session_id": SID, "name": "a"},
        {"session_id": SID, "name": "a", "size": 0},
        {"session_id": SID, "name": "a", "size": "1"},
        {"session_id": SID, "name": "a", "size": 1, "contentType": "text/html; charset=x"},
    ],
)
def test_presign_refuses_a_bad_request(body):
    status, out, signer = _upload(body, _claims())
    assert status == 400 and out["error"] and signer.calls == []


def test_presign_refuses_an_oversized_file_with_413():
    status, out, signer = _upload({"session_id": SID, "name": "a", "size": uploads.MAX_UPLOAD_BYTES + 1}, _claims())
    assert status == 413 and out["maxBytes"] == uploads.MAX_UPLOAD_BYTES and signer.calls == []


def test_presign_is_post_only_and_503_without_a_signer():
    evt = _post("/api/chat/uploads", {})
    evt["requestContext"]["http"]["method"] = "GET"
    assert handler.route(evt, None, uploads=FakeSigner())[0] == 405
    assert handler.route(_post("/api/chat/uploads", {"session_id": SID}, _claims()), None)[0] == 503


def test_upload_signer_pins_key_type_length_and_kms(monkeypatch):
    import boto3

    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    session = boto3.session.Session(aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="x",
                                    aws_session_token="t", region_name="us-west-2")
    from botocore.config import Config

    client = session.client("s3", endpoint_url="https://s3.us-west-2.amazonaws.com",
                            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
    kms = "arn:aws:kms:us-west-2:111111111111:alias/x-sessions"
    signer = handler.UploadSigner("x-sessions-111111111111", kms, "us-west-2", client=client)
    key = f"uploads/{SID}/{UID}/a.txt"
    post = signer.presign(key, "text/plain", 7)
    assert post["url"] == "https://x-sessions-111111111111.s3.us-west-2.amazonaws.com/"
    policy = json.loads(base64.b64decode(post["fields"]["policy"]))
    conditions = policy["conditions"]
    assert {"key": key} in conditions
    assert {"Content-Type": "text/plain"} in conditions
    assert {"x-amz-server-side-encryption": "aws:kms"} in conditions
    assert {"x-amz-server-side-encryption-aws-kms-key-id": kms} in conditions
    assert ["content-length-range", 7, 7] in conditions
    assert post["fields"]["x-amz-server-side-encryption-aws-kms-key-id"] == kms


def test_build_upload_signer_needs_the_bucket_and_key(monkeypatch):
    monkeypatch.delenv("STRANDLY_SESSION_BUCKET", raising=False)
    monkeypatch.setenv("STRANDLY_UPLOAD_KMS_KEY", "k")
    assert handler._build_upload_signer() is None
    monkeypatch.setenv("STRANDLY_SESSION_BUCKET", "b")
    assert isinstance(handler._build_upload_signer(), handler.UploadSigner)


# ---- POST /api/chat with attachments ------------------------------------------------------------


class Invoker:
    def __init__(self):
        self.kwargs: list[dict[str, Any]] = []
        self.messages: list[str] = []

    def launch(self, session_id: str, message: str, **kwargs: Any) -> dict:
        self.messages.append(message)
        self.kwargs.append(kwargs)
        return {"status": "accepted", "taskId": "t1"}


def _attachment(**over) -> dict[str, Any]:
    return {"uploadId": UID, "name": "a.txt", "size": 5, "contentType": "text/plain", **over}


def test_chat_forwards_checked_attachments_with_their_keys():
    inv = Invoker()
    body = {"session_id": SID, "message": "read this", "attachments": [_attachment()]}
    status, _ = handler.route(_post("/api/chat", body, _claims()), None, inv)
    assert status == 200
    assert inv.kwargs[0]["attachments"] == [{**_attachment(), "key": f"uploads/{SID}/{UID}/a.txt"}]


def test_a_message_of_attachments_alone_gets_a_fixed_text():
    inv = Invoker()
    audio = _attachment(name="memo.webm", contentType="audio/webm", source="voice")
    status, _ = handler.route(_post("/api/chat", {"session_id": SID, "attachments": [audio]}, _claims()), None, inv)
    assert status == 200 and inv.messages == [uploads.ATTACHMENTS_ONLY_MESSAGE]
    assert "source" not in inv.kwargs[0]["attachments"][0]
    status, _ = handler.route(_post("/api/chat", {"session_id": SID, "message": " "}, _claims()), None, inv)
    assert status == 400


def test_there_is_no_transcribe_route():
    status, _ = handler.route(_post("/api/chat/transcribe", {"session_id": SID, "uploadId": UID}, _claims()), None)
    assert status == 404


def test_chat_without_attachments_forwards_none():
    inv = Invoker()
    handler.route(_post("/api/chat", {"session_id": SID, "message": "hi", "attachments": []}, _claims()), None, inv)
    assert "attachments" not in inv.kwargs[0]


@pytest.mark.parametrize(
    "attachments",
    [
        [_attachment(key=f"uploads/portal-bob/{UID}/a.txt")],
        [_attachment(name="../a.txt")],
        [_attachment(uploadId=f"{i:032x}") for i in range(uploads.MAX_ATTACHMENTS_PER_MESSAGE + 1)],
        [_attachment(uploadId=f"{i:032x}", size=uploads.MAX_UPLOAD_BYTES) for i in range(3)],
        "not-a-list",
    ],
)
def test_chat_refuses_bad_attachments(attachments):
    inv = Invoker()
    body = {"session_id": SID, "message": "hi", "attachments": attachments}
    status, out = handler.route(_post("/api/chat", body, _claims()), None, inv)
    assert status == 400 and out["error"] and inv.kwargs == []


def test_runtime_invoker_puts_attachments_on_the_payload():
    sent: list[dict[str, Any]] = []
    inv = handler.RuntimeInvoker("arn:aws:bedrock-agentcore:us-west-2:1:runtime/r")
    inv._invoke = lambda session_id, payload: sent.append(payload) or {"status": "accepted"}
    items = [{**_attachment(), "key": f"uploads/{SID}/{UID}/a.txt"}]
    inv.launch(SID, "hi", attachments=items)
    inv.launch(SID, "hi")
    assert sent[0][uploads.ATTACHMENTS_KEY] == items
    assert uploads.ATTACHMENTS_KEY not in sent[1]


def test_the_runtimes_attached_files_line_renders_as_context_not_the_users_words():
    note = f'[Attached files] ["/mnt/workspace/uploads/{UID}/a.txt"]'
    parsed = handler._parse_content([{"text": "read this"}, {"text": note}], "user")
    assert parsed["text"] == "read this"
    assert parsed["blocks"][1] == {"kind": "context", "source": "attachments", "text": note}
    # A message that only starts with the prefix is the user's own text.
    assert handler._parse_content([{"text": note}], "user")["text"] == note
    assert handler._parse_content([{"text": "x"}, {"text": note}], "assistant")["text"].endswith(note)


def test_the_runtimes_audio_lines_render_as_context():
    lines = [prefix + '{"name": "memo.webm"}' for prefix in uploads.AUDIO_NOTE_PREFIXES]
    parsed = handler._parse_content([{"text": uploads.ATTACHMENTS_ONLY_MESSAGE}, *({"text": t} for t in lines)], "user")
    assert parsed["text"] == ""
    assert [b["source"] for b in parsed["blocks"]] == ["attachments", "audio", "audio", "audio", "audio"]
    assert handler._parse_content([{"text": lines[0]}], "user")["text"] == lines[0]  # typed by the user


def test_a_message_of_files_alone_stays_in_the_history():
    note = f'[Attached files] ["/mnt/workspace/uploads/{UID}/memo.webm"]'
    content = [{"text": uploads.ATTACHMENTS_ONLY_MESSAGE}, {"text": note},
               {"text": uploads.TRANSCRIPT_PREFIX + '{"name": "memo.webm"}\n> hello'}]
    [stored] = handler._store_messages([("0", {"role": "user", "content": content}, "t")])
    assert stored["text"] == "" and [b["source"] for b in stored["blocks"]] == ["attachments", "attachments", "audio"]
