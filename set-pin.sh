#!/bin/bash
# Interactive: replace the PIN/password of one bank in secrets/pinfile and clear its lock file.
# Usage: ./set-pin.sh <bank key from config.toml>
set -euo pipefail
cd "$(dirname "$0")"
[ -t 0 ] || { echo "Needs a terminal"; exit 1; }
BANK="${1:-}"
BLZ=$(BANK="$BANK" python3 -c '
import os, sys, tomllib
banks = tomllib.load(open("config.toml", "rb")).get("banks", {})
b = banks.get(os.environ["BANK"])
if not b:
    sys.exit("Usage: set-pin.sh <" + "|".join(banks) + ">")
print(b["blz"])')
umask 077
while true; do
  read -r -s -p "New $BANK password/PIN: " a; echo >&2
  read -r -s -p "Again: " b; echo >&2
  [ "$a" = "$b" ] && [ -n "$a" ] && break
  echo "Did not match or empty, please retry." >&2
done
PW="$a" BLZ="$BLZ" python3 - <<'PY'
import os, re
p = "secrets/pinfile"
lines = open(p).read().splitlines()
esc = os.environ["PW"].replace("\\", "\\\\").replace('"', '\\"')
out, n = [], 0
for l in lines:
    m = re.match(r'(PIN_' + os.environ["BLZ"] + r'_\S+) = ', l)
    if m:
        l = f'{m.group(1)} = "{esc}"'; n += 1
    out.append(l)
if n != 1:
    raise SystemExit(f"expected one line for this bank, found {n}")
open(p, "w").write("\n".join(out) + "\n")
print("PIN file updated")
PY
rm -f "data/lock-$BANK" && echo "lock for $BANK removed"
