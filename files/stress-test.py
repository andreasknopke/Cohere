#!/usr/bin/env python3
"""Stresstest der Cohere-ASR-Lane, optional parallel mit Last auf der LLM-Lane.

  ./stress-test.py                       # Standardplan (~4 min)
  ./stress-test.py --seconds 60          # laengere Phasen
  ./stress-test.py --llm-url http://127.0.0.1:30000
  ./stress-test.py --no-llm

Gemessen wird je Phase: Erfolgsquote, Statuscodes, Latenz-Perzentile,
Durchsatz, RTF (Audio-Sekunden je Wandzeit-Sekunde), LLM-tok/s, dazu
Systemwerte (MemAvailable, GPU-Takt/Auslastung/Temperatur) und ob die
Lanes die Phase ueberleben (Health, Container-RestartCount, Xid-Zaehler).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

AUDIO_DIR = Path("/home/owc/cohere-asr/stress-audio")
# Prompt-Text fuer die LLM-Last: eingebaut, damit der Test nicht von einer
# grossen Korpusdatei abhaengt (und der Lifecycle-Guard sie nicht scannen muss).
TEXT = ("Befund: Knotenschwellung links, kein Restvolumen palpabel. Sonographie der Schilddr\u00fcse "
        "mit homogenem Echo, keine suspekten Knoten. Labor- und Tumormarker vom 4.6.2026 wurden "
        "als Anlage beigefuegt. Empfehlung: Verlaufskontrolle in sechs Monaten, bei Beschwerden "
        "frueher. ")
MODELS = ["cohere", "voxtral", "gpt-4o-transcribe", "irgendwas-xyz", "whisper-1"]


def pct(values, p):
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]


def mem_available_gb() -> float | None:
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return None


def gpu_sample() -> dict:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,clocks.current.sm,temperature.gpu,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
        util, clock, temp, power = [x.strip() for x in out.split(",")]
        return {"util": util, "clock_mhz": clock, "temp_c": temp, "power_w": power}
    except Exception:
        return {}


def docker_stat(name: str) -> dict:
    try:
        out = subprocess.run(["docker", "stats", "--no-stream", "--format",
                              "{{.CPUPerc}}|{{.MemUsage}}", name],
                             capture_output=True, text=True, timeout=15).stdout.strip()
        if "|" in out:
            cpu, mem = out.split("|", 1)
            return {"cpu": cpu.strip(), "mem": mem.strip()}
    except Exception:
        pass
    return {}


def container_restarts(name: str) -> int | None:
    try:
        out = subprocess.run(["docker", "inspect", "-f", "{{.RestartCount}}", name],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return int(out)
    except Exception:
        return None


def container_running(name: str) -> bool:
    try:
        out = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return out == "true"
    except Exception:
        return False


def xid_count() -> int | None:
    """Zaehlt NVRM-Xid-Meldungen im Kernel-Log (None, wenn nicht lesbar)."""
    try:
        out = subprocess.run(["dmesg", "-T"], capture_output=True, text=True, timeout=10).stdout
        return len(re.findall(r"Xid", out))
    except Exception:
        return None


def health(url: str, timeout=5) -> int:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def post_asr(base: str, audio: Path, timeout: float) -> dict:
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("model", random.choice(MODELS)), ("language", "de"),
                        ("response_format", "verbose_json"), ("timestamp_granularities[]", "word")):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    data = audio.read_bytes()
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{audio.name}\"\r\n"
                 f"Content-Type: audio/wav\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(base.rstrip("/") + "/v1/audio/transcriptions", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.load(r)
            dt = time.monotonic() - t0
            return {"ok": True, "status": r.status, "latency": dt,
                    "words": len(payload.get("words") or []), "err": None}
    except urllib.error.HTTPError as e:
        body = e.read()[:200].decode("utf-8", "replace")
        return {"ok": False, "status": e.code, "latency": time.monotonic() - t0, "words": 0, "err": body}
    except Exception as e:  # Timeout, ConnectionRefused, ...
        return {"ok": False, "status": 0, "latency": time.monotonic() - t0, "words": 0,
                "err": f"{type(e).__name__}: {e}"[:200]}


def post_llm(base: str, prompt: str, max_tokens: int, timeout: float,
             reasoning_effort: str = "") -> dict:
    req_body = {"model": "qwen", "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens, "temperature": 0.6}
    if reasoning_effort:
        req_body["reasoning_effort"] = reasoning_effort
    body = json.dumps(req_body).encode()
    req = urllib.request.Request(base.rstrip("/") + "/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.load(r)
            dt = time.monotonic() - t0
            usage = d.get("usage") or {}
            return {"ok": True, "status": r.status, "latency": dt,
                    "tokens": usage.get("completion_tokens", 0),
                    "prompt_tokens": usage.get("prompt_tokens", 0), "err": None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "latency": time.monotonic() - t0, "tokens": 0,
                "prompt_tokens": 0, "err": e.read()[:200].decode("utf-8", "replace")}
    except Exception as e:
        return {"ok": False, "status": 0, "latency": time.monotonic() - t0, "tokens": 0,
                "prompt_tokens": 0, "err": f"{type(e).__name__}: {e}"[:200]}


class Sampler(threading.Thread):
    def __init__(self, container: str, interval=1.0):
        super().__init__(daemon=True)
        self.container, self.interval = container, interval
        self.samples: list[dict] = []
        self.stop_evt = threading.Event()

    def run(self):
        n = 0
        while not self.stop_evt.is_set():
            s = {"t": time.time(), "mem_avail_gb": mem_available_gb(), **gpu_sample()}
            if n % 3 == 0:
                s.update(docker_stat(self.container))
            self.samples.append(s)
            n += 1
            self.stop_evt.wait(self.interval)

    def summary(self):
        mem = [s["mem_avail_gb"] for s in self.samples if s.get("mem_avail_gb") is not None]
        util = [float(s["util"]) for s in self.samples if str(s.get("util", "")).replace(".", "").isdigit()]
        clk = [float(s["clock_mhz"]) for s in self.samples if str(s.get("clock_mhz", "")).replace(".", "").isdigit()]
        tmp = [float(s["temp_c"]) for s in self.samples if str(s.get("temp_c", "")).replace(".", "").isdigit()]
        return {"samples": len(self.samples),
                "mem_avail_gb_min": round(min(mem), 1) if mem else None,
                "mem_avail_gb_end": round(mem[-1], 1) if mem else None,
                "gpu_util_max": max(util) if util else None,
                "gpu_clock_min_mhz": min(clk) if clk else None,
                "gpu_temp_max_c": max(tmp) if tmp else None}


def run_phase(name, args, asr_c, audio, llm_c=0, seconds=None):
    seconds = seconds or args.seconds
    audio_path = AUDIO_DIR / f"stress-{audio}s.wav"
    if not audio_path.exists():
        print(f"!! Audio fehlt: {audio_path}", file=sys.stderr)
        return None

    prompt = ""
    if llm_c:
        reps = max(1, args.prompt_chars // len(TEXT))
        prompt = (TEXT * reps)[: args.prompt_chars] + \
                 "\n\nFasse die wichtigsten Befunde in fuenf Stichpunkten zusammen."

    asr_res, llm_res = [], []
    lock = threading.Lock()
    deadline = time.monotonic() + seconds
    sampler = Sampler(args.container)
    sampler.start()
    restarts_before = container_restarts(args.container)
    xid_before = xid_count()
    t_start = time.monotonic()

    def asr_worker():
        while time.monotonic() < deadline:
            r = post_asr(args.asr_url, audio_path, args.timeout)
            with lock:
                asr_res.append(r)

    def llm_worker():
        while time.monotonic() < deadline:
            r = post_llm(args.llm_url, prompt, args.max_tokens, args.timeout, args.reasoning_effort)
            with lock:
                llm_res.append(r)

    with ThreadPoolExecutor(max_workers=asr_c + llm_c) as pool:
        futures = [pool.submit(asr_worker) for _ in range(asr_c)]
        futures += [pool.submit(llm_worker) for _ in range(llm_c)]
        for f in futures:
            f.result()
    wall = time.monotonic() - t_start
    sampler.stop_evt.set()
    sampler.join(timeout=5)

    ok = [r for r in asr_res if r["ok"]]
    lat = [r["latency"] for r in ok]
    audio_s = sum(audio for _ in ok)
    stats = {
        "phase": name, "asr_concurrency": asr_c, "llm_concurrency": llm_c,
        "audio_s": audio, "seconds": seconds, "wall_s": round(wall, 1),
        "asr_total": len(asr_res), "asr_ok": len(ok),
        "asr_fail": len(asr_res) - len(ok),
        "asr_ok_rate": round(100 * len(ok) / max(1, len(asr_res)), 1),
        "asr_rps": round(len(ok) / wall, 2),
        "asr_audio_rtf": round(audio_s / wall, 2),
        "lat_p50": round(pct(lat, 50), 2) if lat else None,
        "lat_p95": round(pct(lat, 95), 2) if lat else None,
        "lat_p99": round(pct(lat, 99), 2) if lat else None,
        "lat_max": round(max(lat), 2) if lat else None,
        "status_hist": {str(k): sum(1 for r in asr_res if r["status"] == k)
                        for k in sorted({r["status"] for r in asr_res})},
        "errors": [r["err"] for r in asr_res if not r["ok"]][:5],
        "container_running": container_running(args.container),
        "container_restarts_delta": (None if restarts_before is None or container_restarts(args.container) is None
                                     else container_restarts(args.container) - restarts_before),
        "xid_delta": (None if xid_before is None or xid_count() is None else xid_count() - xid_before),
        "health_asr": health(args.asr_url, 10),
        "health_llm": health(args.llm_url, 10) if llm_c else None,
        "sys_samples": sampler.samples,
        **{f"sys_{k}": v for k, v in sampler.summary().items()},
    }
    if llm_res:
        lok = [r for r in llm_res if r["ok"]]
        toks = sum(r["tokens"] for r in lok)
        stats.update({
            "llm_total": len(llm_res), "llm_ok": len(lok),
            "llm_fail": len(llm_res) - len(lok),
            "llm_tok_s": round(toks / wall, 1),
            "llm_lat_p50": round(pct([r["latency"] for r in lok], 50), 2) if lok else None,
            "llm_tok_per_req": round(toks / max(1, len(lok)), 1),
            "llm_errors": [r["err"] for r in llm_res if not r["ok"]][:3],
        })
    print(f"[{name}] ASR {stats['asr_ok']}/{stats['asr_total']} ok ({stats['asr_ok_rate']}%) "
          f"p50 {stats['lat_p50']}s p95 {stats['lat_p95']}s p99 {stats['lat_p99']}s "
          f"| {stats['asr_rps']} req/s | RTF {stats['asr_audio_rtf']}x "
          f"| Mem {stats['sys_mem_avail_gb_min']}GB min | GPU {stats['sys_gpu_util_max']}% "
          + (f"| LLM {stats.get('llm_tok_s')} tok/s " if llm_res else ""))
    if stats["asr_fail"]:
        print(f"    Fehler: {stats['status_hist']} {stats['errors']}")
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asr-url", default="http://127.0.0.1:8000")
    ap.add_argument("--llm-url", default="http://127.0.0.1:30000")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--container", default="cohere-asr")
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--reasoning-effort", default="", help="leer = Server-Default; sonst low/medium/high")
    ap.add_argument("--prompt-chars", type=int, default=4000)
    ap.add_argument("--out", default=None)
    ap.add_argument("--plan", default="full", choices=["quick", "full"])
    ap.add_argument("--phases", default="",
                    help="eigene Phasen: c x audio x llm[@sekunden], kommagetrennt, z.B. 64x12x0@60,32x300x16@60")
    args = ap.parse_args()

    out = Path(args.out or f"/home/owc/cohere-asr/stress-{time.strftime('%Y%m%d-%H%M%S')}")
    out.mkdir(parents=True, exist_ok=True)

    if args.phases:
        plan = []
        for spec in args.phases.split(","):
            spec = spec.strip()
            secs = None
            if "@" in spec:
                spec, s = spec.split("@", 1)
                secs = float(s)
            c, audio, llmc = (int(x) for x in spec.lower().split("x"))
            plan.append((f"c{c}-a{audio}s-l{llmc}", c, audio, llmc, secs))
    elif args.plan == "quick":
        plan = [("asr-c8", 8, 12, 0), ("asr-c16", 16, 12, 0), ("asr-c32", 32, 12, 0)]
    else:
        plan = [
            ("baseline", 1, 12, 0),
            ("asr-c8", 8, 12, 0),
            ("asr-c16", 16, 12, 0),
            ("asr-c32", 32, 12, 0),
            ("asr-c64", 64, 12, 0),
            ("asr-long-c16", 16, 120, 0),
            ("mixed-c32", 32, 12, 8),
            ("mixed-long-c16", 16, 120, 16),
        ]

    print(f"Ziel: ASR {args.asr_url} | LLM {args.llm_url if not args.no_llm else 'aus'} "
          f"| {args.seconds:.0f}s je Phase | Ausgabe: {out}")
    before = {"mem_avail_gb": mem_available_gb(), "restarts": container_restarts(args.container),
              "health_asr": health(args.asr_url), "health_llm": health(args.llm_url)}

    results = []
    for entry in plan:
        name, c, audio, llmc = entry[:4]
        secs = entry[4] if len(entry) > 4 else None
        if args.no_llm:
            llmc = 0
        r = run_phase(name, args, c, audio, llmc, secs)
        if r:
            results.append(r)
            (out / f"{name}.json").write_text(json.dumps(r, indent=2))
        if health(args.asr_url, 5) == 0 or not container_running(args.container):
            print("!! ASR-Lane nach dieser Phase nicht mehr erreichbar — Abbruch.", file=sys.stderr)
            break

    summary = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "args": vars(args),
               "before": before, "phases": results,
               "after": {"mem_avail_gb": mem_available_gb(), "restarts": container_restarts(args.container),
                         "health_asr": health(args.asr_url), "health_llm": health(args.llm_url),
                         "xid": xid_count()}}
    (out / "summary.json").write_text(json.dumps(summary, indent=2))

    print("\n== Zusammenfassung")
    for r in results:
        print(f"{r['phase']:<16} c={r['asr_concurrency']:<3} audio={r['audio_s']:>3}s "
              f"ok={r['asr_ok_rate']:>5}% p95={str(r['lat_p95']):>6}s p99={str(r['lat_p99']):>6}s "
              f"rps={str(r['asr_rps']):>5} RTF={str(r['asr_audio_rtf']):>6}x "
              f"mem_min={str(r['sys_mem_avail_gb_min']):>5}GB restarts={r['container_restarts_delta']}")
    print(f"\nDetails: {out}/summary.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
