# Cohere Transcribe 2.0 — Diktat-Lane für DGX Spark (GB10)

Installationsrezept für `CohereLabs/cohere-transcribe-2.0-vllm` als **Drop-in-Ersatz für
Voxtral/Parakeet**: gleicher Port (`:8000`), Wort-Timestamps, 20 gleichzeitige Nutzer,
**jeder Modellname** wird akzeptiert.

```
Client ──:8000──> proxy.py ──:8001──> vLLM-Container "cohere-asr" ──> Cohere Transcribe 2.0 (2B)
```

Der Proxy macht zwei Dinge: er ersetzt im multipart-Body das Feld `model` durch den
Serve-Namen `cohere` (vLLM antwortet auf fremde Namen sonst mit 404) und er puffert den
Body mit korrekter `Content-Length`, weil vLLM chunked Uploads nicht verarbeitet.

## Voraussetzungen

- DGX Spark / GB10, **arm64** (das Image `vllm/vllm-openai:cohere-asr-v2` gibt es nur für arm64)
- Docker mit GPU-Zugriff (`docker run --gpus all` funktioniert)
- `python3`, `curl`, `iproute2` (`ss`), `systemd --user`, `hf` (huggingface_hub)
- **~35 GB freier Platz**: Image 28,9 GB + Modell 4,1 GB
- Port **8000 frei** — Voxtral/Parakeet müssen gestoppt sein

## Installation

```bash
git clone https://github.com/andreasknopke/Cohere.git
cd Cohere
./install.sh
```

Das Skript ist idempotent: es prüft die Umgebung, kopiert die Laufzeitdateien,
lädt Modell (4,1 GB) und Image (28,9 GB, nur beim ersten Mal), schreibt die
systemd-User-Unit, startet die Lane und wartet auf `/health`.

**Kaltstart dauert ~90–110 s** (davon Modell-Laden ~2 s, der Rest Encoder-Profiling
und CUDA-Graph-Capture).

### Optionen

```bash
./install.sh --no-start          # nur installieren
./install.sh --panel             # zusätzlich Karte im Spark-Admin-Panel
PREFIX=/opt/cohere-asr ./install.sh
GPU_UTIL=0.35 ./install.sh       # Anteil der GESAMT-Unified-Memory (s. Fallstricke)
```

| Variable | Default | Bedeutung |
|---|---|---|
| `PREFIX` | `~/cohere-asr` | Installationsverzeichnis |
| `IMAGE` | `vllm/vllm-openai:cohere-asr-v2` | Docker-Image |
| `MODEL_REPO` | `CohereLabs/cohere-transcribe-2.0-vllm` | HF-Repo |
| `GPU_UTIL` | `0.25` | `--gpu-memory-utilization` für vLLM |
| `MAX_SEQS` | `256` | `--max-num-seqs` |

## Betrieb

```bash
systemctl --user start cohere-asr      # Container + Proxy
systemctl --user stop  cohere-asr
systemctl --user status cohere-asr
journalctl --user -u cohere-asr -f

./smoke-test.sh                        # /v1/models + 3 parallele Transkriptionen
./files/concurrency-test.py http://127.0.0.1:8000 20   # 20 gleichzeitig
```

Im **Spark-Admin-Panel** erscheint die Karte als
„Cohere Transcribe 2.0 (ASR, :8000 statt Voxtral)" — Start/Stop über dieselbe Unit.
Einrichtung: `python3 panel/patch-panel.py` (siehe `panel/README.md`).

## API

Transkription **mit Wort-Timestamps**:

```bash
curl -s localhost:8000/v1/audio/transcriptions \
  -F model=beliebig \
  -F language=de \
  -F response_format=verbose_json \
  -F 'timestamp_granularities[]=word' \
  -F file=@audio.wav
```

Antwort enthält `text`, `segments`, `words[{word,start,end}]`, `duration`, `language`.

`model` darf **jeder** String sein (`gpt-4o-transcribe`, `voxtral`, `parakeet-de-med`,
`irgendwas-xyz` …) — der Proxy schreibt ihn auf `cohere` um. Damit funktionieren Clients,
die ihre ASR-Lane hart verdrahtet haben, unverändert weiter.

## Gemessene Werte (GB10, 121 GB Unified Memory)

| Szenario | Ergebnis |
|---|---|
| 1 Datei, 12 s, deutsch (medizinisch) | Text wortgleich, 22 Wort-Timestamps, ~0,17 s |
| **20 parallel** | **20/20 ok, 1,15 s Wandzeit** (RTF ~209×) |
| 20 parallel neben der LLM-Lane (:30000) | 20/20 ok, 1,33 s (RTF ~180×) |
| Kaltstart | ~90–110 s, davon Modell-Laden ~2 s |

## Fallstricke

- **`--gpu-memory-utilization` bezieht sich auf die GESAMTE Unified Memory** (121 GB auf dem
  GB10), nicht auf den freien Rest. `0.25` = ~30 GB. Mit paralleler LLM-Lane bleiben ~20 GB frei.
- **Chunked Uploads gehen nicht.** Der Proxy lehnt `Transfer-Encoding: chunked` mit 411 ab
  und puffert bis **300 MB** (`CAP_MB`). Genug für Diktat, nicht für sehr lange Meetings.
- **Nur eine ASR-Lane pro Host.** Voxtral, Parakeet und Cohere wollen alle `:8000`.
  `up.sh` bricht ab, wenn der Port belegt ist; im Panel verhindert `health_expect: "cohere"`
  auf `/v1/models`, dass eine fremde Lane die Cohere-Karte grün färbt.
- **HF-Downloads:** `HF_HUB_DISABLE_XET=1` setzen (Xet hängt auf dem Spark bei 0 B/s),
  und `PATH=/usr/bin:$PATH`, falls ein venv-`python3` ohne `huggingface_hub` davorsteht.
  `install.sh` erledigt beides.
- **Erststart ohne Image** braucht 28,9 GB Download — vorher `df -h` prüfen.

## Repo-Struktur

```
install.sh                    Installation (ein Kommando, idempotent)
smoke-test.sh                 Funktionstest der laufenden Lane
files/proxy.py                :8000 -> :8001, Modellnamen-Rewrite
files/up.sh  files/down.sh    Lane hoch/runter
files/start-container.sh      docker run mit den vLLM-Parametern
files/panel-start.sh          detached Start fürs Admin-Panel (180-s-Timeout)
files/concurrency-test.py     N parallele Transkriptionen
systemd/cohere-asr.service.in Unit-Template (@PREFIX@, @GPU_UTIL@)
panel/patch-panel.py          Karte in MANAGED_SERVICES eintragen
```

## Deinstallation

```bash
systemctl --user stop cohere-asr
systemctl --user disable cohere-asr
rm ~/.config/systemd/user/cohere-asr.service
rm -rf ~/cohere-asr
docker rmi vllm/vllm-openai:cohere-asr-v2     # 28,9 GB
```
