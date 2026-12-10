#!/usr/bin/env python3
"""Fuegt die Cohere-Karte in MANAGED_SERVICES des Spark-Admin-Panels ein.

    ./patch-panel.py [--app ~/voxtral-setup/spark_admin/app.py]
                     [--prefix ~/cohere-asr] [--no-restart]

Idempotent: existiert der Schluessel "cohere" bereits, passiert nichts.
Legt vor jeder Aenderung ein Backup an und prueft die Syntax; schlaegt die
Pruefung fehl, wird das Backup zurueckgespielt.
"""
from __future__ import annotations
import argparse
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENTRY = '''    "cohere": {
        # Cohere Transcribe 2.0 (2B, vLLM) als dritte ASR-Alternative auf :8000.
        # Proxy :8000 -> vLLM :8001; der Proxy ersetzt den multipart-Wert `model`,
        # damit Clients mit jedem Modellnamen transkribieren koennen.
        # Start/Stop ueber die User-Unit cohere-asr.service (Container + Proxy):
        # der Kaltstart dauert ~90-110 s, der Panel-Timeout liegt bei 180 s, deshalb
        # startet panel-start.sh die Unit detached.
        "scope": "user",
        "service": "cohere-asr",
        "container": "cohere-asr",
        "container_check": "cohere-asr",   # sonst faerbt :8000 die Voxtral-Karte
        "label": "Cohere Transcribe 2.0 (ASR, :8000 statt Voxtral)",
        "port": 8000,
        "health_url": "http://127.0.0.1:8000/v1/models",
        "health_headers": {},
        "health_expect": "cohere",         # Diskriminator gegen Voxtral/Parakeet auf :8000
        "start_script": "__PREFIX__/panel-start.sh",
        "stop_command": "systemctl --user stop cohere-asr.service",
        "config_files": [
            {
                "id": "cohere-start",
                "label": "start-container.sh",
                "path": "__PREFIX__/start-container.sh",
                "format": "shell",
            },
        ],
    },
'''


def insert_after_dict(raw: str, anchor: str, text: str) -> str | None:
    """Fuegt text hinter den Dict-Eintrag `"anchor": {{...}}` ein."""
    key = f'"{anchor}": {{'
    at = raw.find(key)
    if at < 0:
        return None
    brace = raw.index("{", at)
    depth, i = 0, brace
    while i < len(raw):
        if raw[i] == "{":
            depth += 1
        elif raw[i] == "}":
            depth -= 1
            if depth == 0:
                end = raw.index("\n", i) + 1
                return raw[:end] + text + raw[end:]
        i += 1
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", default=str(Path.home() / "voxtral-setup/spark_admin/app.py"))
    ap.add_argument("--prefix", default=str(Path.home() / "cohere-asr"))
    ap.add_argument("--no-restart", action="store_true")
    args = ap.parse_args()

    app = Path(args.app)
    if not app.is_file():
        print(f"Panel nicht gefunden: {app} — Karte manuell nach panel/README.md einsetzen.", file=sys.stderr)
        return 1

    raw = app.read_text(encoding="utf-8")
    if '"cohere": {' in raw:
        print("Karte ist bereits eingetragen, nichts zu tun.")
        return 0
    if "MANAGED_SERVICES" not in raw:
        print(f"{app} sieht nicht nach dem Spark-Admin-Panel aus (MANAGED_SERVICES fehlt).", file=sys.stderr)
        return 1

    entry = ENTRY.replace("__PREFIX__", args.prefix)
    new = insert_after_dict(raw, "parakeet", entry) or insert_after_dict(raw, "voxtral", entry)
    if new is None:
        print("Anker ('parakeet'/'voxtral') nicht gefunden — bitte manuell einsetzen.", file=sys.stderr)
        return 1

    backup = app.with_name(f"{app.name}.bak-cohere-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(app, backup)
    app.write_text(new, encoding="utf-8")

    try:
        py_compile.compile(str(app), doraise=True)
    except py_compile.PyCompileError as exc:
        shutil.copy2(backup, app)
        print(f"Syntaxpruefung fehlgeschlagen, Backup zurueckgespielt:\n{exc}", file=sys.stderr)
        return 1

    print(f"Karte eingetragen (Backup: {backup.name})")

    if not args.no_restart:
        subprocess.run(["systemctl", "--user", "restart", "spark-admin"], check=False)
        print("Panel neu gestartet — im Browser neu laden.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
