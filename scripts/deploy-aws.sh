#!/usr/bin/env bash
# VisionFaaS on AWS (O5): one EC2 instance running k3s with the same platform as the local
# cluster. See docs/O5-runbook.md.
#
# Accounts made with AWS's newer sign-up ("projects") only accept EC2 API calls from inside
# AWS, so the commands that create or change the instance run in AWS CloudShell, and the ones
# that use it (SSH, the tunnel) run on the Mac. Where the Mac's AWS CLI is allowed, everything
# can run on the Mac.
#
#   On the Mac
#     pack                 bundle the project + this Mac's SSH key and address for CloudShell
#     attach <IP>          remember the instance's address (printed by up/start in CloudShell)
#     logs                 follow the installation on the instance
#     install              copy this project to the instance again and re-run the installation
#     tunnel               forward the platform's ports to this Mac (leave it running)
#     env                  settings for the benchmarks:  eval "$(bash scripts/deploy-aws.sh env)"
#     ssh                  a shell on the instance
#     run '<command>'      copy bench/ and examples/ to the instance and run a benchmark THERE,
#                          in the background (e.g. run '.venv/bin/python bench/o6_eval.py')
#     runlog               follow it (Ctrl-C stops following, not the run)
#     fetch                copy the instance's bench/results/ to this Mac
#   In CloudShell (or anywhere the AWS CLI may call EC2)
#     check                ask AWS whether this account may run the deployment (creates nothing)
#     up                   create the instance, start the installation (20-30 min, runs on the instance)
#     status | stop | start | destroy
#     allow <IP>           also allow SSH from this address (e.g. when the Mac's address changed)
#
# Settings: AWS_REGION (default us-east-1), INSTANCE_TYPE (default c7g.4xlarge: 16 vCPUs, 32 GiB,
# arm64 like the Mac; enough for 10 function pods at 1 CPU each). Only SSH (port 22) is open,
# and only to the addresses allowed; everything else goes through the SSH tunnel.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REGION="${AWS_REGION:-us-east-1}"
TYPE="${INSTANCE_TYPE:-c7g.4xlarge}"
NAME=visionfaas
DIR="${ROOT}/.cache/aws"
STATE="${DIR}/state.env"          # instance id, security group, address (where up ran)
ACCESS="${DIR}/access.env"        # address only (on the Mac, from attach)
KEY="${DIR}/visionfaas-key.pem"   # this machine's SSH key
MAC_DIR="${ROOT}/.mac"            # in the CloudShell bundle: the Mac's public key and address
KEY_NAME=visionfaas-key
SG_NAME=visionfaas-ssh
AWS="aws --region ${REGION}"
mkdir -p "${DIR}"
SSH_OPTS=(-i "${KEY}" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="${DIR}/known_hosts"
          -o ServerAliveInterval=30 -o ConnectTimeout=10)
# Local ports for the tunnel: the kind cluster's ports + 10000, so both can run at once.
PORTS=("28080:30080" "28081:30081" "29000:30900" "29001:30901" "26379:30379" "25432:30432"
       "23000:30300" "29090:30090" "29093:30093" "26443:6443")

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

need_aws() {
  command -v aws >/dev/null 2>&1 || die "the AWS CLI is not installed"
  ${AWS} sts get-caller-identity --query Account --output text >/dev/null 2>&1 \
    || die "the AWS CLI has no working credentials here (on the Mac: aws login; or use CloudShell)"
}
# shellcheck source=/dev/null
load_state() { [ -f "${STATE}" ] || die "no instance yet: bash scripts/deploy-aws.sh up (in CloudShell)"; source "${STATE}"; }
save_state() { printf 'INSTANCE_ID=%s\nSG_ID=%s\nREGION=%s\nIP=%s\n' "${INSTANCE_ID}" "${SG_ID}" "${REGION}" "${IP:-}" > "${STATE}"; }
# The address for SSH: from attach (Mac) or from the state (where up ran).
load_ip() {
  IP=""
  # shellcheck source=/dev/null
  [ -f "${ACCESS}" ] && source "${ACCESS}"
  # shellcheck source=/dev/null
  [ -z "${IP}" ] && [ -f "${STATE}" ] && source "${STATE}"
  [ -n "${IP:-}" ] || die "no instance address yet: run up in CloudShell, then here: bash scripts/deploy-aws.sh attach <IP>"
  [ -f "${KEY}" ] || die "no SSH key in ${KEY}: run  bash scripts/deploy-aws.sh pack  first"
}
instance_state() { ${AWS} ec2 describe-instances --instance-ids "${INSTANCE_ID}" --query 'Reservations[0].Instances[0].State.Name' --output text 2>/dev/null || echo gone; }
refresh_ip() { IP="$(${AWS} ec2 describe-instances --instance-ids "${INSTANCE_ID}" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)"; save_state; }
my_ip() { curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]'; }
allow_ip() {  # allow_ip <ipv4>
  ${AWS} ec2 authorize-security-group-ingress --group-id "${SG_ID}" --protocol tcp --port 22 --cidr "$1/32" >/dev/null 2>&1 \
    && echo "SSH allowed from $1" || echo "SSH already allowed from $1"
}
allow_known_ips() {
  allow_ip "$(my_ip)"
  if [ -f "${MAC_DIR}/mac-ip" ]; then allow_ip "$(tr -d '[:space:]' < "${MAC_DIR}/mac-ip")"; fi
}
ssh_ok() { ssh "${SSH_OPTS[@]}" -o BatchMode=yes "ubuntu@${IP}" true 2>/dev/null; }
make_key() { [ -f "${KEY}" ] || ssh-keygen -q -t ed25519 -N '' -C "visionfaas-$(hostname -s 2>/dev/null || echo host)" -f "${KEY}"; }

