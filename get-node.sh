#!/bin/bash
# Nudge CRM - installs a private copy of Node.js for the linked device, so you don't have to install Node yourself.
# Downloads the official build from nodejs.org, checks its SHA-256 against the published list, and unpacks it
# into ~/.local/node. No sudo, nothing system-wide. Remove with: rm -rf ~/.local/node
set -euo pipefail
DIST="${CRM_NODE_DIST:-https://nodejs.org/dist/latest-v22.x}"
DEST="${CRM_NODE_DEST:-$HOME/.local/node}"
case "$(uname -s)" in Darwin) OS=darwin;; Linux) OS=linux;; *) echo "unsupported system" >&2; exit 1;; esac
case "$(uname -m)" in arm64|aarch64) ARCH=arm64;; x86_64) ARCH=x64;; *) echo "unsupported CPU: $(uname -m)" >&2; exit 1;; esac
if command -v sha256sum >/dev/null; then sum() { sha256sum "$1" | cut -d' ' -f1; }
else sum() { shasum -a 256 "$1" | cut -d' ' -f1; }; fi

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
curl -fsSL --retry 3 -o "$TMP/SHASUMS256.txt" "$DIST/SHASUMS256.txt"
LINE="$(grep -E "  node-v[0-9.]+-$OS-$ARCH\.tar\.gz\$" "$TMP/SHASUMS256.txt" | head -n 1)"
[[ -n "$LINE" ]] || { echo "no Node build for $OS-$ARCH in $DIST" >&2; exit 1; }
WANT="${LINE%% *}"; FILE="${LINE##* }"
[[ "$FILE" =~ ^node-v[0-9.]+-[a-z0-9]+-[a-z0-9]+\.tar\.gz$ ]] || { echo "unexpected file name in the checksum list" >&2; exit 1; }
echo "מוריד $FILE ..."
curl -fL --retry 3 --progress-bar -o "$TMP/$FILE" "$DIST/$FILE"
GOT="$(sum "$TMP/$FILE")"
[[ "$GOT" == "$WANT" ]] || { echo "checksum mismatch for $FILE - nothing was installed" >&2; exit 1; }
mkdir -p "$TMP/x" && tar -xzf "$TMP/$FILE" -C "$TMP/x" --strip-components 1
"$TMP/x/bin/node" --version >/dev/null || { echo "the downloaded Node does not run on this machine" >&2; exit 1; }
mkdir -p "$(dirname "$DEST")"
if [[ -e "$DEST" ]]; then mv "$DEST" "$DEST.old-$(date +%s)"; fi   # an older private copy is kept aside, not deleted
mv "$TMP/x" "$DEST"
echo "✓ Node $("$DEST/bin/node" --version) הותקן ב-$DEST"
