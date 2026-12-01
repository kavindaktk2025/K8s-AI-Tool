# EKS log + metrics pipeline for LLM anomaly detection

Ships EKS application logs, infrastructure logs and cluster metrics into a vector database (Amazon OpenSearch Service, k-NN),
then uses Amazon Bedrock (Claude) to detect anomalies and answer questions about the cluster.

## 1. Architecture

```
 frontend ns (3x python+nginx) --calls--> backend ns (2x python)      monitoring ns: collector (node/pod metrics + warning events)
        \                                      /                               |
         +---- stdout JSON logs, nginx logs ---+---- kube-system infra logs ---+
                                  |
                    Fluent Bit DaemonSet (logging ns, IAM role for service account)
                                  |
                       Kinesis Data Firehose  (buffers ~60s)
                                  |
             Lambda: normalise record + Bedrock Titan Embeddings V2 (1024-d vector)
                                  |
          Amazon OpenSearch Service  <- the vector DB (index `eks-logs`, k-NN)   (failed docs -> S3 backup bucket)
                                  |
          scripts/ai_analyze.py -> Bedrock (Claude): anomaly report + Q&A (RAG)
```

| Component | Role |
|---|---|
| Fluent Bit | Tails `/var/log/containers`, adds pod/namespace metadata, sends to Firehose |
| Firehose | Reliable buffered delivery and retries, S3 backup of failed documents |
| Lambda + Bedrock | Standardises each record and adds a Titan text embedding (meaning as 1024 numbers) |
| OpenSearch | Stores text + vectors; keyword, filter and similarity (k-NN) search |
| collector pod | Prints node/pod CPU, memory, restarts, readiness and warning events as JSON lines, shipped like logs |
| `ai_analyze.py` | Gathers evidence from OpenSearch and asks Claude on Bedrock to judge it |

**Why OpenSearch as the vector DB:** managed, hybrid keyword + vector search, filters on namespace/level/time, plugs into
Bedrock / LangChain. Alternatives: OpenSearch Serverless (zero-ops, ~$175+/mo minimum) or Aurora PostgreSQL + pgvector.

**What an embedding is:** the Lambda sends each log line to Titan, which returns 1024 numbers representing its meaning.
Lines that mean the same ("failed to connect to backend ... timed out" / "cannot reach backend") get nearby vectors, so
similarity search finds them even with different wording. Identical messages (digits masked) reuse a cached vector, and
metric documents are not embedded.

## 2. Repository layout

| Path | Contents |
|---|---|
| `terraform/` | VPC, EKS 1.33 (3 x t3.medium; coredns, kube-proxy, vpc-cni with NetworkPolicy, metrics-server add-ons), OpenSearch, Firehose, Lambda, S3 backup bucket, Fluent Bit via Helm + IAM role (IRSA) |
| `k8s/` | `frontend` (3 replicas python + nginx sidecar, plus load generator), `backend` (2 replicas), `monitoring` (collector), `fault/deny-backend.yaml` |
| `lambda/embed_transform/` | Firehose transform Lambda; creates the k-NN index on first run |
| `scripts/` | `deploy.sh`, `break.sh`, `fix.sh`, `diagnose.sh`, `query_logs.py`, `ai_analyze.py` |

## 3. Prerequisites
- AWS CLI profile (e.g. `export AWS_PROFILE=admin-2`), Terraform >= 1.5, kubectl, Python 3 with `boto3` (`pip3 install boto3`;
  on Homebrew Python use a venv: `python3 -m venv .venv && . .venv/bin/activate && pip install boto3`).
- **Bedrock model access (us-east-1):** Titan Text Embeddings V2, plus the Claude model used by `ai_analyze.py`.
  Test Titan:
  ```bash
  aws bedrock-runtime invoke-model --region us-east-1 --model-id amazon.titan-embed-text-v2:0 \
    --content-type application/json --cli-binary-format raw-in-base64-out \
    --body '{"inputText":"hello","dimensions":1024,"normalize":true}' /tmp/out.json && head -c 150 /tmp/out.json
  ```
  The CLI itself prints only `{"contentType": "application/json"}`; the embedding is in the output file.
  If access is denied, enable it in Console -> Bedrock -> Model access (region us-east-1).

## 4. Deploy
```bash
export AWS_PROFILE=admin-2
cd infrastructure/terraform
terraform init
# Optional: allow your browser IP to open OpenSearch Dashboards (see section 7)
echo 'dashboards_allowed_cidrs = ["<your-public-ipv4>/32"]' > terraform.tfvars   # git-ignored
terraform apply            # ~20 min
cd .. && ./scripts/deploy.sh
```
Terraform outputs the cluster name, OpenSearch endpoint, Dashboards URL and Firehose stream name.

