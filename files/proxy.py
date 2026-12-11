#!/usr/bin/env python3
"""Front-Proxy fuer die Cohere-Transcribe-Lane auf :8000.

1. **Jeden Modellnamen akzeptieren.** vLLM antwortet auf einen unbekannten
   `model`-Wert mit 404. Der Proxy ersetzt im multipart-Body von
   /v1/audio/transcriptions den Wert des Feldes `model` durch `cohere`
   (SERVE_NAME) und schickt den Body mit korrekter Content-Length weiter.
2. **Identischer Port.** Clients sprechen weiter :8000 wie bei Voxtral,
   vLLM laeuft intern auf :8001.

Der Body wird gepuffert (CAP_MB, Default 300). Diktat-Audio liegt im
ein- bis zweistelligen MB-Bereich; 20 parallele Nutzer bleiben damit
unkritisch. Chunked-Uploads werden abgelehnt.

3. **Prioritaets-Gate fuer Langdiktate.** Diktate ueber LONG_AUDIO_SEC gelten als
   niederprioer: der Proxy haelt sie zurueck, solange die Engine beschaeftigt ist
   (vllm:num_requests_running > 0), und laesst sie erst in einer Luecke durch.
   Der Client merkt nur eine laengere Laufzeit; die Live-Diktate sehen praktisch
   keine Stoerung mehr. Nach LONG_PATIENCE Sekunden Warten wird trotzdem gesendet.

ENV: UPSTREAM (http://127.0.0.1:8001), PORT (8000), SERVE_NAME (cohere),
     CAP_MB (300), LONG_GATE (1), LONG_AUDIO_SEC (60), LONG_PATIENCE (30),
     METRICS_URL (http://127.0.0.1:8001/metrics)
"""
import http.client
import os
import shlex
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = urllib.parse.urlparse(os.environ.get("UPSTREAM", "http://127.0.0.1:8001"))
PORT = int(os.environ.get("PORT", "8000"))
SERVE_NAME = os.environ.get("SERVE_NAME", "cohere")
CAP = int(os.environ.get("CAP_MB", "300")) * 1024 * 1024

# Prioritaets-Gate: lange Diktate warten auf eine Luecke im Live-Betrieb.
LONG_GATE = os.environ.get("LONG_GATE", "1") == "1"
LONG_AUDIO_SEC = float(os.environ.get("LONG_AUDIO_SEC", "60"))
LONG_PATIENCE = float(os.environ.get("LONG_PATIENCE", "30"))
LONG_POLL = float(os.environ.get("LONG_POLL", "0.5"))
METRICS_URL = os.environ.get("METRICS_URL", "http://127.0.0.1:8001/metrics")

# Ausfallsicherheit: Transcription-Requests werden gepuffert und bei einem
# Engine-Ausfall erneut gesendet, statt den Client mit 502 abzuweisen.
RETRY_WINDOW = float(os.environ.get("RETRY_WINDOW", "60"))      # s, gesamt
HEAL_CMD = os.environ.get("HEAL_CMD", "")                        # z.B. start-container.sh
HEAL_COOLDOWN = float(os.environ.get("HEAL_COOLDOWN", "180"))   # s zwischen zwei Heal-Versuchen
_LAST_HEAL = 0.0
_HEAL_LOCK = threading.Lock()

HOST = UPSTREAM.hostname or "127.0.0.1"
UP_PORT = UPSTREAM.port or 80
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "content-length"}


def rewrite_model(body: bytes) -> bytes:
    """Ersetzt den Wert des multipart-Feldes `model` (falls vorhanden)."""
    key = b'name="model"'
    at = body.find(key)
    if at < 0:
        return body
    head_end = body.find(b"\r\n\r\n", at)
    if head_end < 0:
        return body
    value_start = head_end + 4
    value_end = body.find(b"\r\n", value_start)
    if value_end < 0:
        return body
    if body[value_start:value_end] == SERVE_NAME.encode():
        return body
    return body[:value_start] + SERVE_NAME.encode() + body[value_end:]


def wav_duration_seconds(body: bytes) -> float | None:
    """Audiolaenge aus einem WAV-Container lesen (ohne Decoding).

    Nur fuer RIFF/WAVE; andere Formate (mp3, ogg, m4a) liefern None und
    werden wie Live-Traffic behandelt.
    """
    at = body.find(b"WAVE")
    if at < 0:
        return None
    i = at + 4
    byte_rate = None
    n = len(body)
    while i + 8 <= n:
        cid = body[i:i + 4]
        size = int.from_bytes(body[i + 4:i + 8], "little")
        if cid == b"fmt " and size >= 16:
            byte_rate = int.from_bytes(body[i + 16:i + 20], "little")
        elif cid == b"data":
            if byte_rate:
                return size / byte_rate
            return None
        i += 8 + size + (size & 1)
    return None


def engine_running() -> int | None:
    """Anzahl laufender Requests aus den vLLM-Metriken (None = nicht lesbar)."""
    try:
        with urllib.request.urlopen(METRICS_URL, timeout=2) as r:
            for line in r:
                if line.startswith(b"vllm:num_requests_running{"):
                    return int(float(line.split()[-1]))
    except Exception:
        return None
    return None


