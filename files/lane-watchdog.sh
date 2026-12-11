#!/bin/bash
# Lane-Watchdog: prueft die Diktat- und die LLM-Lane und startet sie neu,
# wenn sie nicht mehr antworten.
#
#   lane-watchdog.sh [--dry-run]
#
# Regeln gegen Flapping:
#   - eine Lane muss ZWEIMAL in Folge fehlschlagen, bevor neu gestartet wird
#   - max. 3 Neustarts je Lane in 60 Minuten (rollierendes Fenster)
#   - Unit im Zustand "activating" wird nicht angefasst (Kaltstart ~110 s)
# Neustart mit --no-block, damit der Timer-Lauf nicht 2 Minuten haengt.
set -u

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/lane-watchdog"
mkdir -p "$STATE_DIR"
NOW=$(date +%s)

log() { printf '%s %s\n' "$(date -Is)" "$*"; }

check() {  # name unit url expect
    local name="$1" unit="$2" url="$3" expect="$4"
    local failfile="$STATE_DIR/$name.fail" restfile="$STATE_DIR/$name.restarts"

    if curl -sf -m 8 "$url" 2>/dev/null | grep -q "$expect"; then
        [ -s "$failfile" ] && [ "$(cat "$failfile")" != "0" ] && log "$name: wieder erreichbar"
        echo 0 > "$failfile"
        return 0
    fi

    local state
    state=$(systemctl --user show "$unit" -p ActiveState --value 2>/dev/null)
    if [ "$state" = "activating" ] || [ "$state" = "reloading" ]; then
        log "$name: Status $state, kein Eingriff"
        return 0
    fi

    local fails
    fails=$(( $(cat "$failfile" 2>/dev/null || echo 0) + 1 ))
    echo "$fails" > "$failfile"
    if [ "$fails" -lt 2 ]; then
        log "$name: 1. Fehlschlag ($state), warte auf naechsten Zyklus"
        return 0
    fi

    # rollierendes Stundenfenster
    local recent=0
    if [ -f "$restfile" ]; then
        recent=$(awk -v now="$NOW" '$1 > now-3600' "$restfile" | wc -l)
    fi
    if [ "$recent" -ge 3 ]; then
        log "$name: FEHLER, aber schon $recent Neustarts in der letzten Stunde - kein weiterer Versuch"
        return 1
    fi

    log "$name: nicht erreichbar (Status $state, $fails Fehlschlaege) -> restart $unit"
    if [ "$DRY" = "1" ]; then
        log "$name: dry-run, kein Neustart"
    else
        echo "$NOW" >> "$restfile"
        systemctl --user restart --no-block "$unit" || log "$name: restart fehlgeschlagen"
    fi
    echo 0 > "$failfile"
}

rc=0
check "cohere" "${UNIT_COHERE:-cohere-asr.service}" \
      "${URL_COHERE:-http://127.0.0.1:8000/v1/models}" '"cohere"' || rc=1

# Zweite Lane ist optional: nur pruefen, wenn die Unit auf diesem Host existiert.
if systemctl --user cat "${UNIT_LLM:-qwen4-infernix.service}" >/dev/null 2>&1; then
    check "llm" "${UNIT_LLM:-qwen4-infernix.service}" \
          "${URL_LLM:-http://127.0.0.1:30000/health}" '"ok"' || rc=1
fi
exit $rc
