#!/usr/bin/env bash
# Health/latency watchdog for the supervised opencode server (run by the
# opencode-health.timer every 10 minutes). Restarts the service when:
#   - the health endpoint is unreachable or slower than MAX_MS, or
#   - the service has been up longer than MAX_AGE_H (preventive refresh:
#     the server leaks event listeners and degrades over days — the
#     2026-07-16 stall saga and the 2026-07-17 90s/call evening).
# Scheduled restarts happen only in the OK path, so a busy-but-healthy
# server is never yanked mid-request by the age rule alone.
set -uo pipefail

PORT="${OPENCODE_PORT:-4096}"
MAX_MS=2000
MAX_AGE_H=24
LOG="/var/mnt/hdd/tts-amd/.voice/opencode-health.log"

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$1" >> "$LOG"; }

# Rotate by rename, never truncate (ntfs3); one previous generation.
[ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 2000000 ] && mv -f "$LOG" "$LOG.1" 2>/dev/null || true

# Piggyback: registry maintenance every run (cheap; before the early-exit
# restart paths so it always happens). `maintain`, not `sweep` — the cadence
# policy lives in agent-registry.sh, which runs the cheap sweep every pass
# and gates the expensive prune to hourly by a stamp file.
# 2026-08-07: this line said `sweep` and prune had therefore NEVER run in the
# registry's lifetime — 116 records, the oldest 23 days past a 7-day cutoff.
# validate-ignis.sh now asserts both that this line says `maintain` and that
# no record on disk is older than the cutoff, so a scheduler that silently
# stops fails the suite instead of rotting for another three weeks.
bash /var/mnt/hdd/tts-amd/scripts/agent-registry.sh maintain 2>/dev/null || true

ms="$(curl -sf -o /dev/null -w '%{time_total}' --max-time 5 \
      "http://localhost:${PORT}/global/health" 2>/dev/null \
      | awk '{printf "%d", $1 * 1000}')"

if [ -z "$ms" ]; then
    log "health check FAILED (unreachable) — restarting"
    systemctl --user restart opencode-server.service
    exit 0
fi

if [ "$ms" -gt "$MAX_MS" ]; then
    log "health check SLOW (${ms}ms > ${MAX_MS}ms) — restarting"
    systemctl --user restart opencode-server.service
    exit 0
fi

started="$(systemctl --user show opencode-server.service \
           --property=ActiveEnterTimestamp --value 2>/dev/null)"
if [ -n "$started" ] && [ "$started" != "n/a" ]; then
    age_s=$(( $(date +%s) - $(date -d "$started" +%s 2>/dev/null || date +%s) ))
    if [ "$age_s" -gt $(( MAX_AGE_H * 3600 )) ]; then
        log "server up $(( age_s / 3600 ))h (> ${MAX_AGE_H}h) — preventive restart"
        systemctl --user restart opencode-server.service
        exit 0
    fi
fi

log "ok (${ms}ms)"
exit 0
