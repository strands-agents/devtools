"""Chat attachments: the upload contract the dashboard API and the agent runtime share.

A client asks the dashboard API for a presigned upload, sends the file straight to the session
bucket under :func:`upload_key`, then names it in a chat message's ``attachments``. The runtime
copies each one into the sandbox. A voice message is one such upload, an audio recording, which
the dashboard API also has Amazon Transcribe turn into text. Stdlib only: it ships with the
dashboard Lambda.
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, TypeGuard

#: Payload key of a chat message's attachments (dashboard body and runtime invoke payload alike).
ATTACHMENTS_KEY = "attachments"
#: Session-bucket prefix every upload lives under: ``uploads/<session_id>/<upload_id>/<name>``.
UPLOADS_PREFIX = "uploads"
#: Limits per file and per message. The sandbox downloads each file with one command.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_ATTACHMENT_BYTES_PER_MESSAGE = 25 * 1024 * 1024
MAX_UPLOAD_NAME_CHARS = 120
#: Also bounded in UTF-8 bytes: a file name is at most 255 bytes, and the sandbox's write path adds
#: a scratch suffix to it.
MAX_UPLOAD_NAME_BYTES = 200
#: Starts the line the runtime keeps on a stored ask that carried files: their sandbox paths.
ATTACHED_NOTE_PREFIX = "[Attached files] "
#: How long a presigned upload stays valid.
UPLOAD_URL_TTL_SECONDS = 600
#: How long the presigned download the runtime hands the sandbox for one attachment stays valid.
ATTACHMENT_URL_TTL_SECONDS = 300
#: Images the model sees with the message: the formats both Bedrock and Anthropic take, and
#: Bedrock's 3.75 MB and 8000 px per image. Every later call resends them, so a conversation holds
#: at most 20 (above that, Anthropic lowers the size limit to 2000 px) and 10 MB of them (Bedrock
#: takes 20 MB per request, and base64 adds a third).
IMAGE_FORMATS = ("png", "jpeg", "gif", "webp")
MAX_IMAGE_BYTES = 3_750_000
MAX_IMAGE_SIDE_PX = 8000
MAX_IMAGE_BYTES_PER_MESSAGE = 2 * MAX_IMAGE_BYTES
MAX_IMAGES_IN_CONVERSATION = 20
MAX_IMAGE_BYTES_IN_CONVERSATION = 10_000_000
DEFAULT_CONTENT_TYPE = "application/octet-stream"
#: An attachment's ``source`` when it is the recording the message was dictated from.
VOICE_SOURCE = "voice"
#: The longest recording the portal makes (at 64 kbps, ~2.4 MB). The server cannot measure duration:
#: it transcribes at most :data:`MAX_VOICE_BYTES` per upload, a bound on size only (low-bitrate Opus
#: fits about 2 hours in it). Transcribe bills per audio second, and the number of jobs is not capped.
MAX_VOICE_SECONDS = 5 * 60
MAX_VOICE_BYTES = 5 * 1024 * 1024
#: Amazon Transcribe's transcript of a voice upload, next to it: ``uploads/<session>/<upload>/<this>``.
TRANSCRIPT_NAME = "transcript.json"
#: The audio types a voice upload may have, each with its Amazon Transcribe batch ``MediaFormat``.
#: Browsers record ``audio/webm`` (Chrome, Firefox, Edge), ``audio/mp4`` (Safari) or ``audio/ogg``.
VOICE_MEDIA_FORMATS = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/x-m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/flac": "flac",
}

_UPLOAD_ID = re.compile(r"[0-9a-f]{32}")
_SESSION_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}")
_TOKEN = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}"
_CONTENT_TYPE = re.compile(f"{_TOKEN}/{_TOKEN}")
_NAME_PUNCTUATION = frozenset(" .()+,@=-_")
_MAX_EXT_CHARS = 16


def _name_char(ch: str) -> str:
    # Letters, digits, combining marks (Thai, Devanagari) and a little punctuation; the rest is `_`.
    return ch if ch.isalnum() or ch in _NAME_PUNCTUATION or unicodedata.category(ch)[0] == "M" else "_"


def _fits(text: str) -> bool:
    return len(text) <= MAX_UPLOAD_NAME_CHARS and len(text.encode()) <= MAX_UPLOAD_NAME_BYTES


def sanitize_upload_name(raw: Any) -> str:
    """A safe file name: the base name only, no control or path characters, no ``..``, bounded."""
    text = unicodedata.normalize("NFC", str(raw or ""))
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(_name_char(ch) for ch in text)
    text = re.sub(r"\.{2,}", ".", text).strip(" .")
    if not text:
        return "file"
    if not _fits(text):
        stem, ext = os.path.splitext(text)
        ext = ext if len(ext) <= _MAX_EXT_CHARS else ""
        stem = stem[:MAX_UPLOAD_NAME_CHARS]
        while stem and not _fits(stem + ext):
            stem = stem[:-1]
        text = (stem.rstrip(" .") or "file") + ext
    return text


def content_type_of(raw: Any) -> str:
    """The upload's ``type/subtype`` (empty means octet-stream).

    Raises:
        ValueError: If it is not a bare ``type/subtype`` (no parameters).
    """
    value = str(raw or "").strip().lower() or DEFAULT_CONTENT_TYPE
    if not _CONTENT_TYPE.fullmatch(value):
        raise ValueError("'contentType' must be a MIME type like 'text/plain'")
    return value


def session_upload_prefix(session_id: str) -> str:
    """``uploads/<session_id>/``.

    Raises:
        ValueError: If the session id could name another prefix (a slash, ``..``, odd characters).
    """
    if not _SESSION_ID.fullmatch(session_id or "") or ".." in session_id:
        raise ValueError("invalid session id for uploads")
    return f"{UPLOADS_PREFIX}/{session_id}/"


def upload_key(session_id: str, upload_id: str, name: str) -> str:
    """The one object key an upload may have."""
    return f"{session_upload_prefix(session_id)}{upload_id}/{name}"


def is_upload_id(raw: Any) -> TypeGuard[str]:
    """Whether ``raw`` is an upload id as the dashboard API mints them (32 hex digits)."""
    return isinstance(raw, str) and _UPLOAD_ID.fullmatch(raw) is not None


def transcript_key(session_id: str, upload_id: str) -> str:
    """Where Amazon Transcribe writes a voice upload's transcript."""
    return upload_key(session_id, upload_id, TRANSCRIPT_NAME)


