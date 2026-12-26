"""The static tour publishes a fixed set of files and only synthetic balance data."""

import json
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


async def test_tour_artifact(tmp_path):
    build = runpy.run_path(str(ROOT / "scripts/build_site.py"))["build"]
    output = tmp_path / "site"
    await build(output)
    assert {file.name for file in output.iterdir()} == {
        "index.html",
        "style.css",
        "tour.js",
        "weekend-trip.webp",
        "weekend-mobile.webp",
        "share.png",
    }
    data = (output / "tour.js").read_text().splitlines()[0]
    assert data.startswith("const balances = ")
    assert json.loads(data.removeprefix("const balances = ").removesuffix(";")) == [
        [2000, -5000],
        [0, -5000],
        [0, -5000],
        [2000, -5000],
        [0, -5000],
    ]
    (output / "private.txt").touch()
    with pytest.raises(FileExistsError):
        await build(output)