## 5. Break the connection and see the errors
```bash
./scripts/break.sh              # NetworkPolicy blocks all ingress to backend (also: `scale`, `errors`)
kubectl -n frontend logs -l app=frontend -c app --tail=10
# {"level": "ERROR", "service": "frontend", "message": "failed to connect to backend http://backend.backend.svc.cluster.local:8080: URLError: <urlopen error timed out>"}
./scripts/fix.sh                # undo everything break.sh did
```
The load generator sends a request every second, so errors keep flowing while the backend is broken.

## 6. Verify the data reached OpenSearch (allow 2-3 min for Firehose buffering)
```bash
cd infrastructure
export EP=$(terraform -chdir=terraform output -raw opensearch_endpoint)   # run from infrastructure/, not terraform/
python3 scripts/query_logs.py $EP counts                         # docs by source / namespace
python3 scripts/query_logs.py $EP errors 15                      # recent ERROR logs
python3 scripts/query_logs.py $EP similar "cannot reach backend service connection timeout"   # vector search
./scripts/diagnose.sh                                            # checks every hop if something is missing
```
`source` values: `app`, `infra` (kube-system, logging, monitoring, ...), `metric`, `event`.

### Checking the Bedrock (embedding) part
In Dashboards Dev Tools:
```
GET eks-logs/_count
{"query": {"exists": {"field": "embedding"}}}
GET eks-logs/_search?size=1
{"_source": ["message","embedding"], "query": {"term": {"level": "error"}}}
```
Logs/events missing an embedding should be ~0 (metric docs are skipped on purpose). Other checks:
- CloudWatch metric `AWS/Bedrock` `Invocations` for model `amazon.titan-embed-text-v2:0` (console: CloudWatch -> Metrics -> Bedrock -> By Model Id).
- `aws logs filter-log-events --log-group-name /aws/lambda/eks-anomaly-lab-embed-transform --filter-pattern '"embedding failed"'` should be empty.
- The `similar` query returning paraphrased matches is the end-to-end proof.
Invocation count is far lower than log count because of the embedding cache.

## 7. OpenSearch Dashboards
The domain accepts only IAM-signed requests, so a browser is "anonymous" and gets
`User: anonymous is not authorized to perform: es:ESHttpGet`. For the lab, allow your public IP:
```bash
terraform apply -var 'dashboards_allowed_cidrs=["<ipv4>/32"]'    # or put it in terraform.tfvars
```
- Use a plain IPv4 (`curl -4 -s https://checkip.amazonaws.com`); an empty/IPv6/whitespace value fails with
  `ValidationException: Invalid IP address in Conditions`. Pass it literally rather than via `$(curl ...)` if that happens.
- If your IP changes (VPN, new network) re-apply. Pass the variable on every apply or it is removed.

Then open `https://<endpoint>/_dashboards` and **create an index pattern** (Dashboards Management -> Index patterns ->
`eks-logs*`, time field `@timestamp`). Without an index pattern, Discover shows nothing even though data exists.
In Discover set the time range to Last 24 hours and try `level:error`, `source:metric and namespace:backend`, `source:infra`.

## 8. AI anomaly detection and Q&A (Bedrock + Claude)
```bash
export AWS_PROFILE=admin-2
export OPENSEARCH_ENDPOINT=$EP
# Default is us.anthropic.claude-sonnet-4-6. Model availability differs per account: Sonnet 4.5 is 'Legacy',
# and Sonnet/Haiku 5.x returned AccessDenied here. Cheaper option: us.anthropic.claude-haiku-4-5-20251001-v1:0.
# Test which models your account can call:
aws bedrock list-inference-profiles --region us-east-1 \
  --query "inferenceProfileSummaries[?contains(inferenceProfileId,'claude')].inferenceProfileId" --output text
export BEDROCK_MODEL_ID=<id>

python3 scripts/ai_analyze.py detect --window 5 --baseline 60
python3 scripts/ai_analyze.py ask "Why is the frontend failing?"
```
**`detect`** compares the last N minutes against the baseline before it: warn/error counts per namespace, grouped error
patterns (ids/numbers masked) flagged as NEW vs baseline, pod and node CPU/memory/restarts/readiness, Kubernetes warning events,
and a k-NN search for similar past events (RAG). Claude returns: Verdict (NORMAL/ANOMALY + severity), Anomalies, Likely root
cause, Recommended actions, Gaps.
**`ask`** embeds the question, retrieves the 15 most relevant logs by vector search, adds recent errors/metrics/events and answers with citations.

