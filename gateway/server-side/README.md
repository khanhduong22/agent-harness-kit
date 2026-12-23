# Server-Side Read-Only Gatekeeper (`mcp_ro`)

Hardened SSH forced-command gatekeeper and `NOEXEC` Docker helper enabling zero-mutation remote diagnostics for AI agents via `kido-mcp-gateway`'s `ops` MCP upstream.

## Security Architecture

1. **Unprivileged Account (`mcp_ro`)**:
   - System user with `--no-create-home`, home `/var/lib/mcp-ro` (`root:root 0555`), `.ssh` (`root:root 0755`), and `authorized_keys` (`root:root 0644`).
   - Explicitly excluded from `docker`, `sudo`, `wheel`, and `admin`; optionally added to `adm` and `systemd-journal` for read-only log inspection.
2. **SSH Forced Command**:
   - `authorized_keys` enforces `restrict,command="/usr/local/bin/mcp-ro-gatekeeper" <pubkey>`, disabling PTY allocation, port/agent/X11 forwarding, and arbitrary command execution.
3. **Strict Wire Grammar**:
   - `mcp-ro-gatekeeper.py` accepts only `^([a-z_]{3,24})(?:\s+([A-Za-z0-9_-]{0,4096}))?$` via `SSH_ORIGINAL_COMMAND` (decoded `base64url` JSON capped at `3072` bytes). Any deviation logs to `syslog` and exits `126`.
4. **Sudo `NOEXEC` Docker Isolation**:
   - `/etc/sudoers.d/mcp-ro` grants `mcp_ro ALL=(root) NOPASSWD: NOEXEC: /usr/local/libexec/mcp-ro-docker *`.
   - `mcp-ro-docker.py` queries `/var/run/docker.sock` directly over `AF_UNIX` (no `execve()` under `NOEXEC`), enforces `ps|stats|logs|inspect` allowlists, and strips `Config.Env` values (`EnvKeysOnly` keys only).
5. **Path Allowlist & Secret Scrubbing**:
   - `read_config` resolves symlinks with `os.path.realpath`, enforces `/opt/`, `/etc/caddy/`, `/etc/nginx/`, `/etc/systemd/system/`, `/www/wwwroot/`, `/www/server/nginx/`, `/www/server/panel/vhost/nginx/`, `/www/wwwlogs/`, and blocks `.env*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.kdbx`, `id_*`, `authorized_keys`, `*secret*`, `*credential*`, `shadow`, `gshadow`, `sudoers`, `.git`, `*.db`, `*.sqlite` on every segment.
   - All output is scrubbed server-side for tokens/DSNs/keys and capped at `64 KiB`.

## Provisioning

### Ad-hoc Host (One Command)

```bash
./gateway/server-side/provision-remote.sh root@<host> [~/.ssh/id_ed25519_mcp_ro.pub]
```

### Standalone on VPS

```bash
sudo bash setup-mcp-readonly.sh --pubkey "$(cat ~/.ssh/id_ed25519_mcp_ro.pub)"
```

### Smoke Test Over SSH

```bash
ssh -T -i ~/.ssh/id_ed25519_mcp_ro mcp_ro@<host> host_overview
```

## Local Test Mode

`MCP_RO_ROOT_PREFIX` and `MCP_RO_DOCKER_HELPER` are honored **only** when `geteuid() != 0`, `MCP_RO_TEST_MODE=1`, and `SSH_CONNECTION` is unset:

```bash
MCP_RO_TEST_MODE=1 MCP_RO_ALLOW_ARGV=1 MCP_RO_ROOT_PREFIX=/tmp/mock-root \
  python3 ./gateway/server-side/mcp-ro-gatekeeper.py host_overview
```
