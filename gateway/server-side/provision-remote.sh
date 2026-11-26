#!/usr/bin/env bash
set -euo pipefail

# One-command operator provisioning script for remote VPS nodes.
# Usage: ./provision-remote.sh <ssh-host> [pubkey-path]

if [ $# -lt 1 ] || [ $# -gt 2 ]; then
  echo "Usage: $0 <ssh-host> [pubkey-path]" >&2
  exit 2
fi

SSH_HOST="$1"
PUBKEY_PATH="${2:-${HOME}/.ssh/id_ed25519_mcp_ro.pub}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ ! -f "${PUBKEY_PATH}" ]; then
  echo "ERROR: Public key file not found: ${PUBKEY_PATH}" >&2
  exit 1
fi

PUBKEY="$(tr -d '\r\n' < "${PUBKEY_PATH}")"
if [ -z "${PUBKEY}" ]; then
  echo "ERROR: Public key file is empty: ${PUBKEY_PATH}" >&2
  exit 1
fi

for f in setup-mcp-readonly.sh mcp-ro-gatekeeper.py mcp-ro-docker.py; do
  if [ ! -f "${SCRIPT_DIR}/${f}" ]; then
    echo "ERROR: Missing required file: ${SCRIPT_DIR}/${f}" >&2
    exit 1
  fi
done

echo "==> Copying server-side gatekeeper scripts to ${SSH_HOST}:/tmp ..."
scp -q \
  "${SCRIPT_DIR}/setup-mcp-readonly.sh" \
  "${SCRIPT_DIR}/mcp-ro-gatekeeper.py" \
  "${SCRIPT_DIR}/mcp-ro-docker.py" \
  "${SSH_HOST}:/tmp/"

PUBKEY_B64="$(printf '%s' "${PUBKEY}" | base64 | tr -d '\r\n')"

echo "==> Executing setup-mcp-readonly.sh on ${SSH_HOST} ..."
ssh -T "${SSH_HOST}" "bash -s" -- "${PUBKEY_B64}" << 'REMOTE_EOF'
set -euo pipefail
PUBKEY="$(printf '%s' "$1" | base64 -d)"
cleanup() {
  rm -f /tmp/setup-mcp-readonly.sh /tmp/mcp-ro-gatekeeper.py /tmp/mcp-ro-docker.py
}
trap cleanup EXIT

chmod +x /tmp/setup-mcp-readonly.sh /tmp/mcp-ro-gatekeeper.py /tmp/mcp-ro-docker.py
if [ "$(id -u)" -eq 0 ]; then
  /tmp/setup-mcp-readonly.sh --pubkey "${PUBKEY}" \
    --gatekeeper-src /tmp/mcp-ro-gatekeeper.py \
    --docker-src /tmp/mcp-ro-docker.py
else
  sudo /tmp/setup-mcp-readonly.sh --pubkey "${PUBKEY}" \
    --gatekeeper-src /tmp/mcp-ro-gatekeeper.py \
    --docker-src /tmp/mcp-ro-docker.py
fi
REMOTE_EOF

echo "==> Provisioning complete on ${SSH_HOST}."
