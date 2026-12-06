#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

# Keep source excerpts and raw scanner diagnostics out of CI output.
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
status=0
# Scan every tracked Python file outside tests/, so new packages are covered.
# Enumerate into a file with a checked command: a process substitution would
# hide a failed or partial listing and let the gate pass on a subset.
if ! git ls-files -z -- '*.py' ':!:tests/**' >"$scratch/python-files"; then
  echo "Python scan errored (tool failure): could not list tracked Python files."
  exit 1
fi
python_files=()
while IFS= read -r -d '' file; do
  python_files+=("$file")
done <"$scratch/python-files"
if (( ${#python_files[@]} == 0 )); then
  echo "No Python files to review."
else
  echo "Reviewing ${#python_files[@]} tracked Python file(s) outside tests/."
  bandit_status=0
  bandit --quiet --ignore-nosec --severity-level medium --confidence-level high \
    --format json --output "$scratch/bandit.json" \
    -- "${python_files[@]}" >"$scratch/bandit.out" 2>"$scratch/bandit.log" \
    || bandit_status=$?
  echo "Bandit exit status: $bandit_status"
  # Bandit exits 0 even when it cannot parse a file, and 1 for findings, so
  # classify the run from the JSON report. Print only rule IDs and locations.
  python_status=0
  python - "$scratch/bandit.json" "$bandit_status" <<'PY' || python_status=$?
import json
import re
import sys
from pathlib import Path

exit_code = int(sys.argv[2])
try:
    report = json.loads(Path(sys.argv[1]).read_text())
    errors = report["errors"]
    results = report["results"]
except (OSError, ValueError, KeyError, TypeError):
    report = None
safe_path = re.compile(r"[A-Za-z0-9_./-]+")
if report is None or errors or exit_code not in (0, 1):
    print("Python scan errored (tool failure). Re-run locally for the full diagnostics.")
    for error in errors if report is not None else []:
        name = str(error.get("filename", "")).removeprefix("./")
        if safe_path.fullmatch(name):
            print(f"  {name}: could not be scanned")
    sys.exit(2)
if results or exit_code == 1:
    print("Python scan found issues. Re-run locally for the full diagnostics.")
    for result in results:
        name = str(result.get("filename", "")).removeprefix("./")
        line = result.get("line_number")
        rule = str(result.get("test_id", ""))
        severity = str(result.get("issue_severity", ""))
        confidence = str(result.get("issue_confidence", ""))
        if (safe_path.fullmatch(name) and isinstance(line, int)
                and re.fullmatch(r"B[0-9]{3}", rule)
                and re.fullmatch(r"[A-Z]+", severity)
                and re.fullmatch(r"[A-Z]+", confidence)):
            print(f"  {name}:{line}: {rule} ({severity}/{confidence})")
    sys.exit(1)
PY
  if (( python_status != 0 )); then
    status=1
  fi
fi

# On PRs, gate the workflows changed in the merge result, not legacy files
# outside the PR. Omit the base argument for a full local workflow audit.
if [[ $# -eq 0 ]]; then
  git ls-files -z -- '.github/workflows/*.yml' '.github/workflows/*.yaml' > "$scratch/workflows"
elif [[ $# -eq 1 ]]; then
  base=$(git rev-parse --verify --end-of-options "$1^{commit}")
  git diff --name-only --diff-filter=ACMRT -z "$base" HEAD \
    -- '.github/workflows/*.yml' '.github/workflows/*.yaml' > "$scratch/workflows"
else
  echo "Usage: bash scripts/security-check.sh [base-commit]" >&2
  exit 2
fi

workflows=()
while IFS= read -r -d '' workflow; do
  workflows+=("$workflow")
done < "$scratch/workflows"
if (( ${#workflows[@]} == 0 )); then
  echo "No GitHub Actions workflow files to review."
  exit "$status"
fi

echo "Reviewing ${#workflows[@]} GitHub Actions workflow file(s)."
if ! zizmor --quiet --offline --no-config --no-ignores --strict-collection \
  --min-severity medium --min-confidence medium --format json-v1 \
  -- "${workflows[@]}" >"$scratch/zizmor.json" 2>"$scratch/zizmor.log"; then
  echo "Workflow scan failed. Re-run locally for the full diagnostics."
  # Print only known-format rule IDs; not snippets, secret values, or reports.
  python - "$scratch/zizmor.json" <<'PY'
import json
import re
import sys
from pathlib import Path

try:
    findings = json.loads(Path(sys.argv[1]).read_text())
except json.JSONDecodeError:
    findings = []
for rule in sorted({entry["ident"] for entry in findings}):
    if re.fullmatch(r"[a-z][a-z0-9-]+", rule):
        print(f"  {rule}")
PY
  status=1
fi
exit "$status"
