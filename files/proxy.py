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

ENV: UPSTREAM (http://127.0.0.1:8001), PORT (8000), SERVE_NAME (cohere),
     CAP_MB (300)
"""
import http.client
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = urllib.parse.urlparse(os.environ.get("UPSTREAM", "http://127.0.0.1:8001"))
PORT = int(os.environ.get("PORT", "8000"))
SERVE_NAME = os.environ.get("SERVE_NAME", "cohere")
CAP = int(os.environ.get("CAP_MB", "300")) * 1024 * 1024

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
        if body and "multipart/form-data" in ctype and self.path.split("?")[0].endswith("/audio/transcriptions"):
            body = rewrite_model(body)

        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        if body or method in ("POST", "PUT", "PATCH"):
            headers["Content-Length"] = str(len(body))

        conn = http.client.HTTPConnection(HOST, UP_PORT, timeout=1800)
        try:
            conn.request(method, self.path, body=body if (body or method in ("POST", "PUT", "PATCH")) else None,
                         headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in HOP:
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:                      # noqa: BLE001 - an den Client melden
            try:
                payload = f'{{"error":{{"message":"proxy: {type(exc).__name__}: {exc}"}}}}'.encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception:
                pass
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
