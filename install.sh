#!/bin/bash
# WhatsApp CRM — installer for macOS.
# Usage:  ./install.sh            (asks before optional downloads)
#         ./install.sh --yes      (installs everything, including voice transcription)
#         ./install.sh --minimal  (no voice transcription, no linked-device packages)
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
YES=0; MINIMAL=0
for a in "$@"; do case "$a" in --yes) YES=1;; --minimal) MINIMAL=1;; esac; done
ask() { [[ $MINIMAL == 1 ]] && return 1; [[ $YES == 1 ]] && return 0; read -r -p "$1 [y/N] " r; [[ "$r" =~ ^[Yyכ] ]]; }
xe() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }  # XML-escape a path before it goes into a plist
say() { printf "\n\033[1;32m▸ %s\033[0m\n" "$1"; }
warn() { printf "\033[1;33m⚠ %s\033[0m\n" "$1"; }

[[ "$(uname)" == "Darwin" ]] || { echo "WhatsApp CRM works on macOS only."; exit 1; }
say "WhatsApp CRM — התקנה בתיקייה: $DIR"

# 1. Requirements
PY="$(command -v python3 || true)"
[[ -n "$PY" ]] || { warn "חסר python3. התקן עם: xcode-select --install ואז הרץ שוב."; exit 1; }
WA="$HOME/Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
HAS_WA=0
if [[ -d "$WA" ]]; then HAS_WA=1; echo "✓ נמצאה אפליקציית וואטסאפ למחשב"
else warn "לא נמצאה אפליקציית וואטסאפ למחשב. אפשר בלעדיה: ה-CRM יקרא את ההודעות מ'מכשיר מקושר' (סריקת QR) – התקן אותו בשלב 3."; fi
if command -v claude >/dev/null || [[ -x "$HOME/.local/bin/claude" ]]; then echo "✓ נמצא Claude Code (לסיכומים, טיוטות ודוחות)"
else warn "לא נמצא Claude Code CLI. בלעדיו ה-CRM עובד, אבל בלי סיכומים, טיוטות ודוחות AI. התקנה: https://claude.com/claude-code"; fi
NODE="$(command -v node || true)"; [[ -z "$NODE" && -x "$HOME/.local/node/bin/node" ]] && NODE="$HOME/.local/node/bin/node"
# No Node.js on this Mac: offer a private copy (official build, checksum verified, ~/.local/node, no sudo)
if [[ -z "$NODE" ]] && ask "לא נמצא Node.js. להתקין עותק פרטי בשביל 'מכשיר מקושר' (~30MB מ-nodejs.org לתיקייה ~/.local/node, בלי sudo)?"; then
  if bash "$DIR/get-node.sh"; then NODE="$HOME/.local/node/bin/node"; else warn "התקנת Node נכשלה — אפשר להתקין ידנית מ-https://nodejs.org ולהריץ שוב."; fi
fi
[[ -n "$NODE" ]] && export PATH="$(dirname "$NODE"):$PATH"   # npm runs through 'env node'
NPM="$(dirname "${NODE:-/x}")/npm"
# reading through the linked device keeps a local copy of messages with Node's built-in SQLite (Node 22.13+)
NODE_SQLITE=0; [[ -n "$NODE" ]] && "$NODE" --no-warnings -e "require('node:sqlite')" 2>/dev/null && NODE_SQLITE=1

mkdir -p "$DIR/data/memory" "$DIR/data/linked"; chmod 700 "$DIR/data" "$DIR/data/linked"

# 2. Optional: voice-message transcription (local, the audio never leaves the Mac)
if ! command -v whisper-cli >/dev/null && ask "להתקין תמלול הודעות קוליות מקומי (whisper-cpp מ-Homebrew + מודל ~1.6GB)?"; then
  if command -v brew >/dev/null; then HOMEBREW_NO_AUTO_UPDATE=1 brew install whisper-cpp; else warn "צריך Homebrew (https://brew.sh) כדי להתקין whisper-cpp — דילגתי."; fi
fi
if command -v whisper-cli >/dev/null && [[ ! -f "$DIR/models/ggml-large-v3-turbo.bin" ]] && ask "להוריד את מודל התמלול (ggml-large-v3-turbo, ~1.6GB, מ-huggingface.co/ggerganov/whisper.cpp)?"; then
  mkdir -p "$DIR/models"
  curl -fL --retry 3 -o "$DIR/models/ggml-large-v3-turbo.bin.part" "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin"
  mv "$DIR/models/ggml-large-v3-turbo.bin.part" "$DIR/models/ggml-large-v3-turbo.bin"
fi

# 3. Optional: linked device (QR) — unofficial WhatsApp Web protocol via Baileys
BRIDGE=0
if [[ -n "$NODE" ]] && ask "להתקין 'מכשיר מקושר' (קריאה ושליחה אוטומטית מלאה + זמן אמת, ~40MB מ-npm; חיבור לא רשמי — יש סיכון לחסימת מספר)?"; then
  (cd "$DIR/bridge" && "$NPM" install --omit=dev --no-audit --no-fund) && BRIDGE=1
  [[ $NODE_SQLITE == 1 ]] || warn "גרסת Node ישנה ($("$NODE" --version)): המכשיר המקושר ישלח, אבל לא ישמור הודעות לקריאה. לקריאה דרכו צריך Node 22.13 ומעלה."
