#!/bin/zsh
# Runs every minute (LaunchAgent). If the CRM server is down, restart it silently via the launcher app.
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/crm.log"
if [[ -f "$LOG" && $(stat -f%z "$LOG") -gt 5000000 ]]; then tail -n 2000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; fi
if ! /usr/bin/curl -s -o /dev/null --max-time 3 http://127.0.0.1:8765/; then
  touch /tmp/wa-crm-silent-start
  /usr/bin/open -g "$DIR/WhatsApp CRM.app"
  echo "$(date '+%F %T') server was down - restarted" >> "$LOG"
fi
