"""Audio attachments: heard by a model that takes audio, transcribed for one that does not.

Hermetic: a fake bucket serves the upload, a fake Amazon Transcribe client runs the job.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
from typing import Any

import pytest
from strands import Agent
from strands.models import ModelCapabilities, ModelInfo

from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext
from strandly.core.uploads import (
    AUDIO_SENT_PREFIX,
    HEARD_PREFIX,
    MAX_AUDIO_BYTES,
    NOT_HEARD_PREFIX,
    TRANSCRIPT_PREFIX,
)
from strandly.plugins import audio as audio_mod
from strandly.plugins.attachments import Attachments
from strandly.plugins.audio import (
    Transcriber,
    TranscriptionCancelled,
    TranscriptionError,
    accepts_audio,
    build_transcriber,
)

SID = "portal-alice-20300101-abcdef"
UID = "0123456789abcdef0123456789abcdef"
KEY = f"uploads/{SID}/{UID}/memo.webm"
AUDIO = b"\x1aE\xdf\xa3 not really webm"
SPOKEN = "please look at issue forty two"
KMS = "arn:aws:kms:us-west-2:111111111111:key/abcd"


def _with_audio(model: Any, *accepted: str) -> Any:
    model.update_config(model_info=ModelInfo(capabilities=ModelCapabilities(accepted_mime_types=accepted)))
    return model


class FakeBucket:
    name = "sessions-bucket"

    def __init__(self, kms: str | None = KMS, content_type: str = "audio/webm"):
        self.objects: dict[str, bytes] = {KEY: AUDIO}
        self.reads: list[str] = []
        self._kms = kms
        self.types: dict[str, str] = {}
        self._content_type = content_type

    async def presign(self, key: str) -> str:
        return f"https://bucket.test/{key}"

    async def read(self, key: str, max_bytes: int) -> bytes:
        self.reads.append(key)
        body = self.objects[key]
        if len(body) > max_bytes:
            raise ValueError("too big")
        return body

    async def head(self, key: str) -> dict[str, Any]:
        return {"size": len(self.objects[key]), "contentType": self.types.get(key, self._content_type), "kmsKey": self._kms}


class FakeSandbox:
    def start_downloads(self, files: list[dict[str, Any]]) -> concurrent.futures.Future:
        future: concurrent.futures.Future = concurrent.futures.Future()
        future.set_result({f["path"]: "ok" for f in files})
        return future


class AwsError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeTranscribe:
    """``start_transcription_job`` / ``get_transcription_job``; a finished job writes its transcript."""

    def __init__(self, bucket: FakeBucket, statuses: list[str] | None = None, start_error: Exception | None = None,
                 on_poll: Any = None):
        self.bucket = bucket
        self._on_poll = on_poll
        self.started: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self._statuses = statuses or ["IN_PROGRESS", "COMPLETED"]
        self._start_error = start_error

    def start_transcription_job(self, **kwargs: Any) -> None:
        self.started.append(kwargs)
        if self._start_error and not self.deleted:
            raise self._start_error

    def delete_transcription_job(self, TranscriptionJobName: str) -> None:
        self.deleted.append(TranscriptionJobName)
        self._statuses = ["COMPLETED"]

    def get_transcription_job(self, TranscriptionJobName: str) -> dict[str, Any]:
        if self._on_poll:
            self._on_poll()
        status = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        if status == "COMPLETED":
            transcript = {"results": {"transcripts": [{"transcript": SPOKEN}]}}
            self.bucket.objects[f"uploads/{SID}/{UID}/transcript.json"] = json.dumps(transcript).encode()
        return {"TranscriptionJob": {"TranscriptionJobStatus": status, "FailureReason": "bad media"}}


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch):
    monkeypatch.setattr(audio_mod, "TRANSCRIBE_POLL_SECONDS", 0)


def _upload(**over: Any) -> dict[str, Any]:
    return {"uploadId": UID, "name": "memo.webm", "size": len(AUDIO), "contentType": "audio/webm", "key": KEY, **over}


def _recording_model(model: Any, seen: list[list]) -> Any:
    original = model.stream

    async def stream(*args, **kwargs):
        seen.append(list(kwargs.get("messages", args[0] if args else [])))
        async for ev in original(*args, **kwargs):
            yield ev

    model.stream = stream
    return model


async def _turn(agent: Agent, attachments: list[dict[str, Any]] | None = None) -> None:
    ctx = RuntimeContext(session_id=SID, event={"prompt": "here", **({"attachments": attachments} if attachments else {})})
    async for _ in agent.stream_async("here", invocation_state={RUN_CONTEXT_STATE_KEY: ctx}):
        pass


def _agent(model: Any, bucket: FakeBucket, transcribe: FakeTranscribe | None) -> Agent:
    transcriber = Transcriber(bucket, "dep-audio", ["en-US"], transcribe=transcribe) if transcribe else None
    return Agent(model=model, plugins=[Attachments(FakeSandbox(), bucket, transcriber)])  # type: ignore[arg-type]


def test_accepts_audio_reads_the_model_info(text_model):
    assert accepts_audio(_with_audio(text_model("ok"), "audio/*"), "webm")
    assert accepts_audio(_with_audio(text_model("ok"), "image/png", "AUDIO/WEBM"), "webm")
    assert not accepts_audio(_with_audio(text_model("ok"), "audio/mp3"), "webm")
    assert not accepts_audio(_with_audio(text_model("ok"), "image/*"), "webm")
    assert not accepts_audio(_with_audio(text_model("ok"), "audio/webm; codecs=opus"), "webm")  # as ModelProxy reads it
    assert not accepts_audio(text_model("ok"), "webm")  # unknown is not "yes": it gets a transcript
    assert not accepts_audio(object(), "webm")


@pytest.mark.asyncio
async def test_an_audio_capable_model_hears_the_audio(text_model, caplog):
    seen: list[list] = []
    bucket = FakeBucket()
    transcribe = FakeTranscribe(bucket)
    agent = _agent(_recording_model(_with_audio(text_model("ok"), "audio/*"), seen), bucket, transcribe)
    with caplog.at_level(logging.DEBUG):
        await _turn(agent, [_upload()])
    content = agent.messages[0]["content"]
    assert {"audio": {"format": "webm", "source": {"bytes": AUDIO}}} in content
    assert content[content.index({"audio": {"format": "webm", "source": {"bytes": AUDIO}}}) - 1]["text"].startswith(
        HEARD_PREFIX)
    assert any("audio" in b for b in seen[0][0]["content"])  # what the model received
    assert transcribe.started == [] and bucket.reads == [KEY]
    assert str(AUDIO) not in caplog.text


@pytest.mark.asyncio
async def test_a_model_without_audio_gets_a_labeled_transcript(text_model, caplog):
    seen: list[list] = []
    bucket = FakeBucket()
    transcribe = FakeTranscribe(bucket)
    agent = _agent(_recording_model(_with_audio(text_model("ok"), "image/*"), seen), bucket, transcribe)
    with caplog.at_level(logging.DEBUG):
        await _turn(agent, [_upload()])
    content = agent.messages[0]["content"]
    assert not any("audio" in b for b in content)
    [transcript] = [b["text"] for b in content if b.get("text", "").startswith(TRANSCRIPT_PREFIX)]
    assert transcript.endswith(f"\n> {SPOKEN}") and '"name": "memo.webm"' in transcript
    assert {"text": transcript} in seen[0][0]["content"]
    [job] = transcribe.started
    assert job["TranscriptionJobName"] == f"dep-audio-{UID}"
    assert job["Media"] == {"MediaFileUri": f"s3://sessions-bucket/{KEY}"} and job["MediaFormat"] == "webm"
    assert job["OutputKey"] == f"uploads/{SID}/{UID}/transcript.json" and job["OutputEncryptionKMSKeyId"] == KMS
    assert job["LanguageCode"] == "en-US"
    assert SPOKEN not in caplog.text


@pytest.mark.parametrize(
    ("transcribe_kwargs", "kms", "reason"),
    [
        ({"statuses": ["FAILED"]}, KMS, "Amazon Transcribe could not transcribe it (bad media)"),
        ({"start_error": AwsError("AccessDeniedException")}, KMS, "Amazon Transcribe failed (AccessDeniedException)"),
        ({}, None, "the upload is not encrypted with a KMS key"),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_transcription_tells_the_model_why(text_model, transcribe_kwargs, kms, reason):
    bucket = FakeBucket(kms=kms)
    agent = _agent(text_model("ok"), bucket, FakeTranscribe(bucket, **transcribe_kwargs))
    await _turn(agent, [_upload()])
    [note] = [b["text"] for b in agent.messages[0]["content"] if b.get("text", "").startswith(NOT_HEARD_PREFIX)]
    assert json.loads(note[len(NOT_HEARD_PREFIX):]) == {"name": "memo.webm", "uploadId": UID, "reason": reason}
    assert agent.messages[-1]["role"] == "assistant"  # the turn still ran


@pytest.mark.asyncio
async def test_a_repeated_job_is_reused():
    bucket = FakeBucket()
    transcribe = FakeTranscribe(bucket, start_error=AwsError("ConflictException"))
    assert await Transcriber(bucket, "p", [], transcribe=transcribe).transcribe(SID, _upload(), "webm", KMS) == SPOKEN


@pytest.mark.asyncio
async def test_transcription_stops_on_cancel_and_on_timeout(monkeypatch):
    bucket = FakeBucket()
    running = FakeTranscribe(bucket, statuses=["IN_PROGRESS"])
    with pytest.raises(TranscriptionCancelled):
        await Transcriber(bucket, "p", [], transcribe=running).transcribe(SID, _upload(), "webm", KMS, lambda: True)
    monkeypatch.setattr(audio_mod, "TRANSCRIBE_TIMEOUT_SECONDS", -1)
    with pytest.raises(TranscriptionError, match="took longer"):
        await Transcriber(bucket, "p", ["en-US", "de-DE"], transcribe=running).transcribe(SID, _upload(), "webm", KMS)
    assert running.started[-1]["IdentifyLanguage"] is True
    assert running.started[-1]["LanguageOptions"] == ["en-US", "de-DE"]


@pytest.mark.parametrize(
    ("stored", "content_type", "transcribe", "reason"),
    [
        (b"x" * (MAX_AUDIO_BYTES + 1), "audio/webm", True, "it is over the 5 MB audio limit"),  # the claim says 20 B
        (AUDIO, "application/pdf", True, "the stored file is application/pdf, not audio/webm"),
        (AUDIO, "audio/webm", False, "this deployment has no Amazon Transcribe set up"),
    ],
)
@pytest.mark.asyncio
async def test_audio_over_the_limit_mistyped_or_without_transcribe_is_only_a_file(text_model, stored, content_type,
                                                                                  transcribe, reason):
    bucket = FakeBucket(content_type=content_type)
    bucket.objects[KEY] = stored
    fake = FakeTranscribe(bucket)
    agent = _agent(_with_audio(text_model("ok"), "audio/*") if content_type != "audio/webm" else text_model("ok"),
                   bucket, fake if transcribe else None)
    await _turn(agent, [_upload()])
    content = agent.messages[0]["content"]
    assert any(f'"reason": "{reason}"' in b.get("text", "") for b in content)
    assert any(b.get("text", "").startswith("[Attached files] ") for b in content)  # still copied
    assert fake.started == [] and bucket.reads == []


@pytest.mark.asyncio
async def test_audio_rides_only_on_its_own_turn(text_model):
    seen: list[list] = []
    bucket = FakeBucket()
    agent = _agent(_recording_model(_with_audio(text_model("ok"), "audio/*"), seen), bucket, None)
    await _turn(agent, [_upload()])
    await _turn(agent)
    assert any("audio" in b for b in seen[0][0]["content"])
    assert not any("audio" in b for m in seen[1] for b in m["content"])
    first = agent.messages[0]["content"]
    assert not any("audio" in b or b.get("text", "").startswith(HEARD_PREFIX) for b in first)
    assert {"text": AUDIO_SENT_PREFIX + json.dumps({"name": "memo.webm", "uploadId": UID, "type": "audio/webm"})} in first
    assert bucket.reads == [KEY]


@pytest.mark.asyncio
async def test_a_transcription_a_cancel_stopped_is_retried_on_the_next_call(text_model):
    bucket = FakeBucket()
    holder: dict[str, Any] = {}
    transcribe = FakeTranscribe(bucket, statuses=["IN_PROGRESS", "IN_PROGRESS", "COMPLETED"],
                                on_poll=lambda: holder["agent"]._cancel_signal.set())
    agent = _agent(text_model("ok"), bucket, transcribe)
    holder["agent"] = agent
    await _turn(agent, [_upload()])
    assert not any(b.get("text", "").startswith((NOT_HEARD_PREFIX, TRANSCRIPT_PREFIX)) for b in agent.messages[0]["content"])
    agent._cancel_signal.clear()
    transcribe._on_poll = None
    await _turn(agent)
    asks = [m for m in agent.messages if m["role"] == "user"]
    [retried] = [b["text"] for b in asks[-1]["content"] if b.get("text", "").startswith(TRANSCRIPT_PREFIX)]
    assert SPOKEN in retried and '"from": "an earlier message"' in retried
    assert {j["TranscriptionJobName"] for j in transcribe.started} == {f"dep-audio-{UID}"}


@pytest.mark.asyncio
async def test_two_audio_files_are_handled_together(text_model):
    bucket = FakeBucket()
    other = "fedcba9876543210fedcba9876543210"
    bucket.objects[f"uploads/{SID}/{other}/b.ogg"] = AUDIO
    bucket.types[f"uploads/{SID}/{other}/b.ogg"] = "audio/ogg"
    agent = _agent(_with_audio(text_model("ok"), "audio/*"), bucket, None)
    await asyncio.wait_for(_turn(agent, [_upload(), _upload(uploadId=other, name="b.ogg", contentType="audio/ogg",
                                                             key=f"uploads/{SID}/{other}/b.ogg")]), 5)
    formats = [b["audio"]["format"] for b in agent.messages[0]["content"] if "audio" in b]
    assert formats == ["webm", "ogg"]


def test_no_transcriber_without_a_job_prefix():
    from strandly.core.config import Config

    assert build_transcriber(Config({}), FakeBucket()) is None  # type: ignore[arg-type]
    config = Config({"STRANDLY_TRANSCRIBE_JOB_PREFIX": "dep-audio", "STRANDLY_TRANSCRIBE_LANGUAGES": " en-US, de-DE,"})
    assert build_transcriber(config, None) is None
    assert isinstance(build_transcriber(config, FakeBucket()), Transcriber)  # type: ignore[arg-type]
    assert config.transcribe_languages == ["en-US", "de-DE"]


@pytest.mark.asyncio
async def test_an_audio_file_named_like_the_transcript_is_not_transcribed():
    bucket = FakeBucket()
    transcribe = FakeTranscribe(bucket)
    with pytest.raises(TranscriptionError, match="overwritten"):
        await Transcriber(bucket, "p", [], transcribe=transcribe).transcribe(SID, _upload(name="transcript.json"), "webm", KMS)
    assert transcribe.started == []


@pytest.mark.asyncio
async def test_session_bucket_reports_what_s3_stored_and_caps_reads():
    import io
    from types import SimpleNamespace

    from strandly.plugins.attachments import SessionBucket

    class S3:
        def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
            return {"ContentLength": 20, "ContentType": "Audio/WebM", "SSEKMSKeyId": KMS}

        def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
            return {"Body": io.BytesIO(AUDIO)}

    bucket = SessionBucket("b", SimpleNamespace())  # type: ignore[arg-type]
    bucket._s3 = S3()
    assert await bucket.head(KEY) == {"size": 20, "contentType": "audio/webm", "kmsKey": KMS}
    assert await bucket.read(KEY, len(AUDIO)) == AUDIO
    with pytest.raises(ValueError):
        await bucket.read(KEY, len(AUDIO) - 1)


@pytest.mark.asyncio
async def test_a_failed_job_is_deleted_and_started_again():
    bucket = FakeBucket()
    transcribe = FakeTranscribe(bucket, statuses=["FAILED"], start_error=AwsError("ConflictException"))
    assert await Transcriber(bucket, "p", [], transcribe=transcribe).transcribe(SID, _upload(), "webm", KMS) == SPOKEN
    assert transcribe.deleted == [f"p-{UID}"] and len(transcribe.started) == 2


@pytest.mark.asyncio
async def test_a_running_job_is_reused_not_deleted():
    bucket = FakeBucket()
    transcribe = FakeTranscribe(bucket, start_error=AwsError("ConflictException"))
    assert await Transcriber(bucket, "p", [], transcribe=transcribe).transcribe(SID, _upload(), "webm", KMS) == SPOKEN
    assert transcribe.deleted == [] and len(transcribe.started) == 1


def _rejecting_model(text_model, exc: Exception, seen: list[list]):
    """Claims audio/*, but its call fails while the messages carry an audio block (a provider that can't send it)."""
    model = _with_audio(text_model("ok"), "audio/*")
    original = model.stream

    async def stream(*args, **kwargs):
        messages = list(kwargs.get("messages", args[0] if args else []))
        seen.append(messages)
        if any("audio" in b for m in messages for b in m["content"]):
            raise exc
        async for ev in original(*args, **kwargs):
            yield ev

    model.stream = stream
    return model


class _Rejected(Exception):
    status_code = 400


@pytest.mark.parametrize("exc", [TypeError("content_type=<audio> | unsupported type"), _Rejected("bad audio")])
@pytest.mark.asyncio
async def test_a_provider_that_refuses_the_audio_gets_the_transcript_on_a_retry(text_model, exc):
    seen: list[list] = []
    bucket = FakeBucket()
    transcribe = FakeTranscribe(bucket)
    agent = _agent(_rejecting_model(text_model, exc, seen), bucket, transcribe)
    await _turn(agent, [_upload()])
    assert len(seen) == 2 and agent.messages[-1]["role"] == "assistant"
    content = agent.messages[0]["content"]
    assert not any("audio" in b or b.get("text", "").startswith(HEARD_PREFIX) for b in content)
    assert any(b.get("text", "").startswith(TRANSCRIPT_PREFIX) and SPOKEN in b["text"] for b in content)
    assert len(transcribe.started) == 1


@pytest.mark.asyncio
async def test_without_transcribe_the_retry_says_why_and_the_turn_still_runs(text_model):
    seen: list[list] = []
    agent = _agent(_rejecting_model(text_model, TypeError("unsupported"), seen), FakeBucket(), None)
    await _turn(agent, [_upload()])
    assert agent.messages[-1]["role"] == "assistant"
    assert any(b.get("text", "").startswith(NOT_HEARD_PREFIX) for b in agent.messages[0]["content"])


@pytest.mark.asyncio
async def test_a_transient_error_is_not_treated_as_refused_audio(text_model):
    from strands.types.exceptions import ModelThrottledException

    from strandly.plugins.audio import rejects_input

    assert not rejects_input(ModelThrottledException("slow down"))
    assert not rejects_input(ConnectionError("reset"))
    assert rejects_input(AwsError("ValidationException")) and rejects_input(TypeError("x"))


def test_no_status_without_a_model(text_model):
    from strandly.plugins.audio import transcribing_status

    audio = [{"contentType": "audio/webm"}]
    assert transcribing_status(None, audio) is None
    assert transcribing_status(text_model("ok"), audio) is not None
    assert transcribing_status(text_model("ok"), [{"contentType": "text/plain"}]) is None
