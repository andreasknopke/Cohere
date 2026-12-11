#!/bin/bash
# Cohere Transcribe 2.0 als Diktat-Lane: Container auf :8001, Proxy auf :8000.
# Nur EINE Lane haelt :8000 (Voxtral ODER Parakeet ODER Cohere).
set -u
DIR=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
NAME=${NAME:-cohere-asr}
IMAGE=${IMAGE:-vllm/vllm-openai:cohere-asr-v2}
MODEL_DIR=${MODEL_DIR:-$DIR/model}
GPU_UTIL=${GPU_UTIL:-0.25}      # Anteil der GESAMT-Unified-Memory, nicht des freien Rests
MAX_SEQS=${MAX_SEQS:-256}       # 20 Nutzer gleichzeitig brauchen keine 1024

# Nur ein Start gleichzeitig: Proxy-Heal und systemd-Start koennen sonst
# parallel laufen und sich per `docker rm -f` gegenseitig den Container entfernen.
exec 9>"$DIR/.start.lock"
if ! flock -n 9; then
    echo "Start laeuft bereits (lock), uebersprungen." >&2
    exit 0
fi

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "Image fehlt: $IMAGE (docker pull)" >&2
    exit 1
fi
if [ ! -f "$MODEL_DIR/config.json" ]; then
    echo "Modell fehlt: $MODEL_DIR/config.json" >&2
    exit 1
fi

docker rm -f "$NAME" >/dev/null 2>&1 || true
# Der Daemon gibt den Namen nicht immer sofort frei (rm laeuft asynchron);
# ohne Warten scheitert `docker run` mit "name already in use".
for _ in $(seq 1 40); do
    docker inspect "$NAME" >/dev/null 2>&1 || break
    sleep 0.25
done

docker run -d --name "$NAME" --gpus all --ipc host \
    -p 8001:8000 \
    -v "$MODEL_DIR":/model:ro \
    -v "$HOME/.cache/huggingface:/root/.cache/huggingface" \
    -e VLLM_USE_V2_MODEL_RUNNER=1 \
    -e VLLM_MAX_AUDIO_PREPROCESS_WORKERS=3 \
    -e VLLM_MAX_AUDIO_DECODE_DURATION_S=4000 \
    -e VLLM_MAX_AUDIO_CLIP_FILESIZE_MB=700 \
    -e VLLM_MAX_AUDIO_DECODE_BYTES=536870912 \
    "$IMAGE" /model \
    --served-model-name cohere \
    --trust-remote-code \
    --max-num-seqs "$MAX_SEQS" \
    --max-num-batched-tokens 16384 \
    --gpu-memory-utilization "$GPU_UTIL" \
    --kernel-config '{"ir_op_priority":{"rms_norm":["vllm_c","native"],"fused_add_rms_norm":["vllm_c","native"]}}' \
    --compilation-config '{"custom_ops":["none","+rotary_embedding","+silu_and_mul"],"max_cudagraph_capture_size":1024,"decode_cudagraph_capture_request_sizes":[1,2,4,8,16,24,32,48,64,96,128,192,256,384,512,768,1024]}' \
    >/dev/null || { echo "docker run fehlgeschlagen" >&2; exit 1; }

echo "Container $NAME gestartet (intern :8001, GPU-Anteil $GPU_UTIL)."
