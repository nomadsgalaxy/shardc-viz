#!/bin/sh
# Post this machine's load, memory and disk to the dashboard, once. shardc-viz-resources.timer runs it every 20 seconds.
# Needs curl, VIZ_URL (the dashboard) and VIZ_WORKER (this machine's worker name). Any failure is quiet: the page shows the
# sample's age, and the next run tries again.
token=$(cat "${SHARDC_TOKEN_FILE:-$HOME/.config/shardc/token}" 2>/dev/null) || exit 0
body=$(LC_ALL=C awk -v worker="$VIZ_WORKER" -v now="$(date +%s)" -v disk="$(df -B1 ~ | awk 'END { print $4 }')" '
  FILENAME == "/proc/loadavg" { load1 = $1; next }
  { kb[$1] = $2 }
  END { printf "{\"worker\":\"%s\",\"load1\":%s,\"mem_used_bytes\":%.0f,\"mem_total_bytes\":%.0f,\"swap_used_bytes\":%.0f,\"disk_free_bytes\":%s,\"sampled_at\":%s}",
    worker, load1, (kb["MemTotal:"] - kb["MemAvailable:"]) * 1024, kb["MemTotal:"] * 1024, (kb["SwapTotal:"] - kb["SwapFree:"]) * 1024, disk, now }
' /proc/loadavg /proc/meminfo)
# the token goes in on stdin, so it never shows up in the process list
printf 'header = "Authorization: Bearer %s"\n' "$token" | curl -sf -m 10 -o /dev/null -K - -d "$body" "$VIZ_URL/api/resources" || exit 0
