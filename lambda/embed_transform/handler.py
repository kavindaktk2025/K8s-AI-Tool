"""Firehose transformation Lambda.

Normalises Fluent Bit records (app logs, infra logs, collector metrics/events), adds a Titan embedding
(knn_vector) for log/event text and returns them to Firehose for indexing into OpenSearch.
Also creates the k-NN index on first use.
"""
import base64
import json
import os
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

ENDPOINT = os.environ["OPENSEARCH_ENDPOINT"]
INDEX = os.environ.get("INDEX_NAME", "eks-logs")
MODEL_ID = os.environ.get("EMBEDDING_MODEL_ID", "amazon.titan-embed-text-v2:0")
DIMS = int(os.environ.get("EMBEDDING_DIMENSIONS", "1024"))
REGION = os.environ.get("BEDROCK_REGION", os.environ.get("AWS_REGION", "us-east-1"))

INFRA_NAMESPACES = {"kube-system", "kube-node-lease", "kube-public", "logging", "monitoring", "amazon-cloudwatch"}
bedrock = boto3.client("bedrock-runtime", region_name=REGION)
_index_ready = False
_cache = {}  # normalised message -> embedding (per warm container)

INDEX_BODY = {
    "settings": {"index": {"knn": True, "number_of_shards": 1, "number_of_replicas": 0}},
    "mappings": {
        "dynamic": "false",
        "properties": {
            "@timestamp": {"type": "date"},
            "source": {"type": "keyword"},       # app | infra | metric | event
            "record_type": {"type": "keyword"},  # log | metric | event
            "namespace": {"type": "keyword"},
            "pod": {"type": "keyword"},
            "container": {"type": "keyword"},
            "node": {"type": "keyword"},
            "service": {"type": "keyword"},
            "level": {"type": "keyword"},
            "message": {"type": "text"},
            "metrics": {"type": "object", "dynamic": True},
            "raw": {"type": "text", "index": False},
            "embedding": {
                "type": "knn_vector",
                "dimension": DIMS,
                "method": {"name": "hnsw", "space_type": "cosinesimil", "engine": "lucene"},
            },
        },
    },
}


def os_request(method, path, body=None):
    url = f"https://{ENDPOINT}{path}"
    data = json.dumps(body) if body is not None else ""
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    req = AWSRequest(method=method, url=url, data=data, headers={"Content-Type": "application/json"})
    SigV4Auth(creds, "es", REGION).add_auth(req)
    r = urllib.request.Request(url, data=data.encode() if data else None, method=method, headers=dict(req.headers))
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def ensure_index():
    global _index_ready
    if _index_ready:
        return
    status, _ = os_request("HEAD", f"/{INDEX}")
    if status == 404:
        status, text = os_request("PUT", f"/{INDEX}", INDEX_BODY)
        if status >= 300 and "already_exists" not in text:
            raise RuntimeError(f"index create failed {status}: {text}")
    _index_ready = True


def embed(text):
    key = re.sub(r"\d+", "#", text)[:512]
    if key in _cache:
        return _cache[key]
    resp = bedrock.invoke_model(
        modelId=MODEL_ID,
        body=json.dumps({"inputText": text[:8000], "dimensions": DIMS, "normalize": True}),
    )
    vec = json.loads(resp["body"].read())["embedding"]
    if len(_cache) > 5000:
        _cache.clear()
    _cache[key] = vec
    return vec


def infer_level(text):
    m = re.search(r"\b(CRITICAL|FATAL|ERROR|WARN(?:ING)?|INFO|DEBUG)\b", text, re.I)
    if not m:
        return "info"
    lv = m.group(1).lower()
    return {"warning": "warn", "fatal": "critical"}.get(lv, lv)


def normalise(rec):
    k = rec.get("kubernetes") or {}
    rtype = rec.get("record_type", "log")
    message = str(rec.get("message") or rec.get("msg") or rec.get("log") or rec.get("reason_message") or "").strip()
    if rtype == "log":
        source = "infra" if k.get("namespace_name") in INFRA_NAMESPACES else "app"
    else:
        source = rtype  # metric | event
    level = str(rec.get("level") or infer_level(message)).lower()
    doc = {
        "@timestamp": rec.get("time") or rec.get("ts") or datetime.now(timezone.utc).isoformat(),
        "source": source,
        "record_type": rtype,
        "namespace": rec.get("target_namespace") or k.get("namespace_name"),
        "pod": rec.get("target_pod") or k.get("pod_name"),
        "container": k.get("container_name") if rtype == "log" else None,
        "node": rec.get("target_node") or k.get("host"),
        "service": rec.get("service"),
        "level": level,
        "message": message,
        "raw": json.dumps(rec)[:8000],
    }
    if rec.get("metrics"):
        doc["metrics"] = rec["metrics"]
    return {k_: v for k_, v in doc.items() if v is not None}


def process(record):
    try:
        text = base64.b64decode(record["data"]).decode("utf-8", "replace").strip()
        try:
            rec = json.loads(text)
            if not isinstance(rec, dict):
                rec = {"message": text}
        except ValueError:
            rec = {"message": text}
        doc = normalise(rec)
        if doc["record_type"] != "metric" and doc.get("message"):
            try:
                doc["embedding"] = embed(f'{doc.get("namespace","")}/{doc.get("service") or doc.get("pod","")} {doc["level"]}: {doc["message"]}')
            except Exception as e:  # still index the log without a vector
                print(f"embedding failed: {e}")
        out = base64.b64encode((json.dumps(doc) + "\n").encode()).decode()
        return {"recordId": record["recordId"], "result": "Ok", "data": out}
    except Exception as e:
        print(f"processing failed: {e}")
        return {"recordId": record["recordId"], "result": "ProcessingFailed", "data": record["data"]}


def lambda_handler(event, context):
    ensure_index()
    with ThreadPoolExecutor(max_workers=16) as pool:
        out = list(pool.map(process, event["records"]))
    return {"records": out}