Suggested test: `./scripts/break.sh`, wait ~5 min, run `detect` (expect HIGH anomaly: new "failed to connect to backend" pattern,
backend pods healthy -> network path issue); `./scripts/fix.sh`, wait ~5 min, run `detect` again (expect NORMAL).
> Status: `ai_analyze.py` compiles but has not yet been run against a live cluster; the model id and field names may need small adjustments.

## 9. Document schema (`eks-logs`)
`@timestamp, source (app|infra|metric|event), record_type, namespace, pod, container, node, service, level, message, metrics{...}, raw, embedding[1024]`
Metric docs (CPU, memory, restarts, readiness) arrive every 30s from the collector. Control-plane logs go to CloudWatch
(`/aws/eks/eks-anomaly-lab/cluster`). Dynamic mapping is off, so unknown fields are stored but not indexed.

## 10. Issues hit during setup and the fixes applied
| Symptom | Cause | Fix |
|---|---|---|
| `terraform init` could not reach registry.terraform.io (403) | Restricted network while authoring | Run init/validate from an unrestricted network |
| `aws sts get-caller-identity` failed with proxy error `localhost:5214` | Proxy/network restriction in the authoring sandbox | Run the check in your own terminal |
| Browser: `User: anonymous is not authorized ... es:ESHttpGet` | Domain policy allowed IAM-signed requests only | Added `dashboards_allowed_cidrs` variable + IP-conditioned access policy (`opensearch.tf`) |
| `Invalid IP address in Conditions` on apply | `$(curl ...)` returned a bad value | Pass a clean IPv4 literally or use `terraform.tfvars` |
| `/aws/kinesisfirehose/...` log group not found; no delivery error visibility | Firehose error logging was not enabled | Added CloudWatch log group, `cloudwatch_logging_options`, and `logs:PutLogEvents` for the Firehose role (`pipeline.tf`) |
| One `processing-failed/` file in S3 from the first minutes | Start-up batch before the domain/index was ready; later batches succeeded | No change needed; verify with `query_logs.py ... counts` |
| Dashboards empty although data existed | No index pattern / narrow time range | Create `eks-logs*` pattern on `@timestamp`, widen time range (section 7) |
| Collector `HTTP Error 503` from `metrics.k8s.io`; no metric docs | API server could not reach the metrics-server add-on (port 10251) | Added node security-group rule for 10251 from the cluster SG (`vpc_eks.tf`); `kubectl top nodes` now works |
| Collector's own errors counted as application logs | `monitoring` was not in the infra namespace list | Added `monitoring` to `INFRA_NAMESPACES` in the Lambda |
| Converse `AccessDeniedException: ... is not available for this account` | Model exists in the region but is not enabled for the account (Sonnet/Haiku 5.x here) | Test models with a tiny `aws bedrock-runtime converse` call; working here: sonnet-4-6, haiku-4-5, opus-4-5, opus-4-6 |
| Converse `ResourceNotFoundException: Model is marked by provider as Legacy` | Default model (Sonnet 4.5) is legacy and unused for 30 days | Default changed to `us.anthropic.claude-sonnet-4-6`; override with `BEDROCK_MODEL_ID` |
| `scripts/... no such file` / `terraform -chdir=terraform` failed | Commands run from the wrong directory | Run from `infrastructure/` (section 6) |
| Errors only appear from one frontend pod | `curl` loop reuses one connection through kube-proxy | Harmless; check other pods' logs with `kubectl logs` if in doubt |
| `grep -iE` pattern split across lines in zsh | Pasted line wrap | Keep the command on one line |
| macOS `sed -i` failed | BSD sed needs a backup suffix | Use editor/`sed -i ''` |

## 11. Cost and cleanup
EKS control plane + NAT gateway + 3 x t3.medium + t3.medium.search + logs ~ $0.40-0.45/hr (~$10/day; ~$4-5 for 10 hours).
`terraform apply` takes ~20 min. To cut cost: `cluster_enabled_log_types = []` (removes CloudWatch control-plane logs), `node_desired_size = 2`.
Tear down (index data is lost with the domain):
```bash
kubectl delete -k k8s/
cd terraform && terraform destroy
```

## 12. Lab-only shortcuts to harden later
Public EKS/OpenSearch endpoints (IAM-signed or single-IP allow-list, no login), no OpenSearch fine-grained access control,
single-node domain, Docker Hub images, admin IAM user with long-lived key (rotate it; prefer SSO/role), no alerting or scheduled
detection yet (next step: run `ai_analyze.py detect` on a schedule via EventBridge + Lambda/CronJob and send results to SNS/Slack).
