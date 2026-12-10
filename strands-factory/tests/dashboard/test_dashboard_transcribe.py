"""POST /api/chat/transcribe and GET /api/chat/transcribe/{jobId}: voice uploads to Amazon Transcribe."""

from __future__ import annotations

import importlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_API_DIR = Path(__file__).resolve().parents[2] / "dashboard" / "api"
sys.path.insert(0, str(_API_DIR))
handler = importlib.import_module("handler")

SID = "portal-alice-20300101-abcdef"
UID = "0123456789abcdef0123456789abcdef"
SUB = "12345678-1234-1234-1234-123456789abc"
BUCKET = "example-agent-preview-sessions-111111111111"
KMS = "arn:aws:kms:us-west-2:111111111111:key/1234abcd-12ab-34cd-56ef-1234567890ab"
PREFIX = "example-agent-preview-voice"
KEY = f"uploads/{SID}/{UID}/voice.webm"
JOB = f"{PREFIX}-{UID}"


@pytest.fixture(autouse=True)
def _pool(monkeypatch):
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "pool")
    monkeypatch.setenv("AWS_REGION", "us-west-2")


def _claims() -> dict[str, Any]:
    return {"sub": SUB, "token_use": "access", "iss": "https://cognito-idp.us-west-2.amazonaws.com/pool"}


