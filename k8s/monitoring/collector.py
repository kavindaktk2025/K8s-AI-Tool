"""Light-weight cluster metrics + events collector.
Prints one JSON line per datapoint to stdout; Fluent Bit ships it like any other log.
Uses only the Python stdlib and the in-cluster API (metrics.k8s.io for CPU/memory)."""
import json
import os
import ssl
import time
import urllib.request
from datetime import datetime, timezone

SA = "/var/run/secrets/kubernetes.io/serviceaccount"
API = "https://kubernetes.default.svc"
INTERVAL = int(os.environ.get("INTERVAL_SECONDS", "30"))
TOKEN = open(f"{SA}/token").read().strip()
CTX = ssl.create_default_context(cafile=f"{SA}/ca.crt")
seen_events = {}


def get(path):
    req = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, context=CTX, timeout=15) as r:
        return json.loads(r.read())


def emit(**kw):
    print(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "service": "collector", **kw}), flush=True)


def cpu_m(v):  # "123456n" | "12m" | "1"
    if v.endswith("n"): return int(v[:-1]) / 1e6
    if v.endswith("u"): return int(v[:-1]) / 1e3
    if v.endswith("m"): return float(v[:-1])
    return float(v) * 1000


def mem_mi(v):
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024}
    for u, f in units.items():
        if v.endswith(u): return float(v[:-2]) * f
    return float(v) / 1024 / 1024


def collect_nodes():
    caps = {n["metadata"]["name"]: n["status"]["allocatable"] for n in get("/api/v1/nodes")["items"]}
    for n in get("/apis/metrics.k8s.io/v1beta1/nodes")["items"]:
        name, c, m = n["metadata"]["name"], cpu_m(n["usage"]["cpu"]), mem_mi(n["usage"]["memory"])
        cap = caps.get(name, {})
        cpu_pct = round(100 * c / cpu_m(cap["cpu"]), 1) if cap.get("cpu") else None
        mem_pct = round(100 * m / mem_mi(cap["memory"]), 1) if cap.get("memory") else None
        emit(record_type="metric", target_node=name, level="info",
             message=f"node {name} cpu={cpu_pct}% mem={mem_pct}%",
             metrics={"scope": "node", "cpu_millicores": round(c, 1), "memory_mib": round(m, 1),
                      "cpu_percent": cpu_pct, "memory_percent": mem_pct})


def collect_pods():
    usage = {}
    for p in get("/apis/metrics.k8s.io/v1beta1/pods")["items"]:
        key = (p["metadata"]["namespace"], p["metadata"]["name"])
        usage[key] = (sum(cpu_m(c["usage"]["cpu"]) for c in p["containers"]),
                      sum(mem_mi(c["usage"]["memory"]) for c in p["containers"]))
    for p in get("/api/v1/pods")["items"]:
        ns, name = p["metadata"]["namespace"], p["metadata"]["name"]
        statuses = p["status"].get("containerStatuses", [])
        restarts = sum(s.get("restartCount", 0) for s in statuses)
        waiting = [s["state"]["waiting"].get("reason") for s in statuses if "waiting" in s.get("state", {})]
        ready = all(s.get("ready") for s in statuses) if statuses else False
        c, m = usage.get((ns, name), (None, None))
        bad = (p["status"].get("phase") not in ("Running", "Succeeded")) or bool(waiting) or not ready
        emit(record_type="metric", target_namespace=ns, target_pod=name, target_node=p["spec"].get("nodeName"),
             level="warn" if bad else "info",
             message=f"pod {ns}/{name} phase={p['status'].get('phase')} ready={ready} restarts={restarts} waiting={waiting}",
             metrics={"scope": "pod", "restarts": restarts, "ready": int(ready), "cpu_millicores": c and round(c, 1),
                      "memory_mib": m and round(m, 1)})


def collect_events():
    for e in get("/api/v1/events?fieldSelector=type=Warning")["items"]:
        key, count = e["metadata"]["uid"], e.get("count", 1)
        if seen_events.get(key) == count:
            continue
        seen_events[key] = count
        o = e.get("involvedObject", {})
        emit(record_type="event", level="warn", target_namespace=o.get("namespace"),
             target_pod=o.get("name") if o.get("kind") == "Pod" else None,
             message=f"{o.get('kind')}/{o.get('name')} {e.get('reason')}: {e.get('message')}")


if __name__ == "__main__":
    emit(record_type="log", level="info", message=f"collector starting, interval={INTERVAL}s")
    while True:
        for fn in (collect_nodes, collect_pods, collect_events):
            try:
                fn()
            except Exception as ex:
                emit(record_type="log", level="error", message=f"{fn.__name__} failed: {ex}")
        time.sleep(INTERVAL)
