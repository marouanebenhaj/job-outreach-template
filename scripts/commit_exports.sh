#!/usr/bin/env bash
# Used by .github/workflows/daily.yml: commit exports/ (drafts, sent .eml copies, CSVs) to main, if anything changed.
# Secret scan on the staged files first; rebase on main in case the user pushed meanwhile.
set -euo pipefail
msg="${1:-pipeline: exports}"
git add -A exports
if git diff --cached --quiet; then
  echo "exports: nothing to commit"
  exit 0
fi
python scripts/check_secrets.py
git commit -q -m "$msg"
for attempt in 1 2 3; do
  if git pull -q --rebase origin main && git push -q origin HEAD:main; then
    echo "exports committed: $msg"
    exit 0
  fi
  echo "push attempt $attempt failed, retrying" >&2
  sleep $((attempt * 5))
done
echo "could not push exports after 3 attempts" >&2
exit 1
