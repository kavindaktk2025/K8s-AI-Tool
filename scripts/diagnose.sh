#!/usr/bin/env bash
# Checks each hop of: app -> Fluent Bit -> Firehose -> Lambda -> OpenSearch. Run with AWS_PROFILE set.
cd "$(dirname "$0")/.."
REGION=${AWS_REGION:-us-east-1}; NAME=${NAME:-eks-anomaly-lab}
H() { printf '\n===== %s =====\n' "$*"; }

H "1. App is logging errors?"
kubectl -n frontend logs -l app=frontend -c app --tail=3 2>&1

H "2. Fluent Bit pods"
kubectl -n logging get pods 2>&1
kubectl -n logging logs -l app.kubernetes.io/name=fluent-bit --tail=15 2>&1 | grep -iE "error|warn|denied|firehose|fail" | head -15 || true

H "3. Firehose stream status + records received (last 1h)"
aws firehose describe-delivery-stream --region $REGION --delivery-stream-name $NAME-logs \
  --query 'DeliveryStreamDescription.DeliveryStreamStatus' --output text
aws cloudwatch get-metric-statistics --region $REGION --namespace AWS/Firehose --metric-name IncomingRecords \
  --dimensions Name=DeliveryStreamName,Value=$NAME-logs --start-time "$(date -u -v-1H +%FT%TZ 2>/dev/null || date -u -d '-1 hour' +%FT%TZ)" \
  --end-time "$(date -u +%FT%TZ)" --period 3600 --statistics Sum --query 'Datapoints[].Sum' --output text

H "4. Lambda logs (errors)"
aws logs tail /aws/lambda/$NAME-embed-transform --region $REGION --since 1h 2>&1 | grep -iE "error|fail|denied|traceback|REPORT" | tail -15

H "5. Firehose delivery errors / failed docs in S3"
aws logs tail /aws/kinesisfirehose/$NAME-logs --region $REGION --since 1h 2>&1 | tail -10
aws s3 ls s3://$NAME-firehose-backup-$(aws sts get-caller-identity --query Account --output text)/ --recursive 2>&1 | tail -5

H "6. OpenSearch index"
EP=$(terraform -chdir=terraform output -raw opensearch_endpoint)
python3 scripts/query_logs.py "$EP" counts 2>&1 | head -30
