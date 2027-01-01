"""The ``computer`` tool against a real sandbox container (skipped unless one is named).

``STRANDLY_TEST_DOCKER_CONTAINER`` names a running container built from ``sandbox/Dockerfile.sandbox``
(user ``sandbox``, workspace ``/mnt/workspace``).
"""

from __future__ import annotations

import json
import os
import random
import shlex
import uuid
from dataclasses import dataclass

import pytest
from strands.sandbox.docker import DockerSandbox

from strandly.tools.computer import VISUAL_DIR, Computer

CONTAINER = os.environ.get("STRANDLY_TEST_DOCKER_CONTAINER")

pytestmark = pytest.mark.skipif(not CONTAINER, reason="STRANDLY_TEST_DOCKER_CONTAINER is not set")

PAGE = """<!doctype html>
<button style="position:absolute;left:100px;top:100px;width:200px;height:80px"
        onclick="document.body.style.background='black'">Go</button>
"""


async def _sh(sandbox: DockerSandbox, command: str) -> str:
    result = await sandbox.execute(command)
    assert result.exit_code == 0, result.stderr
    return result.stdout


async def _assert_run_files(sandbox: DockerSandbox, run: str) -> list[dict]:
    run_dir = f"{VISUAL_DIR}/{run}"
    entries = [json.loads(line) for line in (await _sh(sandbox, f"cat {run_dir}/actions.jsonl")).splitlines()]
    assert entries
    assert await _sh(sandbox, f"ls {run_dir}/step-*.png")
    await _sh(sandbox, f"test -s {run_dir}/video.webm")
    return entries


LISTENER = """import socket, sys
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind((sys.argv[1], int(sys.argv[2])))
while True:
    data, peer = sock.recvfrom(4096)
    with open(sys.argv[3], "a") as seen:
        seen.write(f"{len(data)} bytes from {peer[0]}\\n")
"""

WEBRTC_PAGE = """<!doctype html>
<script>
const pc = new RTCPeerConnection({iceServers: [{urls: "stun:%s:%d"}]});
pc.createDataChannel("probe");
pc.createOffer().then((offer) => pc.setLocalDescription(offer));
</script>
"""


@dataclass
class Site:
    sandbox: DockerSandbox
    directory: str
    port: int
    suffix: str

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"


@pytest.fixture
async def site():
    """A static site in the container on a random 127.0.0.1 port."""
    assert CONTAINER
    sandbox = DockerSandbox(CONTAINER)
    suffix = uuid.uuid4().hex[:8]
    directory, port = f"/tmp/computer-it-{suffix}", random.randint(20000, 40000)
    served = Site(sandbox, directory, port, suffix)
    await sandbox.write_file(f"{directory}/index.html", PAGE.encode())
    await _sh(
        sandbox,
        f"cd {shlex.quote(directory)} && nohup setsid python3 -m http.server {port} --bind 127.0.0.1 "
        f">/dev/null 2>&1 </dev/null & echo $! > {shlex.quote(directory)}/http.pid; "
        f"for _ in $(seq 50); do curl -sf {served.url} >/dev/null && exit 0; sleep 0.2; done; exit 1",
    )
    yield served
    await sandbox.execute(
        f"kill $(cat {shlex.quote(directory)}/*.pid); rm -rf {shlex.quote(directory)} "
        f"{VISUAL_DIR}/it-{suffix}-* /tmp/computer-it-{suffix}-*"
    )


async def test_launch_click_screenshot_close_and_replay_in_a_real_container(site):
    computer = Computer(site.sandbox)
    first, second = f"it-{site.suffix}-first", f"it-{site.suffix}-second"

    launched = await computer.act("launch", url=site.url, run=first)
    clicked = await computer.act("click", x=150, y=130)
    shot = await computer.act("screenshot")
    closed = await computer.act("close")

    assert [r["status"] for r in (launched, clicked, shot, closed)] == ["success"] * 4
    assert launched["content"][1]["image"]["source"]["bytes"] != clicked["content"][1]["image"]["source"]["bytes"]
    recorded = await _assert_run_files(site.sandbox, first)
    assert [e["action"] for e in recorded] == ["launch", "click", "screenshot", "close"]

    replayed = await computer.act("replay", source_run=first, run=second, url=site.url)

    assert replayed["status"] == "success", replayed
    again = await _assert_run_files(site.sandbox, second)
    assert [e["action"] for e in again] == [e["action"] for e in recorded]


async def test_a_page_cannot_send_webrtc_udp_to_a_non_loopback_address_of_the_container(site):
    sandbox = site.sandbox
    address = (await _sh(sandbox, "hostname -I | awk '{print $1}'")).strip()
    if not address:
        pytest.skip("the container has no non-loopback address")
    port, seen = random.randint(40001, 60000), f"{site.directory}/udp.log"
    await sandbox.write_file(f"{site.directory}/listener.py", LISTENER.encode())
    await sandbox.write_file(f"{site.directory}/webrtc.html", (WEBRTC_PAGE % (address, port)).encode())
    await _sh(
        sandbox,
        f"cd {shlex.quote(site.directory)} && nohup setsid python3 listener.py {address} {port} {shlex.quote(seen)} "
        f">/dev/null 2>&1 </dev/null & echo $! > {shlex.quote(site.directory)}/udp.pid; sleep 1; "
        f"python3 -c \"import socket; socket.socket(socket.AF_INET, socket.SOCK_DGRAM)"
        f".sendto(b'probe', ('{address}', {port}))\"; sleep 1; cat {shlex.quote(seen)}",
    )
    assert (await _sh(sandbox, f"cat {shlex.quote(seen)}")).count("\n") == 1, "the listener does not see UDP"
    computer = Computer(sandbox)

    launched = await computer.act("launch", url=f"{site.url}webrtc.html", run=f"it-{site.suffix}-webrtc")
    waited = await computer.act("wait", seconds=5)
    await computer.act("close")

    assert launched["status"] == waited["status"] == "success"
    assert (await _sh(sandbox, f"cat {shlex.quote(seen)}")).count("\n") == 1, "the page reached a non-loopback address"
