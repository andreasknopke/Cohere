# Cohere-Diktat-Lane: zwei Knoten, ein Endpunkt

Ziel: zwei GIGABYTE AI TOP ATOM (GB10, 128 GB), per **ConnectX-7 (QSFP, 200 Gb/s)**
direkt verbunden, davor ein HAProxy mit keepalived-VIP. Clients sprechen **eine**
Adresse an (`http://<VIP>:8000`) — kein Client muss angepasst werden.

```
Clients ──► VIP :8000 (VRRP, wandert) ──► HAProxy (auf beiden Knoten)
                                             ├── node-a:8000  (lokaler Cohere-Proxy)
                                             └── node-b:8000  (lokaler Cohere-Proxy)
                                                        └── vLLM :8001 je Knoten
```

Warum das für die Diktate reicht: ASR ist zustandslos, jede Anfrage ist unabhängig.
Active/active ohne Sticky Sessions. Ein Knoten, der gerade seine Engine neu startet,
wird nach zwei fehlgeschlagenen Health-Checks (≈ 1–2 s) aus dem Backend genommen.

**VRRP läuft über das LAN (10 GbE), nicht über den CX-7-Link** — VRRP braucht ein
L2-Segment. Der CX-7-Link ist die Datenstrecke (Modell-Sync, später ggf. Tensor-Parallel).

## 1. Voraussetzungen auf beiden Knoten

- Cohere-Lane nach dem Hauptrezept installiert (`./install.sh`), Port `:8000` lokal,
  `GPU_UTIL 0.18`, `MAX_SEQS 64`, Watchdog aktiv.
- Beide Knoten mit **identischem** Image und Modell (`docker image ls`, `model/config.json`).
- `sudo` für HAProxy/keepalived; die Lane selbst bleibt eine User-Unit.

## 2. CX-7-Direktverbindung

Ein QSFP-Kabel zwischen den beiden Atomen (200 Gb/s DAC oder optisch). Auf beiden
Seiten dasselbe Kommando mit eigener IP:

```bash
sudo ./setup-cx7-link.sh --iface <cx7-interface> --ip 10.10.10.1/30
# Gegenseite: --ip 10.10.10.2/30
```

Danach prüfen: `ping 10.10.10.2`, `iperf3 -c 10.10.10.2` (erwartet 170–190 Gb/s),
`ip -d link show <iface>` (MTU 9000).

Das Interface findet man mit `ip -br link` bzw. `ls /sys/class/infiniband` /
`ibdev2netdev`; auf den Atomen heißen die CX-7-Ports typischerweise `enp1s0f0np0`
und `enp1s0f1np1`. **Im Script gibt es keine festen Namen** — alles per Argument.

## 3. VIP und Loadbalancer

Auf **jedem** Knoten einmal, mit den echten LAN-Adressen:

```bash
# Knoten A
sudo ./install-ha.sh --role master \
  --self-lan 192.168.188.21 --peer-lan 192.168.188.22 \
  --vip 192.168.188.50 --iface end0

# Knoten B
sudo ./install-ha.sh --role backup \
  --self-lan 192.168.188.22 --peer-lan 192.168.188.21 \
  --vip 192.168.188.50 --iface end0
```

Das Script

- installiert `haproxy` und `keepalived` (apt), falls nötig,
- rendert `haproxy.cfg` und `keepalived.conf` aus den Templates,
- erzeugt ein zufälliges VRRP-Passwort (nicht im Repo),
- setzt `net.ipv4.ip_nonlocal_bind=1` (HAProxy darf die VIP binden, bevor sie da ist),
- prüft `haproxy -c` und startet beide Dienste.

Die IPs sind bewusst **keine Defaults** — ohne `--self-lan/--peer-lan/--vip` bricht
das Script ab, statt mit geratenen Adressen zu laufen.

## 4. Health-Check und Verhalten

- Check: `GET /v1/models`, erwartet `"cohere"` im Rumpf — erkennt „Engine antwortet",
  nicht nur „Port offen".
- `fall 2`, `inter 2s` → ein toter Knoten fliegt nach ~2 s raus; `rise 2` bringt ihn zurück.
- `balance leastconn`, `maxconn 64` je Backend (entspricht `MAX_SEQS`).
- `timeout client/server 1800s` für lange Uploads.
- Kein Request-Buffering im LB: reißt ein Knoten mitten im Upload ab, antwortet HAProxy
  mit 503, der Client wiederholt. Mit zwei Knoten ist das die Ausnahme.

## 5. Failover testen (vor dem Produktivbetrieb)

```bash
./failover-test.sh --vip 192.168.188.50 --seconds 120
```

Das Script feuert parallel Diktate gegen die VIP und verlangt:

1. **Engine-Neustart auf A** während der Last → 0 Client-Fehler erwartet,
   höchstens einzelne 503 auf dem Request, der gerade lief.
2. **Knoten A hart aus** (Strom/`systemctl stop cohere-asr`) → VIP wandert,
   Clients bedienen weiter über B.
3. Nach dem Zurückkommen von A: `rise 2` → wieder im Backend.

## 6. Rollout eines neuen Modells

Immer erst auf B, dann auf A — nie beide gleichzeitig:

```bash
# auf B
docker pull ... && systemctl --user restart cohere-asr    # HAProxy nimmt B raus
# prüfen, dann auf A
```

Während B neu startet, bedient A; während A neu startet, bedient B.
