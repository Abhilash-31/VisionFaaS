#!/usr/bin/env bash
# Quick look at the VisionFaaS cluster state.
set -uo pipefail
K="kubectl --context kind-visionfaas"
echo "== pods (visionfaas)"; $K -n visionfaas get pods -o wide
echo; echo "== scaled objects"; $K -n visionfaas get scaledobject
echo; echo "== fn-detect replicas"; $K -n visionfaas get deployment fn-detect
echo; echo "== queue length fn:detect"; $K -n visionfaas exec deploy/redis -- redis-cli llen fn:detect
echo; echo "== KEDA"; $K -n keda get pods
