#!/usr/bin/env python3
"""LLM anomaly detection + Q&A over the EKS log index, using Amazon Bedrock.

  ai_analyze.py detect [--window 15] [--baseline 60]     compare last N min against the previous baseline
  ai_analyze.py ask "why is the frontend failing?" [--hours 6]

Env: OPENSEARCH_ENDPOINT (required), AWS_REGION (us-east-1), BEDROCK_MODEL_ID (Claude model / inference profile id)
Needs: pip install boto3
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections import defaultdict

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

REGION = os.environ.get("AWS_REGION", "us-east-1")
INDEX = os.environ.get("INDEX_NAME", "eks-logs")
ENDPOINT = os.environ.get("OPENSEARCH_ENDPOINT", "")
EMBED_MODEL = "amazon.titan-embed-text-v2:0"
LLM = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-4-6")
bedrock = boto3.client("bedrock-runtime", region_name=REGION)

SYSTEM = """You are an SRE assistant analysing Kubernetes (EKS) telemetry: application logs, infrastructure logs,
node/pod metrics and warning events. Use ONLY the evidence provided; never invent pods, errors or numbers.
If the evidence is insufficient, say what is missing. Be concise and concrete."""


# ---------------------------------------------------------------- OpenSearch
def search(body):
    url = f"https://{ENDPOINT}/{INDEX}/_search"
    data = json.dumps(body)
    req = AWSRequest(method="POST", url=url, data=data, headers={"Content-Type": "application/json"})
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), "es", REGION).add_auth(req)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data.encode(), dict(req.headers), method="POST"), timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"OpenSearch error {e.code}: {e.read().decode()[:500]}")


def embed(text):
    r = bedrock.invoke_model(modelId=EMBED_MODEL, body=json.dumps({"inputText": text[:8000], "dimensions": 1024, "normalize": True}))
    return json.loads(r["body"].read())["embedding"]


def rng(start_min, end_min=0):
    r = {"gte": f"now-{start_min}m"}
    if end_min:
        r["lt"] = f"now-{end_min}m"
    return {"range": {"@timestamp": r}}


def norm(msg):
    msg = re.sub(r"[0-9a-f]{8,}(-[0-9a-z]{4,})*", "<id>", msg)
    msg = re.sub(r"-[a-z0-9]{5,10}-[a-z0-9]{5}\b", "-<pod>", msg)
    return re.sub(r"\d+", "#", msg)[:300]


# ---------------------------------------------------------------- evidence
def error_patterns(start, end=0):
    res = search({"size": 300, "sort": [{"@timestamp": "desc"}], "_source": ["message", "namespace", "pod", "@timestamp"],
                  "query": {"bool": {"filter": [rng(start, end), {"terms": {"source": ["app", "infra", "event"]}},
                                                {"terms": {"level": ["error", "warn", "critical"]}}]}}})
    pats = {}
    for h in res["hits"]["hits"]:
        s = h["_source"]
        p = pats.setdefault(norm(s.get("message", "")), {"count": 0, "namespaces": set(), "pods": set(),
                                                           "first": s["@timestamp"], "last": s["@timestamp"], "sample": s.get("message", "")[:300]})
        p["count"] += 1
        p["namespaces"].add(s.get("namespace"))
        p["pods"].add(s.get("pod"))
        p["first"] = min(p["first"], s["@timestamp"])
        p["last"] = max(p["last"], s["@timestamp"])
    return pats, res["hits"]["total"]["value"]


def level_counts(start, end=0):
    res = search({"size": 0, "query": {"bool": {"filter": [rng(start, end), {"terms": {"source": ["app", "infra", "event"]}}]}},
                  "aggs": {"ns": {"terms": {"field": "namespace", "size": 20}, "aggs": {"lvl": {"terms": {"field": "level", "size": 6}}}}}})
    return {b["key"]: {x["key"]: x["doc_count"] for x in b["lvl"]["buckets"]} for b in res["aggregations"]["ns"]["buckets"]}


def pod_metrics(start, end=0):
    res = search({"size": 0, "query": {"bool": {"filter": [rng(start, end), {"term": {"source": "metric"}}, {"exists": {"field": "metrics.restarts"}}]}},
                  "aggs": {"ns": {"terms": {"field": "namespace", "size": 20}, "aggs": {
                      "cpu": {"avg": {"field": "metrics.cpu_millicores"}}, "mem": {"avg": {"field": "metrics.memory_mib"}},
                      "restarts": {"max": {"field": "metrics.restarts"}},
                      "notready": {"filter": {"term": {"metrics.ready": 0}}}}}}})
    return {b["key"]: {"avg_cpu_m": round(b["cpu"]["value"] or 0, 1), "avg_mem_mib": round(b["mem"]["value"] or 0, 1),
                       "max_restarts": b["restarts"]["value"], "not_ready_samples": b["notready"]["doc_count"], "samples": b["doc_count"]}
            for b in res["aggregations"]["ns"]["buckets"]}


def node_metrics(start, end=0):
    res = search({"size": 0, "query": {"bool": {"filter": [rng(start, end), {"exists": {"field": "metrics.cpu_percent"}}]}},
                  "aggs": {"n": {"terms": {"field": "node", "size": 10}, "aggs": {
                      "cpu": {"avg": {"field": "metrics.cpu_percent"}}, "mem": {"avg": {"field": "metrics.memory_percent"}}}}}})
    return {b["key"]: {"cpu_pct": round(b["cpu"]["value"] or 0, 1), "mem_pct": round(b["mem"]["value"] or 0, 1)}
            for b in res["aggregations"]["n"]["buckets"]}


def events(start):
    res = search({"size": 15, "sort": [{"@timestamp": "desc"}], "_source": ["message", "@timestamp"],
                  "query": {"bool": {"filter": [rng(start), {"term": {"source": "event"}}]}}})
    return [f'{h["_source"]["@timestamp"]} {h["_source"]["message"][:250]}' for h in res["hits"]["hits"]]


def similar_history(text, before_min, k=3):
    res = search({"size": k, "_source": ["message", "namespace", "pod", "@timestamp", "level"],
                  "query": {"knn": {"embedding": {"vector": embed(text), "k": k,
                                                   "filter": {"range": {"@timestamp": {"lt": f"now-{before_min}m"}}}}}}})
    return [f'{h["_source"]["@timestamp"]} [{h["_source"].get("level")}] {h["_source"].get("namespace")}/{h["_source"].get("pod")}: {h["_source"]["message"][:200]}'
            for h in res["hits"]["hits"]]


def fmt_patterns(pats, limit=10):
    out = []
    for k, p in sorted(pats.items(), key=lambda kv: -kv[1]["count"])[:limit]:
        out.append({"count": p["count"], "namespaces": sorted(filter(None, p["namespaces"])), "pods": len(p["pods"]),
                    "first_seen": p["first"], "last_seen": p["last"], "example": p["sample"]})
    return out


# ---------------------------------------------------------------- LLM
def ask_llm(prompt, max_tokens=2000):
    r = bedrock.converse(modelId=LLM, system=[{"text": SYSTEM}], messages=[{"role": "user", "content": [{"text": prompt}]}],
                         inferenceConfig={"maxTokens": max_tokens, "temperature": 0.2})
    return r["output"]["message"]["content"][0]["text"]


def detect(window, baseline):
    cur, total_cur = error_patterns(window)
    base, total_base = error_patterns(window + baseline, window)
    new = {k: v for k, v in cur.items() if k not in base}
    history = {}
    for k, p in sorted(cur.items(), key=lambda kv: -kv[1]["count"])[:3]:
        history[p["sample"]] = similar_history(p["sample"], window)
    evidence = {
        "window_minutes": window, "baseline_minutes": baseline,
        "warn_error_log_count": {"current_window": total_cur, "baseline_window": total_base},
        "log_levels_by_namespace_current": level_counts(window),
        "log_levels_by_namespace_baseline": level_counts(window + baseline, window),
        "top_error_patterns_current": fmt_patterns(cur),
        "error_patterns_NEW_vs_baseline": fmt_patterns(new),
        "pod_metrics_current": pod_metrics(window),
        "pod_metrics_baseline": pod_metrics(window + baseline, window),
        "node_metrics_current": node_metrics(window),
        "node_metrics_baseline": node_metrics(window + baseline, window),
        "k8s_warning_events": events(window),
        "similar_past_events_vector_search": history,
    }
    prompt = f"""Analyse this EKS telemetry for anomalies. Compare the current window with the baseline.

