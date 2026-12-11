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
GPU_UTIL=0.30 ./install.sh       # Anteil der GESAMT-Unified-Memory (s. Fallstricke)
```

| Variable | Default | Bedeutung |
|---|---|---|
| `PREFIX` | `~/cohere-asr` | Installationsverzeichnis |
| `IMAGE` | `vllm/vllm-openai:cohere-asr-v2` | Docker-Image |
| `MODEL_REPO` | `CohereLabs/cohere-transcribe-2.0-vllm` | HF-Repo |
| `GPU_UTIL` | `0.18` | `--gpu-memory-utilization` für vLLM (Anteil der *gesamten* Unified Memory) |
| `MAX_SEQS` | `64` | `--max-num-seqs` |

`MAX_SEQS 64` und `GPU_UTIL 0.18` sind die Produktionswerte: der Durchsatz sättigt bei
~48 req/s, höhere Werte kosten nur KV-Reservierung. Mit 0.18 bleiben neben einer
LLM-Lane ~40 GB frei statt ~20 GB.

## Betrieb

```bash
systemctl --user start cohere-asr      # Container + Proxy
systemctl --user stop  cohere-asr
systemctl --user status cohere-asr
journalctl --user -u cohere-asr -f

./smoke-test.sh                        # /v1/models + 3 parallele Transkriptionen
./files/concurrency-test.py http://127.0.0.1:8000 20   # 20 gleichzeitig

systemctl --user status lane-watchdog.timer   # Selbstheilung (alle 60 s)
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

Einzel-Stream und Parallelitaet, 12 s Diktat-Audio, deutsch:

| Parallel | p50 | p95 | p99 | Durchsatz | RTF |
|---|---|---|---|---|---|
| 1 | 0,16 s | 0,17 s | 0,18 s | 6,0 req/s | 72× |
| 8 | 0,28 s | 0,31 s | 0,32 s | 28,0 req/s | 335× |
| 16 | 0,42 s | 0,48 s | 0,50 s | 37,0 req/s | 444× |
| 32 | 0,68 s | 0,76 s | 0,78 s | 45,7 req/s | 548× |
| 64 | 1,30 s | 2,17 s | 2,41 s | 47,9 req/s | 575× |
| 128 | 2,35 s | 2,49 s | 2,54 s | 53,6 req/s | 643× |

Lange Diktate und Mischlast mit einer LLM-Lane auf derselben GPU:

| Szenario | p50 | Durchsatz | RTF | LLM parallel |
|---|---|---|---|---|
| 120 s Audio, 16 parallel | 3,34 s | 4,45 req/s | 534× | — |
| 300 s Audio, 64 parallel | 40,3 s | 1,36 req/s | 408× | — |
| 300 s Audio, 96 parallel | 78,4 s | 1,09 req/s | 326× | 90 tok/s |
| 12 s, 32 parallel + LLM 8 | 1,96 s | 15,5 req/s | 185× | 134 tok/s |
| 12 s, 16 parallel + LLM 8 (Dauerlast) | 1,15 s | 13,1 req/s | 157× | 145 tok/s |
| 120 s, 16 parallel + LLM 16 | 8,04 s | 1,5 req/s | 180× | 144 tok/s |
| 12 s × 16 **+ 1 Langdiktat 120 s** | live 0,54 s · lang 1,06 s | 31,1 req/s | 474× | — |
| 12 s × 16 **+ 1 Langdiktat 300 s** | live 0,52 s · lang 1,26 s | 25,9 req/s | 527× | — |
| 900 s (15 min) Einzelstream | 1,93 s | — | 467× | — |

Kaltstart ~90–110 s (Modell-Laden ~2 s, Rest Encoder-Profiling und CUDA-Graphs).

### Lange Diktate: eine Engine reicht

Ein Langdiktat neben laufendem Live-Betrieb kostet die Live-Nutzer **0,1 s im Median und
0,4 s am p99** (16 Live-Streams, 12 s Audio):

| Szenario | live p50 | live p95 | live p99 | Langdiktat |
|---|---|---|---|---|
| ohne Langdiktat | 0,42 s | 0,48 s | 0,50 s | — |
| + 1 × 120 s fortlaufend | 0,54 s | 0,66 s | 0,67 s | 1,06 s |
| + 1 × 300 s fortlaufend | 0,52 s | 0,90 s | 0,91 s | 1,26 s |

**Eine eigene Engine für Langdiktate lohnt nicht.** Sie würde einen zweiten Satz Gewichte,
CUDA-Graphs und einen eigenen KV-Block brauchen — bei geteilter Unified Memory genau der
Speicher, der neben einer LLM-Lane fehlt. `--max-num-seqs 1` nimmt dem Langdiktat außerdem
das Batching: aktuell läuft es im selben Schritt wie die Live-Requests (300 s Audio in
1,26 s). Ohne MIG/Partitionierung bekommt ein zweiter Container keine eigenen SMs, nur
Scheduling-Overhead. Die Warteschlange im Client (ein Langdiktat zur Zeit) ist der richtige
Ort für die Serialisierung.

Bis 900 s (15 min) am Stück läuft ein Diktat durch, letzter Timestamp bei 899,5 s — kein
Abschneiden. Der KV-Cache ist die Grenze für *viele lange* Diktate gleichzeitig:
bei `GPU_UTIL 0.18` sind es 21 gleichzeitige Requests mit voller 512-Token-Länge.

### Langdiktate als Hintergrundlast

