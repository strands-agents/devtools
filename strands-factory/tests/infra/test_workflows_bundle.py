"""``infra/scripts/build_workflows_bundle.py``'s ``--extra-source``: workflows defined outside the package."""

from __future__ import annotations

import argparse
import runpy
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "infra" / "scripts" / "build_workflows_bundle.py"
bundle = runpy.run_path(str(_SCRIPT))


def test_an_extra_source_lands_at_its_destination(tmp_path: Path) -> None:
    pkg = tmp_path / "example_workflows"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "outside_sync.py").write_text("X = 1\n")
    (pkg / "__pycache__").mkdir()
    out = tmp_path / "bundle"
    (out / "src" / "strandly_workflows").mkdir(parents=True)
    extra = bundle["parse_extra_source"](f"{pkg}=src/example_workflows")
    bundle["copy_extra_sources"](out, [extra])
    assert (out / "src/example_workflows/outside_sync.py").read_text() == "X = 1\n"
    assert not (out / "src/example_workflows/__pycache__").exists()


def test_an_extra_source_never_replaces_what_the_bundle_ships(tmp_path: Path) -> None:
    src = tmp_path / "strandly_workflows"
    src.mkdir()
    out = tmp_path / "bundle"
    (out / "src" / "strandly_workflows").mkdir(parents=True)
    with pytest.raises(FileExistsError, match="already has"):
        bundle["copy_extra_sources"](out, [bundle["parse_extra_source"](f"{src}=src/strandly_workflows")])


@pytest.mark.parametrize("value", ["no-equals", "{src}=", "{src}=/abs/path", "{src}=../outside", "{missing}=src/x"])
def test_a_malformed_extra_source_is_refused(tmp_path: Path, value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        bundle["parse_extra_source"](value.format(src=tmp_path, missing=tmp_path / "missing"))


def test_main_passes_extra_sources_to_the_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []
    monkeypatch.setitem(bundle["main"].__globals__, "build", lambda out, extras: seen.append((out, extras)) or 0)
    assert bundle["main"](["--out", str(tmp_path / "b"), "--extra-source", f"{tmp_path}=src/example"]) == 0
    assert seen == [((tmp_path / "b").resolve(), [(tmp_path.resolve(), Path("src/example"))])]
