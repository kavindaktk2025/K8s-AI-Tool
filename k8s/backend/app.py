"""Backend: tiny orders API. FAIL_RATE (0-1) can inject random 500s."""
import json
import os
import random
import socket
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

POD = os.environ.get("POD_NAME", socket.gethostname())
FAIL_RATE = float(os.environ.get("FAIL_RATE", "0"))


def log(level, message, **extra):
    print(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "level": level, "service": "backend",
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
        if self.path == "/orders":
            if random.random() < FAIL_RATE:
                log("ERROR", "database timeout while loading orders", error_type="DBTimeout")
                return self._send(500, {"error": "internal error"})
            orders = [{"id": i, "item": random.choice(["book", "pen", "laptop"]), "qty": random.randint(1, 5)}
                      for i in range(3)]
            log("INFO", "served orders", count=len(orders))
            return self._send(200, {"orders": orders, "served_by": POD})
        self._send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    log("INFO", "backend starting", port=8080, fail_rate=FAIL_RATE)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
