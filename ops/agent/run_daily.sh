#!/bin/bash
# Daily ops agent (cron 10:00). Headless claude -p with a narrow prompt and locked-down permissions:
#   ops/agent/settings.json  - allow list (tools.sh, reads in the bot dir, edits only in the auto-fixes worktree
#                              and tuning.json), dontAsk mode = everything else is denied without asking
#   ops/agent/guard.py       - PreToolUse hook, blocks secrets / shell chaining / writes outside the allowed paths
set -u
BOT=/root/gta6_shorts_bot
export PATH=/root/.local/bin:/usr/local/bin:/usr/bin:/bin
export HOME=/root
mkdir -p "$BOT/ops/agent/state"
# Long-lived login for unattended runs (`claude setup-token`, valid ~1 year): the token sits in a root-only file
# outside the repo and is never printed. Without it the normal sign-in is used (it expired on 2026-12-30).
TOKEN_FILE=/root/.config/claude-oauth-token
if [ -s "$TOKEN_FILE" ]; then
  CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE")"
  export CLAUDE_CODE_OAUTH_TOKEN
fi
LOG="$BOT/ops/agent/state/agent-$(date +%F).log"
cd "$BOT" || exit 1

timeout 45m claude -p "$(cat "$BOT/ops/agent/prompt.md")" \
  --model sonnet \
  --permission-mode dontAsk \
  --settings "$BOT/ops/agent/settings.json" \
  --setting-sources project \
  --strict-mcp-config \
  --add-dir /root/gta6_auto_fixes \
  --max-budget-usd 2 \
  --no-session-persistence \
  --output-format text > "$LOG" 2>&1
rc=$?
if [ $rc -ne 0 ]; then
  "$BOT/venv/bin/python3" "$BOT/notifier.py" "🛠️ Denni kontrola selhala (exit $rc, log ops/agent/state/$(basename "$LOG"))."
fi
find "$BOT/ops/agent/state" -name 'agent-*.log' -mtime +14 -delete
exit $rc
