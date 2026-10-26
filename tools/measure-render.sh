#!/usr/bin/env bash
# Run ONE render command and report wall time, CPU time and peak RSS.
# Usage: tools/measure-render.sh <label> -- <command> [args...]
# Uses GNU time (/usr/bin/time -v). On macOS install gtime (brew install gnu-time).
set -eu
label="$1"; shift
[ "$1" = "--" ] && shift
TIME_BIN="$(command -v /usr/bin/time || command -v gtime || true)"
[ -n "$TIME_BIN" ] || { echo "GNU time not found" >&2; exit 2; }
log="$(mktemp)"
"$TIME_BIN" -v -o "$log" "$@"
awk -v l="$label" -F': ' '
  /Elapsed \(wall clock\)/        {wall=$2}
  /User time \(seconds\)/         {user=$2}
  /System time \(seconds\)/       {sys=$2}
  /Maximum resident set size/     {rss=$2/1024}
  END {printf "label=%s wall=%s user_s=%s sys_s=%s peak_rss_mb=%.0f\n", l, wall, user, sys, rss}' "$log"
rm -f "$log"
