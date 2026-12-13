#!/bin/zsh
# Runs the CRM server + Cloudflare tunnel.  Usage: ./tunnel.sh you@example.com crm.example.com
# Requires the one-time setup in CLOUDFLARE.md (tunnel "wa-crm" + a Cloudflare Access policy for your email).
# Only the CRM (port 8765) goes through the tunnel - never the linked-device bridge (8766) or its token.
set -e
[[ -z "$1" || -z "$2" ]] && { echo "Usage: ./tunnel.sh you@example.com crm.your-domain.com"; exit 1; }
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
: "${CRM_ACCESS_TEAM:?Set CRM_ACCESS_TEAM to your Cloudflare Access team name}"
: "${CRM_ACCESS_AUD:?Set CRM_ACCESS_AUD to the application audience tag}"
if ! python3 -c 'from jwt import PyJWKClient; from cryptography.hazmat.primitives.asymmetric import rsa' 2>/dev/null; then
  echo "Install PyJWT[crypto] in the active Python environment as described in CLOUDFLARE.md." >&2
  exit 1
fi
pkill -f "[Pp]ython.* $DIR/server.py" 2>/dev/null || true
CRM_ALLOWED_EMAIL="$1" CRM_TUNNEL_HOST="$2" nohup python3 "$DIR/server.py" >> crm.log 2>&1 &
trap 'pkill -f "[Pp]ython.* $DIR/server.py"' EXIT
# wait until the server really answers (a slow start or a crash must not leave a link that leads nowhere)
for i in {1..30}; do curl -s -o /dev/null --max-time 2 http://127.0.0.1:8765/ && break; sleep 1; done
curl -s -o /dev/null --max-time 2 http://127.0.0.1:8765/ || { echo "The CRM server did not start - see crm.log" >&2; exit 1; }
KEY="$(python3 "$DIR/crm_auth.py" mint --ttl 900)"
echo "Sign in once: https://$2/?k=$KEY"
echo "  (one-time link, valid 15 minutes - then bookmark https://$2/ ; run ./tunnel.sh again for a new link)"
cloudflared tunnel run wa-crm
