#!/usr/bin/python3
"""Privileged read-only Docker Engine helper for the mcp_ro gatekeeper.

Invoked via sudo NOEXEC:
    mcp_ro ALL=(root) NOPASSWD: NOEXEC: /usr/local/libexec/mcp-ro-docker *

Uses Python 3 stdlib only and communicates with /var/run/docker.sock over
AF_UNIX by default so it never calls execve() under sudo NOEXEC. Falls back to
the `docker` CLI only when explicitly in non-root test mode without a Unix
socket override or when no Docker socket exists.
"""

from __future__ import annotations

import base64
import concurrent.futures
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
from typing import Any

ALLOWED_SUBCMDS = frozenset({"ps", "stats", "logs", "inspect"})
PAYLOAD_B64_RE = re.compile(r"^[A-Za-z0-9_-]{0,4096}$")
CONTAINER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
NAME_FILTER_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")
SINCE_RE = re.compile(r"^(\d+)([smhd])$")
MAX_DECODED_BYTES = 3072
CMD_TIMEOUT_SECONDS = 10

SECRET_KEY_RE = re.compile(
    r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|DSN|DATABASE_URL|REDIS_URL)",
    re.IGNORECASE,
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
            r"(?im)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|DATABASE_URL|REDIS_URL|CREDENTIAL)[A-Z0-9_]*)"
            r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;\"'`]+)"
        ),
        r"\1\2[REDACTED]",
    ),
]


def scrub_secrets(text: str) -> str:
    for pattern, repl in SCRUB_PATTERNS:
        text = pattern.sub(repl, text)
    return text


# Secrets passed on a command line as a separate argument ("--requirepass", "<value>") or
# inline ("--password=<value>", "sh -c 'redis-server --requirepass <value>'") are not caught
# by KEY=value scrubbing, so argv gets its own pass before it is returned.
_SECRET_FLAG_NAMES = (
    r"requirepass|masterauth|pass(?:word|wd)?|secret|token|api[-_]?key|access[-_]?key"
    r"|secret[-_]?key|auth(?:[-_]?token)?|credentials?|private[-_]?key"
)
_SECRET_FLAG_RE = re.compile(rf"^--?(?:{_SECRET_FLAG_NAMES})$", re.IGNORECASE)
_SECRET_FLAG_EQ_RE = re.compile(rf"^(--?(?:{_SECRET_FLAG_NAMES})=)(.+)$", re.IGNORECASE)
_INLINE_SECRET_FLAG_RE = re.compile(
    rf"(?i)((?:^|\s)--?(?:{_SECRET_FLAG_NAMES})(?:\s+|=))(\"[^\"]*\"|'[^']*'|[^\s\"']+)"
)
_REDIS_CLI_AUTH_RE = re.compile(r"(\bredis-cli\b[^|;&\n]*?\s-a\s+)(\"[^\"]*\"|'[^']*'|\S+)")


def scrub_argv(values: list[Any]) -> list[str]:
    out: list[str] = []
    redact_next = False
    previous = ""
    for raw in values:
        item = str(raw)
        if redact_next:
            out.append("[REDACTED]")
            redact_next = False
            previous = item
            continue
        match = _SECRET_FLAG_EQ_RE.match(item)
        if match:
            out.append(match.group(1) + "[REDACTED]")
        elif _SECRET_FLAG_RE.match(item) or (item == "-a" and previous.endswith("redis-cli")):
            out.append(item)
            redact_next = True
        else:
            inline = _INLINE_SECRET_FLAG_RE.sub(r"\1[REDACTED]", item)
            inline = _REDIS_CLI_AUTH_RE.sub(r"\1[REDACTED]", inline)
            out.append(scrub_secrets(inline))
        previous = item
    return out


def is_test_mode() -> bool:
    return (
        os.geteuid() != 0
        and os.environ.get("MCP_RO_TEST_MODE") == "1"
        and "SSH_CONNECTION" not in os.environ
    )


def fail(message: str, code: int = 2) -> int:
    sys.stderr.write(f"mcp-ro-docker: {message}\n")
    return code