class AwsError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self, objects: dict[str, tuple[str, bytes]]):
        self.objects = objects

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        assert Bucket == BUCKET
        if Key not in self.objects:
            raise AwsError("404")
        content_type, body = self.objects[Key]
        return {"ContentType": content_type, "ContentLength": len(body)}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise AwsError("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key][1])}


class FakeTranscribe:
    def __init__(self):
        self.started: list[dict[str, Any]] = []
        self.jobs: dict[str, dict[str, Any]] = {}
        self.fail: str | None = None

    def start_transcription_job(self, **params: Any) -> dict[str, Any]:
        if self.fail:
            raise AwsError(self.fail)
        if params["TranscriptionJobName"] in self.jobs:
            raise AwsError("ConflictException")
        self.started.append(params)
        self.jobs[params["TranscriptionJobName"]] = {
            "TranscriptionJobStatus": "IN_PROGRESS", "Media": params["Media"],
        }
        return {}

    def get_transcription_job(self, TranscriptionJobName: str) -> dict[str, Any]:
        if TranscriptionJobName not in self.jobs:
            raise AwsError("BadRequestException")
        return {"TranscriptionJob": self.jobs[TranscriptionJobName]}


def _transcriber(objects: dict[str, tuple[str, bytes]] | None = None, languages: list[str] | None = None):
    s3 = FakeS3({KEY: ("audio/webm", b"\x1aE\xdf\xa3voice")} if objects is None else objects)
    return handler.Transcriber(BUCKET, KMS, "us-west-2", PREFIX, languages or [], s3=s3, transcribe=FakeTranscribe())


def _event(method: str, path: str, *, body: dict | None = None, query: dict | None = None,
           claims: dict | None = None) -> dict[str, Any]:
    ctx: dict[str, Any] = {"http": {"method": method, "path": path}}
    if claims is not None:
        ctx["authorizer"] = {"jwt": {"claims": claims}}
    event: dict[str, Any] = {"rawPath": path, "requestContext": ctx}
    if body is not None:
        event["body"] = json.dumps(body)
    if query is not None:
        event["queryStringParameters"] = query
    return event


def _start(t, body: dict | None = None, claims: dict | None = None):
    body = {"session_id": SID, "uploadId": UID, "name": "voice.webm"} if body is None else body
    return handler.route(_event("POST", "/api/chat/transcribe", body=body, claims=_claims() if claims is None else claims),
                         None, transcriber=t)


def _poll(t, job: str = JOB, sid: str = SID, claims: dict | None = None):
    return handler.route(_event("GET", f"/api/chat/transcribe/{job}", query={"session_id": sid},
                                claims=_claims() if claims is None else claims), None, transcriber=t)


def test_start_reads_the_recording_and_writes_the_transcript_next_to_it():
    t = _transcriber()
    status, out = _start(t)
    assert (status, out) == (200, {"jobId": JOB, "status": "running"})
    (params,) = t._transcribe.started
    assert params == {
        "TranscriptionJobName": JOB,
        "Media": {"MediaFileUri": f"s3://{BUCKET}/{KEY}"},
        "MediaFormat": "webm",
        "OutputBucketName": BUCKET,
        "OutputKey": f"uploads/{SID}/{UID}/transcript.json",
        "OutputEncryptionKMSKeyId": KMS,
        "IdentifyLanguage": True,
    }


def test_the_job_name_is_the_deployment_prefix_and_upload_id_only():
    status, out = _start(_transcriber())
    assert status == 200 and out["jobId"] == f"{PREFIX}-{UID}"
    assert "alice" not in out["jobId"] and "voice.webm" not in out["jobId"]


def test_starting_twice_keeps_the_one_job():
    t = _transcriber()
    assert _start(t)[0] == 200 and _start(t) == (200, {"jobId": JOB, "status": "running"})
    assert len(t._transcribe.started) == 1


@pytest.mark.parametrize(
    ("languages", "expected"),
    [
        (["de-DE"], {"LanguageCode": "de-DE"}),
        (["en-US", "es-US"], {"IdentifyLanguage": True, "LanguageOptions": ["en-US", "es-US"]}),
    ],
)
def test_configured_languages(languages, expected):
    t = _transcriber(languages=languages)
    _start(t)
    (params,) = t._transcribe.started
    assert {k: v for k, v in params.items() if k in ("LanguageCode", "IdentifyLanguage", "LanguageOptions")} == expected


@pytest.mark.parametrize("claims", [{}, {**_claims(), "token_use": "id"}, {**_claims(), "iss": "forged"}])
def test_start_and_poll_require_a_verified_cognito_user(claims):
    t = _transcriber()
    assert _start(t, claims=claims)[0] == 401
    assert _poll(t, claims=claims)[0] == 401
    assert t._transcribe.started == []


@pytest.mark.parametrize(
    "body",
    [
        {"uploadId": UID, "name": "voice.webm"},
        {"session_id": "acp-abc", "uploadId": UID, "name": "voice.webm"},
        {"session_id": SID, "sessionId": "portal-bob-20300101-abcdef", "uploadId": UID, "name": "voice.webm"},
        {"session_id": SID, "uploadId": "../" + UID, "name": "voice.webm"},
        {"session_id": SID, "uploadId": UID, "name": "../voice.webm"},
        {"session_id": SID, "uploadId": UID},
        {"session_id": "../portal-bob", "uploadId": UID, "name": "voice.webm"},
        {"session_id": SID, "uploadId": UID, "name": "transcript.json"},  # its own transcript would overwrite it
    ],
)
def test_start_refuses_anything_outside_the_sessions_uploads(body):
    t = _transcriber()
    assert _start(t, body)[0] == 400 and t._transcribe.started == []


def test_another_sessions_upload_is_not_found():
    # The key is built from the caller's session, so bob's recording is simply absent from it.
    t = _transcriber({f"uploads/portal-bob-20300101-abcdef/{UID}/voice.webm": ("audio/webm", b"x")})
    assert _start(t)[0] == 404 and t._transcribe.started == []


@pytest.mark.parametrize("content_type", ["text/plain", "application/octet-stream", "video/webm", "application/json"])
def test_start_refuses_a_type_transcribe_does_not_take(content_type):
    t = _transcriber({KEY: (content_type, b"x")})
    status, out = _start(t)
    assert status == 415 and "audio/webm" in out["contentTypes"] and t._transcribe.started == []


@pytest.mark.parametrize(("content_type", "media_format"), [("audio/mp4", "mp4"), ("audio/ogg", "ogg")])
def test_start_names_the_media_format(content_type, media_format):
    t = _transcriber({KEY: (content_type, b"x")})
    assert _start(t)[0] == 200 and t._transcribe.started[0]["MediaFormat"] == media_format


def test_start_refuses_an_oversized_object():
    t = _transcriber()
    t._s3.head_object = lambda **_: {"ContentType": "audio/webm", "ContentLength": handler.MAX_VOICE_BYTES + 1}
    assert _start(t)[0] == 413 and t._transcribe.started == []


def test_an_aws_failure_is_a_502_not_a_crash():
    t = _transcriber()
    t._transcribe.fail = "LimitExceededException"
    status, out = _start(t)
    assert status == 502 and "LimitExceededException" in out["error"]


def test_transcription_off_without_its_configuration(monkeypatch):
    assert handler.route(_event("POST", "/api/chat/transcribe", body={}, claims=_claims()), None)[0] == 503
    monkeypatch.setenv("STRANDLY_SESSION_BUCKET", BUCKET)
    monkeypatch.setenv("STRANDLY_TRANSCRIBE_JOB_PREFIX", PREFIX)
    # The presign's alias ARN is not enough: Transcribe gets the key ARN.
    monkeypatch.setenv("STRANDLY_UPLOAD_KMS_KEY", "arn:aws:kms:us-west-2:111111111111:alias/example-agent-preview-sessions")
    assert handler._build_transcriber() is None
    monkeypatch.setenv("STRANDLY_UPLOAD_KMS_KEY_ARN", KMS)
    monkeypatch.setenv("STRANDLY_VOICE_LANGUAGES", " en-US, de-DE ,")
    built = handler._build_transcriber()
    assert built.job_prefix == PREFIX and built._languages == ["en-US", "de-DE"] and built._kms_key == KMS


def test_wrong_methods():
    t = _transcriber()
    assert handler.route(_event("GET", "/api/chat/transcribe", claims=_claims()), None, transcriber=t)[0] == 405
    assert handler.route(_event("POST", f"/api/chat/transcribe/{JOB}", body={}, claims=_claims()), None,
                         transcriber=t)[0] == 405


def test_poll_running_then_done_with_the_text_and_language():
    t = _transcriber()
    _start(t)
    assert _poll(t) == (200, {"jobId": JOB, "status": "running"})
    t._transcribe.jobs[JOB].update(TranscriptionJobStatus="COMPLETED", LanguageCode="en-US")
    transcript = {"results": {"transcripts": [{"transcript": "Please re-run the failing test."}], "items": []}}
    t._s3.objects[f"uploads/{SID}/{UID}/transcript.json"] = ("application/json", json.dumps(transcript).encode())
    assert _poll(t) == (200, {"jobId": JOB, "status": "done", "text": "Please re-run the failing test.",
                              "languageCode": "en-US"})


def test_poll_reports_a_failed_job_without_its_internal_reason():
    t = _transcriber()
    _start(t)
    t._transcribe.jobs[JOB].update(TranscriptionJobStatus="FAILED", FailureReason=f"s3://{BUCKET}/{KEY} bad")
    status, out = _poll(t)
    assert status == 200 and out["status"] == "failed" and BUCKET not in out["error"]


def test_poll_reports_an_unreadable_transcript_as_failed():
    t = _transcriber()
    _start(t)
    t._transcribe.jobs[JOB]["TranscriptionJobStatus"] = "COMPLETED"
    assert _poll(t)[1]["status"] == "failed"


@pytest.mark.parametrize(
    ("job", "sid"),
    [
        (JOB, "portal-bob-20300101-abcdef"),  # another session's caller
        (f"other-voice-{UID}", SID),  # not this deployment's job
        (f"{PREFIX}-not-an-upload-id", SID),
        (f"{PREFIX}-{'f' * 32}", SID),  # no such job
    ],
)
def test_poll_hides_any_job_that_is_not_this_sessions(job, sid):
    t = _transcriber()
    _start(t)
    assert _poll(t, job=job, sid=sid)[0] == 404


def test_poll_requires_a_portal_session():
    t = _transcriber()
    assert _poll(t, sid="")[0] == 400 and _poll(t, sid="acp-x")[0] == 400


def test_a_voice_attachment_reaches_the_runtime_with_its_source():
    class Invoker:
        def launch(self, session_id, message, **kwargs):
            self.kwargs = kwargs
            return {"taskId": "t"}

    invoker = Invoker()
    voice = {"uploadId": UID, "name": "voice.webm", "size": 9, "contentType": "audio/webm", "source": "voice"}
    status, _ = handler.route(
        _event("POST", "/api/chat", body={"session_id": SID, "message": "hi", "attachments": [voice]},
               claims=_claims()), None, invoker)
    assert status == 200 and invoker.kwargs["attachments"][0]["source"] == "voice"
