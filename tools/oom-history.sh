#!/usr/bin/env bash
# Show recent OOM kills and what was killed. Needs read access to the kernel log/journal.
# Usage: tools/oom-history.sh [since="7 days ago"]
since="${1:-7 days ago}"
if command -v journalctl >/dev/null; then
  journalctl -k --since "$since" --no-pager 2>/dev/null | grep -Ei 'out of memory|oom-kill|killed process' || echo "no OOM kills in journal since: $since"
  journalctl -u systemd-oomd --since "$since" --no-pager 2>/dev/null | grep -i killed || true
else
  dmesg -T 2>/dev/null | grep -Ei 'out of memory|oom-kill|killed process' || echo "no OOM kills found in dmesg"
fi
