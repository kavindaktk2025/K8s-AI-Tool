#!/usr/bin/env bash
# Undo everything break.sh did.
set -euo pipefail
cd "$(dirname "$0")/.."
kubectl delete -f k8s/fault/deny-backend.yaml --ignore-not-found
kubectl -n backend scale deploy/backend --replicas=2
kubectl -n backend set env deploy/backend FAIL_RATE=0
echo "Fixed."
