# Dependencies and updates

## Python locks
Declare all Python dependencies in `pyproject.toml`: the base runtime in
`[project].dependencies`, the PostgreSQL driver in the `postgres` extra,
and tooling in the `test`, `lint`, `security`, and `audit` groups.
`dev` includes all four tool groups. The Dockerfile installs none of them.

| Generated lock | Selection | Used by |
| --- | --- | --- |
| `requirements.lock` | Base runtime | Default image, ingestion tests |
| `requirements-postgres.lock` | Base runtime plus `postgres` | PostgreSQL image and database tests |

Both locks target Python 3.12 on amd64 and arm64. To reproduce the test
environment in a clean virtualenv with pip 25.1 or newer:

```sh
python -m pip install --require-hashes --no-deps -r requirements.lock
python -m pip list --format=freeze > runtime-constraints.txt
python -m pip install --group test -c runtime-constraints.txt
rm runtime-constraints.txt
python -m pip check
python -m pytest -ra
```

Use `requirements-postgres.lock` for PostgreSQL. Constraints keep test
tooling from changing the installed runtime versions. For a package
install, use `pip install .` or `pip install '.[postgres]'`. For tooling
without the app, use `python -m pip install --group dev`.

After editing runtime dependencies, regenerate and commit both locks with
[uv](https://docs.astral.sh/uv/pip/compile/):

```sh
uv pip compile --generate-hashes --universal --python-version=3.12 pyproject.toml --output-file=requirements.lock
uv pip compile --generate-hashes --universal --python-version=3.12 pyproject.toml --extra=postgres --output-file=requirements-postgres.lock
```

Keep the generated command in each lock header for Renovate, including the
`--option=value` form. Add `--upgrade-package NAME` to move one dependency
or `--upgrade` to refresh all versions. Change `--python-version` in both
commands when the base image changes Python minor versions.

## Automated updates (Renovate)

[`renovate.json`](../renovate.json) configures the
[Renovate GitHub App](https://docs.renovatebot.com/) (installing the app is a
repository-owner action). On a weekly schedule (before 06:00 UTC on Monday) it
opens PRs for:

- dependencies in `pyproject.toml` and their generated locks via the
  `pip-compile` manager, plus weekly maintenance of locked transitive packages;
- pinned test, lint, and audit tools declared in the same file;
- the Dockerfile base image and Compose/workflow service images, pinned by
  digest;
- GitHub Actions, pinned by commit SHA with a version comment.

Minor and patch updates are grouped per ecosystem; majors get separate PRs.
Every PR is labelled `dependencies`. PR titles follow the commit conventions in
`CONTRIBUTING.md`: `deps(python):`/`deps(docker):` for runtime dependencies and
the base image (they ship in the images), `chore(deps):` for dev tools, CI
images and actions.

Renovate **only opens PRs**: `automerge` is `false` for every update, and a
maintainer reviews and merges each one. Passing CI is not merge approval.
Enabling automerge for any update type requires an explicit opt-in from the
repository owner in a separate, reviewed change to `renovate.json`. Even then,
`ofxparse`, `sqlmodel`, `sqlalchemy`, `alembic`, `psycopg*` (parsing and
database behaviour) and Python base-image minor/major bumps should stay manual.
They already get their own PRs instead of joining a group.

**Release cooldown.** `minimumReleaseAge` is `3 days`. It covers every version
Renovate itself proposes from a datasource that publishes release timestamps
(PyPI direct dependencies, GitHub Actions, GitHub releases): Renovate does not
propose such a version until it has been published for three days, so a release
that is yanked or found to be compromised shortly after publication never
reaches a PR. `internalChecksFilter: strict` keeps such updates out of branches
entirely (they wait on the Dependency Dashboard).

What the cooldown does not cover:

- **No release timestamp** (Docker tags and digests, some CDN packages):
  `minimumReleaseAgeBehaviour: timestamp-optional` lets the update through
  without the cooldown instead of blocking it forever, so base-image security
  refreshes are not held back.
- **Transitive versions chosen during any lock regeneration.** When Renovate
  bumps a direct dependency it re-runs `uv pip compile` for the locks, and the
  resolver may pick a newer transitive dependency of that package; Renovate
  does not age-check what the resolver picks.
- **Weekly lock file maintenance.** Renovate does not apply `minimumReleaseAge`
  to the `lockFileMaintenance` PR, which re-resolves every transitive
  dependency to its latest version. It stays enabled as a documented
  exception: it is the only route by which transitive security fixes reach the
  hash-pinned locks, and it still arrives only as a PR for review.

For the last two, check the lock diff in the PR: if any changed package was
published in the last three days, close the PR (Renovate retries next run) or
wait before merging. Every update, covered or not, arrives only as a PR.

The Dependency Dashboard issue lists pending, rate-limited and failed updates.
Triage it weekly:

- review grouped and major PRs, read the release notes for parsing or
  database packages, and run the tests locally if CI does not cover the change;
- for a Python base-image minor bump, regenerate both locks with the new
  `--python-version` in the same PR;
- close a PR you do not want with a comment saying why; Renovate will not
  reopen it for that version.

Keep GitHub's Dependabot **security alerts** enabled alongside Renovate. They
cover advisories between weekly runs. Dependabot version updates are not
configured, to avoid duplicate PRs. See also
[dependency-audit.md](dependency-audit.md).
