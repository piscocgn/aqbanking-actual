#!/bin/bash
# Interactive: set up the FinTS PIN/TAN access of one bank from config.toml in AqBanking and list its accounts.
# Needs [banks.<key>] with blz and server (bic optional) in config.toml. Safe to run again: steps that are
# done already are skipped. Usage (needs a terminal): ./add-bank.sh <bank key>
set -euo pipefail
cd "$(dirname "$0")"
[ -t 0 ] || { echo "Needs a terminal (ssh -t ...)"; exit 1; }
KEY="${1:-}"
BANKCFG=$(KEY="$KEY" python3 -c '
import os, sys, tomllib
banks = tomllib.load(open("config.toml", "rb")).get("banks", {})
b = banks.get(os.environ["KEY"])
if not b or "server" not in b:
    sys.exit("Usage: add-bank.sh <bank key>; the bank needs blz and server in config.toml. Banks: " + ", ".join(banks))
print(b["blz"]); print(b["server"]); print(b.get("bic", ""))') || exit 1
{ read -r BLZ; read -r SERVER; read -r BIC; } <<<"$BANKCFG"
[ -n "$BLZ" ] && [ -n "$SERVER" ] || { echo "could not read blz/server from config.toml"; exit 1; }
umask 077
mkdir -p aqbanking secrets data
AQ=(docker compose --profile job run --rm fetch aqhbci-tool4 -D /conf --pinfile=/secrets/pinfile --acceptvalidcerts)

# config file of the AqBanking user for this bank code, and one of its values (empty if none)
user_conf() { grep -l "bankCode=\"$BLZ\"" aqbanking/settings6/users/*.conf 2>/dev/null | head -1 || true; }
user_value() {   # $1 = int|char, $2 = name
  local f; f=$(user_conf); [ -n "$f" ] || return 0
  grep -h -m1 -E "^\s*$1\s+$2=" "$f" | sed -E 's/[^"]*"([^"]*)".*/\1/' || true
}

echo "== $KEY: bank code $BLZ, server $SERVER"
UID_=$(user_value int uniqueId)
if [ -z "$UID_" ]; then
  read -r -p "FinTS user ID (Benutzerkennung / login name): " USER_ID
  read -r -p "Customer ID (Kundennummer) [same as user ID]: " CUST_ID
  CUST_ID=${CUST_ID:-$USER_ID}
  for v in "$USER_ID" "$CUST_ID"; do
    [[ "$v" =~ ^[A-Za-z0-9@._-]+$ ]] || { echo "unexpected characters in the user or customer ID"; exit 1; }
  done
else
  echo "AqBanking user exists (unique id $UID_)"
  USER_ID=$(user_value char userId)
fi

# PIN line for this bank (never printed)
touch secrets/pinfile
if ! grep -q "^PIN_${BLZ}_" secrets/pinfile; then
  while true; do
    read -r -s -p "$KEY online banking PIN/password (stored in secrets/pinfile): " a; echo >&2
    read -r -s -p "Again: " b; echo >&2
    [ "$a" = "$b" ] && [ -n "$a" ] && break
    echo "Did not match or empty, please retry." >&2
  done
  esc=${a//\\/\\\\}; esc=${esc//\"/\\\"}
  printf 'PIN_%s_%s = "%s"\n' "$BLZ" "$USER_ID" "$esc" >> secrets/pinfile
  unset a b esc
  echo "PIN stored"
fi

if [ -z "$UID_" ]; then
  "${AQ[@]}" adduser -t pintan --context=1 -b "$BLZ" -u "$USER_ID" -c "$CUST_ID" -N "$KEY" -s "$SERVER" --hbciversion=300
  UID_=$(user_value int uniqueId)
  [ -n "$UID_" ] || { echo "adduser did not create a user"; exit 1; }
fi

# TAN method first, then the system ID (the other order fails with 9210 at some banks)
if [ "$(user_value int selectedTanMethod)" -lt 1 ] 2>/dev/null || [ -z "$(user_value int selectedTanMethod)" ]; then
  "${AQ[@]}" getitanmodes -u "$UID_"
  "${AQ[@]}" listitanmodes -u "$UID_"
  read -r -p "TAN method to use (the number in front, prefer an app approval / decoupled method): " METHOD
  "${AQ[@]}" setitanmode -u "$UID_" -m "$METHOD"
fi
"${AQ[@]}" getsysid -u "$UID_"
"${AQ[@]}" getaccounts -u "$UID_"

# accounts of this bank: add the BIC if the bank did not send one, prefer CAMT downloads
echo "== accounts of $KEY (put the wanted ones into config.toml as [accounts.<name>]):"
for f in $(grep -l "bankCode=\"$BLZ\"" aqbanking/settings6/accounts/*.conf || true); do
  AID=$(grep -h -m1 -E '^\s*int\s+uniqueId=' "$f" | sed -E 's/.*"([0-9]+)".*/\1/')
  if [ -n "$BIC" ] && ! grep -q -E '^\s*char\s+bic=' "$f"; then
    BIC="$BIC" python3 - "$f" <<'PY'
import os, re, sys
p = sys.argv[1]
s = open(p).read()
s = re.sub(r'^(\s*)(char\s+bankCode=)', lambda m: f'{m.group(1)}char bic="{os.environ["BIC"]}"\n{m.group(1)}{m.group(2)}', s, count=1, flags=re.M)
open(p, "w").write(s)
PY
  fi
  grep -q 'preferCamtDownload' "$f" || "${AQ[@]}" addaccountflags -a "$AID" -f preferCamtDownload >/dev/null
  NAME=$(grep -h -m1 -E '^\s*char\s+accountName=' "$f" | sed -E 's/.*"(.*)".*/\1/' | python3 -c 'import sys, urllib.parse; print(urllib.parse.unquote(sys.stdin.read().strip()))')
  NUM=$(grep -h -m1 -E '^\s*char\s+accountNumber=' "$f" | sed -E 's/.*"(.*)".*/\1/')
  echo "  aqbanking_id = $AID   name: ${NAME:-?}   account number ends with: ${NUM: -3}"
done
echo "Next: add the accounts to config.toml, then run ./fetch.sh --interactive --bank $KEY"
