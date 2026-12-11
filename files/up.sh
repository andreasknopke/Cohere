#!/bin/bash
# Bringt die Cohere-Transcribe-Lane hoch: Container (vLLM :8001) +
# Proxy (:8000, akzeptiert jeden Modellnamen), wartet auf Ready.
set -u
DIR=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
cd "$DIR" || exit 1

if ss -lptn 'sport = :8000' 2>/dev/null | grep -q LISTEN; then
    echo "FEHLER: :8000 ist belegt. Erst die andere ASR-Lane stoppen (Voxtral/Parakeet)." >&2
    ss -lptn 'sport = :8000' | tail -1 >&2
    exit 1
fi

./start-container.sh || exit 1

echo -n "Warte auf vLLM (:8001) ..."
for i in $(seq 1 150); do
    if curl -sf -m 2 http://127.0.0.1:8001/health >/dev/null 2>&1; then echo " ready nach $((i*4))s"; break; fi
    sleep 4
    if [ "$i" = "150" ]; then
        echo " TIMEOUT"
        docker logs --tail 30 cohere-asr >&2
        exit 1
    fi
done

if ! ss -lptn 'sport = :8000' 2>/dev/null | grep -q LISTEN; then
    PORT=8000 UPSTREAM=http://127.0.0.1:8001 \
    LONG_GATE="${LONG_GATE:-1}" LONG_AUDIO_SEC="${LONG_AUDIO_SEC:-60}" \
    LONG_PATIENCE="${LONG_PATIENCE:-30}" \
    RETRY_WINDOW="${RETRY_WINDOW:-2}" HEAL_COOLDOWN="${HEAL_COOLDOWN:-180}" \
    HEAL_CMD="${HEAL_CMD:-$DIR/start-container.sh}" \
    GPU_UTIL="${GPU_UTIL:-0.18}" MAX_SEQS="${MAX_SEQS:-64}" \
    nohup "$(command -v python3)" "$DIR/proxy.py" > "$DIR/proxy.log" 2>&1 &
    echo $! > "$DIR/proxy.pid"
    sleep 2
fi

curl -s -m 5 -o /dev/null -w "Lane: :8000 -> %{http_code}\n" http://127.0.0.1:8000/health
