"""The wheel version must come from core/_version.py, never a second literal."""

import tomllib
from pathlib import Path

from core._version import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_reads_version_from_core():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "version" not in pyproject["project"]
    assert "version" in pyproject["project"]["dynamic"]
    attr = pyproject["tool"]["setuptools"]["dynamic"]["version"]["attr"]
    assert attr == "core._version.__version__"
    assert isinstance(__version__, str) and __version__
