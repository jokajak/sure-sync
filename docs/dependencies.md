# Dependencies and updates

## Python locks

`requirements.txt` and `requirements-postgres.txt` are the human-edited inputs
(direct dependencies and any version bounds). The Docker image and CI install
the generated, hash-pinned locks instead:

| Lock | Inputs | Used by |
| --- | --- | --- |
| `requirements.lock` | `requirements.txt` | default image, ingestion tests |
| `requirements-postgres.lock` | `requirements.txt`, `requirements-postgres.txt` | `INSTALL_POSTGRES=true` image, database tests |

The locks are universal (resolved with environment markers for every platform)
for Python 3.12, so the same file works on amd64 and arm64 images and for local
development. Install one with:

```sh
python -m pip install --require-hashes --no-deps -r requirements.lock
python -m pip install -r requirements-test.txt   # pytest/httpx, for tests
```

Hash-checking applies to the whole pip invocation, so install unhashed tools
such as `requirements-test.txt` in a separate command.

`pyproject.toml` declares the same dependencies for package installs (`pip
install .`, the `sure-sync` CLI): mirror any change to the inputs there.
`tests/test_dependency_inputs.py` fails if they drift or if a lock header no
longer matches the commands below.

After changing an input, regenerate both locks with [uv](https://docs.astral.sh/uv/)
and commit them with the input change:

```sh
uv pip compile --generate-hashes --universal --python-version=3.12 \
  requirements.txt --output-file=requirements.lock
uv pip compile --generate-hashes --universal --python-version=3.12 \
  requirements.txt requirements-postgres.txt --output-file=requirements-postgres.lock
```

Keep the exact command that uv writes into each lock header: Renovate reruns
it to update the lock, and it needs the `--option=value` form. Add
`--upgrade-package NAME` to move a single dependency, or `--upgrade` to refresh
everything. When the base image's Python minor version changes, update
`--python-version` in both commands.

## Automated updates (Renovate)

[`renovate.json`](../renovate.json) configures the
[Renovate GitHub App](https://docs.renovatebot.com/) (installing the app is a
repository-owner action). On a weekly schedule (before 06:00 UTC on Monday) it
opens PRs for:

- the Python locks and their inputs (`pip-compile` manager) together with the
  matching `pyproject.toml` entries (`pep621` manager; same branch, one PR), plus a weekly lock
  file maintenance PR that refreshes transitive dependencies;
- pinned dev tools in `requirements-lint.txt`, `requirements-security.txt` and
  `requirements-test.txt`;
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
