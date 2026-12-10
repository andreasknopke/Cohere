#!/bin/bash
# Panel-Wrapper fuer die Cohere-Lane.
# Der Panel-Aufruf hat 180 s Timeout; der Kaltstart (vLLM + Encoder-Profiling)
# dauert ~90-110 s. Deshalb: Unit detached starten, sofort zurueckkehren,
# Vorpruefungen hier erledigen.
set -u
DIR=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)

if systemctl --user is-active --quiet cohere-asr.service; then
    echo "Cohere-Lane laeuft bereits."
    exit 0
fi

# Fremde ASR-Lane auf :8000? (Voxtral/Parakeet teilen sich denselben Port)
if ss -lptn 'sport = :8000' 2>/dev/null | grep -q LISTEN; then
    if ! curl -sf -m 3 http://127.0.0.1:8000/v1/models 2>/dev/null | grep -q '"cohere"'; then
        echo "FEHLER: :8000 ist von einer anderen ASR-Lane belegt (Voxtral/Parakeet). Erst dort stoppen." >&2
        exit 1
    fi
fi

systemctl --user start --no-block cohere-asr.service
sleep 3

STATE=$(systemctl --user show cohere-asr.service -p ActiveState --value 2>/dev/null)
case "$STATE" in
    active|activating|reloading)
        echo "Cohere-Lane startet (Kaltstart ~90 s bis /health)."
        exit 0
        ;;
    *)
        echo "Start fehlgeschlagen (ActiveState=$STATE):" >&2
        journalctl --user -u cohere-asr.service -n 8 --no-pager >&2
        tail -5 "$DIR/proxy.log" 2>/dev/null >&2
        exit 1
        ;;
esac
