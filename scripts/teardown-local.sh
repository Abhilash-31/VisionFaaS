#!/usr/bin/env bash
# Deletes the local kind cluster. Pass --all to also remove the local registry
# container (and with it every image pushed to localhost:5001).
set -euo pipefail
kind delete cluster --name visionfaas
if [ "${1:-}" = "--all" ]; then
  docker rm -f kind-registry >/dev/null 2>&1 && echo "removed kind-registry" || true
fi
