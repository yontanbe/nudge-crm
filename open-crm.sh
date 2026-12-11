#!/bin/zsh
# Called by "WhatsApp CRM.app" (and the watchdog). Starts the server if needed, then opens the CRM
# with a fresh one-time key (valid 2 minutes, usable once) that the server trades for a web session in an HttpOnly
# cookie. The key is not the API token or the bridge token (see crm_auth.py). Silent mode: no browser.
DIR="$(cd "$(dirname "$0")" && pwd)"
export PATH="$HOME/.local/bin:$HOME/.local/node/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$DIR" || exit 1
alive() { curl -s -o /dev/null --max-time 5 http://127.0.0.1:8765/; }
if ! alive && ! { sleep 3; alive; }; then
  # A CRM server that still holds the port but no longer answers (frozen) is stopped by its port, so a fresh one can start.
  OLD=$(/usr/sbin/lsof -nP -iTCP:8765 -sTCP:LISTEN -t 2>/dev/null)
  for P in ${(f)OLD}; do
    if ps -o command= -p "$P" | grep -q "server.py"; then
      echo "$(date '+%F %T') server on port 8765 was not answering - stopped it" >> crm.log
      kill "$P" 2>/dev/null; sleep 2; kill -9 "$P" 2>/dev/null
    fi
  done
  nohup python3 server.py >> crm.log 2>&1 &
  for i in {1..20}; do sleep 0.5; curl -s -o /dev/null --max-time 1 http://127.0.0.1:8765/ && break; done
fi
if [[ -f /tmp/wa-crm-silent-start ]]; then rm -f /tmp/wa-crm-silent-start; exit 0; fi
KEY="$(python3 "$DIR/crm_auth.py" mint)" || { echo "$(date '+%F %T') could not create a sign-in key" >> crm.log; exit 1; }
open "http://127.0.0.1:8765/?k=$KEY"
