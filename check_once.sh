#!/usr/bin/env bash
set -euo pipefail

# Save successful batches even when a later Telegram message failed.
result=0
python watcher.py --once || result=$?
if [[ -n "$(git status --porcelain -- seen.json)" ]]; then
  git config user.name "internyet-bot"
  git config user.email "internyet-bot@users.noreply.github.com"
  git add seen.json
  git commit -m "chore: update seen internships"
  git pull --rebase origin main
  git push origin HEAD:main
fi
exit "$result"
