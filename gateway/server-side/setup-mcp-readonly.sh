#!/usr/bin/env bash
set -euo pipefail

# Idempotent server-side setup for the read-only MCP SSH gatekeeper (mcp_ro).
# Usage: sudo bash setup-mcp-readonly.sh --pubkey "ssh-ed25519 AAAA... comment"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PUBKEY="${MCP_RO_SSH_PUBKEY:-}"
GATEKEEPER_SRC="${SCRIPT_DIR}/mcp-ro-gatekeeper.py"
DOCKER_HELPER_SRC="${SCRIPT_DIR}/mcp-ro-docker.py"

while [ $# -gt 0 ]; do
  case "$1" in
    --pubkey)
      PUBKEY="${2:-}"
      shift 2
      ;;
    --gatekeeper-src)
      GATEKEEPER_SRC="${2:-}"
      shift 2
      ;;
    --docker-src)
      DOCKER_HELPER_SRC="${2:-}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--pubkey <ssh-pubkey>] [--gatekeeper-src <path>] [--docker-src <path>]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "setup-mcp-readonly.sh must be run as root" >&2
  exit 1
fi

if [ -z "${PUBKEY}" ]; then
  echo "ERROR: SSH public key required via --pubkey or MCP_RO_SSH_PUBKEY" >&2
  exit 1
fi

if ! printf '%s\n' "${PUBKEY}" | grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521|sk-ssh-ed25519@openssh\.com)[[:space:]]+[A-Za-z0-9+/=]+([[:space:]]+.*)?$'; then
  echo "ERROR: Invalid SSH public key format" >&2
  exit 1
fi

if [ ! -f "${GATEKEEPER_SRC}" ] || [ ! -f "${DOCKER_HELPER_SRC}" ]; then
  echo "ERROR: Missing source scripts (${GATEKEEPER_SRC}, ${DOCKER_HELPER_SRC})" >&2
  exit 1
fi

echo "==> Provisioning mcp_ro user and read-only gatekeeper..."

# 1. Create or reconcile system user mcp_ro
if ! id mcp_ro >/dev/null 2>&1; then
  useradd --system --no-create-home --home-dir /var/lib/mcp-ro --shell /bin/sh mcp_ro
fi
usermod -p '*' mcp_ro >/dev/null 2>&1 || true

# Ensure mcp_ro is NEVER in privileged groups
for forbidden_grp in docker sudo wheel admin; do
  if id -nG mcp_ro 2>/dev/null | tr ' ' '\n' | grep -qx "${forbidden_grp}"; then
    gpasswd -d mcp_ro "${forbidden_grp}" >/dev/null 2>&1 || deluser mcp_ro "${forbidden_grp}" >/dev/null 2>&1 || true
  fi
done

# Grant read-only log access where supported
for ro_grp in adm systemd-journal; do
  if getent group "${ro_grp}" >/dev/null 2>&1; then
    usermod -aG "${ro_grp}" mcp_ro >/dev/null 2>&1 || true
  fi
done

# 2. Prepare locked-down root-owned SSH home & forced-command authorized_keys
install -d -o root -g root -m 0755 /var/lib/mcp-ro
install -d -o root -g root -m 0755 /var/lib/mcp-ro/.ssh

AUTH_LINE="restrict,command=\"/usr/local/bin/mcp-ro-gatekeeper\" ${PUBKEY}"
TMP_AUTH="$(mktemp)"
printf '%s\n' "${AUTH_LINE}" > "${TMP_AUTH}"
install -o root -g root -m 0644 "${TMP_AUTH}" /var/lib/mcp-ro/.ssh/authorized_keys
rm -f "${TMP_AUTH}"
chmod 0555 /var/lib/mcp-ro

# 3. Install Python gatekeeper and NOEXEC Docker helper
PY3_BIN="$(command -v python3 || echo /usr/bin/python3)"
install -d -o root -g root -m 0755 /usr/local/bin /usr/local/libexec
install -o root -g root -m 0755 "${GATEKEEPER_SRC}" /usr/local/bin/mcp-ro-gatekeeper
install -o root -g root -m 0755 "${DOCKER_HELPER_SRC}" /usr/local/libexec/mcp-ro-docker
"${PY3_BIN}" -c '
import sys
from pathlib import Path

shebang = "#!" + sys.argv[1] + "\n"
for target in sys.argv[2:]:
    path = Path(target)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    if lines:
        lines[0] = shebang
    else:
        lines = [shebang]
    path.write_text("".join(lines), encoding="utf-8")
' "${PY3_BIN}" /usr/local/bin/mcp-ro-gatekeeper /usr/local/libexec/mcp-ro-docker

# 4. Install and validate sudoers NOEXEC rule (omit !requiretty on sudo-rs where it is unsupported)
TMP_SUDOERS="$(mktemp)"
cat << 'EOF' > "${TMP_SUDOERS}"
Defaults:mcp_ro !requiretty
mcp_ro ALL=(root) NOPASSWD: NOEXEC: /usr/local/libexec/mcp-ro-docker *
EOF
chmod 0440 "${TMP_SUDOERS}"
if ! visudo -cf "${TMP_SUDOERS}" >/dev/null 2>&1; then
  cat << 'EOF' > "${TMP_SUDOERS}"
mcp_ro ALL=(root) NOPASSWD: NOEXEC: /usr/local/libexec/mcp-ro-docker *
EOF
  chmod 0440 "${TMP_SUDOERS}"
  visudo -cf "${TMP_SUDOERS}"
fi
install -o root -g root -m 0440 "${TMP_SUDOERS}" /etc/sudoers.d/mcp-ro
rm -f "${TMP_SUDOERS}"

# 5. Harden /opt/*/.env* permissions so unprivileged local users cannot read secrets
for env_file in /opt/*/.env /opt/*/.env.*; do
  if [ -f "${env_file}" ]; then
    chmod 600 "${env_file}"
  fi
done

# 6. Grant narrow read-only ACLs for aaPanel Nginx configs and logs (never /www/server/panel/data)
if { [ -d /www/server/panel/vhost/nginx ] || [ -d /www/wwwlogs ]; } && ! command -v setfacl >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
  DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq acl >/dev/null 2>&1 || true
fi
if command -v setfacl >/dev/null 2>&1; then
  for parent_dir in /www /www/server /www/server/panel /www/server/panel/vhost; do
    if [ -d "${parent_dir}" ]; then
      setfacl -m u:mcp_ro:x "${parent_dir}"
    fi
  done
  if [ -d /www/server/panel/vhost/nginx ]; then
    setfacl -R -m u:mcp_ro:rX /www/server/panel/vhost/nginx
    find /www/server/panel/vhost/nginx -type d -exec setfacl -m d:u:mcp_ro:rX {} +
  fi
  if [ -d /www/wwwlogs ]; then
    setfacl -R -m u:mcp_ro:rX /www/wwwlogs
    find /www/wwwlogs -type d -exec setfacl -m d:u:mcp_ro:rX {} +
  fi
fi

echo "==> mcp_ro read-only gatekeeper installed successfully."
