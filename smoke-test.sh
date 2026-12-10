#!/bin/bash
# Kurzer Funktionstest der laufenden Lane: /v1/models + 3 parallele Transkriptionen
# mit absichtlich fremden Modellnamen.
set -u
BASE=${BASE:-http://127.0.0.1:8000}
DIR=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)

printf 'GET %s/v1/models -> ' "$BASE"
code=$(curl -s -m 10 -o /tmp/cohere-models.json -w '%{http_code}' "$BASE/v1/models" || true)
echo "$code"
if [ "$code" != "200" ]; then
    echo "FEHLER: /v1/models antwortet $code" >&2
    exit 1
fi
grep -q '"cohere"' /tmp/cohere-models.json || { echo "FEHLER: Modell 'cohere' nicht gelistet" >&2; exit 1; }

python3 "$( [ -f "$DIR/concurrency-test.py" ] && echo "$DIR/concurrency-test.py" \
          || echo "$DIR/files/concurrency-test.py" )" "$BASE" 3 "$@" || exit 1
