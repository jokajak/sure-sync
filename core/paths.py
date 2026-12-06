"""Platform-aware default locations for local (non-container) installs.

Containers set ``DATA_PATH=/app/data`` explicitly (or rely on the
``core.config`` default); this module is only used by the local CLI to pick a
per-user directory when ``DATA_PATH`` is not set.

Kept dependency-free (stdlib only) and free of ``core.config`` / ``core.db``
imports so it can run *before* those modules read the environment.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping, MutableMapping

APP_NAME = "sure-sync"


def default_data_dir(
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> Path:
    """Return the per-user data directory for ``platform``.

    - macOS: ``~/Library/Application Support/sure-sync``
    - Windows: ``%LOCALAPPDATA%/sure-sync`` (falls back to ``~/AppData/Local``)
    - Linux/other: ``$XDG_DATA_HOME/sure-sync`` or ``~/.local/share/sure-sync``
    """
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    home = Path(home) if home is not None else Path.home()

    if platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    if platform.startswith("win"):
        base = env.get("LOCALAPPDATA")
        return (Path(base) if base else home / "AppData" / "Local") / APP_NAME

    xdg = env.get("XDG_DATA_HOME")
    # Per the XDG spec, relative paths are invalid and must be ignored.
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / APP_NAME
    return home / ".local" / "share" / APP_NAME


def ensure_data_path_env(env: MutableMapping[str, str] | None = None) -> Path:
    """Make sure ``DATA_PATH`` is set in ``env`` and the directory exists.

    If ``DATA_PATH`` is unset or empty, it is set to :func:`default_data_dir`.
    A missing directory is created with mode 0700.
    Must be called before ``core.config`` / ``core.db`` are imported.
    """
    env = os.environ if env is None else env
    value = env.get("DATA_PATH")
    path = Path(value).expanduser() if value else default_data_dir(env=env)
    env["DATA_PATH"] = str(path)
    if not path.exists():
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def load_env_file(
    path: str | os.PathLike,
    env: MutableMapping[str, str] | None = None,
    override: bool = False,
) -> dict[str, str]:
    """Load simple ``KEY=VALUE`` lines from ``path`` into ``env``.

    Supports blank lines, ``#`` comments, an optional leading ``export``,
    and single/double-quoted values. Variables already present in ``env``
    win unless ``override`` is true. Returns the parsed mapping.
    """
    env = os.environ if env is None else env
    parsed: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export ") :].lstrip()
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].rstrip()
            if not key:
                continue
            parsed[key] = value
            if override or key not in env:
                env[key] = value
    return parsed
