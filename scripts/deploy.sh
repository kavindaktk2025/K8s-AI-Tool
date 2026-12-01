#!/usr/bin/env bash
# Deploy apps + collector to the cluster (run after `terraform apply`).
set -euo pipefail
cd "$(dirname "$0")/.."
REGION=${AWS_REGION:-us-east-1}
CLUSTER=${CLUSTER_NAME:-eks-anomaly-lab}
aws eks update-kubeconfig --region "$REGION" --name "$CLUSTER"
kubectl apply -k k8s/
kubectl -n frontend rollout status deploy/frontend --timeout=180s
kubectl -n backend rollout status deploy/backend --timeout=180s
kubectl -n monitoring rollout status deploy/collector --timeout=180s
kubectl get pods -A -o wide | grep -E 'frontend|backend|monitoring|logging'
