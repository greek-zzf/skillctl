#!/bin/bash
# Opens the packed app the way a user would, and checks that the panel answers and that nothing is left behind.
# Usage: mac/check.sh dist/skillctl-mac.zip
set -euo pipefail
work=$(mktemp -d)
ditto -x -k "$1" "$work"
app=$work/skillctl.app
url=http://127.0.0.1:8766
codesign --verify --deep --strict "$app"
"$app/Contents/Resources/python/bin/python3.13" -I -B -c 'import ssl, sqlite3, zlib, urllib.request; urllib.request.urlopen("https://github.com").close()'

open "$app"
for _ in $(seq 60); do curl -fs "$url" >/dev/null && break; sleep 0.5; done
curl -fsS "$url" -o "$work/page" && grep -q skillctl-token "$work/page"
curl -fsS "$url/api/data" -o "$work/data" && grep -q '"skills"' "$work/data"
sleep 2
codesign --verify --deep --strict "$app"   # running it must not change it

kill "$(pgrep -f "$app/Contents/MacOS/skillctl")"
for _ in $(seq 20); do pgrep -f "$app" >/dev/null || break; sleep 0.5; done
if pgrep -fl "$app"; then echo 'still running after the app was closed'; exit 1; fi
echo "ok on $(uname -m), macOS $(sw_vers -productVersion)"
