"""Check that a pull request title follows Conventional Commits.

Reads the title from the ``TITLE`` environment variable (or the first
argument) so CI never interpolates untrusted text into a shell command.
"""

from __future__ import annotations

import os
import re
import sys

TYPES = (
    "feat",
    "fix",
    "perf",
    "refactor",
    "docs",
    "test",
    "ci",
    "build",
    "chore",
    "revert",
    "deps",
)
PATTERN = re.compile(rf"({'|'.join(TYPES)})(\([a-z0-9._/-]+\))?!?: \S.*")

HELP = f"""\
PR titles become the squash-merge commit on master and must follow
Conventional Commits: <type>[(scope)][!]: <description>

Allowed types: {", ".join(TYPES)}
Scopes are lowercase (a-z, 0-9, '.', '_', '/', '-'). Add '!' for a breaking
change. Examples:
  feat(worker): add OFX statement import
  fix(web): keep account filter after refresh
  chore(deps): bump fastapi
  feat(db)!: drop legacy mapping table

See CONTRIBUTING.md for the full rules."""


def is_valid(title: str) -> bool:
    """Return True when ``title`` is a single-line Conventional Commits header."""
    return PATTERN.fullmatch(title) is not None


def main(argv: list[str]) -> int:
    title = argv[1] if len(argv) > 1 else os.environ.get("TITLE", "")
    if is_valid(title):
        print("PR title follows Conventional Commits.")
        return 0
    print("PR title does not follow Conventional Commits.", file=sys.stderr)
    print(HELP, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
