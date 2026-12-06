"""Regression: the security gate must fail closed when enumeration fails."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "security-check.sh"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_failed_python_enumeration_fails_the_gate(tmp_path):
    real_git = shutil.which("git")
    shim = tmp_path / "git"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = ls-files ]; then echo "synthetic failure" >&2; exit 128; fi\n'
        f'exec "{real_git}" "$@"\n'
    )
    shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    result = subprocess.run(
        ["bash", str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "could not list tracked Python files" in result.stdout
    assert "No Python files to review" not in result.stdout
    assert "Reviewing" not in result.stdout