elif [[ -z "$NODE" ]]; then warn "Node.js לא נמצא — 'מכשיר מקושר' לא יותקן (אפשר להתקין Node 22.13+ ולהריץ שוב)."; fi
if [[ $HAS_WA == 0 && $BRIDGE == 0 && ! -d "$DIR/bridge/node_modules" ]]; then
  warn "אין אפליקציית וואטסאפ למחשב ואין מכשיר מקושר: ל-CRM אין מאיפה לקרוא הודעות. התקן Node.js 22.13+ והרץ שוב, או התקן את WhatsApp Desktop."
fi

# 4. Launcher app (double-click to open the CRM)
say "בונה את אפליקציית ההפעלה"
osacompile -o "$DIR/WhatsApp CRM.app" "$DIR/launcher.applescript"
# Optional: sign the launcher with your own Apple certificate, so macOS keeps one stable identity for its permissions.
#   CRM_SIGN_ID="Developer ID Application: Your Name (TEAMID)" ./install.sh
if [[ -n "${CRM_SIGN_ID:-}" ]]; then
  plutil -replace CFBundleIdentifier -string "io.jonathanai.nudge-crm" "$DIR/WhatsApp CRM.app/Contents/Info.plist" \
    && codesign --force --deep --options runtime --sign "$CRM_SIGN_ID" "$DIR/WhatsApp CRM.app" \
    && echo "✓ האפליקציה נחתמה עם: $CRM_SIGN_ID" || warn "החתימה נכשלה — ממשיך עם האפליקציה הלא חתומה."
fi
chmod +x "$DIR/watchdog.sh" "$DIR/open-crm.sh" "$DIR/Stop CRM.command" "$DIR/Start CRM in Terminal.command" "$DIR/get-node.sh" "$DIR/uninstall.sh" "$DIR/tunnel.sh" 2>/dev/null || true

# 5. Always on: watchdog every minute (+ start at login), and the linked-device service
say "מגדיר הפעלה אוטומטית עם המחשב"
LA="$HOME/Library/LaunchAgents"; mkdir -p "$LA"; UIDN="$(id -u)"
DIRX="$(xe "$DIR")"; NODEX="$(xe "${NODE:-}")"
cat > "$LA/com.whatsapp-crm.autostart.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.whatsapp-crm.autostart</string>
  <key>ProgramArguments</key><array><string>/bin/zsh</string><string>$DIRX/watchdog.sh</string></array>
  <key>RunAtLoad</key><true/><key>StartInterval</key><integer>60</integer>
</dict></plist>
EOF
launchctl bootout "gui/$UIDN/com.whatsapp-crm.autostart" 2>/dev/null || true
launchctl bootstrap "gui/$UIDN" "$LA/com.whatsapp-crm.autostart.plist"
if [[ $BRIDGE == 1 ]]; then
cat > "$LA/com.whatsapp-crm.bridge.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.whatsapp-crm.bridge</string>
  <key>ProgramArguments</key><array><string>$NODEX</string><string>$DIRX/bridge/index.mjs</string></array>
  <key>WorkingDirectory</key><string>$DIRX/bridge</string>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DIRX/data/linked/bridge.log</string><key>StandardErrorPath</key><string>$DIRX/data/linked/bridge.log</string>
</dict></plist>
EOF
launchctl bootout "gui/$UIDN/com.whatsapp-crm.bridge" 2>/dev/null || true
launchctl bootstrap "gui/$UIDN" "$LA/com.whatsapp-crm.bridge.plist"
fi

# 6. Start
say "מפעיל"
open "$DIR/WhatsApp CRM.app"
cat <<'MSG'

✅ הותקן. ה-CRM נפתח בדפדפן.

מעכשיו פותחים אותו תמיד דרך WhatsApp CRM.app (אפשר לגרור ל-Dock). פתיחה ישירה של הכתובת מציגה דף נעול – זה מכוון.

חשוב בפעם הראשונה:
  • עם אפליקציית וואטסאפ למחשב: macOS ישאל אם לאפשר ל-"WhatsApp CRM" גישה לנתונים של אפליקציות אחרות — לחץ Allow.
  • אם "רענן" נכשל עם authorization denied ואין חלון הרשאה (קורה ב-macOS חדש): חבר 'מכשיר מקושר' בעמוד "חיבורים",
    או הפעל דרך "Start CRM in Terminal.command" אחרי שנתת ל-Terminal הרשאת Full Disk Access.
  • בלי אפליקציית המחשב: עמוד "חיבורים" › סרוק QR, וההודעות ייטענו מהטלפון למכשיר המקושר תוך כמה דקות.
  • בדף הבית תראה רשימת צעדים קצרה להתחלה. להפעלת סיכומים בחר את השיחות ואשר עיבוד ברקע בעמוד חיבורים › פרטיות ו-AI.
  • 'מכשיר מקושר' (אם התקנת): עמוד "חיבורים" › סרוק QR או קבל קוד לפי מספר טלפון.

עולה אוטומטית עם המחשב ומרענן כל 10 דקות. להסרה: ./uninstall.sh
MSG
