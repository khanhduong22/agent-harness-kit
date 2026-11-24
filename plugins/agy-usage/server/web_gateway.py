"""Localhost-locked HTTP control-plane server and OpenAI/Anthropic-compatible proxy gateway."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

try:
    from quotas import DEFAULT_DIRECT_URLS, validate_base_url
except ImportError:  # pragma: no cover
    from .quotas import DEFAULT_DIRECT_URLS, validate_base_url

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
PROXY_KINDS = ("newapi_proxy", "openrouter", "direct_api")
MAX_BODY_BYTES = 10 * 1024 * 1024
_POOL_LOCK = threading.Lock()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validate_base_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _is_loopback_value(raw_val: str, *, allow_empty: bool = False, is_host: bool = False) -> bool:
    raw = (raw_val or "").strip()
    if not raw:
        return allow_empty
    try:
        parsed = urlsplit(f"//{raw}" if is_host else raw)
        if is_host:
            _ = parsed.port
    except ValueError:
        return False
    return (parsed.hostname or "").lower() in LOOPBACK_HOSTS


def _infer_provider(path: str, body_bytes: bytes) -> Optional[str]:
    if path.startswith("/v1/messages"):
        return "claude"
    if body_bytes:
        try:
            model = str((json.loads(body_bytes.decode("utf-8")) or {}).get("model") or "").lower()
            if "claude" in model:
                return "claude"
            if "gemini" in model:
                return "gemini"
            if any(k in model for k in ("gpt", "o1", "o3", "o4", "codex")):
                return "openai"
        except Exception:
            pass
    return None


def _select_candidates(
    pool: Dict[str, Any], data_dir: Path, get_secret: Callable[[Path, str], str], inferred: Optional[str], now: float
) -> Tuple[str, List[Tuple[Dict[str, Any], str]]]:
    routing_mode = str(pool.get("routing_mode") or "global_sticky")
    accounts: List[Dict[str, Any]] = pool.get("accounts") if isinstance(pool.get("accounts"), list) else []
    by_id = {str(a.get("id")): a for a in accounts if isinstance(a, dict) and a.get("id")}

    def eligible_secret(acc: Optional[Dict[str, Any]]) -> Optional[str]:
        if not acc or not acc.get("enabled", True) or acc.get("kind") not in PROXY_KINDS:
            return None
        if float(acc.get("cooldown_until") or 0.0) > now:
            return None
        return str(get_secret(data_dir, str(acc.get("id"))) or "").strip() or None

    if routing_mode == "global_sticky":
        pinned = by_id.get(str(pool.get("pinned_account_id") or ""))
        if pinned and pinned.get("kind") in PROXY_KINDS:
            sec = eligible_secret(pinned)
            return routing_mode, ([(pinned, sec)] if sec else [])
        pbp = pool.get("pinned_by_provider") if isinstance(pool.get("pinned_by_provider"), dict) else {}
        cand_ids = ([pbp.get(inferred)] if inferred else []) + list(pbp.values())
        for cid in dict.fromkeys(str(x) for x in cand_ids if x):
            acc = by_id.get(cid)
            sec = eligible_secret(acc)
            if acc and sec:
                return routing_mode, [(acc, sec)]
        return routing_mode, []

    ranked: List[Tuple[int, int, Dict[str, Any], str]] = []
    for idx, acc in enumerate(accounts):
        sec = eligible_secret(acc)
        if sec:
            ranked.append((int(acc.get("priority") or 99), idx, acc, sec))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return routing_mode, [(acc, sec) for _, _, acc, sec in ranked]


def _build_upstream_request(acc: Dict[str, Any], secret: str, req_path: str, method: str, body: bytes, in_hdrs: Any) -> Tuple[str, Dict[str, str]]:
    kind, provider = str(acc.get("kind") or ""), str(acc.get("provider") or "openai").lower()
    raw_base = str(acc.get("base_url") or "").strip()
    if not raw_base:
        raw_base = "https://openrouter.ai" if kind == "openrouter" else DEFAULT_DIRECT_URLS.get(provider, DEFAULT_DIRECT_URLS["openai"])
    base_url = validate_base_url(raw_base)
    parsed_req = urlsplit(req_path)
    up_path = "/" + parsed_req.path.lstrip("/")
    host = urlsplit(base_url).hostname or ""

    if kind == "openrouter" and host == "openrouter.ai" and not base_url.endswith("/api"):
        up_path = f"/api{up_path}"
    elif kind == "direct_api" and provider == "gemini" and host == "generativelanguage.googleapis.com" and up_path.startswith("/v1/"):
        up_path = "/v1beta/openai" + up_path[3:]
    elif base_url.endswith("/v1") and up_path.startswith("/v1/"):
        up_path = up_path[3:]

    target_url = f"{base_url}{up_path}" + (f"?{parsed_req.query}" if parsed_req.query else "")
    hdrs: Dict[str, str] = {"Accept": in_hdrs.get("Accept") or "application/json", "User-Agent": "agy-usage-gateway/1.0"}
    if method == "POST" or body:
        hdrs["Content-Type"] = in_hdrs.get("Content-Type") or "application/json"
    if kind == "direct_api" and provider == "gemini":
        hdrs["x-goog-api-key"] = secret
    elif kind == "direct_api" and provider == "claude":
        hdrs["x-api-key"] = secret
        hdrs["anthropic-version"] = in_hdrs.get("anthropic-version") or "2023-06-01"
        if in_hdrs.get("anthropic-beta"):
            hdrs["anthropic-beta"] = in_hdrs["anthropic-beta"]
    else:
        hdrs["Authorization"] = f"Bearer {secret}"
    return target_url, hdrs


def _forward_http(url: str, method: str, headers: Dict[str, str], body: bytes, timeout: float) -> Tuple[int, str, bytes]:
    req = urllib.request.Request(url, data=(body if method == "POST" else None), headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, (resp.headers.get("Content-Type") or "application/json"), resp.read()
    except urllib.error.HTTPError as exc:
        ctype = exc.headers.get("Content-Type") if exc.headers else "application/json"
        return exc.code, (ctype or "application/json"), (exc.read() if exc.fp else b"")


class GatewayHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying RPC, HTML supplier, and proxy gateway callbacks."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr: Tuple[str, int], rpc_handler: Callable[[str, Dict[str, Any]], Any], html_supplier: Callable[[], str], gateway_context: Optional[Dict[str, Any]] = None) -> None:
        self.rpc_handler, self.html_supplier, self.gateway_context = rpc_handler, html_supplier, gateway_context
        super().__init__(addr, GatewayRequestHandler)


class GatewayRequestHandler(BaseHTTPRequestHandler):
    """Loopback-only HTTP request handler for UI, RPC bridge, and `/v1/*` proxy."""

    server: GatewayHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_bytes(self, status: int, content_type: str, payload: bytes, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        origin = (self.headers.get("Origin") or "").strip()
        if origin and _is_loopback_value(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _send_json(self, status: int, obj: Any) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(obj, separators=(",", ":")).encode("utf-8"), {"Cache-Control": "no-store"})

    def _guard_loopback(self) -> bool:
        if not _is_loopback_value(self.headers.get("Host") or "", allow_empty=False, is_host=True):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden Host header"})
            return False
        if not _is_loopback_value(self.headers.get("Origin") or "", allow_empty=True):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request forbidden"})
            return False
        return True

    def _read_body(self) -> Optional[bytes]:
        try:
            length = int((self.headers.get("Content-Length") or "0").strip())
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Payload too large"})
            return None
        return self.rfile.read(length) if length > 0 else b""

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._guard_loopback():
            return
        self._send_bytes(HTTPStatus.NO_CONTENT, "text/plain", b"", {
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, x-api-key, x-goog-api-key, anthropic-version",
        })

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard_loopback():
            return
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", self.server.html_supplier().encode("utf-8"))
        elif path == "/v1/models":
            self._handle_proxy("GET", b"")
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard_loopback():
            return
        body = self._read_body()
        if body is None:
            return
        path = urlsplit(self.path).path
        if path == "/api/rpc":
            self._handle_rpc(body)
        elif path.startswith("/v1/"):
            self._handle_proxy("POST", body)
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})

    def _handle_rpc(self, body: bytes) -> None:
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except Exception:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("name"), str) or not payload["name"].strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "RPC payload requires 'name'"})
            return
        args = {} if payload.get("arguments") is None else payload.get("arguments")
        if not isinstance(args, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "'arguments' must be an object"})
            return
        try:
            self._send_json(HTTPStatus.OK, self.server.rpc_handler(payload["name"].strip(), args))
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_proxy(self, method: str, body: bytes) -> None:
        ctx = self.server.gateway_context
        if not isinstance(ctx, dict):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Proxy gateway not configured"})
            return
        data_dir, load_pool, save_pool, get_secret = Path(ctx["data_dir"]), ctx["load_pool"], ctx["save_pool"], ctx["get_secret"]
        timeout = float(ctx.get("timeout") or 60.0)
        inferred = _infer_provider(urlsplit(self.path).path, body)
        with _POOL_LOCK:
            pool = load_pool(data_dir)
            routing_mode, candidates = _select_candidates(pool, data_dir, get_secret, inferred, time.time())
        if not candidates:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "No eligible upstream account available"})
            return

        last_resp: Optional[Tuple[int, str, bytes]] = None
        for idx, (acc, secret) in enumerate(candidates):
            try:
                url, hdrs = _build_upstream_request(acc, secret, self.path, method, body, self.headers)
                status, ctype, resp_body = _forward_http(url, method, hdrs, body, timeout)
            except (ValueError, urllib.error.URLError, TimeoutError, OSError):
                if routing_mode == "priority_failover" and idx + 1 < len(candidates):
                    continue
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": "Upstream connection failed"})
                return
            if status in (429, 402):
                with _POOL_LOCK:
                    acc["cooldown_until"] = time.time() + 300.0
                    save_pool(data_dir, pool)
                last_resp = (status, ctype, resp_body)
                if routing_mode == "priority_failover" and idx + 1 < len(candidates):
                    continue
            self._send_bytes(status, ctype, resp_body, {"Cache-Control": "no-store"})
            return
        if last_resp is not None:
            self._send_bytes(last_resp[0], last_resp[1], last_resp[2], {"Cache-Control": "no-store"})
        else:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "No eligible upstream account available"})


def create_web_server(host: str, port: int, rpc_handler: Callable[[str, Dict[str, Any]], Any], html_supplier: Callable[[], str], gateway_context: Optional[Dict[str, Any]] = None) -> GatewayHTTPServer:
    """Create a loopback-locked ThreadingHTTPServer for UI, RPC, and `/v1/*` proxy routing."""
    return GatewayHTTPServer((host, port), rpc_handler, html_supplier, gateway_context)


def run_web_server(host: str, port: int, rpc_handler: Callable[[str, Dict[str, Any]], Any], html_supplier: Callable[[], str], gateway_context: Optional[Dict[str, Any]] = None) -> None:
    """Start the local control-plane HTTP server and block until interrupted."""
    server = create_web_server(host, port, rpc_handler, html_supplier, gateway_context)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
