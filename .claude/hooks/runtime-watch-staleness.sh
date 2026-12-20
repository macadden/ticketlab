#!/bin/sh
# SessionStart hook (docs/spec/13-runtime.md, "Watch procedure").
# Reads the date in the first column of the last row of the "Watch log" table. When it is 14 or
# more days before today (UTC) it reports "runtime-watch last run N days ago — run /runtime-watch";
# otherwise it prints nothing. If the table cannot be read it reports one line instead of staying
# silent. Read-only, no network, always exits 0, so it never blocks or fails session start.
# Output is hook JSON: systemMessage for the user, additionalContext for Claude.

root="${CLAUDE_PROJECT_DIR:-$(cd "$(dirname "$0")/../.." 2>/dev/null && pwd)}"
spec="$root/docs/spec/13-runtime.md"
today=$(date -u +%Y-%m-%d 2>/dev/null)

days=$(awk -v today="$today" '
  function day_number(text,   parts, y, m, d) {
    split(text, parts, "-"); y = parts[1] + 0; m = parts[2] + 0; d = parts[3] + 0
    if (m <= 2) { y -= 1; m += 12 }
    return 365 * y + int(y / 4) - int(y / 100) + int(y / 400) + int((153 * (m - 3) + 2) / 5) + d
  }
  /^## Watch log/ { in_log = 1; next }
  /^## / && in_log { in_log = 0 }
  in_log && /^\| *[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] *\|/ {
    match($0, /[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]/)
    last = substr($0, RSTART, RLENGTH)
  }
  END {
    if (last == "" || today !~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$/) print "unreadable"
    else print day_number(today) - day_number(last)
  }
' "$spec" 2>/dev/null)

report() {
  printf '{"systemMessage": "%s", "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "%s"}}\n' "$1" "$1"
}

case "$days" in
  '' | unreadable | *[!0-9-]*)
    report "runtime-watch: could not read the Watch log in docs/spec/13-runtime.md — run /runtime-watch"
    ;;
  -*)
    : # a date in the future counts as fresh
    ;;
  *)
    if [ "$days" -ge 14 ]; then
      report "runtime-watch last run $days days ago — run /runtime-watch"
    fi
    ;;
esac
exit 0
