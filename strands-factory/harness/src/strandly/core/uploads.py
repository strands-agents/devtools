"""Chat attachments: the upload contract the dashboard API and the agent runtime share.

A client asks the dashboard API for a presigned upload, sends the file straight to the session
bucket under :func:`upload_key`, then names it in a chat message's ``attachments``. The runtime
copies each one into the sandbox, and gives an audio upload to the model as audio or, for a model
that does not take audio, as an Amazon Transcribe transcript. Stdlib only: it ships with the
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
#: Limits per file and per message.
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
ATTACHMENT_URL_TTL_SECONDS = 900
DEFAULT_CONTENT_TYPE = "application/octet-stream"
#: The message text the dashboard API sends for a message that has attachments and no text.
ATTACHMENTS_ONLY_MESSAGE = "(The user sent only the attached files.)"
#: Lines the runtime adds to a stored ask for an audio attachment, each followed by quoted JSON naming
#: it: the audio follows (sent with this turn only), its Amazon Transcribe transcript follows, or why
#: neither. A later turn keeps :data:`AUDIO_SENT_PREFIX` in place of the label and the audio.
HEARD_PREFIX = "[Attached audio] "
AUDIO_SENT_PREFIX = "[Attached audio, given to the model only with the message it came with] "
TRANSCRIPT_PREFIX = "[Transcript of attached audio, by Amazon Transcribe] "
NOT_HEARD_PREFIX = "[Attached audio not heard] "
AUDIO_NOTE_PREFIXES = (HEARD_PREFIX, AUDIO_SENT_PREFIX, TRANSCRIPT_PREFIX, NOT_HEARD_PREFIX)
#: The longest recording the portal makes (at 64 kbps, ~2.4 MB).
MAX_RECORDING_SECONDS = 5 * 60
#: The largest audio attachment the runtime gives the model, as audio or as a transcript. A larger
#: one is only copied into the sandbox. Transcribe bills per audio second; this bounds size only.
MAX_AUDIO_BYTES = 5 * 1024 * 1024
#: Amazon Transcribe's transcript of an audio upload, next to it: ``uploads/<session>/<upload>/<this>``.
TRANSCRIPT_NAME = "transcript.json"
#: The audio types the runtime hears or transcribes, each with its format: the same name as a Strands
#: ``AudioFormat`` and an Amazon Transcribe ``MediaFormat``. Browsers record webm, mp4 or ogg.
AUDIO_FORMATS = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/x-m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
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
    """Where Amazon Transcribe writes an audio upload's transcript."""
    return upload_key(session_id, upload_id, TRANSCRIPT_NAME)


def check_attachment(item: Any, session_id: str) -> dict[str, Any]:
    """One attachment, normalized to ``{uploadId, name, size, contentType, key}``.

    Raises:
        ValueError: If any field is malformed, over :data:`MAX_UPLOAD_BYTES`, the key is not the
            one :func:`upload_key` gives for this session.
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
    return {"uploadId": upload_id, "name": name, "size": size,
            "contentType": content_type_of(item.get("contentType")), "key": key}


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