# Current Ubuntu 24.04 image: from Canonical's SSM parameter, or the newest matching image
# Canonical (099720109477) publishes.
ubuntu_ami() {  # ubuntu_ami <arm64|amd64>
  local id
  id="$(${AWS} ssm get-parameter --name "/aws/service/canonical/ubuntu/server/24.04/stable/current/$1/hvm/ebs-gp3/ami-id" \
        --query Parameter.Value --output text 2>/dev/null || true)"
  if [ -z "${id}" ] || [ "${id}" = None ]; then
    id="$(${AWS} ec2 describe-images --owners 099720109477 \
          --filters "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-$1-server-*" "Name=state,Values=available" \
          --query 'sort_by(Images, &CreationDate)[-1].ImageId' --output text)"
  fi
  [ -n "${id}" ] && [ "${id}" != None ] || die "could not find an Ubuntu 24.04 ($1) image in ${REGION}"
  echo "${id}"
}
arch_of() { case "$1" in *[0-9]g.*|*[0-9]gd.*|*[0-9]gn.*) echo arm64 ;; *) echo amd64 ;; esac; }

# ------------------------------------------------------------------ Mac side
# Copies the project to the instance and starts scripts/aws/remote-bootstrap.sh there. The
# installation runs ON the instance, so it carries on if this session closes (CloudShell ends
# idle sessions). Follow it with: logs
install_on_instance() {
  say "Copying the project to the instance"
  ( cd "${ROOT}" && tar czf - --exclude=./.venv --exclude=./.venv-test --exclude='*/node_modules' --exclude=./.cache --exclude=./.mac \
      --exclude=./bench/results --exclude=./.git --exclude='*/dist' --exclude='*/__pycache__' --exclude='*/.pytest_cache' . ) \
    | ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'mkdir -p visionfaas && tar xzf - -C visionfaas'

  say "Starting the installation on the instance (k3s, KEDA, the platform: 20-30 minutes)"
  ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" \
    'nohup bash -c "bash visionfaas/scripts/aws/remote-bootstrap.sh; echo BOOTSTRAP-EXIT=\$?" > bootstrap.log 2>&1 < /dev/null & echo $! > bootstrap.pid'
}

cmd_pack() {
  make_key
  local ip; ip="$(my_ip)"
  local out="${DIR}/visionfaas-for-cloudshell.tgz"
  local tmp; tmp="$(mktemp -d)"
  mkdir -p "${tmp}/.mac"
  cp "${KEY}.pub" "${tmp}/.mac/mac-key.pub"
  echo "${ip}" > "${tmp}/.mac/mac-ip"
  ( cd "${ROOT}" && COPYFILE_DISABLE=1 tar cf - --exclude=./.venv --exclude=./.venv-test --exclude='*/node_modules' \
      --exclude=./.cache --exclude=./.mac --exclude=./bench/results --exclude=./.git --exclude='*/dist' \
      --exclude='*/__pycache__' --exclude='*/.pytest_cache' . ) | ( cd "${tmp}" && tar xf - )
  ( cd "${tmp}" && COPYFILE_DISABLE=1 tar czf "${out}" . )
  rm -rf "${tmp}"
  echo "Made ${out} ($(du -h "${out}" | cut -f1)) with this Mac's public key and address ${ip}."
  cat <<TXT
In CloudShell: Actions > Upload file > choose that file, then run:
  mkdir -p visionfaas && tar xzf visionfaas-for-cloudshell.tgz -C visionfaas && cd visionfaas
  bash scripts/deploy-aws.sh up
TXT
}

