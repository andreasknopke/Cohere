#!/bin/bash
# Stoppt die Cohere-Lane (Proxy :8000 + Container). Idempotent.
#
# Kein `pkill -f` mehr: das Muster traf auch fremde Prozesse, deren
# Kommandozeile den Pfad enthielt (Shells, Panel-Probes, der Aufrufer selbst).
# Jetzt wird gezielt der PID aus proxy.pid beendet, sonst der Besitzer von :8000 -
# jeweils nur, wenn es wirklich unser proxy.py ist.
set -u
DIR=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
PIDFILE="$DIR/proxy.pid"

kill_if_proxy() {
    local pid="${1:-}"
    [ -n "$pid" ] || return 0
    [ -r "/proc/$pid/cmdline" ] || return 0
    if tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q "proxy.py"; then
        kill "$pid" 2>/dev/null || true
        for _ in 1 2 3 4 5; do
            [ -r "/proc/$pid/cmdline" ] || break
            sleep 0.2
        done
        [ -r "/proc/$pid/cmdline" ] && kill -9 "$pid" 2>/dev/null || true
    fi
}

if [ -f "$PIDFILE" ]; then
    kill_if_proxy "$(cat "$PIDFILE" 2>/dev/null)"
    rm -f "$PIDFILE"
fi

# Fallback: aktueller Besitzer von :8000 (nur wenn es ein proxy.py ist)
OWNER=$(ss -lptnH 'sport = :8000' 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
kill_if_proxy "${OWNER:-}"

docker rm -f cohere-asr >/dev/null 2>&1
echo "Cohere-Lane gestoppt."
