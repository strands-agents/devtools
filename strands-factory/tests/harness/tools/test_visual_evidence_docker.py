"""The visual evidence of a dummy change, end to end in a real sandbox container (skipped unless one is named).

``STRANDLY_TEST_DOCKER_CONTAINER`` names a running container built from ``sandbox/Dockerfile.sandbox``
(user ``sandbox``, workspace ``/mnt/workspace``). A notes page whose "Add" button does nothing (base) and
the fixed page (head) are served on 127.0.0.1 inside it. The test drives the base with the real
``computer`` tool by scripted actions, replays them on the head, builds the evidence page, passes it
through ``build_page`` and writes it to ``STRANDLY_TEST_VISUAL_PAGE_OUT`` when that is set. The tests write the same
file one after the other, so after a run of the whole file it holds the page of the last one that writes: the
dropdown whose scrollbar flashes (base) against the fixed one (head), with the hover step marked as differing.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import random
import re
import shlex
import struct
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from strands.sandbox.docker import DockerSandbox

from strandly.core.config import GitHubSettings
from strandly.tools.computer import VISUAL_DIR, Computer
from strandly.tools.pr_picture_page import ChangedFile, build_page
from strandly.tools.visual_evidence import (
    Run,
    _frames,
    build_evidence_page,
    load_run,
    publish_visual_evidence,
)

CONTAINER = os.environ.get("STRANDLY_TEST_DOCKER_CONTAINER")
PAGE_OUT = os.environ.get("STRANDLY_TEST_VISUAL_PAGE_OUT")

pytestmark = pytest.mark.skipif(not CONTAINER, reason="STRANDLY_TEST_DOCKER_CONTAINER is not set")

HEAD = "a" * 40
SETTINGS = GitHubSettings(allowed_owners=("acme",), internal_owners=("acme",), token="t")
CHANGED = [{"filename": "notes/app.js", "status": "modified", "additions": 6, "deletions": 1}]

NOTES_PAGE = """<!doctype html>
<meta charset="utf-8">
<style>
  * {{ caret-color: transparent; }}
  body {{ margin: 0; font: 22px system-ui, sans-serif; background: #f3f4f6; color: #111827; }}
  h1 {{ position: absolute; left: 100px; top: 40px; margin: 0; font-size: 40px; }}
  input {{ position: absolute; left: 100px; top: 140px; width: 500px; height: 50px; font-size: 22px; padding: 0 12px; }}
  button {{ position: absolute; left: 620px; top: 140px; width: 140px; height: 74px; font-size: 24px;
    background: #2563eb; color: white; border: 0; border-radius: 6px; }}
  #count {{ position: absolute; left: 100px; top: 240px; font-size: 28px; }}
  #list {{ position: absolute; left: 100px; top: 300px; margin: 0; padding: 0; list-style: none; font-size: 30px; }}
  #list li {{ padding: 12px 20px; margin-bottom: 8px; background: white; border-left: 8px solid #16a34a; }}
</style>
<h1>My notes</h1>
<input id="text" placeholder="Write a note">
<button id="add">Add</button>
<div id="count">Notes: 0</div>
<ul id="list"></ul>
<script>
{script}
</script>
"""
BASE_SCRIPT = "document.getElementById('add').onclick = () => {};"
HEAD_SCRIPT = """document.getElementById('add').onclick = () => {
  const field = document.getElementById('text');
  const item = document.createElement('li');
  item.textContent = field.value;
  document.getElementById('list').append(item);
  field.value = '';
  document.getElementById('count').textContent = 'Notes: ' + document.getElementById('list').children.length;
};"""


MOTION_PAGE = """<!doctype html>
<meta charset="utf-8">
<style>
  * {{ caret-color: transparent; }}
  body {{ margin: 0; font: 22px system-ui, sans-serif; background: #f3f4f6; color: #111827; }}
  h1 {{ position: absolute; left: 100px; top: 40px; margin: 0; font-size: 40px; }}
  input {{ position: absolute; left: 100px; top: 140px; width: 500px; height: 50px; font-size: 22px; padding: 0 12px; }}
  #add {{ position: absolute; left: 620px; top: 140px; width: 140px; height: 74px; font-size: 24px;
    background: #2563eb; color: white; border: 0; border-radius: 6px; }}
  #list {{ position: absolute; left: 100px; top: 300px; margin: 0; padding: 0; list-style: none; font-size: 30px; }}
  #list li {{ display: flex; justify-content: space-between; align-items: center; box-sizing: border-box;
    width: 560px; height: 56px; padding: 0 12px 0 20px; margin-bottom: 8px; background: white;
    border-left: 8px solid #16a34a; }}
  .del {{ width: 110px; height: 40px; font-size: 20px; background: #dc2626; color: white; border: 0; border-radius: 4px; }}
  #toast {{ display: none; position: absolute; left: 100px; top: 600px; width: 420px; height: 90px; padding: 12px 20px;
    box-sizing: border-box; background: #111827; color: white; border-radius: 8px; font-size: 26px; }}
  #toast b {{ color: #fbbf24; margin-left: 24px; }}
  #bar {{ position: absolute; left: 0; bottom: 0; height: 18px; background: #fbbf24; border-radius: 0 0 8px 8px; }}
  @keyframes shrink {{ from {{ width: 100%; }} to {{ width: 0; }} }}
</style>
<h1>My notes</h1>
<input id="text" placeholder="Write a note" autofocus>
<button id="add">Add</button>
<ul id="list"></ul>
<div id="toast">Note deleted <b>Undo</b><div id="bar"></div></div>
<script>
let hide;
document.getElementById('add').onclick = () => {{
  const field = document.getElementById('text');
  const item = document.createElement('li');
  const label = document.createElement('span');
  const button = document.createElement('button');
  label.textContent = field.value;
  button.className = 'del';
  button.textContent = 'Delete';
  button.onclick = () => {{
    item.remove();
    const toast = document.getElementById('toast');
    const bar = document.getElementById('bar');
    toast.style.display = 'block';
    bar.style.animation = 'none';
    bar.offsetWidth;
    bar.style.animation = 'shrink {toast_ms}ms linear forwards';
    clearTimeout(hide);
    hide = setTimeout(() => {{ toast.style.display = 'none'; }}, {toast_ms});
  }};
  item.append(label, button);
  document.getElementById('list').append(item);
  field.value = '';
}};
</script>
"""


DROPDOWN_PAGE = """<!doctype html>
<meta charset="utf-8">
<style>
  body {{ margin: 0; font: 20px system-ui, sans-serif; background: #f3f4f6; }}
  nav {{ position: relative; height: 60px; background: #111827; }}
  #trigger {{ position: absolute; left: 100px; width: 200px; height: 60px; line-height: 60px; text-align: center;
    background: #1f2937; color: white; }}
  #menu {{ position: absolute; left: 100px; top: 60px; width: 400px; background: #b6dbff; {closed} }}
  #trigger:hover + #menu, #menu:hover {{ {opened} }}
  #menu a {{ display: block; height: 40px; line-height: 40px; padding: 0 16px; color: #111827; }}
</style>
<nav><div id="trigger">Docs</div><div id="menu">{links}</div></nav>
"""
DROPDOWN_LINKS = "".join(f'<a href="#">Item {number}</a>' for number in range(12))
# The base reveals the menu by growing its max-height, which makes a scrollbar flash while the box is still
# shorter than its 480 px of links; the head always has the full height (no overflow) and clips the menu away.
BASE_DROPDOWN = DROPDOWN_PAGE.format(
    closed="max-height: 0; overflow: hidden; transition: max-height 0.2s ease;",
    opened="max-height: calc(100vh - 84px); overflow-y: auto;",
    links=DROPDOWN_LINKS,
)
HEAD_DROPDOWN = DROPDOWN_PAGE.format(
    closed="max-height: calc(100vh - 84px); overflow-y: auto; clip-path: inset(0 0 100% 0); transition: clip-path 0.2s ease;",
    opened="clip-path: inset(0);",
    links=DROPDOWN_LINKS,
)
# The same fixed page in greys whose 8-bit values sit on the boundaries of the clips' 256-colour palette, where the
# video codec's noise moves a whole flat area to the next palette colour.
GREY_DROPDOWN = HEAD_DROPDOWN.replace("#f3f4f6", "#808080").replace("#b6dbff", "#c0c0c0").replace("#111827", "#404040")


async def _sh(sandbox: DockerSandbox, command: str) -> str:
    result = await sandbox.execute(command)
    assert result.exit_code == 0, result.stderr
    return result.stdout


@dataclass
class Apps:
    sandbox: DockerSandbox
    suffix: str
    base_url: str
    head_url: str


async def _serve(sandbox: DockerSandbox, directory: str, page: str, port: int) -> str:
    await sandbox.write_file(f"{directory}/index.html", page.encode())
    url = f"http://127.0.0.1:{port}/"
    await _sh(
        sandbox,
        f"cd {shlex.quote(directory)} && nohup setsid python3 -m http.server {port} --bind 127.0.0.1 "
        f">/dev/null 2>&1 </dev/null & echo $! > {shlex.quote(directory)}/http.pid; "
        f"for _ in $(seq 50); do curl -sf {url} >/dev/null && exit 0; sleep 0.2; done; exit 1",
    )
    return url


@contextlib.asynccontextmanager
async def _served_pair(base_page: str, head_page: str) -> AsyncIterator[Apps]:
    """The base and the head of a dummy app, each on its own 127.0.0.1 port."""
    assert CONTAINER
    sandbox = DockerSandbox(CONTAINER)
    suffix = uuid.uuid4().hex[:8]
    directory = f"/tmp/visual-it-{suffix}"
    first = random.randint(20000, 39000)
    served = Apps(
        sandbox,
        suffix,
        await _serve(sandbox, f"{directory}/base", base_page, first),
        await _serve(sandbox, f"{directory}/head", head_page, first + 1),
    )
    yield served
    await sandbox.execute(
        f"kill $(cat {shlex.quote(directory)}/*/http.pid); rm -rf {shlex.quote(directory)} "
        f"{VISUAL_DIR}/it-{suffix}-* /tmp/computer-it-{suffix}-*"
    )


@pytest.fixture
async def apps() -> AsyncIterator[Apps]:
    async with _served_pair(NOTES_PAGE.format(script=BASE_SCRIPT), NOTES_PAGE.format(script=HEAD_SCRIPT)) as served:
        yield served


@pytest.fixture
async def motion_apps() -> AsyncIterator[Apps]:
    async with _served_pair(
        MOTION_PAGE.format(toast_ms=150), MOTION_PAGE.format(toast_ms=3000)
    ) as served:
        yield served


@pytest.fixture
async def dropdown_apps() -> AsyncIterator[Apps]:
    async with _served_pair(BASE_DROPDOWN, HEAD_DROPDOWN) as served:
        yield served


@pytest.fixture
async def grey_dropdown_twice() -> AsyncIterator[Apps]:
    async with _served_pair(GREY_DROPDOWN, GREY_DROPDOWN) as served:
        yield served


@pytest.fixture
async def head_dropdown_twice() -> AsyncIterator[Apps]:
    async with _served_pair(HEAD_DROPDOWN, HEAD_DROPDOWN) as served:
        yield served


def _data_images(page: str) -> list[bytes]:
    return [base64.b64decode(m) for m in re.findall(r'src="data:image/(?:png|jpeg);base64,([A-Za-z0-9+/=]+)"', page)]


class FakeGitHub:
    def __init__(self) -> None:
        self.uploads: list[dict[str, Any]] = []

    def __call__(self, method: str, path: str, token: str, **options: Any) -> Any:
        if method == "PUT":
            self.uploads.append(options["body"])
            return {"number": 1}
        return CHANGED


async def test_the_page_shows_the_fix_of_the_dummy_app_side_by_side(apps: Apps) -> None:
    computer = Computer(apps.sandbox)
    base_run, head_run = f"it-{apps.suffix}-base", f"it-{apps.suffix}-head"

    launched = await computer.act("launch", url=apps.base_url, run=base_run)
    await computer.act("note", text="The page starts with no notes: the counter reads 0.")
    await computer.act("click", x=300, y=165)
    typed = await computer.act("type", text="Buy milk")
    await computer.act("click", x=690, y=177)
    await computer.act(
        "note", text="After Add, the note Buy milk should be listed and the counter should read 1."
    )
    await computer.act("close")
    replayed = await computer.act("replay", source_run=base_run, run=head_run, url=apps.head_url)

    assert launched["status"] == typed["status"] == replayed["status"] == "success"
    base, head = await load_run(apps.sandbox, base_run), await load_run(apps.sandbox, head_run)
    summary = (
        "The notes page should list a note and count it when Add is pressed. On the base, Add does "
        "nothing visible and the counter stays at 0. On the head, the note appears and the counter reads 1."
    )
    files = [ChangedFile("notes/app.js", "modified", 6, 1)]

    page = build_evidence_page(base, head, summary)
    document = build_page(page, repository="acme/notes", number=7, files=files, total_files=1)

    assert len(base.images) == len(head.images) == 4
    stills = [*base.images.values(), *head.images.values()]
    clips = [*base.clips.values(), *head.clips.values()]
    assert sorted(_data_images(document)) == sorted([*stills, *clips])
    assert "data:image/jpeg;base64," in document
    assert all(link.startswith("data:image/") for link in re.findall(r'src="([^"]*)"', document))
    assert "1 of 4 steps differ: 5." in document
    assert "Add, the note Buy milk should be listed" in document

    github = FakeGitHub()
    published = await publish_visual_evidence(
        SETTINGS, apps.sandbox, "acme/notes", 7, HEAD, base_run, head_run, summary, rest=github
    )
    assert published["status"] == "success"
    assert github.uploads[0]["body"] == document
    if PAGE_OUT:
        Path(PAGE_OUT).parent.mkdir(parents=True, exist_ok=True)
        Path(PAGE_OUT).write_text(document, encoding="utf-8")


def _frame_count(clip: bytes) -> int:
    start = clip.index(b"acTL") + 4
    return int(struct.unpack(">I", clip[start : start + 4])[0])


def _clip_pictures(clip: bytes) -> list[list[tuple[int, int, int]]]:
    """Every frame of a clip as RGB triples, row by row (400 x 250 pixels)."""
    palette = clip[clip.index(b"PLTE") + 4 :][:768]
    colours = [tuple(palette[i : i + 3]) for i in range(0, len(palette), 3)]
    return [[colours[index] for index in frame] for _, _, frame in _frames(clip)]


CLIP_WIDTH = 400
SCALE = CLIP_WIDTH / 1280
TOAST = (int(110 * SCALE), int(610 * SCALE), int(500 * SCALE), int(660 * SCALE))
BAR_ROW = int(682 * SCALE)
TOAST_WIDTH = 420 * SCALE


def _toast_shown(picture: list[tuple[int, int, int]]) -> bool:
    left, top, right, bottom = TOAST
    pixels = [picture[y * CLIP_WIDTH + x] for y in range(top, bottom) for x in range(left, right)]
    return sum(sum(pixel) < 250 for pixel in pixels) > len(pixels) / 2


def _bar_share(picture: list[tuple[int, int, int]]) -> float:
    row = picture[BAR_ROW * CLIP_WIDTH : (BAR_ROW + 1) * CLIP_WIDTH]
    return sum(r > 180 and g > 120 and b < 100 for r, g, b in row) / TOAST_WIDTH


@pytest.mark.parametrize("thinking_seconds", [0, 2], ids=["back-to-back", "base-run-thinks-between-actions"])
async def test_the_page_shows_motion_that_stills_cannot(motion_apps: Apps, thinking_seconds: int) -> None:
    computer = Computer(motion_apps.sandbox)
    base_run, head_run = f"it-{motion_apps.suffix}-base", f"it-{motion_apps.suffix}-head"

    async def base_act(action: str, **arguments: Any) -> None:
        await asyncio.sleep(thinking_seconds)  # a model takes this long to choose its next action; the replay does not
        await computer.act(action, **arguments)

    await computer.act("launch", url=motion_apps.base_url, run=base_run)
    await base_act("type", text="Buy milk")
    await base_act("click", x=690, y=177)
    await base_act("click", x=593, y=328)
    await base_act("wait", seconds=3)
    await base_act("screenshot")
    await base_act("close")
    replayed = await computer.act("replay", source_run=base_run, run=head_run, url=motion_apps.head_url)
    assert replayed["status"] == "success"

    base = await load_run(motion_apps.sandbox, base_run)
    head = await load_run(motion_apps.sandbox, head_run)
    assert base.clip_error == head.clip_error == ""
    delete = 4
    shared = sorted(base.clips.keys() & head.clips.keys())
    assert delete in shared
    for clip in (*base.clips.values(), *head.clips.values()):
        assert clip.startswith(b"\x89PNG\r\n\x1a\n")
    animated = [step for step in shared if _frame_count(base.clips[step]) > 1 and _frame_count(head.clips[step]) > 1]
    assert delete in animated
    assert base.clips[delete] != head.clips[delete]

    # The base toast lasts 150 ms, a few 40 ms frames: the clip of Delete must catch it in its first second, and the head toast too,
    # with its countdown bar still near full there and shorter later on.
    base_frames, head_frames = _clip_pictures(base.clips[delete]), _clip_pictures(head.clips[delete])
    assert any(_toast_shown(frame) for frame in base_frames[:15])
    assert sum(_toast_shown(frame) for frame in base_frames) <= 5
    first_head = next(index for index, frame in enumerate(head_frames[:15]) if _toast_shown(frame))
    assert _bar_share(head_frames[first_head]) > 0.8
    assert sum(_toast_shown(frame) for frame in head_frames) >= 10
    last_head = max(index for index, frame in enumerate(head_frames) if _toast_shown(frame))
    assert _bar_share(head_frames[last_head]) < 0.4

    summary = "Delete shows an Undo toast. On the base it vanishes at once; on the head it stays and counts down."
    page = build_evidence_page(base, head, summary)
    files = [ChangedFile("notes/app.js", "modified", 6, 1)]
    document = build_page(page, repository="acme/notes", number=8, files=files, total_files=1)

    assert "1 of 6 steps differ: 4." in document, re.findall(r"\d+ of 6 steps differ[^<]*", document)
    assert "Base (motion)" in document
    assert len(document.encode()) < 2_000_000
    github = FakeGitHub()
    published = await publish_visual_evidence(
        SETTINGS, motion_apps.sandbox, "acme/notes", 8, HEAD, base_run, head_run, summary, rest=github
    )
    assert published["status"] == "success"
    assert github.uploads[0]["body"] == document
    if PAGE_OUT:
        Path(PAGE_OUT).parent.mkdir(parents=True, exist_ok=True)
        Path(PAGE_OUT).write_text(document, encoding="utf-8")


TRIGGER = (200, 30)
SCROLLBAR_STRIP = (150, 22, 157, 100)


def _scrollbar_shown(picture: list[tuple[int, int, int]]) -> bool:
    """Dark grey pixels (the thumb: red equals green, blue is lower) in the strip at the menu's right edge."""
    left, top, right, bottom = SCROLLBAR_STRIP
    pixels = [picture[y * CLIP_WIDTH + x] for y in range(top, bottom) for x in range(left, right)]
    return sum(red == green and blue < 200 for red, green, blue in pixels) >= 20


async def _hover_runs(apps: Apps) -> tuple[Run, Run]:
    """Hover the trigger on the base URL, then replay it on the head URL."""
    computer = Computer(apps.sandbox)
    base_run, head_run = f"it-{apps.suffix}-base", f"it-{apps.suffix}-head"
    await computer.act("launch", url=apps.base_url, run=base_run)
    await computer.act("click", x=TRIGGER[0], y=TRIGGER[1])
    await computer.act("wait", seconds=2)
    await computer.act("close")
    replayed = await computer.act("replay", source_run=base_run, run=head_run, url=apps.head_url)
    assert replayed["status"] == "success"
    base, head = await load_run(apps.sandbox, base_run), await load_run(apps.sandbox, head_run)
    assert base.clip_error == head.clip_error == ""
    return base, head


async def test_a_scrollbar_that_flashes_while_a_dropdown_opens_is_in_the_clip_and_marks_the_step(
    dropdown_apps: Apps,
) -> None:
    base, head = await _hover_runs(dropdown_apps)

    hover = 2
    assert any(_scrollbar_shown(frame) for frame in _clip_pictures(base.clips[hover]))
    assert not any(_scrollbar_shown(frame) for frame in _clip_pictures(head.clips[hover]))
    summary = "Hovering Docs opens a menu. On the base a scrollbar flashes for a moment while it opens; the head has none."
    page = build_evidence_page(base, head, summary)
    assert "1 of 3 steps differ: 2." in page
    document = build_page(page, repository="acme/docs", number=9, files=[ChangedFile("menu.css", "modified", 3, 3)], total_files=1)
    assert len(document.encode()) < 2_000_000
    if PAGE_OUT:
        Path(PAGE_OUT).parent.mkdir(parents=True, exist_ok=True)
        Path(PAGE_OUT).write_text(document, encoding="utf-8")


async def test_two_runs_of_the_fixed_dropdown_page_do_not_differ_on_any_step(head_dropdown_twice: Apps) -> None:
    base, head = await _hover_runs(head_dropdown_twice)

    assert "0 of 3 steps differ." in build_evidence_page(base, head, "The same page twice.")


async def test_two_runs_of_the_fixed_dropdown_page_in_greys_do_not_differ_on_any_step(grey_dropdown_twice: Apps) -> None:
    base, head = await _hover_runs(grey_dropdown_twice)

    assert "0 of 3 steps differ." in build_evidence_page(base, head, "The same grey page twice.")
