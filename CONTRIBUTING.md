# Contributing

Use Python 3.12 to match the application containers. Use an isolated environment
for development tooling:

```sh
python3.12 -m venv "$HOME/.venvs/sure-sync"
. "$HOME/.venvs/sure-sync/bin/activate"
python -m pip install -r requirements-lint.txt
```

Run the same check-only commands as pull request CI, passing your changed Python
paths. To apply safe lint fixes and format, use:

```sh
ruff check --fix -- path/to/changed.py
ruff format -- path/to/changed.py
```

Then re-run `ruff check -- path/to/changed.py` and
`ruff format --check -- path/to/changed.py`. To inspect all Python files, use
`ruff check .` and `ruff format --check .`.

CI checks whole **changed** Python files, not only edited lines, so new code and
touched files must pass. Unchanged legacy code has not yet been reformatted;
keep cleanup needed on a changed file separate from behavior changes where
practical. Do not commit real transactions, exports, credentials, or settings to
this public repository. Use synthetic fixtures.

## Commits, PR titles and versioning

Commits and pull request titles follow
[Conventional Commits](https://www.conventionalcommits.org/):
`<type>[(scope)][!]: <description>`, with a lowercase type and an imperative,
lowercase description, for example `fix(worker): retry Sure API timeouts`.

| Type | Use for | Release |
| --- | --- | --- |
| `feat` | New user-visible behavior | minor |
| `fix` | Bug fixes | patch |
| `perf` | Performance improvements | patch |
| `refactor` | Code changes with no behavior change | none |
| `docs` | Documentation only | none |
| `test` | Tests only | none |
| `ci` | GitHub Actions and CI scripts | none |
| `build` | Dockerfile, compose, packaging | none |
| `chore` | Maintenance; `chore(deps)` for dev/CI-only dependency bumps | none |
| `deps` | Runtime dependency or base-image bumps (ship in images, e.g. security fixes) | patch |
| `revert` | Reverting an earlier commit | as reverted |

Mark a breaking change with `!` after the type or scope (`feat(db)!: ...`) and
explain the required operator action in a `BREAKING CHANGE:` footer of the PR
description. The `PR title` workflow (`scripts/check_pr_title.py`) enforces the
title format.

Pull requests are squash-merged, so the PR title becomes the commit on
`master` and drives the version bump. Recommended repository settings: allow
squash merging only, with the default commit message set to the pull request
title (and description). Keep the title accurate as the PR evolves.

### Agent-authored changes

Agents (for example Claude Code) follow the same rules: title PRs and commits
with the single type that best describes the user-visible effect, add a scope
for the area touched (`core`, `worker`, `web`, `db`, `docker`, `deps`, ...),
reference the issue in the body (`Closes #33`), never in the title, and use
`!` whenever any breaking condition below applies. Keep commit trailers such as
`Co-Authored-By:` in the body.

### Semantic versioning

The version lives in `core/_version.py` and follows [SemVer](https://semver.org/).
A change is **breaking** (major bump) if it includes any of:

- a database migration without a working downgrade;
- renaming or removing an environment or configuration variable;
- a change to a CLI command, option or exit-code contract;
- a change to the Sure `source`/`external_id` contract (#7), which would
  duplicate or orphan already-imported transactions;
- a change to compose defaults that requires operator action, such as running
  as a non-root `PUID`/`PGID` that needs volume ownership changes.

Other `feat` changes bump the minor version; `fix` and `perf` bump the patch
version. While the project is `0.x`, breaking changes bump the minor version
and everything else bumps the patch version; `1.0.0` marks a stable contract.

## Dependencies

Edit `requirements.txt` or `requirements-postgres.txt`, then regenerate the
hash-pinned locks and commit them together; the image and CI install only the
locks. To run the tests, install a lock with `--require-hashes` and then
`requirements-test.txt`. Keep `pyproject.toml` in step with the inputs.

Renovate only opens dependency PRs; nothing is automerged, and a maintainer
reviews and merges each one. Automerge needs an explicit opt-in from the
repository owner. The commands, and how Renovate PRs are triaged via the
Dependency Dashboard, are in [docs/dependencies.md](docs/dependencies.md).
