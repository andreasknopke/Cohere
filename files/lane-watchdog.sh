#!/bin/bash
# Lane-Watchdog: prueft die Diktat- und die LLM-Lane und startet sie neu,
# wenn sie nicht mehr antworten.
#
#   lane-watchdog.sh [--dry-run]
#
# Arbeitsteilung mit dem Proxy:
#   - **000 (keine Verbindung)** = der Proxy selbst ist tot -> Unit neu starten
#     (erst beim zweiten Fehlschlag, max. 3x/h).
#   - **502/503** = Proxy lebt, nur die Engine ist weg -> der Proxy heilt sich
#     selbst (startet den Container, haelt die Requests). Erst wenn das laenger
#     als ENGINE_GRACE (600 s) dauert, greift der Watchdog ein.
#   - Unit im Zustand activating/reloading: kein Eingriff (Kaltstart ~110 s).
#
# Der Unterschied ist wichtig: ein Unit-Restart waehrend der Proxy gerade heilt,
# toetet den Proxy und damit alle wartenden Requests.
set -u

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/lane-watchdog"
mkdir -p "$STATE_DIR"
NOW=$(date +%s)
ENGINE_GRACE="${ENGINE_GRACE:-600}"

log() { printf '%s %s\n' "$(date -Is)" "$*"; }

http_code() { curl -s -o /dev/null -m 8 -w '%{http_code}' "$1" 2>/dev/null || echo 000; }

restart_unit() {  # name unit reason
    local name="$1" unit="$2" reason="$3"
    local restfile="$STATE_DIR/$name.restarts" recent=0
    [ -f "$restfile" ] && recent=$(awk -v now="$NOW" '$1 > now-3600' "$restfile" | wc -l)
    if [ "$recent" -ge 3 ]; then
        log "$name: $reason, aber schon $recent Neustarts in der letzten Stunde - kein weiterer Versuch"
        return 1
    fi
    log "$name: $reason -> restart $unit"
    if [ "$DRY" = "1" ]; then
        log "$name: dry-run, kein Neustart"
    else
        echo "$NOW" >> "$restfile"
        systemctl --user restart --no-block "$unit" || log "$name: restart fehlgeschlagen"
    fi
    return 0
}

check() {  # name unit url
    local name="$1" unit="$2" url="$3"
    local failfile="$STATE_DIR/$name.fail"
    local sincefile="$STATE_DIR/$name.since"
    local code state fails since stuck

    code=$(http_code "$url")

    if [ "$code" = "200" ]; then
        [ -s "$failfile" ] && [ "$(cat "$failfile")" != "0" ] && log "$name: wieder erreichbar"
        echo 0 > "$failfile"
        rm -f "$sincefile"
        return 0
    fi

    state=$(systemctl --user show "$unit" -p ActiveState --value 2>/dev/null)
    case "$state" in
        activating|reloading|deactivating)
            log "$name: Status $state, kein Eingriff"
            return 0
            ;;
    esac

    if [ "$code" = "000" ]; then
        fails=$(( $(cat "$failfile" 2>/dev/null || echo 0) + 1 ))
        echo "$fails" > "$failfile"
        if [ "$fails" -lt 2 ]; then
            log "$name: 1. Fehlschlag (keine Verbindung), warte auf naechsten Zyklus"
            return 0
        fi
        restart_unit "$name" "$unit" "Proxy nicht erreichbar ($fails Fehlschlaege)"
        echo 0 > "$failfile"
        return $?
    fi

    # Proxy antwortet, Engine nicht (502/503): der Proxy heilt selbst.
    [ -f "$sincefile" ] || echo "$NOW" > "$sincefile"
    since=$(cat "$sincefile" 2>/dev/null || echo "$NOW")
    stuck=$(( NOW - since ))
    if [ "$stuck" -lt "$ENGINE_GRACE" ]; then
        log "$name: HTTP $code - Proxy heilt die Engine (${stuck}s von ${ENGINE_GRACE}s), kein Eingriff"
        return 0
    fi
    restart_unit "$name" "$unit" "Engine seit ${stuck}s nicht erreichbar (HTTP $code)"
    rm -f "$sincefile"
    return 0
}

rc=0
check "cohere" "${UNIT_COHERE:-cohere-asr.service}" \
      "${URL_COHERE:-http://127.0.0.1:8000/v1/models}" || rc=1

# Zweite Lane ist optional: nur pruefen, wenn die Unit auf diesem Host existiert.
if systemctl --user cat "${UNIT_LLM:-qwen4-infernix.service}" >/dev/null 2>&1; then
    check "llm" "${UNIT_LLM:-qwen4-infernix.service}" \
          "${URL_LLM:-http://127.0.0.1:30000/health}" || rc=1
fi
exit $rc
