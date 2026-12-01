#!/usr/bin/env python3
"""Query the OpenSearch log index (SigV4). Needs: pip install boto3
  query_logs.py <endpoint> errors [minutes]      recent ERROR logs
  query_logs.py <endpoint> counts                doc counts by source/namespace
  query_logs.py <endpoint> similar "<text>"      semantic (vector) search using Titan embeddings
"""
import json
import sys
import urllib.error
import urllib.request

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

REGION = "us-east-1"
INDEX = "eks-logs"
MODEL = "amazon.titan-embed-text-v2:0"


def search(endpoint, body):
    url = f"https://{endpoint}/{INDEX}/_search"
    data = json.dumps(body)
    req = AWSRequest(method="POST", url=url, data=data, headers={"Content-Type": "application/json"})
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), "es", REGION).add_auth(req)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data.encode(), dict(req.headers), method="POST")) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"{e.code}: {e.read().decode()}")


def show(res):
    for h in res["hits"]["hits"]:
        s = h["_source"]
        print(f'{s.get("@timestamp")} [{s.get("level")}] {s.get("namespace")}/{s.get("pod")}: {s.get("message")}')
    print(f'-- {res["hits"]["total"]["value"]} hits')


def main():
    endpoint, cmd, *rest = sys.argv[1:]
    if cmd == "errors":
        mins = rest[0] if rest else "15"
        show(search(endpoint, {"size": 20, "sort": [{"@timestamp": "desc"}], "query": {"bool": {"filter": [
            {"term": {"level": "error"}}, {"range": {"@timestamp": {"gte": f"now-{mins}m"}}}]}}}))
    elif cmd == "counts":
        res = search(endpoint, {"size": 0, "aggs": {"src": {"terms": {"field": "source"}, "aggs": {
            "ns": {"terms": {"field": "namespace"}}}}}})
        print(json.dumps(res["aggregations"], indent=2))
    elif cmd == "similar":
        emb = json.loads(boto3.client("bedrock-runtime", region_name=REGION).invoke_model(
            modelId=MODEL, body=json.dumps({"inputText": rest[0], "dimensions": 1024, "normalize": True})
        )["body"].read())["embedding"]
        show(search(endpoint, {"size": 10, "query": {"knn": {"embedding": {"vector": emb, "k": 10}}}}))
    else:
        sys.exit(__doc__)


main()
