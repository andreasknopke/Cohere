# Cohere-Karte im Spark-Admin-Panel

Das Panel (`~/voxtral-setup/spark_admin/app.py`, Port 9001) beschreibt alle Lanes in
`MANAGED_SERVICES`. Die Cohere-Lane ist eine **User-Unit** — Start/Stop im Panel wirken auf
`cohere-asr.service`, also auf dieselbe Quelle wie `systemctl --user`.

## Automatisch

```bash
python3 panel/patch-panel.py                 # nimmt ~/voxtral-setup/spark_admin/app.py
python3 panel/patch-panel.py --prefix /opt/cohere-asr --no-restart
```

Das Skript

- fügt den Eintrag hinter `"parakeet"` (Fallback: hinter `"voxtral"`) ein,
- ist idempotent (existiert `"cohere": {` bereits, ändert es nichts),
- legt ein Backup `app.py.bak-cohere-<Zeitstempel>` an,
- prüft die Syntax und spielt bei Fehlern das Backup zurück,
- startet `spark-admin` neu (außer `--no-restart`).

Danach im Browser neu laden — die Karte erscheint zwischen Parakeet und den Qwen-Lanes.

## Manuell

Eintrag in `MANAGED_SERVICES` (Pfade anpassen):

```python
"cohere": {
    "scope": "user",
    "service": "cohere-asr",
    "container": "cohere-asr",
    "container_check": "cohere-asr",
    "label": "Cohere Transcribe 2.0 (ASR, :8000 statt Voxtral)",
    "port": 8000,
    "health_url": "http://127.0.0.1:8000/v1/models",
    "health_headers": {},
    "health_expect": "cohere",
    "start_script": "/home/owc/cohere-asr/panel-start.sh",
    "stop_command": "systemctl --user stop cohere-asr.service",
    "config_files": [
        {"id": "cohere-start", "label": "start-container.sh",
         "path": "/home/owc/cohere-asr/start-container.sh", "format": "shell"},
    ],
},
```

## Warum diese Felder

- **`health_expect: "cohere"` auf `/v1/models`** — Voxtral und Parakeet beantworten `/health`
  ebenfalls mit 200. Nur der Modellname im Rumpf unterscheidet die drei Lanes auf `:8000`.
- **`container_check`** verhindert, dass die Karte grün wird, wenn eine fremde Lane antwortet.
- **`start_script` statt `service`-Start** — der Panel-Start bricht nach 180 s ab, der Kaltstart
  dauert ~90–110 s. `panel-start.sh` startet die Unit detached (`systemctl --user start --no-block`)
  und kehrt sofort zurück; die Karte zeigt während des Boots „Container läuft, HTTP noch nicht".
- **`stop_command`** ruft die Unit, damit Container **und** Proxy verschwinden (ExecStop = `down.sh`).

## Prüfen ohne Browser

```bash
cd ~/voxtral-setup/spark_admin
python3 -c "
import sys, asyncio; sys.path.insert(0,'.')
import app
p = asyncio.run(app.build_service_payload())
print(next(s for s in p if s['key']=='cohere'))
print(app.perform_service_action('cohere','stop'), app.perform_service_action('cohere','start'))
"
```

Erwartet: `status.active_state = active`, `http.ok = true`, `container_running = true`.
`sub_state = exited` ist bei `Type=oneshot` + `RemainAfterExit=yes` korrekt.