cmd_attach() {
  [ -n "${1:-}" ] || die "usage: bash scripts/deploy-aws.sh attach <IP printed in CloudShell>"
  printf 'IP=%s\n' "$1" > "${ACCESS}"
  IP="$1"
  [ -f "${KEY}" ] || die "no SSH key in ${KEY}: run pack first (and up again in CloudShell with the new bundle)"
  if ssh_ok; then echo "SSH to $1 works."; else die "SSH to $1 does not answer: wait a minute, or in CloudShell run  bash scripts/deploy-aws.sh allow $(my_ip)"; fi
  fetch_kubeconfig || true
}

fetch_kubeconfig() {
  if ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'test -f ~/.kube/config'; then
    ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'cat ~/.kube/config' \
      | sed 's#https://127.0.0.1:6443#https://127.0.0.1:26443#' > "${DIR}/kubeconfig"
    chmod 600 "${DIR}/kubeconfig"
    echo "kubeconfig saved (context visionfaas-aws)"
  else
    echo "k3s is not installed yet on the instance; the kubeconfig is fetched by the next tunnel"
    return 1
  fi
}

cmd_install() {
  load_ip
  if ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'test -f bootstrap.pid && kill -0 "$(cat bootstrap.pid)" 2>/dev/null'; then
    die "an installation is still running on ${IP}: bash scripts/deploy-aws.sh logs"
  fi
  install_on_instance
  echo "Follow it with:  bash scripts/deploy-aws.sh logs"
}

# Benchmarks run ON the instance against the NodePorts, so no tunnel or internet hop is measured.
# shellcheck disable=SC2016  # expands on the instance
REMOTE_ENV='export KUBECONFIG=$HOME/.kube/config VF_CONTEXT=visionfaas-aws VF_API_URL=http://localhost:30080 VF_GATEWAY_URL=http://localhost:30081 VF_S3_ENDPOINT=http://localhost:30900 VF_REDIS_PORT=30379 PYTHONUNBUFFERED=1'

cmd_run() {
  [ -n "${1:-}" ] || die "usage: bash scripts/deploy-aws.sh run '.venv/bin/python bench/o6_eval.py [options]'"
  load_ip
  if ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'test -f run.pid && kill -0 "$(cat run.pid)" 2>/dev/null'; then
    die "a run is still going on ${IP}: bash scripts/deploy-aws.sh runlog"
  fi
  say "Copying bench/ and examples/ to the instance"
  ( cd "${ROOT}" && COPYFILE_DISABLE=1 tar czf - --exclude='*/__pycache__' --exclude=./bench/results --exclude=./bench/data bench examples ) \
    | ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'tar xzf - -C visionfaas'
  say "Starting on the instance: $1"
  # shellcheck disable=SC2029  # the command is meant to expand on the instance
  ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" \
    "cd visionfaas && ${REMOTE_ENV} && { nohup bash -c '$1; echo RUN-EXIT=\$?' > ~/run.log 2>&1 < /dev/null & echo \$! > ~/run.pid; }"
  echo "Running. Follow it with:  bash scripts/deploy-aws.sh runlog     (it ends with RUN-EXIT=0)"
}

cmd_runlog() {
  load_ip
  ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" \
    'test -f run.pid || { echo "nothing started yet"; exit 1; }; tail -n +1 -f --pid="$(cat run.pid)" run.log'
}

cmd_fetch() {
  load_ip
  ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'cd visionfaas && test -d bench/results && tar czf - bench/results' | ( cd "${ROOT}" && tar xzf - )
  echo "copied the instance's bench/results/ into ${ROOT}/bench/results/"
}

cmd_logs() {
  load_ip
  # Follows the installation log until the installation ends (then prints its exit status).
  ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" \
    'test -f bootstrap.pid || { echo "no installation started"; exit 1; }; tail -n +1 -f --pid="$(cat bootstrap.pid)" bootstrap.log'
}

cmd_tunnel() {
  load_ip
  local args=()
  for p in "${PORTS[@]}"; do args+=(-L "${p%%:*}:localhost:${p##*:}"); done
  fetch_kubeconfig || true
  echo "Tunnel to ${IP} open (Ctrl-C to close). Dashboard http://localhost:28080 · Grafana http://localhost:23000"
  echo "In another window:  eval \"\$(bash scripts/deploy-aws.sh env)\""
  exec ssh "${SSH_OPTS[@]}" -N "${args[@]}" "ubuntu@${IP}"
}

