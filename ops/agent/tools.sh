#!/bin/bash
# ops/agent/tools.sh - the ONLY shell entry point of the daily ops agent (claude -p, cron 10:00).
# Every action the agent may take is a subcommand here; anything else is denied by its permissions.
# Secrets (.env, tokens, webhook) are never printed: log output goes through a redaction filter.
set -u
BOT=/root/gta6_shorts_bot
FIX=/root/gta6_auto_fixes
PY=$BOT/venv/bin/python3
STATE=$BOT/ops/agent/state
mkdir -p "$STATE"
cd "$BOT" || exit 1
# A real auto_bot process (python ... auto_bot.py). A bare 'auto_bot.py' also matched the ops agent itself,
# whose prompt on the command line mentions the file.
BOT_PROC='^[^ ]*python[0-9.]*( -[A-Za-z]+)* [^ ]*auto_bot\.py'

redact() {
  sed -E -e 's#https://(ptb\.|canary\.)?discord(app)?\.com/api/webhooks/[^[:space:]]+#[skryto]#g' \
         -e 's#AIza[0-9A-Za-z_-]{20,}#[skryto]#g' \
         -e 's#(api[_-]?key|token|secret|password|authorization)([=: ]+)[^[:space:]]+#\1\2[skryto]#Ig'
}

once_per() {  # once_per <name> <seconds>: fail when the action ran within the period
  local f="$STATE/last_$1" now; now=$(date +%s)
  if [ -f "$f" ] && [ $(( now - $(cat "$f") )) -lt "$2" ]; then
    echo "ODMITNUTO: '$1' uz bezel pred $(( (now - $(cat "$f")) / 3600 )) h (limit $(( $2 / 3600 )) h)."; return 1
  fi
  echo "$now" > "$f"
}

cmd=${1:-help}; shift || true
case "$cmd" in
  status)
    echo "== cas: $(date '+%F %T %Z')"
    echo "== cron sluzba: $(systemctl is-active cron)"
    echo "== crontab (GTA radky):"; crontab -l 2>/dev/null | grep -E 'gta6|morning_summary|ops/agent' | redact
    echo "== bezici auto_bot: $(pgrep -fc "$BOT_PROC" || true)"
    echo "== disk: $(df -h "$BOT" | tail -1 | awk '{print $4" volno ("$5" pouzito)"}')"
    echo "== output/: $(ls "$BOT"/output/*.mp4 2>/dev/null | wc -l) videi, temp/: $(du -sh "$BOT/temp" 2>/dev/null | cut -f1)"
    echo "== Gemini rozpocet:"; $PY gemini_client.py 2>&1 | redact | tail -n 6
    echo "== fronta videi:"; $PY video_queue.py list 2>&1 | redact
    echo "== posledni behy:"; grep -a '^Start: ' "$BOT/cron.log" | tail -6
    echo "== git: $(git -C "$BOT" rev-parse --abbrev-ref HEAD) | zmeny: $(git -C "$BOT" status --porcelain | grep -v history.json | wc -l)"
    if [ -d "$FIX" ]; then
      echo "== auto-fixes: $(git -C "$FIX" rev-list --count gta6-bot..auto-fixes) commitu navic oproti gta6-bot, necommitnute: $(git -C "$FIX" status --porcelain | wc -l)"
    fi
    echo "== klipy: $($PY -c "import json;i=json.load(open('downloads/broll/clip_index.json'));print(len(i),'v indexu,',sum(v.get('category')=='skip' for v in i.values()),'skip,',sum('has_subtitles' not in v for v in i.values()),'bez kontroly titulku')")"
    ;;
  logs)  # logs [hours]  - cron.log of the cycles started in the last N hours (default 24)
    H=${1:-24}; [[ "$H" =~ ^[0-9]+$ ]] || H=24
    SINCE=$(date -d "-$H hours" '+%Y-%m-%d %H:%M:%S')
    awk -v since="$SINCE" '/^Start: /{show = (substr($0, 8, 19) >= since)} show' "$BOT/cron.log" \
      | grep -av 'Generuji dabing\|Nahrano: [0-9]' | redact | tail -n 400
    ;;
  qa)  # qa [hours]
    H=${1:-24}; [[ "$H" =~ ^[0-9]+$ ]] || H=24
    $PY -c "
import json, qa_gate, datetime
for r in qa_gate.read_log($H):
    r['time'] = datetime.datetime.fromtimestamp(r['time']).strftime('%m-%d %H:%M')
    print(json.dumps(r, ensure_ascii=False))" | redact
    ;;
  summary)    $PY morning_summary.py --print 2>&1 | redact ;;
  analytics)  $PY analytics_engine.py 2>&1 | redact | tail -n 60 ;;
  reach)      $PY reach_check.py 2>&1 | grep -v -i warning | redact ;;
  trends)     $PY -c "
