"""Audio attachments: the model hears them when it takes audio, else reads an Amazon Transcribe transcript.

Whether a model takes audio is its own fact: :func:`accepts_audio` reads the Strands model info
(``model_info.capabilities.accepted_mime_types``), the list ``ModelProxy`` checks too. A model the
SDK knows nothing about counts as not taking audio, so it gets a transcript rather than a block it
might drop. :class:`Transcriber` runs one Amazon Transcribe batch job per upload, named
``<prefix>-<uploadId>``, over the object in the session bucket; the transcript is written next to it,
encrypted with the key that encrypts the upload. A repeated request (a retry after a cancel) finds
the same job. Nothing here logs audio or transcript text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from strandly.core.uploads import AUDIO_FORMATS, TRANSCRIPT_NAME, transcript_key

if TYPE_CHECKING:
    from strandly.core.config import Config
    from strandly.plugins.attachments import SessionBucket

logger = logging.getLogger(__name__)

TRANSCRIBE_POLL_SECONDS = 2.0
TRANSCRIBE_TIMEOUT_SECONDS = 180.0
# A transcript JSON is ~200 bytes per spoken word: a five-minute recording is well under this.
_TRANSCRIPT_MAX_BYTES = 4 * 1024 * 1024
_RUNNING = frozenset({"QUEUED", "IN_PROGRESS"})


def accepts_audio(model: Any, audio_format: str) -> bool:
    """Whether ``model`` takes ``audio/<audio_format>`` in a user message; unknown is ``False``."""
    try:
        accepted = model.model_info.capabilities.accepted_mime_types
    except Exception:  # noqa: BLE001 - a model without model info is one we know nothing about
        return False
    if not isinstance(accepted, tuple | list):
        return False
    # The entries as ModelProxy matches them, so a block sent here is never then omitted there.
    wanted = {f"audio/{audio_format}", "audio/*"}
    return any(str(entry).lower() in wanted for entry in accepted)


def rejects_input(exc: BaseException) -> bool:
    """Whether a failed model call looks like the provider refusing its input, not a transient error."""
    from strands.types.exceptions import ContextWindowOverflowException, ModelThrottledException

    if isinstance(exc, ModelThrottledException | ContextWindowOverflowException):
        return False
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return isinstance(exc, TypeError | ValueError) or status in (400, 415, 422) or _aws_code(exc) == "ValidationException"


def transcribing_status(model: Any, attachments: Any) -> str | None:
    """The status line for a turn whose attachments include audio ``model`` cannot hear, else ``None``.

    ``None`` for no model too (an agent stand-in without one): there is nothing to decide on.
    """
    items = attachments if isinstance(attachments, list) and model is not None else []
    formats = [AUDIO_FORMATS.get(str(item.get("contentType") or "").lower()) for item in items if isinstance(item, dict)]
    count = sum(1 for audio_format in formats if audio_format and not accepts_audio(model, audio_format))
    if not count:
        return None
    return (f"Transcribing {count} audio attachment{'s' if count > 1 else ''} with Amazon Transcribe "
            f"(up to {TRANSCRIBE_TIMEOUT_SECONDS / 60:.0f} minutes)…")


class TranscriptionError(Exception):
    """A transcript that could not be made; the message is safe to show the model and the user."""


class TranscriptionCancelled(Exception):
    """A cancel stopped the wait; the job goes on, and a later call finds it by name."""


def _aws_code(exc: BaseException) -> str:
    return str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))


class Transcriber:
    """Amazon Transcribe batch jobs over audio uploads in the session bucket."""

    def __init__(self, bucket: SessionBucket, job_prefix: str, languages: list[str], config: Config | None = None,
                 *, transcribe: Any = None) -> None:
        """Initialize with the session bucket, the deployment's job prefix and language codes."""
        self._bucket = bucket
        self._job_prefix = job_prefix
        self._languages = languages
        self._config = config
        self._transcribe = transcribe

    def _client(self) -> Any:
        if self._transcribe is None:
            import boto3

            self._transcribe = ((self._config.boto_session() if self._config else None) or boto3).client("transcribe")
        return self._transcribe

    def _start(self, job_name: str, key: str, media_format: str, output_key: str, kms_key: str) -> None:
        language: dict[str, Any] = {"IdentifyLanguage": True}
        if len(self._languages) == 1:
            language = {"LanguageCode": self._languages[0]}
        elif self._languages:
            language["LanguageOptions"] = self._languages
        request = {
            "TranscriptionJobName": job_name,
            "Media": {"MediaFileUri": f"s3://{self._bucket.name}/{key}"},
            "MediaFormat": media_format,
            "OutputBucketName": self._bucket.name,
            "OutputKey": output_key,
            "OutputEncryptionKMSKeyId": kms_key,
            **language,
        }
        try:
            self._client().start_transcription_job(**request)
        except Exception as exc:
            if _aws_code(exc) != "ConflictException":  # the job exists: an earlier request for this upload
                raise
            # A failed job keeps its name; delete it so this request tries again rather than failing forever.
            if self._status(job_name)[0] == "FAILED":
                self._client().delete_transcription_job(TranscriptionJobName=job_name)
                self._client().start_transcription_job(**request)

    def _status(self, job_name: str) -> tuple[str, str]:
        job = self._client().get_transcription_job(TranscriptionJobName=job_name)["TranscriptionJob"]
        return str(job.get("TranscriptionJobStatus") or ""), str(job.get("FailureReason") or "")

    async def transcribe(self, session_id: str, upload: dict[str, Any], media_format: str, kms_key: str | None,
                         cancelled: Callable[[], bool] = lambda: False) -> str:
        """The transcript of one checked upload (``{uploadId, name, key}``), waiting for the job.

        ``kms_key`` is the ARN of the key that encrypts the upload; the transcript gets it too.

        Raises:
            TranscriptionError: The job failed or timed out, or AWS refused a call.
            TranscriptionCancelled: ``cancelled()`` turned true while the job ran.
        """
        if upload["name"] == TRANSCRIPT_NAME:
            raise TranscriptionError(f"a file named {TRANSCRIPT_NAME} would be overwritten by its transcript")
        job_name = f"{self._job_prefix}-{upload['uploadId']}"
        output_key = transcript_key(session_id, upload["uploadId"])
        try:
            if not kms_key:
                raise TranscriptionError("the upload is not encrypted with a KMS key")
            await asyncio.to_thread(self._start, job_name, upload["key"], media_format, output_key, kms_key)
            deadline = time.monotonic() + TRANSCRIBE_TIMEOUT_SECONDS
            while True:
                status, reason = await asyncio.to_thread(self._status, job_name)
                if status == "COMPLETED":
                    break
                if status not in _RUNNING:
                    logger.warning("transcription job %s ended %s", job_name, status)
                    raise TranscriptionError(f"Amazon Transcribe could not transcribe it ({reason or status})")
                if cancelled():
                    raise TranscriptionCancelled(job_name)
                if time.monotonic() > deadline:
                    raise TranscriptionError(f"Amazon Transcribe took longer than {TRANSCRIBE_TIMEOUT_SECONDS:.0f} s")
                await asyncio.sleep(TRANSCRIBE_POLL_SECONDS)
            body = await self._bucket.read(output_key, _TRANSCRIPT_MAX_BYTES)
            results = json.loads(body).get("results") or {}
            return " ".join(str(t.get("transcript") or "") for t in results.get("transcripts") or []).strip()
        except (TranscriptionError, TranscriptionCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the model and the user, never fails the turn
            logger.warning("transcription job %s failed: %s", job_name, _aws_code(exc) or type(exc).__name__)
            raise TranscriptionError(f"Amazon Transcribe failed ({_aws_code(exc) or type(exc).__name__})") from exc


def build_transcriber(config: Config, bucket: SessionBucket | None) -> Transcriber | None:
    """The deployment's transcriber, or ``None`` without a session bucket or a job prefix."""
    prefix = config.transcribe_job_prefix
    if bucket is None or not prefix:
        return None
    return Transcriber(bucket, prefix, config.transcribe_languages, config)
