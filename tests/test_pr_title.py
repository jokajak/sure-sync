"""Tests for the Conventional Commits PR title check."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_pr_title.py"
check = runpy.run_path(str(SCRIPT))


@pytest.mark.parametrize(
    "title",
    [
        "feat: add OFX import",
        "fix(web): keep filter after refresh",
        "feat(db)!: drop legacy mapping table",
        "chore(deps): bump fastapi",
        "deps: bump requests",
        "ci(github/actions): pin checkout",
        "refactor(core.services): split ingest",
        'revert: "feat: add OFX import"',
        "docs!: rename SURE_API_URL",
    ],
)
def test_valid_titles(title):
    assert check["is_valid"](title)


@pytest.mark.parametrize(
    "title",
    [
        "",
        "Add OFX import",
        "feat add OFX import",
        "feat:add OFX import",
        "feat:  ",
        "Feat: add OFX import",
        "feature: add OFX import",
        "fix(Web): uppercase scope",
        "fix(): empty scope",
        "fix(web) : space before colon",
        "fix!(web): bang before scope",
        "fix: first line\nsecond line",
    ],
)
def test_invalid_titles(title):
    assert not check["is_valid"](title)


def test_main_reads_env(monkeypatch, capsys):
    monkeypatch.setenv("TITLE", "fix: handle empty export")
    assert check["main"](["check_pr_title.py"]) == 0
    monkeypatch.setenv("TITLE", "Update stuff")
    assert check["main"](["check_pr_title.py"]) == 1
    assert "Allowed types" in capsys.readouterr().err
