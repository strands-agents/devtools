"""The visual evidence of a dummy change, end to end in a real sandbox container (skipped unless one is named).

``STRANDLY_TEST_DOCKER_CONTAINER`` names a running container built from ``sandbox/Dockerfile.sandbox``
(user ``sandbox``, workspace ``/mnt/workspace``). A notes page whose "Add" button does nothing (base) and
the fixed page (head) are served on 127.0.0.1 inside it. The test drives the base with the real
``computer`` tool by scripted actions, replays them on the head, builds the evidence page, passes it
through ``build_page`` and writes it to ``STRANDLY_TEST_VISUAL_PAGE_OUT`` when that is set.
"""

from __future__ import annotations

import base64
import os
import random
import re
import shlex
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
from strandly.tools.visual_evidence import build_evidence_page, load_run, publish_visual_evidence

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


async def _serve(sandbox: DockerSandbox, directory: str, script: str, port: int) -> str:
    await sandbox.write_file(f"{directory}/index.html", NOTES_PAGE.format(script=script).encode())
    url = f"http://127.0.0.1:{port}/"
    await _sh(
        sandbox,
        f"cd {shlex.quote(directory)} && nohup setsid python3 -m http.server {port} --bind 127.0.0.1 "
        f">/dev/null 2>&1 </dev/null & echo $! > {shlex.quote(directory)}/http.pid; "
        f"for _ in $(seq 50); do curl -sf {url} >/dev/null && exit 0; sleep 0.2; done; exit 1",
    )
    return url


@pytest.fixture
async def apps() -> AsyncIterator[Apps]:
    """The base and the head of the dummy notes app, each on its own 127.0.0.1 port."""
    assert CONTAINER
    sandbox = DockerSandbox(CONTAINER)
    suffix = uuid.uuid4().hex[:8]
    directory = f"/tmp/visual-it-{suffix}"
    first = random.randint(20000, 39000)
    served = Apps(
        sandbox,
        suffix,
        await _serve(sandbox, f"{directory}/base", BASE_SCRIPT, first),
        await _serve(sandbox, f"{directory}/head", HEAD_SCRIPT, first + 1),
    )
    yield served
    await sandbox.execute(
        f"kill $(cat {shlex.quote(directory)}/*/http.pid); rm -rf {shlex.quote(directory)} "
        f"{VISUAL_DIR}/it-{suffix}-* /tmp/computer-it-{suffix}-*"
    )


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
    assert sorted(_data_images(document)) == sorted([*base.images.values(), *head.images.values()])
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
