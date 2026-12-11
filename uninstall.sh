#!/bin/bash
# WhatsApp CRM — uninstall. Stops the services and removes auto-start.
# Your CRM data (data/) is kept unless you pass --purge.  WhatsApp itself is never touched.
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
UIDN="$(id -u)"
for L in com.whatsapp-crm.autostart com.whatsapp-crm.bridge; do
  launchctl bootout "gui/$UIDN/$L" 2>/dev/null && echo "✓ stopped $L"
  rm -f "$HOME/Library/LaunchAgents/$L.plist"
done
pkill -f "[Pp]ython.* $DIR/server.py" 2>/dev/null; pkill -f "[Pp]ython.* server.py" 2>/dev/null
rm -f "$DIR/data/.start-in-terminal"
echo "✓ auto-start removed"
if [[ "${1:-}" == "--purge" ]]; then
  read -r -p "למחוק לצמיתות את נתוני ה-CRM (זיכרון, לקוחות, משימות, דוחות, חיבור המכשיר המקושר) בתיקייה $DIR/data? [y/N] " r
  if [[ "$r" =~ ^[Yy]$ ]]; then rm -rf "${DIR:?}/data" && echo "✓ CRM data deleted (WhatsApp itself was not touched)"; fi
fi
echo "Done. To remove the linked device from WhatsApp too: phone › Settings › Linked devices."
