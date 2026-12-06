# Static security checks

Use Python 3.12 in a virtual environment outside the repo and install
the `security` dependency group in `pyproject.toml`. Run `bash scripts/security-check.sh` for
the entire repository, or pass a base commit to scope the workflow audit
to changes since that commit. The scanners analyze source without importing
the application, contacting Sure, or requiring deployment credentials.

- Bandit checks every git-tracked `*.py` file outside `tests/` on every
  PR, so new top-level packages are covered without editing the script.
  It gates medium-or-higher severity, high-confidence findings. The
  initial tree has no findings at that threshold. The script prints
  Bandit's exit status and reports either "Python scan found issues"
  (findings, listed as rule IDs and locations) or "Python scan errored
  (tool failure)" (Bandit failed or could not parse a file, which it
  otherwise reports with exit status 0). Both fail the check.
- zizmor checks new or changed workflows as they would merge, offline,
  on medium-or-higher severity and confidence. This includes checks for
  action pins, permissions, and privileged execution of PR code. The
  full local audit also includes the legacy Docker publish workflow,
  which has existing action pins to update separately.

The PR job publishes only rule IDs and source locations, not raw results,
and does not upload any reports. To diagnose a check, run the appropriate
scanner locally:

```sh
git ls-files -z -- '*.py' ':!:tests/**' | xargs -0 \
  bandit --severity-level medium --confidence-level high --ignore-nosec --
zizmor --offline --no-config --no-ignores --strict-collection \
  --min-severity medium --min-confidence medium .github/workflows/
```

Fix a valid finding before merging. Raise suspected vulnerabilities through a
private maintainer channel without posting financial data, credentials, or
raw scan output. If a false positive requires an exception, propose a reviewable
suppression for the specific rule and location with a rationale and expiry date.
This check does not accept inline or blanket ignores. Use only synthetic data
in fixtures. Dependency, image and secret scans are separate checks.
