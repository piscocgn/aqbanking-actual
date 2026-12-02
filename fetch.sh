#!/bin/bash
# Run the fetch job. Without a terminal (cron) it is unattended; when a run is not ok and an
# executable ./notify exists, it gets a subject as $1 and the summary on stdin (see notify.example).
# Manual approval run: ./fetch.sh --interactive --bank <bank key from config.toml>
set -uo pipefail
cd "$(dirname "$0")"
if [ -t 0 ]; then tty=(); else tty=(-T); fi
docker compose --profile job run --rm "${tty[@]}" fetch python3 /app/fetch.py "$@"
rc=$?
if [ $rc -ne 0 ] && [ ! -t 0 ]; then
  summary=$(python3 -c '
import json
s = json.load(open("data/status.json"))
for k, v in {**s.get("banks", {}), "actual": s.get("actual", {})}.items():
    if v and v.get("result") != "ok":
        print(k + ": " + str(v.get("result")) + " - " + str(v.get("message", "")))
' 2>/dev/null || echo "fetch failed with exit code $rc, see data/logs")
  body=$(printf "%s\n\nManual run on %s: %s/fetch.sh --interactive --bank <bank>\n" "$summary" "$(hostname)" "$PWD")
  # the same problem is reported once, then at most once a day (frequent cron runs would repeat it)
  sig=$(printf "%s" "$summary" | sha256sum | cut -c1-16)
  last=data/notify-last
  if [ "$(cat "$last" 2>/dev/null)" != "$sig" ] || [ -n "$(find "$last" -mmin +1380 2>/dev/null)" ]; then
    if [ -x ./notify ]; then
      printf "%s\n" "$body" | ./notify "[$(hostname)] finance fetch needs attention"
    else
      printf "%s\n" "$body" >&2
    fi
    printf "%s\n" "$sig" > "$last"
  fi
elif [ $rc -eq 0 ]; then
  rm -f data/notify-last
fi
exit $rc
