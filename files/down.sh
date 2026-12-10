#!/bin/bash
# Stoppt die Cohere-Lane (Proxy :8000 + Container). Idempotent.
set -u
DIR=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)

pkill -f "$DIR/proxy.py" 2>/dev/null
pkill -f "cohere-asr/proxy.py" 2>/dev/null
docker rm -f cohere-asr >/dev/null 2>&1
echo "Cohere-Lane gestoppt."
