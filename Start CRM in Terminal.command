#!/bin/zsh
# Nudge CRM - start the server from Terminal instead of from "WhatsApp CRM.app".
# Use this when macOS refuses the app access to WhatsApp Desktop's data ("authorization denied") and shows no
# permission window: the server then runs under Terminal's permission instead of the app's.
# One time: System Settings > Privacy & Security > Full Disk Access > turn on Terminal, then run this file again.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1
mkdir -p data && touch data/.start-in-terminal   # the watchdog now restarts the server this way too
if [[ ! -f /tmp/wa-crm-silent-start ]]; then
  # restart, so a server that was started by the app (without access) is replaced
  pkill -f "[Pp]ython.* server.py" 2>/dev/null && sleep 1
fi
/bin/zsh "$DIR/open-crm.sh"
echo "Nudge CRM רץ. אפשר לסגור את החלון הזה."