<evidence>
{json.dumps(evidence, indent=1, default=str)}
</evidence>

Reply in markdown with exactly these sections:
## Verdict   (NORMAL or ANOMALY, severity LOW/MEDIUM/HIGH/CRITICAL, one sentence)
## Anomalies   (bullet per anomaly: what changed, evidence with numbers/pod names, when it started)
## Likely root cause   (reason from the evidence; say if uncertain)
## Recommended actions   (concrete kubectl/aws commands or config changes)
## Gaps   (what extra data would raise confidence)"""
    print(ask_llm(prompt))


def ask(question, hours):
    start = hours * 60
    hits = search({"size": 15, "_source": ["message", "namespace", "pod", "level", "@timestamp", "source"],
                   "query": {"knn": {"embedding": {"vector": embed(question), "k": 15, "filter": rng(start)}}}})["hits"]["hits"]
    recent, _ = error_patterns(min(start, 60))
    ctx = {"most_relevant_logs": [f'{h["_source"]["@timestamp"]} [{h["_source"].get("level")}] {h["_source"].get("namespace")}/{h["_source"].get("pod")}: {h["_source"]["message"][:250]}' for h in hits],
           "recent_error_patterns_last_hour": fmt_patterns(recent, 8), "pod_metrics_last_15m": pod_metrics(15), "k8s_warning_events": events(60)}
    print(ask_llm(f"""Question: {question}

<evidence>
{json.dumps(ctx, indent=1, default=str)}
</evidence>

Answer the question using the evidence. Cite timestamps/pods. Then give the likely cause and fix steps if relevant."""))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default=ENDPOINT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("detect")
    d.add_argument("--window", type=int, default=15)
    d.add_argument("--baseline", type=int, default=60)
    q = sub.add_parser("ask")
    q.add_argument("question")
    q.add_argument("--hours", type=int, default=6)
    a = ap.parse_args()
    ENDPOINT = a.endpoint
    if not ENDPOINT:
        sys.exit("Set OPENSEARCH_ENDPOINT or pass --endpoint")
    detect(a.window, a.baseline) if a.cmd == "detect" else ask(a.question, a.hours)
