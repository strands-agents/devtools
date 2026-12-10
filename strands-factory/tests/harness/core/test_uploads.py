"""The chat upload contract (strandly.core.uploads): names, keys, and the per-file/message caps."""

from __future__ import annotations

import pytest

from strandly.core import uploads
from strandly.core.uploads import (
    check_attachment,
    check_attachments,
    content_type_of,
    sanitize_upload_name,
    session_upload_prefix,
    upload_key,
)

SID = "portal-alice-20300101-abcdef"
UID = "0123456789abcdef0123456789abcdef"


def test_limits_are_the_documented_defaults():
    assert uploads.MAX_UPLOAD_BYTES == 10 * 1024 * 1024
    assert uploads.MAX_ATTACHMENTS_PER_MESSAGE == 10
    assert uploads.MAX_ATTACHMENT_BYTES_PER_MESSAGE == 25 * 1024 * 1024
    assert uploads.MAX_UPLOAD_NAME_CHARS == 120
    assert uploads.UPLOADS_PREFIX == "uploads"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\notes.txt", "notes.txt"),
        ("a..b...c", "a.b.c"),
        ("..", "file"),
        (".env", "env"),
        ("", "file"),
        (None, "file"),
        ("line\nbreak\t`$(rm -rf)`.sh", "line_break___(rm -rf)_.sh"),
        ("résumé 2030.pdf", "résumé 2030.pdf"),
    ],
)
def test_sanitize_keeps_a_bare_safe_name(raw, clean):
    assert sanitize_upload_name(raw) == clean


def test_sanitize_bounds_the_length_and_keeps_the_extension():
    name = sanitize_upload_name("x" * 300 + ".tar.gz")
    assert len(name) == uploads.MAX_UPLOAD_NAME_CHARS
    assert name.endswith(".gz")
    assert "/" not in name and ".." not in name


def test_sanitize_is_idempotent():
    for raw in ("../a b/c..d.txt", "x" * 500, "日本語.md", "a\x00b"):
        once = sanitize_upload_name(raw)
        assert sanitize_upload_name(once) == once


def test_content_type_is_a_bare_mime_type():
    assert content_type_of("") == "application/octet-stream"
    assert content_type_of("Image/PNG") == "image/png"
    for bad in ("text/plain; charset=utf-8", "text", "../x", "a/b/c"):
        with pytest.raises(ValueError):
            content_type_of(bad)


@pytest.mark.parametrize("sid", ["", "a/b", "..", "a..b", "-x", "x" * 300, "a b"])
def test_a_session_id_that_could_escape_its_prefix_is_refused(sid):
    with pytest.raises(ValueError):
        session_upload_prefix(sid)


def test_upload_key_layout():
    assert upload_key(SID, UID, "a.txt") == f"uploads/{SID}/{UID}/a.txt"


def _item(**over):
    return {"uploadId": UID, "name": "a.txt", "size": 5, "contentType": "text/plain", **over}


def test_check_attachment_normalizes_and_adds_the_key():
    assert check_attachment(_item(), SID) == {
        "uploadId": UID, "name": "a.txt", "size": 5, "contentType": "text/plain",
        "key": f"uploads/{SID}/{UID}/a.txt",
    }


@pytest.mark.parametrize(
    "over",
    [
        {"uploadId": "../x"},
        {"uploadId": UID.upper()},
        {"name": "../a.txt"},
        {"name": "a/b.txt"},
        {"size": 0},
        {"size": True},
        {"size": "5"},
        {"size": uploads.MAX_UPLOAD_BYTES + 1},
        {"contentType": "text/plain; x=y"},
        {"key": f"uploads/portal-bob/{UID}/a.txt"},
        {"key": f"uploads/{SID}/../portal-bob/{UID}/a.txt"},
        {"source": "voice"},
        {"source": "dictation", "contentType": "audio/webm"},
    ],
)
def test_check_attachment_refuses(over):
    with pytest.raises(ValueError):
        check_attachment(_item(**over), SID)


def test_voice_limits_and_types():
    assert uploads.MAX_VOICE_SECONDS == 300
    assert uploads.MAX_VOICE_BYTES == 5 * 1024 * 1024 < uploads.MAX_UPLOAD_BYTES
    # What browsers' MediaRecorder produces, each mapped to an Amazon Transcribe batch MediaFormat.
    assert {uploads.VOICE_MEDIA_FORMATS[t] for t in ("audio/webm", "audio/mp4", "audio/ogg")} == {"webm", "mp4", "ogg"}
    assert set(uploads.VOICE_MEDIA_FORMATS.values()) <= {"mp3", "mp4", "wav", "flac", "ogg", "amr", "webm", "m4a"}
    assert all(content_type_of(t) == t for t in uploads.VOICE_MEDIA_FORMATS)
    assert uploads.transcript_key(SID, UID) == f"uploads/{SID}/{UID}/transcript.json"
    assert uploads.is_upload_id(UID) and not uploads.is_upload_id(UID.upper()) and not uploads.is_upload_id(None)


def test_a_voice_attachment_keeps_its_source():
    voice = check_attachment(_item(name="voice.webm", contentType="audio/webm", source="voice"), SID)
    assert voice["source"] == "voice"
    assert "source" not in check_attachment(_item(), SID)


def test_check_attachments_caps_count_total_and_repeats():
    assert check_attachments(None, SID) == []
    many = [_item(uploadId=f"{i:032x}") for i in range(uploads.MAX_ATTACHMENTS_PER_MESSAGE + 1)]
    with pytest.raises(ValueError, match="at most 10"):
        check_attachments(many, SID)
    big = [_item(uploadId=f"{i:032x}", size=uploads.MAX_UPLOAD_BYTES) for i in range(3)]
    with pytest.raises(ValueError, match="total"):
        check_attachments(big, SID)
    with pytest.raises(ValueError, match="twice"):
        check_attachments([_item(), _item()], SID)
    with pytest.raises(ValueError):
        check_attachments({"uploadId": UID}, SID)
    assert len(check_attachments(many[:10], SID)) == 10


@pytest.mark.parametrize("raw", ["Ж" * 300 + ".txt", "文" * 300 + ".md", "ไฟล์" * 100])
def test_sanitize_bounds_the_utf8_length_too(raw):
    name = sanitize_upload_name(raw)
    assert len(name.encode()) <= uploads.MAX_UPLOAD_NAME_BYTES
    assert sanitize_upload_name(name) == name


def test_sanitize_keeps_combining_marks_and_drops_invisible_controls():
    assert sanitize_upload_name("ไฟล์.txt") == "ไฟล์.txt"
    assert sanitize_upload_name("a\u202eb\u200bc／d.txt") == "a_b_c_d.txt"


def test_sanitize_is_fast_on_a_huge_name():
    assert len(sanitize_upload_name("x" * 5_000_000)) == uploads.MAX_UPLOAD_NAME_CHARS
