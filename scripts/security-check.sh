#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

# Keep source excerpts and raw scanner diagnostics out of CI output.
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
status=0
echo "Reviewing Python in core/, worker/ and web/."
if ! bandit --quiet --ignore-nosec --severity-level medium --confidence-level high \
  --format custom --msg-template '{relpath}:{line}: {test_id} ({severity}/{confidence})' \
  -r core worker web 2>"$scratch/bandit.log"; then
  echo "Python scan failed. Re-run locally for the full diagnostics."
  status=1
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
