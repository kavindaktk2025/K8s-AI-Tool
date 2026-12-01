"""Frontend: small Python web app (behind an nginx sidecar). Calls the backend in another namespace
and logs structured JSON; backend failures are logged at ERROR level."""
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BACKEND_URL = os.environ.get("BACKEND_URL", "http://backend.backend.svc.cluster.local:8080")
TIMEOUT = float(os.environ.get("BACKEND_TIMEOUT", "2"))
POD = os.environ.get("POD_NAME", socket.gethostname())


def log(level, message, **extra):
    print(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "level": level, "service": "frontend",
                      "pod": POD, "message": message, **extra}), flush=True)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, {"status": "ok"})
        if self.path == "/":
            return self._send(200, {"service": "frontend", "pod": POD})
        if self.path.startswith("/api/orders"):
            try:
                with urllib.request.urlopen(f"{BACKEND_URL}/orders", timeout=TIMEOUT) as r:
                    data = json.loads(r.read())
                log("INFO", "fetched orders from backend", backend=BACKEND_URL, count=len(data.get("orders", [])))
                return self._send(200, data)
            except urllib.error.HTTPError as e:
                log("ERROR", f"backend returned HTTP {e.code}", backend=BACKEND_URL, error_type="HTTPError")
                return self._send(502, {"error": f"backend returned {e.code}"})
            except Exception as e:  # timeouts, connection refused, DNS failures...
                log("ERROR", f"failed to connect to backend {BACKEND_URL}: {type(e).__name__}: {e}",
                    backend=BACKEND_URL, error_type=type(e).__name__)
                return self._send(504, {"error": "backend unreachable"})
        self._send(404, {"error": "not found"})

    def log_message(self, *args):  # access logs come from nginx
        pass


if __name__ == "__main__":
    log("INFO", "frontend starting", port=8000, backend=BACKEND_URL)
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
