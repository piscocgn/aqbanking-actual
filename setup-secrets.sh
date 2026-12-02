#!/bin/bash
# Interactive: writes the PIN file for all banks in config.toml and the Actual passwords into secrets/ (mode 600).
set -euo pipefail
cd "$(dirname "$0")"
[ -t 0 ] || { echo "Needs a terminal"; exit 1; }
umask 077
mkdir -p secrets
ask() { local a b; while true; do read -r -s -p "$1: " a; echo >&2; read -r -s -p "$1 (again): " b; echo >&2; [ "$a" = "$b" ] && [ -n "$a" ] && { printf "%s" "$a"; return; }; echo "Did not match or empty, please retry." >&2; done; }
esc() { local s=${1//\\/\\\\}; printf "%s" "${s//\"/\\\"}"; }
mapfile -t BANKS < <(python3 -c '
import tomllib
for k, b in tomllib.load(open("config.toml", "rb")).get("banks", {}).items():
    print(k, b["blz"])')
[ ${#BANKS[@]} -gt 0 ] || { echo "No [banks.*] in config.toml"; exit 1; }
tmp=$(mktemp secrets/pinfile.XXXXXX)
for entry in "${BANKS[@]}"; do
  read -r key blz <<<"$entry"
  read -r -p "$key: FinTS user ID (as set up in AqBanking): " user
  pw=$(ask "$key: online banking password/PIN")
  printf 'PIN_%s_%s = "%s"\n' "$blz" "$user" "$(esc "$pw")" >> "$tmp"
done
if [ "$(grep -c . "$tmp")" -ne ${#BANKS[@]} ]; then rm -f "$tmp"; echo "PIN file has an unexpected line count (line break in a value?), please run again"; exit 1; fi
mv "$tmp" secrets/pinfile
echo "Now the Actual passwords. Keep both in your password manager; without the encryption password the budget cannot be opened."
ACT_PW=$(ask "Actual server password (for the login page)")
ACT_ENC=$(ask "Actual encryption password (for the budget file)")
[ ! -f secrets/actual.json ] || mv secrets/actual.json secrets/actual.json.prev
ACT_PW="$ACT_PW" ACT_ENC="$ACT_ENC" python3 -c '
import json, os
json.dump({"password": os.environ["ACT_PW"], "encryption_password": os.environ["ACT_ENC"]}, open("secrets/actual.json", "w"))'
chmod 600 secrets/pinfile secrets/actual.json
echo "Written: secrets/pinfile, secrets/actual.json"
