#!/usr/bin/env bash
# Runs ON the EC2 instance (Ubuntu 24.04), started by scripts/deploy-aws.sh up.
# Installs Docker, k3s and Helm, then runs the same scripts/setup-local.sh as on the Mac
# against the k3s cluster (CLUSTER_MODE=existing). Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")/../.."
say() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }

say "Packages: Docker, Python venv"
sudo apt-get update -y -q
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io python3-venv python3-pip curl
# BuildKit (docker buildx) when the package exists; otherwise docker uses its older builder.
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker-buildx || true
sudo systemctl enable --now docker
sudo usermod -aG docker "${USER}"

say "k3s (Kubernetes), pulling localhost:5001 images from the local registry"
sudo mkdir -p /etc/rancher/k3s
sudo tee /etc/rancher/k3s/registries.yaml >/dev/null <<'YAML'
mirrors:
  "localhost:5001":
    endpoint:
      - "http://127.0.0.1:5001"
YAML
if ! command -v k3s >/dev/null 2>&1; then
  curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="server --disable traefik --write-kubeconfig-mode 644" sh -
fi
for _ in $(seq 1 60); do
  sudo k3s kubectl get nodes 2>/dev/null | grep -q ' Ready' && break
  sleep 5
done
sudo k3s kubectl get nodes -o wide
# kubeconfig with the context name the benchmarks use (VF_CONTEXT=visionfaas-aws)
mkdir -p "${HOME}/.kube"
sed -E 's/(name|cluster|user|current-context): default$/\1: visionfaas-aws/' /etc/rancher/k3s/k3s.yaml > "${HOME}/.kube/config"
chmod 600 "${HOME}/.kube/config"
# k3s's built-in kubectl reads /etc/rancher/k3s/k3s.yaml (context "default") unless KUBECONFIG
# is set, so point kubectl and helm at the renamed copy.
export KUBECONFIG="${HOME}/.kube/config"

if ! command -v helm >/dev/null 2>&1; then
  say "Helm"
  curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash
fi

say "VisionFaaS platform (scripts/setup-local.sh against k3s)"
# On the instance the services are on their NodePorts (kind maps them to 18080 etc. on the Mac).
# The docker group membership above only applies to new logins; sg gives it to this command.
sg docker -c "KUBECONFIG=${KUBECONFIG} CLUSTER_MODE=existing KUBE_CONTEXT=visionfaas-aws VF_CONTEXT=visionfaas-aws \
  VF_API_URL=http://localhost:30080 VF_GATEWAY_URL=http://localhost:30081 \
  VF_S3_ENDPOINT=http://localhost:30900 VF_REDIS_PORT=30379 bash scripts/setup-local.sh"
