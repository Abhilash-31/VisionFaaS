#!/usr/bin/env bash
# Switch how the object store (RustFS) delivers upload events to the gateway, then re-apply
# the bucket notification rules of every function with an upload trigger.
#   direct  empty queue directory = no queue: each event is sent immediately (default in
#           30-objectstore.yaml); events that arrive while the gateway is down are lost.
#   queued  events are written to a queue directory and sent in batches (every 5 s or 16
#           events); survives gateway restarts.
# Compare with:  .venv/bin/python bench/o1_uploads.py warm --count 10   ("upload -> job queued")
set -euo pipefail
K="kubectl --context kind-visionfaas -n visionfaas"
API="${VF_API_URL:-http://localhost:18080}"
case "${1:-}" in
  queued) ${K} set env deployment/objectstore RUSTFS_NOTIFY_WEBHOOK_QUEUE_DIR_PRIMARY=/notify-queue ;;
  direct) ${K} set env deployment/objectstore RUSTFS_NOTIFY_WEBHOOK_QUEUE_DIR_PRIMARY= ;;
  *) echo "usage: $0 direct|queued" >&2; exit 1 ;;
esac
${K} rollout status deployment/objectstore --timeout=300s
sleep 3
echo "re-applying bucket notification rules:"
for fn in $(curl -sf "${API}/api/functions" | python3 -c 'import json,sys; print(" ".join(f["name"] for f in json.load(sys.stdin) if f["trigger"]["type"] == "storage"))'); do
  curl -sf -X POST "${API}/api/functions/${fn}/redeploy" \
    | python3 -c 'import json,sys; f=json.load(sys.stdin); print("  %s: %s %s" % (f["name"], f["status"], f.get("statusMessage") or "(notifications ok)"))'
done
echo "object store now delivers events: $1"
