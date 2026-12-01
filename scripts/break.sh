#!/usr/bin/env bash
# Deliberately break frontend -> backend connectivity.
#   ./break.sh            network policy blocks all ingress to backend (connection timeouts)
#   ./break.sh scale      scale backend to 0 (connection refused / no endpoints)
#   ./break.sh errors     backend returns random HTTP 500s (50%)
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-netpol}" in
  netpol) kubectl apply -f k8s/fault/deny-backend.yaml ;;
  scale)  kubectl -n backend scale deploy/backend --replicas=0 ;;
  errors) kubectl -n backend set env deploy/backend FAIL_RATE=0.5 ;;
  *) echo "unknown mode"; exit 1 ;;
esac
echo "Broken. Watch errors: kubectl -n frontend logs -l app=frontend -c app -f --tail=5"
