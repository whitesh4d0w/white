#!/usr/bin/env python3
"""
PreToolUse hook of the daily ops agent (defence in depth on top of the permission rules in settings.json).
Exit 2 = block the tool call; the stderr text is shown to the agent.

Blocks:
  - anything that mentions a secret file or the webhook (.env, token*.json, client_secret*, DISCORD_WEBHOOK)
  - Bash other than ops/agent/tools.sh (single command, no chaining / redirection / substitution)
  - Edit/Write outside the auto-fixes worktree and tuning.json
  - Read/Grep/Glob outside the bot directory and the worktree
"""
import json
import re
import sys

BOT = "/root/gta6_shorts_bot"
FIX = "/root/gta6_auto_fixes"
SECRET = re.compile(r"(^|[/\s'\"=])\.env\b|token[^/\s]*\.json|client_secret|DISCORD_WEBHOOK|credentials\.json|\.claude/",
                    re.I)
TOOLS = re.compile(r"^\s*(?:/root/gta6_shorts_bot/)?ops/agent/tools\.sh(?:\s|$)")
SHELL_META = re.compile(r"[;&|`<>]|\$\(")


def block(msg: str) -> None:
    print(f"BLOKOVANO hookem: {msg}", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except Exception:
        block("neplatny vstup hooku")
    tool = data.get("tool_name", "")
    inp = data.get("tool_input") or {}
    blob = json.dumps(inp, ensure_ascii=False)

    if tool == "Bash":
        cmd = str(inp.get("command", ""))
        if not TOOLS.match(cmd):
            block("shell je povoleny jen jako ops/agent/tools.sh <prikaz>")
        # the text of 'notify' / commit messages may contain anything except shell syntax
        if SHELL_META.search(cmd):
            block("zadne retezeni, presmerovani ani $(...) - jeden prikaz tools.sh, text v uvozovkach bez ; & | < > `")
        if SECRET.search(cmd):
            block("prikaz zminuje tajny soubor nebo webhook")
        return

    if SECRET.search(blob):
        block("pristup k tajnym souborum (.env, tokeny, client_secret, webhook) je zakazany")

    path = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        if not (path.startswith(FIX + "/") or path == BOT + "/tuning.json"):
            block(f"zapis jen do {FIX}/ (vetev auto-fixes) nebo {BOT}/tuning.json")
        if path.startswith(FIX + "/") and re.search(r"/(downloads|music|assets|venv|output|temp)/", path):
            block("data a symlinky v worktree nemen")
        return
    if tool in ("Read", "Grep", "Glob"):
        if path and not (path.startswith(BOT) or path.startswith(FIX)):
            block("cteni jen v adresari bota a worktree auto-fixes")
        return
    if tool in ("WebFetch", "WebSearch", "Agent", "Task"):
        block("web a subagenti nejsou povoleni")


if __name__ == "__main__":
    main()