import json; d=json.load(open('trends.json'))
for t in d.get('topics', []): print('-', t.get('category'), t.get('angle'), t.get('topic'))" 2>&1 | redact ;;
  restart)
    if pgrep -f "$BOT_PROC" >/dev/null; then echo "auto_bot prave bezi - restart neprovadim."; exit 1; fi
    systemctl restart cron && echo "cron restartovan: $(systemctl is-active cron)"
    [ -f "$BOT/temp/auto_bot.lock" ] && rm -f "$BOT/temp/auto_bot.lock" && echo "stary lockfile odstranen"
    ;;
  retag)      timeout 1800 $PY -u clip_index.py 2>&1 | redact | tail -n 15 ;;
  retag-all)  once_per retag_all $((7*86400)) || exit 1
              timeout 3600 $PY -u clip_index.py --all 2>&1 | redact | tail -n 15 ;;
  cleanup)
    find "$BOT/temp" -maxdepth 1 -type f -mtime +2 -print -delete 2>/dev/null | wc -l | sed 's/^/temp: smazano souboru: /'
    find "$BOT/output" -maxdepth 1 -type f -name '*.mp4' -mtime +3 -print -delete 2>/dev/null | wc -l | sed 's/^/output: smazano videi: /'
    find "$BOT" -name __pycache__ -type d -not -path '*/venv/*' -prune -exec rm -rf {} + 2>/dev/null
    if [ "$(stat -c %s "$BOT/cron.log")" -gt 20000000 ]; then
      tail -c 5000000 "$BOT/cron.log" > "$BOT/cron.log.tmp" && mv "$BOT/cron.log.tmp" "$BOT/cron.log" && echo "cron.log zkracen na 5 MB"
    fi
    ;;
  tuning-check)
    $PY -c "
import json; json.load(open('tuning.json'))
from trend_engine import load_tuning, topic_pool
t = load_tuning(); print('OK, platne:', json.dumps(t, ensure_ascii=False)); print('temat v zasobe:', len(topic_pool()))" || exit 1
    git -C "$BOT" diff --stat -- tuning.json
    ;;
  tuning-commit)  # tuning-commit "message"
    [ -n "${1:-}" ] || { echo "chybi zprava"; exit 1; }
    $0 tuning-check >/dev/null || { echo "tuning.json neplatny - necommituji"; exit 1; }
    git -C "$BOT" add tuning.json && git -C "$BOT" commit -m "tuning: $1" -- tuning.json | tail -2
    ;;
  autofix-sync)
    [ -d "$FIX" ] || { echo "worktree $FIX neexistuje"; exit 1; }
    if [ -n "$(git -C "$FIX" status --porcelain)" ]; then echo "auto-fixes ma necommitnute zmeny - sync preskocen"; exit 0; fi
    if [ "$(git -C "$FIX" rev-list --count gta6-bot..auto-fixes)" = "0" ]; then
      git -C "$FIX" merge --ff-only -q gta6-bot && echo "auto-fixes = gta6-bot ($(git -C "$FIX" rev-parse --short HEAD))"
    else
      echo "auto-fixes ma $(git -C "$FIX" rev-list --count gta6-bot..auto-fixes) neschvalenych commitu - pracuj nad nimi, nic nerebasuji."
    fi
    ;;
  autofix-diff)   git -C "$FIX" status --short; git -C "$FIX" diff gta6-bot -- . | head -n 400 ;;
  autofix-check)
    rc=0
    for f in $(git -C "$FIX" diff --name-only gta6-bot -- '*.py'; git -C "$FIX" diff --name-only -- '*.py') ; do
      [ -f "$FIX/$f" ] || continue
      $PY -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$FIX/$f" && echo "ast OK: $f" || { echo "SYNTAX CHYBA: $f"; rc=1; }
    done
    if ! file "$FIX/auto_bot.py" | grep -q CRLF; then echo "CHYBA: auto_bot.py ztratil CRLF konce radku"; rc=1; fi
    exit $rc
    ;;
  autofix-commit)  # autofix-commit "message"
    [ -n "${1:-}" ] || { echo "chybi zprava"; exit 1; }
    [ "$(git -C "$FIX" rev-parse --abbrev-ref HEAD)" = "auto-fixes" ] || { echo "worktree neni na auto-fixes"; exit 1; }
    $0 autofix-check || { echo "kontrola neprosla - necommituji"; exit 1; }
    git -C "$FIX" add -A -- . ':!*.env*' ':!token*.json' ':!client_secret*' && \
      git -C "$FIX" commit -q -m "auto-fix: $1" && git -C "$FIX" log --oneline -1
    ;;
  autofix-dryrun)  # autofix-dryrun [short|long] - full render of the auto-fixes code, never uploads, 1x/day
    L=${1:-short}; [[ "$L" =~ ^(short|long)$ ]] || L=short
    if pgrep -f "$BOT_PROC" >/dev/null; then echo "jiny auto_bot bezi - zkus pozdeji"; exit 1; fi
    once_per autofix_dryrun $((20*3600)) || exit 1
    for d in downloads music assets/sfx assets/cta; do
      [ -e "$FIX/$d" ] || { mkdir -p "$(dirname "$FIX/$d")"; ln -s "$BOT/$d" "$FIX/$d"; }
    done
    for f in .env token_analytics.json performance.json trends.json facts_cache.json; do
      [ -e "$BOT/$f" ] && [ ! -e "$FIX/$f" ] && ln -s "$BOT/$f" "$FIX/$f"
    done
    mkdir -p "$FIX/temp" "$FIX/output"
    cd "$FIX" && timeout 1500 $PY -u auto_bot.py --dry-run --length "$L" > "$STATE/autofix_dryrun.log" 2>&1
    echo "exit=$?"; grep -av 'Generuji dabing' "$STATE/autofix_dryrun.log" | redact | tail -n 45
    ;;
  notify)  # notify "text"  |  notify -  (stdin)
    if [ "${1:-}" = "-" ]; then $PY notifier.py -; else $PY notifier.py "$*"; fi
    ;;
  *)
    sed -n '2,4p' "$0"
    echo "prikazy: status | logs [h] | qa [h] | summary | analytics | reach | trends | restart | retag | retag-all |"
    echo "         cleanup | tuning-check | tuning-commit MSG | autofix-sync | autofix-diff | autofix-check |"
    echo "         autofix-commit MSG | autofix-dryrun [short|long] | notify TEXT|-"
    ;;
esac