def decode_payload(raw_b64: str) -> dict[str, Any]:
    if not raw_b64:
        return {}
    if not PAYLOAD_B64_RE.fullmatch(raw_b64):
        raise ValueError("invalid base64url payload")
    padded = raw_b64 + "=" * ((-len(raw_b64)) % 4)
    decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    if len(decoded) > MAX_DECODED_BYTES:
        raise ValueError("payload exceeds 3072 decoded bytes")
    obj = json.loads(decoded.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("payload must decode to a JSON object")
    return obj


def clamp_int(value: Any, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("lines must be an integer")
    return max(low, min(high, value))


def validate_container(value: Any, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValueError("container is required")
        return None
    if not isinstance(value, str) or not CONTAINER_RE.fullmatch(value):
        raise ValueError("invalid container name")
    return value


def validate_name_filter(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not NAME_FILTER_RE.fullmatch(value):
        raise ValueError("invalid name_filter")
    return value


def validate_since(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not SINCE_RE.fullmatch(value):
        raise ValueError("invalid since duration")
    return value


def since_to_unix(since_str: str) -> int:
    m = SINCE_RE.fullmatch(since_str)
    assert m is not None
    qty = int(m.group(1))
    unit = m.group(2)
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return max(0, int(time.time()) - qty * mult)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = CMD_TIMEOUT_SECONDS) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def docker_api_get(socket_path: str, path: str) -> tuple[int, bytes]:
    conn = _UnixHTTPConnection(socket_path, timeout=CMD_TIMEOUT_SECONDS)
    try:
        conn.request("GET", path, headers={"Host": "docker"})
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


def _demux_docker_stream(data: bytes) -> str:
    """Demultiplex Docker non-TTY 8-byte framed log stream."""
    chunks: list[bytes] = []
    pos = 0
    total = len(data)
    while pos + 8 <= total:
        stream_type = data[pos]
        if stream_type not in (0, 1, 2) or data[pos + 1 : pos + 4] != b"\x00\x00\x00":
            return data.decode("utf-8", errors="replace")
        frame_len = int.from_bytes(data[pos + 4 : pos + 8], "big")
        pos += 8
        if pos + frame_len > total:
            chunks.append(data[pos:])
            break
        chunks.append(data[pos : pos + frame_len])
        pos += frame_len
    if pos < total and not chunks:
        return data.decode("utf-8", errors="replace")
    return b"".join(chunks).decode("utf-8", errors="replace")


def _format_bytes(num: float) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    val = float(max(0.0, num))
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.1f}{unit}" if unit != "B" else f"{int(val)}B"
        val /= 1024.0
    return f"{val:.1f}TiB"


def _sanitize_inspect_item(item: dict[str, Any]) -> dict[str, Any]:
    cfg = item.get("Config") or {}
    if not isinstance(cfg, dict):
        cfg = {}

    raw_labels = cfg.get("Labels") or {}
    sanitized_labels: dict[str, str] = {}
    if isinstance(raw_labels, dict):
        for k, v in sorted(raw_labels.items()):
            ks = str(k)
            if SECRET_KEY_RE.search(ks):
                sanitized_labels[ks] = "[REDACTED]"
            else:
                sanitized_labels[ks] = scrub_secrets(str(v))

    raw_env = cfg.get("Env") or []
    env_keys: list[str] = []
    if isinstance(raw_env, list):
        seen: set[str] = set()
        for entry in raw_env:
            if isinstance(entry, str) and entry:
                key_name = entry.split("=", 1)[0]
                if key_name and key_name not in seen:
                    seen.add(key_name)
                    env_keys.append(key_name)
        env_keys.sort()

    host_cfg_raw = item.get("HostConfig") or {}
    if not isinstance(host_cfg_raw, dict):
        host_cfg_raw = {}
    host_cfg_keys = (
        "RestartPolicy",
        "Memory",
        "MemoryReservation",
        "MemorySwap",
        "NanoCpus",
        "CpuShares",
        "CpuPeriod",
        "CpuQuota",
        "PidsLimit",
        "OomKillDisable",
        "ReadonlyRootfs",
        "NetworkMode",
        "PortBindings",
        "LogConfig",
        "Privileged",
        "CapAdd",
        "CapDrop",
    )
    host_cfg = {k: host_cfg_raw[k] for k in host_cfg_keys if k in host_cfg_raw}

    mounts_raw = item.get("Mounts") or []
    mounts: list[dict[str, Any]] = []
    if isinstance(mounts_raw, list):
        for m in mounts_raw:
            if isinstance(m, dict):
                mounts.append(
                    {
                        k: m[k]
                        for k in ("Type", "Name", "Source", "Destination", "Mode", "RW")
                        if k in m
                    }
                )

    ns_raw = item.get("NetworkSettings") or {}
    if not isinstance(ns_raw, dict):
        ns_raw = {}
    nets: dict[str, dict[str, Any]] = {}
    for net_name, net_val in (ns_raw.get("Networks") or {}).items():
        if isinstance(net_val, dict):
            nets[str(net_name)] = {
                k: net_val[k]
                for k in ("IPAddress", "Gateway", "IPPrefixLen", "MacAddress", "Aliases")
                if k in net_val
            }

    state_raw = item.get("State") or {}
    if isinstance(state_raw, dict) and isinstance(state_raw.get("Error"), str):
        state_clean = dict(state_raw)
        state_clean["Error"] = scrub_secrets(state_clean["Error"])
    else:
        state_clean = state_raw

    cmd_val = cfg.get("Cmd")
    if isinstance(cmd_val, list):
        cmd_val = scrub_argv(cmd_val)
    elif isinstance(cmd_val, str):
        cmd_val = scrub_argv([cmd_val])[0]

    entry_val = cfg.get("Entrypoint")
    if isinstance(entry_val, list):
        entry_val = scrub_argv(entry_val)
    elif isinstance(entry_val, str):
        entry_val = scrub_argv([entry_val])[0]

    result: dict[str, Any] = {
        "Id": item.get("Id"),
        "Name": item.get("Name"),
        "Created": item.get("Created"),
        "Path": scrub_secrets(str(item.get("Path"))) if item.get("Path") is not None else None,
        "State": state_clean,
        "RestartCount": item.get("RestartCount"),
        "Config": {
            "Image": cfg.get("Image"),
            "Cmd": cmd_val,
            "Entrypoint": entry_val,
            "WorkingDir": cfg.get("WorkingDir"),
            "ExposedPorts": cfg.get("ExposedPorts"),
            "Labels": sanitized_labels,
            "EnvKeysOnly": env_keys,
        },
        "HostConfig": host_cfg,
        "Mounts": mounts,
        "NetworkSettings": {
            "Ports": ns_raw.get("Ports"),
            "Networks": nets,
        },
    }
    if "SizeRw" in item:
        result["SizeRw"] = item["SizeRw"]
    if "SizeRootFs" in item:
        result["SizeRootFs"] = item["SizeRootFs"]
    return result


def _calc_memory_usage(mem_stats: dict[str, Any]) -> tuple[float, float, float]:
    """Compute container memory used, limit, and percentage matching Docker CLI (cgroup v1 & v2)."""
    mem_usage = float(mem_stats.get("usage", 0))
    stats_map = mem_stats.get("stats") or {}
    if "inactive_file" in stats_map:
        cache = float(stats_map.get("inactive_file", 0))
    else:
        cache = float(stats_map.get("total_inactive_file", stats_map.get("cache", 0)))
    mem_used = max(0.0, mem_usage - cache)
    mem_limit = float(mem_stats.get("limit", 0))
    mem_pct = (mem_used / mem_limit) * 100.0 if mem_limit > 0 else 0.0
    return mem_used, mem_limit, mem_pct


def _format_ports(ports: list[dict[str, Any]]) -> str:
    rendered: list[str] = []
    for p in ports:
        priv = p.get("PrivatePort")
        ptype = p.get("Type", "tcp")
        pub = p.get("PublicPort")
        ip = p.get("IP")
        if pub is not None:
            prefix = f"{ip}:" if ip else ""
            rendered.append(f"{prefix}{pub}->{priv}/{ptype}")
        elif priv is not None:
            rendered.append(f"{priv}/{ptype}")
    return ", ".join(rendered)


def _run_via_socket(socket_path: str, subcmd: str, params: dict[str, Any]) -> int:
    if subcmd == "ps":
        show_all = bool(params.get("all", False))
        name_filter = validate_name_filter(params.get("name_filter"))
        query: dict[str, str] = {"all": "true" if show_all else "false"}
        if name_filter:
            query["filters"] = json.dumps({"name": [name_filter]})
        status, body = docker_api_get(socket_path, f"/containers/json?{urllib.parse.urlencode(query)}")
        if status >= 400:
            return fail(body.decode("utf-8", errors="replace").strip())
        containers = json.loads(body.decode("utf-8"))
        lines = ["CONTAINER ID\tNAMES\tIMAGE\tSTATUS\tPORTS"]
        for c in containers:
            cid = str(c.get("Id", ""))[:12]
            names = ",".join(n.lstrip("/") for n in (c.get("Names") or []))
            image = str(c.get("Image", ""))
            cstatus = str(c.get("Status", c.get("State", "")))
            ports = _format_ports(c.get("Ports") or [])
            lines.append(f"{cid}\t{names}\t{image}\t{cstatus}\t{ports}")
        sys.stdout.write(scrub_secrets("\n".join(lines) + "\n"))
        return 0

    if subcmd == "inspect":
        container = validate_container(params.get("container"), required=True)
        assert container is not None
        quoted = urllib.parse.quote(container, safe="")
        status, body = docker_api_get(socket_path, f"/containers/{quoted}/json?size=true")
        if status >= 400:
            return fail(body.decode("utf-8", errors="replace").strip())
        raw_item = json.loads(body.decode("utf-8"))
        sanitized = [_sanitize_inspect_item(raw_item)]
        sys.stdout.write(scrub_secrets(json.dumps(sanitized, indent=2) + "\n"))
        return 0

    if subcmd == "logs":
        container = validate_container(params.get("container"), required=True)
        assert container is not None
        lines = clamp_int(params.get("lines"), 100, 1, 500)
        since = validate_since(params.get("since"))
        quoted = urllib.parse.quote(container, safe="")
        meta_status, meta_body = docker_api_get(socket_path, f"/containers/{quoted}/json")
        if meta_status >= 400:
            return fail(meta_body.decode("utf-8", errors="replace").strip())
        meta = json.loads(meta_body.decode("utf-8"))
        is_tty = bool((meta.get("Config") or {}).get("Tty", False))

        query_params: dict[str, str] = {
            "stdout": "1",
            "stderr": "1",
            "timestamps": "1",
            "tail": str(lines),
        }
        if since:
            query_params["since"] = str(since_to_unix(since))
        status, body = docker_api_get(
            socket_path, f"/containers/{quoted}/logs?{urllib.parse.urlencode(query_params)}"
        )
        if status >= 400:
            return fail(body.decode("utf-8", errors="replace").strip())
        text = body.decode("utf-8", errors="replace") if is_tty else _demux_docker_stream(body)
        sys.stdout.write(scrub_secrets(text))
        if text and not text.endswith("\n"):
            sys.stdout.write("\n")
        return 0

    if subcmd == "stats":
        container = validate_container(params.get("container"), required=False)
        targets: list[tuple[str, str]] = []
        if container:
            targets.append((container, container))
        else:
            status, body = docker_api_get(socket_path, "/containers/json?all=false")
            if status >= 400:
                return fail(body.decode("utf-8", errors="replace").strip())
            for c in json.loads(body.decode("utf-8")):
                cid = str(c.get("Id", ""))[:12]
                cname = ",".join(n.lstrip("/") for n in (c.get("Names") or [])) or cid
                targets.append((cid, cname))

        def fetch_stat(target: tuple[str, str]) -> str:
            cid, cname = target
            quoted = urllib.parse.quote(cid, safe="")
            st, sbody = docker_api_get(socket_path, f"/containers/{quoted}/stats?stream=false")
            if st >= 400:
                return f"{cid[:12]}\t{cname}\tERR\tERR\tERR\tERR\tERR\t0"
            data = json.loads(sbody.decode("utf-8"))
            cpu_stats = data.get("cpu_stats") or {}
            precpu_stats = data.get("precpu_stats") or {}
            cpu_delta = (cpu_stats.get("cpu_usage") or {}).get("total_usage", 0) - (
                precpu_stats.get("cpu_usage") or {}
            ).get("total_usage", 0)
            sys_delta = cpu_stats.get("system_cpu_usage", 0) - precpu_stats.get("system_cpu_usage", 0)
            online_cpus = cpu_stats.get("online_cpus") or len(
                (cpu_stats.get("cpu_usage") or {}).get("percpu_usage") or []
            ) or 1
            cpu_pct = (cpu_delta / sys_delta) * online_cpus * 100.0 if sys_delta > 0 and cpu_delta > 0 else 0.0

            mem_used, mem_limit, mem_pct = _calc_memory_usage(data.get("memory_stats") or {})

            rx_bytes = sum(float(v.get("rx_bytes", 0)) for v in (data.get("networks") or {}).values())
            tx_bytes = sum(float(v.get("tx_bytes", 0)) for v in (data.get("networks") or {}).values())

            blk_read = 0.0
            blk_write = 0.0
            for entry in ((data.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []):
                op = str(entry.get("op", "")).lower()
                if op == "read":
                    blk_read += float(entry.get("value", 0))
                elif op == "write":
                    blk_write += float(entry.get("value", 0))

            pids = (data.get("pids_stats") or {}).get("current", 0)
            name = str(data.get("name", cname)).lstrip("/") or cname
            short_id = str(data.get("id", cid))[:12]
            return (
                f"{short_id}\t{name}\t{cpu_pct:.2f}%\t"
                f"{_format_bytes(mem_used)} / {_format_bytes(mem_limit)}\t{mem_pct:.2f}%\t"
                f"{_format_bytes(rx_bytes)} / {_format_bytes(tx_bytes)}\t"
                f"{_format_bytes(blk_read)} / {_format_bytes(blk_write)}\t{pids}"
            )

        rows = ["CONTAINER\tNAME\tCPU %\tMEM USAGE / LIMIT\tMEM %\tNET I/O\tBLOCK I/O\tPIDS"]
        if targets:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
                rows.extend(pool.map(fetch_stat, targets))
        sys.stdout.write(scrub_secrets("\n".join(rows) + "\n"))
        return 0

    return fail(f"unsupported subcommand: {subcmd}")


def _run_via_cli(subcmd: str, params: dict[str, Any]) -> int:
    docker_bin = shutil.which("docker") or "/usr/bin/docker"

    if subcmd == "ps":
        show_all = bool(params.get("all", False))
        name_filter = validate_name_filter(params.get("name_filter"))
        cmd = [docker_bin, "ps"]
        if show_all:
            cmd.append("-a")
        if name_filter:
            cmd.extend(["--filter", f"name={name_filter}"])
        cmd.extend(["--format", "table {{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"])
        proc = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=CMD_TIMEOUT_SECONDS)
        if proc.returncode != 0:
            return fail(proc.stderr.strip() or f"docker ps failed ({proc.returncode})", proc.returncode or 1)
        sys.stdout.write(scrub_secrets(proc.stdout))
        return 0

    if subcmd == "stats":
        container = validate_container(params.get("container"), required=False)
        cmd = [
            docker_bin,
            "stats",
            "--no-stream",
            "--format",
            "table {{.Container}}\t{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}\t{{.BlockIO}}\t{{.PIDs}}",
        ]
        if container:
            cmd.append(container)
        proc = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=CMD_TIMEOUT_SECONDS)
        if proc.returncode != 0:
            return fail(proc.stderr.strip() or f"docker stats failed ({proc.returncode})", proc.returncode or 1)
        sys.stdout.write(scrub_secrets(proc.stdout))
        return 0

    if subcmd == "logs":
        container = validate_container(params.get("container"), required=True)
        assert container is not None
        lines = clamp_int(params.get("lines"), 100, 1, 500)
        since = validate_since(params.get("since"))
        cmd = [docker_bin, "logs", "--timestamps", "--tail", str(lines)]
        if since:
            cmd.extend(["--since", since])
        cmd.append(container)
        proc = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=CMD_TIMEOUT_SECONDS)
        if proc.returncode != 0:
            return fail(proc.stderr.strip() or f"docker logs failed ({proc.returncode})", proc.returncode or 1)
        combined = proc.stdout + ("\n" + proc.stderr if proc.stderr and proc.stdout and not proc.stdout.endswith("\n") else proc.stderr)
        sys.stdout.write(scrub_secrets(combined))
        return 0

    if subcmd == "inspect":
        container = validate_container(params.get("container"), required=True)
        assert container is not None
        cmd = [docker_bin, "inspect", "--size", "--type=container", container]
        proc = subprocess.run(cmd, shell=False, capture_output=True, text=True, timeout=CMD_TIMEOUT_SECONDS)
        if proc.returncode != 0:
            return fail(proc.stderr.strip() or f"docker inspect failed ({proc.returncode})", proc.returncode or 1)
        raw_items = json.loads(proc.stdout)
        if not isinstance(raw_items, list):
            raw_items = [raw_items]
        sanitized = [_sanitize_inspect_item(item) for item in raw_items if isinstance(item, dict)]
        sys.stdout.write(scrub_secrets(json.dumps(sanitized, indent=2) + "\n"))
        return 0

    return fail(f"unsupported subcommand: {subcmd}")


def _resolve_socket_path() -> str | None:
    if is_test_mode():
        sock_override = os.environ.get("MCP_RO_DOCKER_SOCK")
        if sock_override and os.path.exists(sock_override):
            return sock_override
        return None
    default_sock = "/var/run/docker.sock"
    if os.path.exists(default_sock):
        return default_sock
    return None


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        return fail("usage: mcp-ro-docker <ps|stats|logs|inspect> [base64url-json]")

    subcmd = argv[0]
    if subcmd not in ALLOWED_SUBCMDS:
        return fail(f"denied subcommand: {subcmd}", 126)

    raw_b64 = argv[1] if len(argv) == 2 else ""
    try:
        params = decode_payload(raw_b64)
    except Exception as exc:
        return fail(f"invalid payload: {exc}", 2)

    try:
        sock_path = _resolve_socket_path()
        if sock_path:
            return _run_via_socket(sock_path, subcmd, params)
        return _run_via_cli(subcmd, params)
    except ValueError as exc:
        return fail(str(exc), 2)
    except subprocess.TimeoutExpired:
        return fail("docker command timed out", 124)
    except Exception as exc:
        return fail(str(exc), 1)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
