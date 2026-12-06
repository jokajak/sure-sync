"""pyproject.toml must declare the same dependencies the locks are built from."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _normalize(requirement: str) -> str:
    return re.sub(r"\s+", "", requirement).lower()


def _requirements(name: str) -> set[str]:
    lines = (ROOT / name).read_text().splitlines()
    return {
        _normalize(line)
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    }


def test_pyproject_dependencies_mirror_requirement_inputs():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert {_normalize(r) for r in project["dependencies"]} == _requirements(
        "requirements.txt"
    )
    postgres = project["optional-dependencies"]["postgres"]
    assert {_normalize(r) for r in postgres} == _requirements(
        "requirements-postgres.txt"
    )


def test_locks_are_generated_from_the_inputs():
    for lock, inputs in {
        "requirements.lock": "requirements.txt",
        "requirements-postgres.lock": "requirements.txt requirements-postgres.txt",
    }.items():
        header = (ROOT / lock).read_text().splitlines()[1]
        assert header.strip() == (
            "#    uv pip compile --generate-hashes --universal --python-version=3.12 "
            f"{inputs} --output-file={lock}"
        )
