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

## Dependencies

Edit `requirements.txt` or `requirements-postgres.txt`, then regenerate the
hash-pinned locks and commit them together; the image and CI install only the
locks. To run the tests, install a lock with `--require-hashes` and then
`requirements-test.txt`. The commands, and how Renovate update PRs are triaged
via the Dependency Dashboard, are in
[docs/dependencies.md](docs/dependencies.md).