Lange Diktate dürfen warten — das nutzt der Proxy mit einem Prioritäts-Gate
(`LONG_GATE=1`, Standard): Audio über `LONG_AUDIO_SEC` (Default 60 s) wird
zurückgehalten, solange die Engine beschäftigt ist (`vllm:num_requests_running > 0`
aus `/metrics`), und erst in einer Lücke freigegeben. Nach `LONG_PATIENCE`
Sekunden (Default 30) geht es trotzdem raus, damit nichts verhungert. Die
Wartezeit steht als Header `X-Cohere-Gate-Wait` in der Antwort.

Gemessen (16 bzw. 64 Live-Streams à 12 s + 1 Langdiktat à 300 s):

| Last | live p99 ohne Gate | live p99 mit Gate | Langdiktat p50 |
|---|---|---|---|
| 16 Live | 0,91 s | 0,93 s | 1,26 s → 1,31 s |
| 64 Live | 2,33 s | 2,32 s | 1,3 s → 7,7 s (nur 11 statt ~60 fertig) |

**Ehrlich: für die Live-Latenz bringt das Gate nichts Messbares** — ein einzelnes
Langdiktat kostet ohnehin nur ~0,4 s am p99. Sein Wert liegt woanders: die Engine
sieht Lang-Audio nur noch in Lücken, der Speicherspitzen-Pegel bleibt planbar, und
mit `LONG_PATIENCE=3600` werden Langdiktate komplett zur Nacht-/Idle-Arbeit
(Queue im Client bleibt Voraussetzung).

## Betriebssicherheit

- **`Restart=on-failure`** in der Unit (Cohere) bzw. `Restart=always` in der LLM-Lane.
  Vorher stand die LLM-Lane auf `Restart=no` — nach einem OOM blieb sie tot.
- **`lane-watchdog.timer`** prüft alle 60 s beide Lanes (`/v1/models` bzw. `/health`)
  und startet die Unit neu, wenn eine nicht antwortet. Regeln gegen Flapping: erst beim
  **zweiten** Fehlschlag, maximal 3 Restarts pro Lane und Stunde, keine Eingriffe im
  Zustand `activating` (Kaltstart dauert ~110 s).
- Ein toter Proxy bei laufendem Container ist der typische stille Ausfall (die Unit bleibt
  `active`). Getestet: Proxy `kill -9` → Watchdog erkennt es nach 2 Zyklen, startet die
  Unit, Lane nach ~2 min wieder gesund.

```bash
systemctl --user status lane-watchdog.timer
journalctl --user -u lane-watchdog.service -f
~/bin/lane-watchdog.sh --dry-run
```

## Zwei Knoten (Ausfallschutz + Lastverteilung)

Für den Betrieb mit zwei GB10-Knoten liegt unter [`ha/`](ha/README.md) das komplette
Setup: ConnectX-7-Direktlink, HAProxy mit Health-Check auf `/v1/models` (erkennt
„Engine antwortet", nicht nur „Port offen") und keepalived-VIP, sodass die Clients
weiter **eine** Adresse auf Port 8000 ansprechen.

```bash
# je Knoten, Adressen sind Pflichtargumente (keine Defaults im Repo):
sudo ./ha/install-ha.sh --role master --self-lan <LAN-A> --peer-lan <LAN-B> \
     --vip <VIP> --iface <LAN-IFACE>
./ha/failover-test.sh --vip <VIP> --seconds 120
```

## Stresstest

```bash
./files/stress-test.py --seconds 30                  # Standardplan, mit LLM-Lane
./files/stress-test.py --phases "64x300x16@45"       # c x audio x llm[@sekunden]
./files/stress-test.py --no-llm --plan quick
```

Pro Phase: Erfolgsquote, Statuscodes, p50/p95/p99, req/s, RTF, LLM-tok/s,
`MemAvailable` min, GPU-Auslastung/Takt/Temperatur, Container-RestartCount
und Xid-Zähler. Ergebnisse als JSON unter `stress-<ts>/`.

**Befunde aus dem Lasttest (Dez 2026, GB10 mit LLM-Lane auf :30000):**

- **Accept-Backlog war der Engpass, nicht die GPU.** `socketserver.TCPServer`
  hat `request_queue_size = 5`. Bei 128 gleichzeitigen Verbindungen antwortete
  der Kernel mit RST: 84 % Erfolg, 265 × `Connection reset by peer`. Nach dem
  Fix (`request_queue_size = 512`) 128 gleichzeitig → **100 %**, 53,6 req/s.
- **Kein Speicherleck.** Nach Dauerlast (2 × 120 s, 3.265 Requests) erholt sich
  `MemAvailable` wieder auf 19,6 GB. Der Speicher wird nicht dauerhaft belegt.
- **Aber: Lange Audios sind der Speicher-Hebel.** 64 × 300 s Audio drückten
  `MemAvailable` auf 0,9 GB (Container seit 19 h up). Frisch gestartet liegt
  dasselbe Szenario bei 8,2 GB. Für Produktion heißt das: `GPU_UTIL` niedriger
  setzen (0,15 statt 0,25) oder gleichzeitige Lang-Audios begrenzen.
- **`pkill -f "<pfad>/proxy.py"` war gefährlich.** Das Muster trifft jeden
  Prozess, dessen Kommandozeile den Pfad enthält — inklusive der aufrufenden
  Shell und Panel-Probes; ein `systemctl restart` hat sich damit selbst
  abgeschossen. `down.sh` beendet jetzt gezielt die PID aus `proxy.pid`
  (Fallback: Besitzer von `:8000`, geprüft gegen `proxy.py`).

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