cmd_env() {
  cat <<ENV
export VF_CONTEXT=visionfaas-aws
export KUBECONFIG="\${HOME}/.kube/config:${DIR}/kubeconfig"
export VF_API_URL=http://localhost:28080 VF_GATEWAY_URL=http://localhost:28081
export VF_S3_ENDPOINT=http://localhost:29000 VF_REDIS_PORT=26379
export VF_PROMETHEUS_URL=http://localhost:29090 VF_ALERTMANAGER_URL=http://localhost:29093 VF_GRAFANA_URL=http://localhost:23000
echo "benchmarks now target AWS (tunnel must be open); open a new Terminal window for the local cluster"
ENV
}

cmd_ssh() { load_ip; exec ssh "${SSH_OPTS[@]}" -t "ubuntu@${IP}"; }

# ------------------------------------------------------------- AWS API side
# Asks AWS whether this account may do each step (--dry-run: nothing is created, nothing is billed).
dry() {  # dry <label> <aws ec2 args...>
  local label="$1"; shift
  local out; out="$(${AWS} ec2 "$@" --dry-run 2>&1 || true)"
  case "${out}" in
    *DryRunOperation*) printf '  ALLOWED  %s\n' "${label}" ;;
    *UnauthorizedOperation*|*"explicit deny"*) printf '  DENIED   %s\n' "${label}"; DENIED=1 ;;
    *) printf '  ?        %s: %s\n' "${label}" "$(printf '%s' "${out}" | head -c 300)" ;;
  esac
}
cmd_check() {
  need_aws
  DENIED=0
  local arch ami; arch="$(arch_of "${TYPE}")"
  ami="$(ubuntu_ami "${arch}")"
  echo "Account $(${AWS} sts get-caller-identity --query Account --output text), region ${REGION} (nothing is created):"
  [ -f "${DIR}/check.pub" ] || ssh-keygen -q -t ed25519 -N '' -C check -f "${DIR}/check"
  dry "import a key pair" import-key-pair --key-name visionfaas-check --public-key-material "fileb://${DIR}/check.pub"
  dry "create a security group" create-security-group --group-name visionfaas-check --description check
  dry "start a ${TYPE} (${arch}) instance" run-instances --image-id "${ami}" --instance-type "${TYPE}" --count 1
  if [ "${DENIED}" = 0 ]; then echo "All allowed: bash scripts/deploy-aws.sh up"; else echo "Something is denied (see above)."; fi
}

cmd_up() {
  need_aws
  [ -f "${MAC_DIR}/mac-key.pub" ] || echo "note: no Mac key in this bundle (${MAC_DIR}); only this machine will reach the instance"
  if [ -f "${STATE}" ]; then
    # shellcheck source=/dev/null
    source "${STATE}"
    local st; st="$(instance_state)"
    if [ "${st}" = running ] || [ "${st}" = pending ] || [ "${st}" = stopped ]; then
      say "Instance ${INSTANCE_ID} already exists (${st}); installing on it again"
      [ "${st}" = stopped ] && cmd_start
    else
      rm -f "${STATE}"
    fi
  fi
  if [ ! -f "${STATE}" ]; then
    say "Key pair ${KEY_NAME}"
    if [ ! -f "${KEY}" ]; then
      make_key
      ${AWS} ec2 delete-key-pair --key-name "${KEY_NAME}" >/dev/null 2>&1 || true
    fi
    if ! ${AWS} ec2 describe-key-pairs --key-names "${KEY_NAME}" >/dev/null 2>&1; then
      ${AWS} ec2 import-key-pair --key-name "${KEY_NAME}" --public-key-material "fileb://${KEY}.pub" >/dev/null
      echo "public key imported as ${KEY_NAME}"
    fi
    say "Security group ${SG_NAME} (SSH only from the allowed addresses)"
    SG_ID="$(${AWS} ec2 describe-security-groups --filters "Name=group-name,Values=${SG_NAME}" --query 'SecurityGroups[0].GroupId' --output text 2>/dev/null || true)"
    if [ -z "${SG_ID}" ] || [ "${SG_ID}" = None ]; then
      SG_ID="$(${AWS} ec2 create-security-group --group-name "${SG_NAME}" --description 'VisionFaaS: SSH from allowed addresses' --query GroupId --output text)"
    fi
    allow_known_ips
    local arch ami; arch="$(arch_of "${TYPE}")"; ami="$(ubuntu_ami "${arch}")"
    say "Launching ${TYPE} (${arch}, Ubuntu 24.04 ${ami}) in ${REGION}"
    INSTANCE_ID="$(${AWS} ec2 run-instances --image-id "${ami}" --instance-type "${TYPE}" --key-name "${KEY_NAME}" \
      --security-group-ids "${SG_ID}" \
      --block-device-mappings '[{"DeviceName":"/dev/sda1","Ebs":{"VolumeSize":40,"VolumeType":"gp3","DeleteOnTermination":true}}]' \
      --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${NAME}},{Key=project,Value=visionfaas}]" \
      --query 'Instances[0].InstanceId' --output text)"
    IP=""; save_state
    echo "instance ${INSTANCE_ID}; waiting until it runs ..."
    ${AWS} ec2 wait instance-running --instance-ids "${INSTANCE_ID}"
  fi
  refresh_ip
  say "Waiting for SSH on ${IP}"
  for _ in $(seq 1 60); do ssh_ok && break; sleep 5; done
  ssh_ok || die "SSH to ${IP} does not answer"
  if [ -f "${MAC_DIR}/mac-key.pub" ]; then
    ssh "${SSH_OPTS[@]}" "ubuntu@${IP}" 'k="$(cat)"; grep -qxF "$k" ~/.ssh/authorized_keys || echo "$k" >> ~/.ssh/authorized_keys' < "${MAC_DIR}/mac-key.pub"
    echo "the Mac's SSH key is allowed on the instance"
  fi

  install_on_instance
  cat <<TXT

