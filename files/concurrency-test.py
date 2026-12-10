#!/usr/bin/env python3
"""Nebenlaeufigkeits-Test der Cohere-Lane: N parallele Transkriptionen.

Nutzung:  ./concurrency-test.py [BASE_URL] [N] [AUDIO ...]
Ohne AUDIO wird ein kurzer Testton erzeugt (nur Lane-/Parallelitaets-Test,
kein Qualitaetsvergleich).
"""
from __future__ import annotations
import json, math, os, struct, sys, tempfile, time, urllib.request, uuid, mimetypes, pathlib, wave
from concurrent.futures import ThreadPoolExecutor

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 20
FILES = sys.argv[3:]
MODELS = ["gpt-4o-transcribe", "whisper-1", "voxtral", "parakeet-de-med", "cohere", "irgendwas"]


def synth_wav(seconds: float = 3.0) -> str:
    """Erzeugt einen kurzen Sprach-aehnlichen Testton, damit Upload+Decode getestet werden."""
    path = os.path.join(tempfile.gettempdir(), "cohere-lane-test.wav")
    rate = 16000
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(int(rate * seconds)):
            t = i / rate
            # 3 Formanten frei erfunden, nur fuer einen nicht-trivialen Decoder-Pfad
            v = (0.3 * math.sin(2 * math.pi * 140 * t)
                 + 0.2 * math.sin(2 * math.pi * 700 * t)
                 + 0.1 * math.sin(2 * math.pi * 1200 * t))
            frames += struct.pack("<h", int(max(-1.0, min(1.0, v)) * 20000))
        w.writeframes(bytes(frames))
    return path


if not FILES:
    FILES = [synth_wav()]
    print(f"Kein Audio angegeben, nutze generierten Testton: {FILES[0]}")
    print("(Testton ohne Sprache — words=0 in der Antwort ist dabei erwartet)")


def post(i: int):
    path = FILES[i % len(FILES)]
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []

    def field(name, value):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())

    field("model", MODELS[i % len(MODELS)])
    field("language", "de")
    field("response_format", "verbose_json")
    field("timestamp_granularities[]", "word")
    data = pathlib.Path(path).read_bytes()
    ctype = mimetypes.guess_type(path)[0] or "audio/wav"
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{pathlib.Path(path).name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)

    req = urllib.request.Request(f"{BASE}/v1/audio/transcriptions", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            d = json.load(r)
        dt = time.monotonic() - t0
        return (i, True, dt, len((d.get("words") or [])), len(d.get("text") or ""), None)
    except Exception as exc:  # noqa: BLE001
        return (i, False, time.monotonic() - t0, 0, 0, str(exc)[:120])


t_start = time.monotonic()
with ThreadPoolExecutor(max_workers=N) as pool:
    results = list(pool.map(post, range(N)))
wall = time.monotonic() - t_start

ok = [r for r in results if r[1]]
lat = sorted(r[2] for r in ok)
print(f"{len(ok)}/{N} erfolgreich | Wandzeit {wall:.2f}s")
if lat:
    print(f"Latenz: min {lat[0]:.2f}s  median {lat[len(lat)//2]:.2f}s  max {lat[-1]:.2f}s")
    print(f"Wort-Timestamps: {sum(1 for r in ok if r[3] > 0)}/{len(ok)} Antworten mit words")
for r in results:
    if not r[1]:
        print("FEHLER:", r[5])
