#!/usr/bin/env bash
# Sample Linux resource pressure while a render runs. Read-only; safe on a live server.
# Usage: tools/pressure-snapshot.sh [interval_s=5] [out_file=pressure.log]
# Run in a second terminal, start the render, Ctrl-C when done, then read the log.
set -u
interval="${1:-5}"
out="${2:-pressure.log}"

read_psi() { [ -r "/proc/pressure/$1" ] && sed "s/^/$1 /" "/proc/pressure/$1" || echo "$1 unavailable"; }

echo "# started $(date -Is) host=$(hostname) cores=$(nproc)" | tee -a "$out"
trap 'echo "# stopped $(date -Is)" | tee -a "$out"; exit 0' INT TERM

while true; do
  {
    echo "--- $(date -Is)"
    read_psi cpu
    read_psi memory
    read_psi io
    echo "loadavg $(cut -d' ' -f1-3 /proc/loadavg)"
    awk '/MemAvailable|SwapFree|SwapTotal/ {printf "%s %.0fMB\n", $1, $2/1024}' /proc/meminfo
    echo "top5-by-rss:"
    ps -eo pid,rss,pcpu,comm --sort=-rss | head -6 | awk 'NR>1 {printf "  pid=%s rss=%.0fMB cpu=%s%% %s\n", $1, $2/1024, $3, $4}'
  } >> "$out"
  sleep "$interval"
done
