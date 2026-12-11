#!/bin/bash
# Cohere Transcribe 2.0 — Diktat-Lane auf Port 8000 (Proxy) -> vLLM auf 8001.
#
# Ein Kommando, idempotent:
#     ./install.sh                 # Installation + Start
#     ./install.sh --no-start      # nur installieren
#     ./install.sh --panel         # zusaetzlich Karte im Spark-Admin-Panel
#     ./install.sh --dry-run       # nur zeigen, was passieren wuerde
#     PREFIX=/opt/cohere-asr ./install.sh
#
# Voraussetzungen: Linux arm64 (DGX Spark / GB10), Docker mit GPU-Zugriff,
# python3, curl, ss, systemd --user. Platz: ~29 GB Image + ~5 GB Modell.
set -euo pipefail

PREFIX="${PREFIX:-$HOME/cohere-asr}"
IMAGE="${IMAGE:-vllm/vllm-openai:cohere-asr-v2}"
MODEL_REPO="${MODEL_REPO:-CohereLabs/cohere-transcribe-2.0-vllm}"
GPU_UTIL="${GPU_UTIL:-0.18}"
MAX_SEQS="${MAX_SEQS:-64}"
DO_START=1
DO_PANEL=0
DRY=0

for arg in "$@"; do
    case "$arg" in
        --no-start) DO_START=0 ;;
        --panel)    DO_PANEL=1 ;;
        --dry-run)  DRY=1 ;;
        -h|--help)  sed -n '2,15p' "$0"; exit 0 ;;
        *) echo "Unbekannte Option: $arg" >&2; exit 2 ;;
    esac
done

say() { printf '\n== %s\n' "$*"; }
die() { printf 'FEHLER: %s\n' "$*" >&2; exit 1; }
run() {
    if [ "$DRY" = "1" ]; then
        printf '[dry-run] %s\n' "$*"
    else
        "$@"
    fi
}

say "Vorpruefungen"
[ "$(uname -m)" = "aarch64" ] || die "arm64 erwartet (gefunden: $(uname -m)). Das Image ist nur fuer arm64/GB10 gebaut."
command -v docker >/dev/null || die "docker fehlt"
docker info >/dev/null 2>&1 || die "docker nicht erreichbar (docker info)"
command -v python3 >/dev/null || die "python3 fehlt"
command -v ss >/dev/null || die "ss (iproute2) fehlt"
command -v hf >/dev/null || die "hf (huggingface_hub) fehlt: pip install -U huggingface_hub"
systemctl --user show-environment >/dev/null 2>&1 || die "systemd --user nicht verfuegbar"
echo "OK: $(uname -m), docker $(docker version --format '{{.Server.Version}}' 2>/dev/null)"

SRC="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"

say "Dateien nach $PREFIX"
[ "$DRY" = "1" ] || mkdir -p "$PREFIX"
for f in proxy.py up.sh down.sh start-container.sh panel-start.sh concurrency-test.py stress-test.py; do
    run install -m 0755 "$SRC/files/$f" "$PREFIX/$f"
done

say "Modell $MODEL_REPO -> $PREFIX/model (4,1 GB)"
if [ -f "$PREFIX/model/config.json" ]; then
    echo "bereits vorhanden, uebersprungen"
elif [ "$DRY" = "1" ]; then
    echo "[dry-run] hf download $MODEL_REPO --local-dir $PREFIX/model"
else
    # HF_HUB_DISABLE_XET: Xet haengt auf dem Spark bei 0 B/s; PATH=/usr/bin
    # stellt sicher, dass ein Python mit huggingface_hub genutzt wird.
    PATH=/usr/bin:$PATH HF_HUB_DISABLE_XET=1 \
        hf download "$MODEL_REPO" --local-dir "$PREFIX/model"
fi

say "Docker-Image $IMAGE (28,9 GB)"
if docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "bereits vorhanden"
else
    run docker pull "$IMAGE"
fi

say "systemd-Unit"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_FILE="$UNIT_DIR/cohere-asr.service"
if [ "$DRY" = "1" ]; then
    echo "[dry-run] $UNIT_FILE schreiben (PREFIX=$PREFIX, GPU_UTIL=$GPU_UTIL)"
else
    mkdir -p "$UNIT_DIR"
    sed -e "s|@PREFIX@|$PREFIX|g" -e "s|@GPU_UTIL@|$GPU_UTIL|g" \
        -e "s|@MAX_SEQS@|$MAX_SEQS|g" \
        "$SRC/systemd/cohere-asr.service.in" > "$UNIT_FILE"
    systemctl --user daemon-reload
    echo "$UNIT_FILE geschrieben"
fi

say "Lane-Watchdog"
WATCHDOG="$HOME/bin/lane-watchdog.sh"
if [ "$DRY" = "1" ]; then
    echo "[dry-run] $WATCHDOG + lane-watchdog.service/.timer installieren"
else
    mkdir -p "$HOME/bin"
    install -m 0755 "$SRC/files/lane-watchdog.sh" "$WATCHDOG"
    sed -e "s|@WATCHDOG@|$WATCHDOG|g" "$SRC/systemd/lane-watchdog.service.in" > "$UNIT_DIR/lane-watchdog.service"
    sed -e "s|@PREFIX@|$PREFIX|g" "$SRC/systemd/lane-watchdog.timer.in" > "$UNIT_DIR/lane-watchdog.timer"
    systemctl --user daemon-reload
    systemctl --user enable --now lane-watchdog.timer
fi

if ss -lptn 'sport = :8000' 2>/dev/null | grep -q LISTEN; then
    if curl -sf -m 3 http://127.0.0.1:8000/v1/models 2>/dev/null | grep -q '"cohere"'; then
        echo "Hinweis: :8000 wird bereits von dieser Cohere-Lane gehalten."
    else
        echo "WARNUNG: :8000 ist belegt (Voxtral/Parakeet). Erst dort stoppen."
    fi
fi

if [ "$DO_START" = "1" ]; then
    say "Start"
    run systemctl --user start --no-block cohere-asr.service
    if [ "$DRY" = "1" ]; then
        echo "[dry-run] warte auf /v1/models bis 180 s, dann smoke-test.sh"
    else
        printf 'Warte auf /health'
        for i in $(seq 1 45); do
            if curl -sf -m 3 http://127.0.0.1:8000/v1/models 2>/dev/null | grep -q '"cohere"'; then
                printf ' ready nach %ss\n' "$((i*4))"
                break
            fi
            printf '.'
            sleep 4
            [ "$i" = "45" ] && { echo " TIMEOUT"; docker logs --tail 40 cohere-asr >&2 || true; exit 1; }
        done
        "$SRC/smoke-test.sh" || true
    fi
fi

if [ "$DO_PANEL" = "1" ]; then
    say "Spark-Admin-Panel"
    run python3 "$SRC/panel/patch-panel.py" --prefix "$PREFIX"
fi

cat <<EOF

Fertig. Lane: http://127.0.0.1:8000 (Proxy) -> vLLM 127.0.0.1:8001

  systemctl --user start|stop|restart cohere-asr
  systemctl --user status lane-watchdog.timer   # Selbstheilung alle 60 s
  ./smoke-test.sh
  ./files/concurrency-test.py http://127.0.0.1:8000 20
  ./files/stress-test.py --seconds 30        # Lasttest inkl. LLM-Lane

  Transkription mit Wort-Timestamps:
  curl -s localhost:8000/v1/audio/transcriptions \\
    -F model=beliebig -F language=de \\
    -F response_format=verbose_json -F 'timestamp_granularities[]=word' \\
    -F file=@audio.wav
EOF
