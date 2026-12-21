#!/bin/bash
set -e

# Nastaví 2x denně automatické generování a publikaci GTA 6 Shorts
# optimalizované pro americké publikum (časy jsou v Europe/Prague):
# - 19:00 CZ = 13:00 EST / 10:00 PST (polední špička východního pobřeží)
# - 00:30 CZ = 18:30 EST / 15:30 PST (večerní herní prime-time v USA)
#
# Cron spouští render o 15 minut dříve (18:45 a 00:15) a předá --schedule,
# aby YouTube stihl video zpracovat před přesným časem zveřejnění.

BOT_DIR="/root/gta6_shorts_bot"
PY_BIN="$BOT_DIR/venv/bin/python3"
LOG_FILE="$BOT_DIR/cron.log"

JOB_1="45 18 * * * $PY_BIN $BOT_DIR/auto_bot.py --mode auto --schedule 19:00 >> $LOG_FILE 2>&1"
JOB_2="15 0 * * * $PY_BIN $BOT_DIR/auto_bot.py --mode auto --schedule 00:30 >> $LOG_FILE 2>&1"

# Ranni souhrn na Discord a denni kontrola agentem (claude -p, uzke opravneni: ops/agent/)
JOB_3="30 8 * * * $PY_BIN $BOT_DIR/morning_summary.py >> $BOT_DIR/ops/agent/state/morning.log 2>&1"
JOB_4="0 10 * * * $BOT_DIR/ops/agent/run_daily.sh >> $BOT_DIR/ops/agent/state/cron_agent.log 2>&1"
# First comment as the channel under each new Short, once public (19:00 / 00:30 slots + catch-up runs).
JOB_5="5,35 0,1,19,20 * * * $PY_BIN $BOT_DIR/first_comment.py >> $BOT_DIR/comments.log 2>&1"

# Odstraní staré záznamy GTA bota a zapíše nové (ostatní roboti v crontabu zůstanou)
mkdir -p "$BOT_DIR/ops/agent/state"
(crontab -l 2>/dev/null | grep -v -e "gta6_shorts_bot/auto_bot.py" -e "morning_summary.py" -e "ops/agent/run_daily.sh" -e "first_comment.py" || true
 echo "$JOB_1"; echo "$JOB_2"; echo "$JOB_3"; echo "$JOB_4"; echo "$JOB_5") | crontab -

echo "✅ Cron nastaven: 2 Shorts denně, souhrn 08:30, denní kontrola 10:00:"
crontab -l | grep -e "auto_bot.py" -e "morning_summary" -e "run_daily" -e "first_comment"
