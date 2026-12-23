#!/usr/bin/env python3
"""Forced-command SSH read-only gatekeeper for AI operations diagnostics.

Installed at /usr/local/bin/mcp-ro-gatekeeper and bound via:
    restrict,command="/usr/local/bin/mcp-ro-gatekeeper" <pubkey>

Pure Python 3 stdlib only. Enforces a strict wire grammar, parameter
validation, root-prefix path allowlisting, symlink escape prevention,
secret scrubbing, and a 64 KiB output cap.
"""

from __future__ import annotations

import base64
import glob
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import syslog
from typing import Any

WIRE_RE = re.compile(r"\A([a-z_]{3,24})(?: ([A-Za-z0-9_-]{0,4096}))?\Z")
CONTAINER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
NAME_FILTER_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")
SINCE_RE = re.compile(r"^\d+[smhd]$")
UNIT_RE = re.compile(r"^[a-zA-Z0-9@_.-]{1,128}$")

MAX_DECODED_BYTES = 3072
MAX_OUTPUT_BYTES = 65536
MAX_READ_FILE_BYTES = 65536
MAX_TREE_ENTRIES = 200
CMD_TIMEOUT_SECONDS = 10

ALLOWED_ACTIONS = frozenset(
    {
        "host_overview",
        "docker_ps",
        "docker_stats",
        "docker_logs",
        "docker_inspect",
        "systemd_status",
        "proxy_logs",
        "read_config",
    }
)

ALLOWED_CONFIG_ROOTS = (
    "/opt/",
    "/etc/caddy/",
    "/etc/nginx/",
    "/etc/systemd/system/",
    "/www/wwwroot/",
    "/www/server/nginx/",
    "/www/server/panel/vhost/nginx/",
    "/www/wwwlogs/",
)

BLOCKED_EXACT_NAMES = frozenset(
    {
        ".env",
        "authorized_keys",
        "shadow",
        "gshadow",
        "sudoers",
        ".git",
    }
)

BLOCKED_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".kdbx",
    ".db",
    ".sqlite",
)

SCRUB_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[^\n]*"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)[^/\s@]+(@)"),
        r"\1[REDACTED]\2",
    ),
    (
        re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"']+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-+/=]{12,}"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"),
        "[REDACTED]",
    ),
    (
        re.compile(r"\bsk[-_](?:proj-|ant-|live_|test_)?[A-Za-z0-9_\-]{12,}\b"),
        "[REDACTED]",
    ),
    (
        re.compile(r"\bAIza[0-9A-Za-z_\-]{16,}\b"),
        "[REDACTED]",
    ),
    (
        re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{8,}\b"),
        "[REDACTED]",
    ),
    (
        re.compile(
            r"(?im)(\"(?:[^\"]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|DATABASE_URL|REDIS_URL|CREDENTIAL)[^\"]*)\"\s*:\s*)\"[^\"]*\""
        ),
        r'\1"[REDACTED]"',
    ),
    (
        re.compile(
            r"(?im)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|DATABASE_URL|REDIS_URL|CREDENTIAL)[A-Z0-9_]*)"
            r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;\"'`]+)"
        ),
        r"\1\2[REDACTED]",
    ),
]


def _syslog_warn(message: str) -> None:
    try:
        syslog.openlog("mcp-ro-gatekeeper", syslog.LOG_PID, syslog.LOG_AUTH)
        syslog.syslog(syslog.LOG_WARNING, message[:512])
        syslog.closelog()
    except OSError:
        pass


def is_test_mode() -> bool:
    return (
        os.geteuid() != 0
        and os.environ.get("MCP_RO_TEST_MODE") == "1"
        and "SSH_CONNECTION" not in os.environ
    )


def get_root_prefix() -> str:
    if is_test_mode():
        raw = os.environ.get("MCP_RO_ROOT_PREFIX", "").strip()
        if raw:
            return os.path.realpath(raw)
    return ""


def get_docker_helper() -> str:
    if is_test_mode():
        override = os.environ.get("MCP_RO_DOCKER_HELPER", "").strip()
        if override:
            return override
    return "/usr/local/libexec/mcp-ro-docker"


def scrub_secrets(text: str) -> str:
    for pattern, repl in SCRUB_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def cap_output(text: str, limit: int = MAX_OUTPUT_BYTES) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return text
    suffix = b"\n...[truncated to 64 KiB]\n"
    keep = max(0, limit - len(suffix))
    truncated = encoded[:keep].decode("utf-8", errors="ignore")
    return truncated + suffix.decode("utf-8")


