# Repository hygiene

This repository is public. Keep real bank exports, logs, databases, archives,
and deployment credentials outside the checkout. Only deliberately invented data
belongs in `tests/fixtures/`. Never sanitize a real statement into a fixture.
Ignore rules are a convenience, not a security boundary. Before committing,
review `git diff --cached --name-only`; check fixtures and filenames as well as
contents. The secret scanner is not a financial data classifier.

Install [Gitleaks 8.28.0](https://github.com/gitleaks/gitleaks/releases/tag/v8.28.0)
locally. Before committing, scan the staged diff:

```sh
gitleaks git --staged --redact=100 --ignore-gitleaks-allow --gitleaks-ignore-path /dev/null .
```

Before pushing a PR branch, use its actual base and scan the full commit range:

```sh
gitleaks git --redact=100 --ignore-gitleaks-allow --gitleaks-ignore-path /dev/null --log-opts='origin/master..HEAD' .
```

The PR job checks the commit history from the PR base to head, uses the base
branch's scanner rules, and does not publish reports or match details. If a
false positive requires a rule exception, use a separately reviewed, narrowly
scoped configuration change, not an inline suppression or a directory-wide
allowlist. GitHub's native secret protection/push protection can be checked
separately in repository settings; the CI check does not enable either.

If a real secret was committed, **revoke or rotate it first**. Remove it from the
active tree, assess use of the old credential, and coordinate any history
cleanup with repository maintainers. Do not post values or scanner outputs in
issues or PRs. Contact the maintainer privately if an actual statement appears
in a commit; deleting it in a later commit does not remove earlier copies.