def check_attachment(item: Any, session_id: str) -> dict[str, Any]:
    """One attachment, normalized to ``{uploadId, name, size, contentType, key}`` (+ ``source``).

    Raises:
        ValueError: If any field is malformed, over :data:`MAX_UPLOAD_BYTES`, the key is not the
            one :func:`upload_key` gives for this session, or a voice ``source`` is not audio.
    """
    if not isinstance(item, dict):
        raise ValueError("an attachment must be an object")
    upload_id = item.get("uploadId")
    if not is_upload_id(upload_id):
        raise ValueError("invalid 'uploadId'")
    name = item.get("name")
    if not isinstance(name, str) or sanitize_upload_name(name) != name:
        raise ValueError("invalid attachment 'name'")
    size = item.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_UPLOAD_BYTES:
        raise ValueError(f"attachment 'size' must be 1 to {MAX_UPLOAD_BYTES} bytes")
    key = upload_key(session_id, upload_id, name)
    if item.get("key", key) != key:
        raise ValueError("attachment is outside this session's uploads")
    checked = {"uploadId": upload_id, "name": name, "size": size,
               "contentType": content_type_of(item.get("contentType")), "key": key}
    source = item.get("source")
    if source is not None:
        if source != VOICE_SOURCE or checked["contentType"] not in VOICE_MEDIA_FORMATS:
            raise ValueError(f"an attachment's 'source' may only be '{VOICE_SOURCE}', on audio")
        checked["source"] = source
    return checked


def check_attachments(raw: Any, session_id: str) -> list[dict[str, Any]]:
    """A message's attachments, each checked, within the per-message count and size caps.

    Raises:
        ValueError: On the first bad attachment, a repeated upload, or a message over its caps.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("'attachments' must be a list")
    if len(raw) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValueError(f"at most {MAX_ATTACHMENTS_PER_MESSAGE} attachments per message")
    items = [check_attachment(item, session_id) for item in raw]
    if len({item["uploadId"] for item in items}) != len(items):
        raise ValueError("an attachment is listed twice")
    if sum(item["size"] for item in items) > MAX_ATTACHMENT_BYTES_PER_MESSAGE:
        raise ValueError(f"attachments total more than {MAX_ATTACHMENT_BYTES_PER_MESSAGE} bytes")
    return items