def encode_payload(obj: dict[str, Any]) -> str:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_payload(raw_b64: str) -> dict[str, Any]:
    if not raw_b64:
        return {}
    padded = raw_b64 + "=" * ((-len(raw_b64)) % 4)
    decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    if len(decoded) > MAX_DECODED_BYTES:
        raise ValueError("decoded payload exceeds 3072 bytes")
    obj = json.loads(decoded.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("decoded payload must be a JSON object")
    return obj


def clamp_int(value: Any, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expected integer parameter")
    return max(low, min(high, value))


def run_cmd(argv: list[str], timeout: int = CMD_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    proc = subprocess.run(
        argv,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def run_cmd_optional(argv: list[str]) -> str:
    try:
        rc, out, err = run_cmd(argv)
        if rc == 0:
            return out.strip() or "(empty)"
        return out.strip() or err.strip() or f"(exit {rc})"
    except FileNotFoundError:
        return f"(unavailable: {argv[0]} not installed)"
    except subprocess.TimeoutExpired:
        return f"(timeout running {argv[0]})"
    except OSError as exc:
        return f"(unavailable: {exc})"


def invoke_docker_helper(subcmd: str, params: dict[str, Any]) -> tuple[int, str]:
    helper = get_docker_helper()
    payload_b64 = encode_payload(params)
    if is_test_mode() and os.environ.get("MCP_RO_DOCKER_HELPER"):
        cmd = [helper, subcmd, payload_b64]
    elif os.geteuid() == 0:
        cmd = [helper, subcmd, payload_b64]
    else:
        cmd = ["sudo", "-n", helper, subcmd, payload_b64]

    rc, out, err = run_cmd(cmd)
    if rc != 0:
        detail = (err or out or f"docker helper exited {rc}").strip()
        return rc, detail
    return 0, out


def _read_proc_file(root_prefix: str, proc_rel: str) -> str:
    path = os.path.join(root_prefix, proc_rel.lstrip("/")) if root_prefix else proc_rel
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError as exc:
        return f"(unavailable: {exc})"


def action_host_overview(params: dict[str, Any]) -> tuple[int, str]:
    del params
    root_prefix = get_root_prefix()
    sections: list[str] = []

    sections.append("=== UPTIME ===\n" + _read_proc_file(root_prefix, "/proc/uptime"))
    sections.append("=== LOADAVG ===\n" + _read_proc_file(root_prefix, "/proc/loadavg"))

    if shutil.which("free"):
        sections.append("=== MEMORY (free -h) ===\n" + run_cmd_optional(["free", "-h"]))
    else:
        sections.append("=== MEMORY (/proc/meminfo) ===\n" + _read_proc_file(root_prefix, "/proc/meminfo"))

    if shutil.which("df"):
        try:
            rc, out, _ = run_cmd(["df", "-hT", "-x", "tmpfs", "-x", "devtmpfs", "-x", "overlay"])
            df_out = out.strip() if rc == 0 else run_cmd_optional(["df", "-h"])
        except (OSError, subprocess.TimeoutExpired):
            df_out = run_cmd_optional(["df", "-h"])
    else:
        df_out = "(unavailable: df not installed)"
    sections.append("=== DISK (df) ===\n" + df_out)

    sysctl_pairs = (
        ("net.ipv4.tcp_congestion_control", "/proc/sys/net/ipv4/tcp_congestion_control"),
        ("net.ipv4.tcp_available_congestion_control", "/proc/sys/net/ipv4/tcp_available_congestion_control"),
        ("net.core.default_qdisc", "/proc/sys/net/core/default_qdisc"),
        ("net.core.somaxconn", "/proc/sys/net/core/somaxconn"),
        ("net.ipv4.tcp_max_syn_backlog", "/proc/sys/net/ipv4/tcp_max_syn_backlog"),
    )
    sysctl_lines = [
        f"{key} = {_read_proc_file(root_prefix, proc_path)}"
        for key, proc_path in sysctl_pairs
    ]
    sections.append("=== KERNEL NETWORK (sysctl) ===\n" + "\n".join(sysctl_lines))

    sections.append("=== LISTENING SOCKETS (ss -tuln) ===\n" + run_cmd_optional(["ss", "-tuln"]))

    ps_out = ""
    try:
        rc, out, _ = run_cmd(["ps", "-eo", "pid,user,%cpu,%mem,rss,comm", "--sort=-%mem"])
        if rc == 0 and out.strip():
            ps_out = "\n".join(out.splitlines()[:17])
        else:
            rc2, out2, _ = run_cmd(["ps", "-eo", "pid,user,%cpu,%mem,rss,comm"])
            ps_out = "\n".join(out2.splitlines()[:17]) if rc2 == 0 else "(ps unavailable)"
    except (OSError, subprocess.TimeoutExpired):
        ps_out = "(ps unavailable)"
    sections.append("=== TOP PROCESSES ===\n" + ps_out)

    oom_lines: list[str] = []
    oom_re = re.compile(r"(?:out of memory|oom-killer|killed process)", re.IGNORECASE)
    for cmd in (["dmesg", "-T"], ["journalctl", "-k", "-n", "50", "--no-pager"]):
        if not shutil.which(cmd[0]):
            continue
        try:
            rc, out, _ = run_cmd(cmd)
            if rc == 0 and out:
                oom_lines = [ln for ln in out.splitlines() if oom_re.search(ln)][-20:]
                break
        except (OSError, subprocess.TimeoutExpired):
            continue
    oom_text = "\n".join(oom_lines) if oom_lines else "(no recent OOM events detected or kernel log restricted)"
    sections.append("=== OOM EVENTS ===\n" + oom_text)

    return 0, "\n\n".join(sections) + "\n"


def action_docker_ps(params: dict[str, Any]) -> tuple[int, str]:
    show_all = bool(params.get("all", False))
    name_filter = params.get("name_filter")
    if name_filter is not None:
        if not isinstance(name_filter, str) or not NAME_FILTER_RE.fullmatch(name_filter):
            return 2, "DENIED: invalid name_filter"
    payload: dict[str, Any] = {"all": show_all}
    if name_filter is not None:
        payload["name_filter"] = name_filter
    return invoke_docker_helper("ps", payload)


def action_docker_stats(params: dict[str, Any]) -> tuple[int, str]:
    container = params.get("container")
    if container is not None:
        if not isinstance(container, str) or not CONTAINER_RE.fullmatch(container):
            return 2, "DENIED: invalid container name"
    payload: dict[str, Any] = {}
    if container is not None:
        payload["container"] = container
    return invoke_docker_helper("stats", payload)


def action_docker_logs(params: dict[str, Any]) -> tuple[int, str]:
    container = params.get("container")
    if not isinstance(container, str) or not CONTAINER_RE.fullmatch(container):
        return 2, "DENIED: invalid container name"
    try:
        lines = clamp_int(params.get("lines"), 100, 1, 500)
    except ValueError:
        return 2, "DENIED: invalid lines parameter"

    since = params.get("since")
    if since is not None:
        if not isinstance(since, str) or not SINCE_RE.fullmatch(since):
            return 2, "DENIED: invalid since parameter"

    grep_term = params.get("grep")
    if grep_term is not None:
        if not isinstance(grep_term, str) or len(grep_term) > 120:
            return 2, "DENIED: invalid grep parameter (max 120 chars)"

    payload: dict[str, Any] = {"container": container, "lines": lines}
    if since is not None:
        payload["since"] = since

    rc, out = invoke_docker_helper("logs", payload)
    if rc != 0:
        return rc, out

    if grep_term:
        filtered = [ln for ln in out.splitlines() if grep_term in ln]
        return 0, ("\n".join(filtered) + "\n") if filtered else ""
    return 0, out


def action_docker_inspect(params: dict[str, Any]) -> tuple[int, str]:
    container = params.get("container")
    if not isinstance(container, str) or not CONTAINER_RE.fullmatch(container):
        return 2, "DENIED: invalid container name"
    return invoke_docker_helper("inspect", {"container": container})


def action_systemd_status(params: dict[str, Any]) -> tuple[int, str]:
    unit = params.get("unit")
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit):
        return 2, "DENIED: invalid systemd unit name"
    if unit.startswith("-") or ".." in unit:
        return 2, "DENIED: invalid systemd unit name"
    try:
        lines = clamp_int(params.get("lines"), 50, 1, 200)
    except ValueError:
        return 2, "DENIED: invalid lines parameter"

    status_out = run_cmd_optional(["systemctl", "status", "--no-pager", "--lines=20", unit])
    journal_out = run_cmd_optional(["journalctl", "-u", unit, "-n", str(lines), "--no-pager"])
    return 0, f"=== SYSTEMCTL STATUS ({unit}) ===\n{status_out}\n\n=== JOURNALCTL ({unit}, last {lines} lines) ===\n{journal_out}\n"


def _tail_file_lines(path: str, limit: int) -> list[str]:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        all_lines = fh.readlines()
    return [ln.rstrip("\r\n") for ln in all_lines[-limit:]]


def _filter_http_status(lines: list[str], status_filter: str) -> list[str]:
    if status_filter == "all":
        return lines
    digit = "4" if status_filter == "4xx" else "5"
    status_re = re.compile(rf'(?:^|\s|"status"\s*:\s*)({digit}\d{{2}})(?:\s|,|$|")')
    return [ln for ln in lines if status_re.search(ln)]


def action_proxy_logs(params: dict[str, Any]) -> tuple[int, str]:
    proxy = params.get("proxy")
    if proxy not in ("caddy", "nginx"):
        return 2, "DENIED: proxy must be 'caddy' or 'nginx'"

    stream = params.get("stream")
    if stream is None:
        stream = "container" if proxy == "caddy" else "access"
    if stream not in ("access", "error", "container"):
        return 2, "DENIED: stream must be 'access', 'error', or 'container'"

    status_filter = params.get("status_filter", "all")
    if status_filter not in ("all", "4xx", "5xx"):
        return 2, "DENIED: status_filter must be 'all', '4xx', or '5xx'"

    try:
        lines = clamp_int(params.get("lines"), 100, 1, 300)
    except ValueError:
        return 2, "DENIED: invalid lines parameter"

    root_prefix = get_root_prefix()
    raw_lines: list[str] = []

    if proxy == "nginx":
        log_dir = os.path.join(root_prefix, "var/log/nginx") if root_prefix else "/var/log/nginx"
        log_dir_real = os.path.realpath(log_dir)
        filename = "error.log" if stream == "error" else "access.log"
        target_real = os.path.realpath(os.path.join(log_dir_real, filename))
        if target_real != os.path.join(log_dir_real, filename) or not os.path.isfile(target_real):
            if stream == "container":
                rc, out = invoke_docker_helper("logs", {"container": "nginx", "lines": lines})
                if rc != 0:
                    return rc, out
                raw_lines = out.splitlines()
            else:
                wwwlogs_dir = os.path.join(root_prefix, "www/wwwlogs") if root_prefix else "/www/wwwlogs"
                wwwlogs_dir_real = os.path.realpath(wwwlogs_dir)
                wwwlog_candidates: list[str] = []
                if os.path.isdir(wwwlogs_dir_real):
                    pattern = "*error.log" if stream == "error" else "*.log"
                    for candidate in sorted(glob.glob(os.path.join(wwwlogs_dir_real, pattern))):
                        if stream == "access" and os.path.basename(candidate).endswith("error.log"):
                            continue
                        cand_real = os.path.realpath(candidate)
                        if cand_real.startswith(wwwlogs_dir_real + os.sep) and os.path.isfile(cand_real):
                            wwwlog_candidates.append(cand_real)
                if wwwlog_candidates:
                    newest_log = max(wwwlog_candidates, key=os.path.getmtime)
                    raw_lines = _tail_file_lines(newest_log, lines)
                else:
                    return 1, f"proxy log file not found: /var/log/nginx/{filename} (and no matching logs in /www/wwwlogs/)"
        else:
            raw_lines = _tail_file_lines(target_real, lines)
    else:
        caddy_dir = os.path.join(root_prefix, "var/log/caddy") if root_prefix else "/var/log/caddy"
        caddy_dir_real = os.path.realpath(caddy_dir)
        caddy_files: list[str] = []
        if os.path.isdir(caddy_dir_real) and stream != "container":
            for candidate in sorted(glob.glob(os.path.join(caddy_dir_real, "*.log"))):
                cand_real = os.path.realpath(candidate)
                if cand_real.startswith(caddy_dir_real + os.sep) and os.path.isfile(cand_real):
                    if stream == "error" and "access" in os.path.basename(cand_real).lower():
                        continue
                    caddy_files.append(cand_real)
        if caddy_files:
            for cfile in caddy_files:
                raw_lines.extend(_tail_file_lines(cfile, lines))
            raw_lines = raw_lines[-lines:]
        else:
            rc, out = invoke_docker_helper("logs", {"container": "caddy", "lines": lines})
            if rc != 0:
                return rc, out
            raw_lines = out.splitlines()

    filtered = _filter_http_status(raw_lines, status_filter)
    return 0, ("\n".join(filtered) + "\n") if filtered else ""


def is_blocked_segment(segment: str) -> bool:
    if not segment:
        return False
    low = segment.lower()
    if low in BLOCKED_EXACT_NAMES:
        return True
    if low.startswith(".env.") or low.startswith("id_"):
        return True
    if low.endswith(BLOCKED_SUFFIXES):
        return True
    if "secret" in low or "credential" in low:
        return True
    return False


def _resolved_allowed_roots(root_prefix: str) -> list[str]:
    roots: list[str] = []
    for root in ALLOWED_CONFIG_ROOTS:
        rel = root.strip("/")
        joined = os.path.join(root_prefix, rel) if root_prefix else "/" + rel
        roots.append(os.path.realpath(joined))
    return roots


def _is_under_any_root(real_path: str, allowed_roots: list[str]) -> bool:
    for root in allowed_roots:
        if real_path == root or real_path.startswith(root + os.sep):
            return True
    return False


def _validate_resolved_path(real_path: str, root_prefix: str, allowed_roots: list[str]) -> str | None:
    if not _is_under_any_root(real_path, allowed_roots):
        return "DENIED: resolved path is outside allowlisted config roots"

    if root_prefix:
        prefix_real = os.path.realpath(root_prefix)
        if real_path != prefix_real and not real_path.startswith(prefix_real + os.sep):
            return "DENIED: resolved path escaped test root prefix"
        rel = os.path.relpath(real_path, prefix_real)
        segments = [] if rel == "." else rel.split(os.sep)
    else:
        segments = [seg for seg in real_path.split(os.sep) if seg]

    for seg in segments:
        if is_blocked_segment(seg):
            return f"DENIED: secret-blocked path segment '{seg}'"
    return None


def action_read_config(params: dict[str, Any]) -> tuple[int, str]:
    target = params.get("path")
    mode = params.get("mode", "read")
    if mode not in ("read", "tree"):
        return 2, "DENIED: mode must be 'read' or 'tree'"
    if not isinstance(target, str) or not target or "\x00" in target:
        return 2, "DENIED: invalid path"
    if not target.startswith("/"):
        return 2, "DENIED: path must be absolute"

    raw_segments = target.split("/")
    if ".." in raw_segments:
        return 2, "DENIED: path traversal ('..') is forbidden"
    for seg in raw_segments:
        if seg and is_blocked_segment(seg):
            return 126, f"DENIED: secret-blocked path segment '{seg}'"

    normalized = posixpath.normpath(target)
    if not any(
        normalized == root.rstrip("/") or normalized.startswith(root)
        for root in ALLOWED_CONFIG_ROOTS
    ):
        return 126, "DENIED: path is outside allowlisted config roots"

    root_prefix = get_root_prefix()
    allowed_roots = _resolved_allowed_roots(root_prefix)
    joined = os.path.join(root_prefix, normalized.lstrip("/")) if root_prefix else normalized
    real = os.path.realpath(joined)

    err = _validate_resolved_path(real, root_prefix, allowed_roots)
    if err:
        return 126, err

    try:
        st = os.stat(real)
    except PermissionError:
        return (
            126,
            f"DENIED: permission denied accessing {normalized} (re-run setup-mcp-readonly.sh to apply read-only ACLs)",
        )
    except FileNotFoundError:
        return 1, f"{'file' if mode == 'read' else 'directory'} not found: {normalized}"

    if mode == "read":
        if not stat.S_ISREG(st.st_mode):
            return 2, f"DENIED: target is not a regular file: {normalized}"
        size = st.st_size
        if size > MAX_READ_FILE_BYTES:
            return 2, f"DENIED: file exceeds {MAX_READ_FILE_BYTES} bytes ({size} bytes)"
        try:
            with open(real, "rb") as fh:
                raw_bytes = fh.read(MAX_READ_FILE_BYTES + 1)
        except PermissionError:
            return (
                126,
                f"DENIED: permission denied accessing {normalized} (re-run setup-mcp-readonly.sh to apply read-only ACLs)",
            )
        if len(raw_bytes) > MAX_READ_FILE_BYTES:
            return 2, f"DENIED: file exceeds {MAX_READ_FILE_BYTES} bytes"
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return 2, "DENIED: binary or non-UTF-8 file"
        return 0, text

    # mode == "tree"
    if not stat.S_ISDIR(st.st_mode):
        return 2, f"DENIED: target is not a directory: {normalized}"
    try:
        os.listdir(real)
    except PermissionError:
        return (
            126,
            f"DENIED: permission denied listing {normalized} (re-run setup-mcp-readonly.sh to apply read-only ACLs)",
        )

    entries: list[str] = []
    truncated = False

    def walk_dir(current_dir: str, rel_prefix: str) -> None:
        nonlocal truncated
        if truncated:
            return
        try:
            names = sorted(os.listdir(current_dir))
        except OSError:
            return
        for name in names:
            if len(entries) >= MAX_TREE_ENTRIES:
                truncated = True
                return
            full = os.path.join(current_dir, name)
            rel_item = f"{rel_prefix}/{name}" if rel_prefix else name

            if is_blocked_segment(name):
                entries.append(f"{rel_item} [REDACTED_SECRET_FILE]")
                continue

            if os.path.islink(full):
                link_real = os.path.realpath(full)
                if _validate_resolved_path(link_real, root_prefix, allowed_roots) is not None:
                    entries.append(f"{rel_item} [REDACTED_SECRET_FILE]")
                    continue

            if os.path.isdir(full) and not os.path.islink(full):
                entries.append(f"{rel_item}/")
                walk_dir(full, rel_item)
            else:
                entries.append(rel_item)

    walk_dir(real, "")
    if truncated:
        entries.append(f"...[truncated at {MAX_TREE_ENTRIES} entries]")
    return 0, ("\n".join(entries) + "\n") if entries else "(empty directory)\n"


ACTION_HANDLERS = {
    "host_overview": action_host_overview,
    "docker_ps": action_docker_ps,
    "docker_stats": action_docker_stats,
    "docker_logs": action_docker_logs,
    "docker_inspect": action_docker_inspect,
    "systemd_status": action_systemd_status,
    "proxy_logs": action_proxy_logs,
    "read_config": action_read_config,
}


def main(argv: list[str]) -> int:
    raw_cmd = os.environ.get("SSH_ORIGINAL_COMMAND")
    if (
        (raw_cmd is None or raw_cmd == "")
        and os.environ.get("MCP_RO_ALLOW_ARGV") == "1"
        and "SSH_CONNECTION" not in os.environ
    ):
        raw_cmd = " ".join(argv)

    raw_cmd = raw_cmd or ""
    if any(ch in raw_cmd for ch in ("\r", "\n", "\t", "\x00")):
        _syslog_warn(f"DENIED control character in wire command: {raw_cmd!r}")
        sys.stderr.write("DENIED: read-only gatekeeper rejects arbitrary commands\n")
        return 126

    raw_cmd = raw_cmd.strip(" ")
    match = WIRE_RE.fullmatch(raw_cmd)
    if not match:
        _syslog_warn(f"DENIED invalid wire command: {raw_cmd!r}")
        sys.stderr.write("DENIED: read-only gatekeeper rejects arbitrary commands\n")
        return 126

    action = match.group(1)
    payload_b64 = match.group(2) or ""
    if action not in ALLOWED_ACTIONS:
        _syslog_warn(f"DENIED unsupported action: {action!r}")
        sys.stderr.write("DENIED: read-only gatekeeper rejects arbitrary commands\n")
        return 126

    try:
        params = decode_payload(payload_b64)
    except Exception as exc:
        _syslog_warn(f"DENIED malformed payload for {action}: {exc}")
        sys.stderr.write(f"DENIED: malformed JSON payload ({exc})\n")
        return 2

    handler = ACTION_HANDLERS[action]
    try:
        rc, output = handler(params)
    except subprocess.TimeoutExpired:
        sys.stderr.write(f"ERROR: action '{action}' timed out after {CMD_TIMEOUT_SECONDS}s\n")
        return 124
    except Exception as exc:
        sys.stderr.write(f"ERROR: action '{action}' failed: {exc}\n")
        return 1

    cleaned = cap_output(scrub_secrets(output))
    if rc != 0:
        sys.stderr.write(cleaned if cleaned.endswith("\n") else cleaned + "\n")
        return rc

    sys.stdout.write(cleaned)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
