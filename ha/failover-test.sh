#!/usr/bin/env python3
"""Failover-Test gegen die HA-VIP.

    ./failover-test.sh --vip 192.168.188.50 --seconds 120 --concurrency 8

Feuert parallel Diktate gegen http://<vip>:8000 und zaehlt Erfolge, saubere
503er (erwartet, wenn ein Knoten rausfaellt) und abgerissene Verbindungen.
Waehrend der Laufzeit auf einem Knoten die Lane stoppen:

    systemctl --user stop cohere-asr      # gleicher Knoten wie getestet

Bewertung: abgerissene Verbindungen = 0, Erfolgsquote + 503 = 100 %.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import pathlib
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

AUDIO_DEFAULT = "/home/owc/cohere-asr/stress-audio/stress-12s.wav"


def post(url: str, path: str, model: str, timeout: float) -> dict:
    boundary = uuid.uuid4().hex
    data = pathlib.Path(path).read_bytes()
    ctype = mimetypes.guess_type(path)[0] or "audio/wav"
    body = b"".join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'.encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\nde\r\n'.encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\nverbose_json\r\n'.encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{pathlib.Path(path).name}"\r\n'
        f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    req = urllib.request.Request(url + "/v1/audio/transcriptions", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            json.load(r)
            return {"ok": True, "status": r.status, "latency": time.monotonic() - t0, "err": None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "latency": time.monotonic() - t0,
                "err": e.read()[:120].decode("utf-8", "replace")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": 0, "latency": time.monotonic() - t0,
                "err": f"{type(e).__name__}: {e}"[:120]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vip", required=True, help="VIP des HAProxy, z.B. 192.168.188.50")
    ap.add_argument("--port", default=8000, type=int)
    ap.add_argument("--seconds", default=120, type=float)
    ap.add_argument("--concurrency", default=8, type=int)
    ap.add_argument("--audio", default=AUDIO_DEFAULT)
    ap.add_argument("--timeout", default=300, type=float)
    args = ap.parse_args()

    url = f"http://{args.vip}:{args.port}"
    print(f"Ziel {url} | {args.concurrency} parallel | {args.seconds:.0f}s")
    print("Waehrend des Laufs auf einem Knoten: systemctl --user stop cohere-asr\n")

    results: list[dict] = []
    lock = threading.Lock()
    deadline = time.monotonic() + args.seconds

    def worker(i: int):
        model = ["cohere", "voxtral", "whisper-1"][i % 3]
        while time.monotonic() < deadline:
            r = post(url, args.audio, model, args.timeout)
            with lock:
                results.append(r)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(args.concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [r for r in results if r["ok"]]
    s503 = [r for r in results if r["status"] == 503]
    broken = [r for r in results if r["status"] == 0]
    lat = sorted(r["latency"] for r in ok)

    def pct(p):
        if not lat:
            return None
        return lat[min(len(lat) - 1, int(round(p / 100 * (len(lat) - 1))))]

    print(f"\nAnfragen: {len(results)}")
    print(f"  ok        : {len(ok)} ({100 * len(ok) / max(1, len(results)):.1f} %)")
    print(f"  503       : {len(s503)}  (Knoten war waehrend des Failovers weg)")
    print(f"  abgerissen: {len(broken)}  <- muss 0 sein")
    if lat:
        print(f"  Latenz    : p50 {pct(50):.2f}s  p95 {pct(95):.2f}s  max {lat[-1]:.2f}s")
    errs = sorted({r["err"] for r in broken if r["err"]})
    for e in errs[:3]:
        print("  Fehler:", e)

    return 0 if not broken else 1


if __name__ == "__main__":
    sys.exit(main())