def wait_for_gap() -> float:
    """Wartet auf eine Luecke im Live-Betrieb; gibt die Wartezeit zurueck."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < LONG_PATIENCE:
        running = engine_running()
        if running is None or running == 0:
            return time.monotonic() - t0
        time.sleep(LONG_POLL)
    return time.monotonic() - t0


def maybe_heal() -> None:
    """Startet die Engine neu, wenn sie weg ist (rate-limitiert).

    Der Proxy laeuft dabei weiter und haelt die Request-Bodies, damit der
    Client nichts merkt. Ein Neustart der Unit waere falsch - der wuerde den
    Proxy selbst mitbeenden.
    """
    global _LAST_HEAL
    if not HEAL_CMD:
        return
    with _HEAL_LOCK:                              # nur ein Heal gleichzeitig
        now = time.monotonic()
        if now - _LAST_HEAL < HEAL_COOLDOWN:
            return
        _LAST_HEAL = now
        try:
            res = subprocess.run(shlex.split(HEAL_CMD), timeout=60, check=False,
                                 capture_output=True, text=True)
            out = (res.stdout or "") + (res.stderr or "")
            print(f"heal: {HEAL_CMD} rc={res.returncode} {out.strip()[:300]}",
                  file=sys.stderr, flush=True)
        except Exception as exc:                  # noqa: BLE001
            print(f"heal fehlgeschlagen: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _proxy(self, method: str):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if self.headers.get("Transfer-Encoding"):
            self.send_error(411, "chunked upload not supported")
            return
        if length > CAP:
            self.send_error(413, f"body larger than {CAP // (1024 * 1024)} MB")
            return

        body = b""
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(1 << 20, remaining))
            if not chunk:
                break
            body += chunk
            remaining -= len(chunk)

        ctype = (self.headers.get("Content-Type") or "").lower()
        gate_wait = 0.0
        if body and "multipart/form-data" in ctype and self.path.split("?")[0].endswith("/audio/transcriptions"):
            body = rewrite_model(body)
            if LONG_GATE and LONG_AUDIO_SEC > 0:
                duration = wav_duration_seconds(body)
                if duration is not None and duration >= LONG_AUDIO_SEC:
                    gate_wait = wait_for_gap()
                    if gate_wait >= 1.0:
                        print(f"gate: {duration:.0f}s Audio nach {gate_wait:.1f}s Wartezeit freigegeben",
                              file=sys.stderr, flush=True)

        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        if body or method in ("POST", "PUT", "PATCH"):
            headers["Content-Length"] = str(len(body))

        # Transkriptionen sind idempotent und der Body liegt komplett vor:
        # bei einem Engine-Ausfall erneut senden, statt den Client zu verlieren.
        retryable = (method == "POST"
                     and self.path.split("?")[0].endswith("/audio/transcriptions")
                     and RETRY_WINDOW > 0)
        deadline = time.monotonic() + RETRY_WINDOW
        attempt = 0

        while True:
            conn = http.client.HTTPConnection(HOST, UP_PORT, timeout=1800)
            try:
                conn.request(method, self.path, body=body if (body or method in ("POST", "PUT", "PATCH")) else None,
                             headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                if resp.status >= 500 and retryable and time.monotonic() < deadline:
                    raise RuntimeError(f"upstream HTTP {resp.status}")
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() in HOP:
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                if gate_wait:
                    self.send_header("X-Cohere-Gate-Wait", f"{gate_wait:.1f}")
                if attempt:
                    self.send_header("X-Cohere-Retries", str(attempt))
                self.end_headers()
                self.wfile.write(data)
                return
            except BrokenPipeError:
                return                            # Client ist weg, nichts mehr zu tun
            except Exception as exc:              # noqa: BLE001
                if retryable and time.monotonic() < deadline:
                    attempt += 1
                    print(f"retry {attempt}: {type(exc).__name__}: {str(exc)[:120]} "
                          f"(noch {deadline - time.monotonic():.0f}s)", file=sys.stderr, flush=True)
                    maybe_heal()
                    time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
                    continue
                try:
                    payload = (f'{{"error":{{"message":"proxy: Engine nicht erreichbar '
                               f'({type(exc).__name__}); bitte wiederholen","type":"unavailable"}}}}').encode()
                    self.send_response(503)
                    self.send_header("Retry-After", "5")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception:
                    pass
                return
            finally:
                conn.close()

    def do_GET(self):
        self._proxy("GET")

    def do_POST(self):
        self._proxy("POST")

    def do_HEAD(self):
        self._proxy("HEAD")

    def do_DELETE(self):
        self._proxy("DELETE")


class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer mit groesserem Accept-Backlog.

    socketserver.TCPServer.request_queue_size ist 5. Bei vielen gleichzeitigen
    Verbindungen (Stresstest: 128) laeuft der Backlog ueber und der Kernel
    beantwortet neue Verbindungen mit RST -> "Connection reset by peer".
    """
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 512


if __name__ == "__main__":
    srv = Server(("0.0.0.0", PORT), Handler)
    print(f"cohere-asr proxy on 0.0.0.0:{PORT} -> {HOST}:{UP_PORT} | serve-name={SERVE_NAME} | cap={CAP // (1024 * 1024)} MB", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)