Instance ${INSTANCE_ID} (${TYPE}) at ${IP}. The installation is running on it.
On your Mac (in ~/Documents/VisionFaaS):
  bash scripts/deploy-aws.sh attach ${IP}
  bash scripts/deploy-aws.sh logs          (follow the installation; it ends with BOOTSTRAP-EXIT=0)
Here, to follow it instead:  bash scripts/deploy-aws.sh logs
Stop the instance when you are not using it (here):  bash scripts/deploy-aws.sh stop
TXT
}

cmd_status() {
  need_aws; load_state
  ${AWS} ec2 describe-instances --instance-ids "${INSTANCE_ID}" \
    --query 'Reservations[0].Instances[0].[InstanceId,InstanceType,State.Name,PublicIpAddress,LaunchTime]' --output table
}

cmd_stop() {
  need_aws; load_state
  ${AWS} ec2 stop-instances --instance-ids "${INSTANCE_ID}" >/dev/null
  echo "stopping ${INSTANCE_ID} ..."; ${AWS} ec2 wait instance-stopped --instance-ids "${INSTANCE_ID}"
  echo "stopped (the 40 GB disk is kept and still billed at the EBS rate)"
}

cmd_start() {
  need_aws; load_state
  ${AWS} ec2 start-instances --instance-ids "${INSTANCE_ID}" >/dev/null
  echo "starting ${INSTANCE_ID} ..."; ${AWS} ec2 wait instance-running --instance-ids "${INSTANCE_ID}"
  refresh_ip; allow_known_ips
  echo "running at ${IP} (a new address after every start)."
  echo "On your Mac:  bash scripts/deploy-aws.sh attach ${IP}    (k3s and the platform need 2-3 minutes to come up)"
}

cmd_allow() {
  [ -n "${1:-}" ] || die "usage: bash scripts/deploy-aws.sh allow <IPv4 address>"
  need_aws; load_state; allow_ip "$1"
}

cmd_destroy() {
  need_aws; load_state
  printf 'This deletes instance %s, its disk, security group %s and key pair %s. Type destroy to continue: ' "${INSTANCE_ID}" "${SG_ID}" "${KEY_NAME}"
  read -r answer
  [ "${answer}" = destroy ] || die "cancelled"
  ${AWS} ec2 terminate-instances --instance-ids "${INSTANCE_ID}" >/dev/null
  echo "terminating ..."; ${AWS} ec2 wait instance-terminated --instance-ids "${INSTANCE_ID}"
  ${AWS} ec2 delete-security-group --group-id "${SG_ID}" || echo "could not delete the security group (delete it in the console)"
  ${AWS} ec2 delete-key-pair --key-name "${KEY_NAME}" || true
  mv -f "${STATE}" "${STATE}.destroyed"
  echo "deleted."
}

case "${1:-}" in
  pack) cmd_pack ;; install) cmd_install ;; attach) cmd_attach "${2:-}" ;; logs) cmd_logs ;; run) cmd_run "${2:-}" ;; runlog) cmd_runlog ;; fetch) cmd_fetch ;; tunnel) cmd_tunnel ;; env) cmd_env ;; ssh) cmd_ssh ;;
  check) cmd_check ;; up) cmd_up ;; status) cmd_status ;; stop) cmd_stop ;; start) cmd_start ;;
  allow) cmd_allow "${2:-}" ;; destroy) cmd_destroy ;;
  *) sed -n 2,30p "$0"; exit 1 ;;
esac
