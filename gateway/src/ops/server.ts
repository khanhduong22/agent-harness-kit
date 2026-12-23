/**
 * Read-only `ops` MCP server exposing 9 strictly typed inspection tools.
 */

import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import {
  CallToolRequestSchema,
  ListToolsRequestSchema,
  type CallToolResult,
  type Tool,
} from "@modelcontextprotocol/sdk/types.js";

import { ALLOWED_CONFIG_ROOTS, redactSecrets, validateReadConfigPath } from "./redact.js";
import { HOST_ID_RE, listConfiguredHosts, runRemoteOpsAction } from "./ssh.js";
import type { OpsAction } from "./types.js";

const NAME_FILTER_RE = /^[a-zA-Z0-9_.-]{1,128}$/;
const CONTAINER_RE = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/;
const SINCE_RE = /^\d+[smhd]$/;
const UNIT_RE = /^[a-zA-Z0-9@_.-]{1,128}$/;
const MAX_GREP_LENGTH = 120;

const PROXY_VALUES = new Set(["caddy", "nginx"]);
const STREAM_VALUES = new Set(["access", "error", "container"]);
const STATUS_FILTER_VALUES = new Set(["all", "4xx", "5xx"]);
const READ_MODE_VALUES = new Set(["read", "tree"]);

export const OPS_TOOLS: Tool[] = [
  {
    name: "list_hosts",
    description:
      "List configured read-only ops hosts, their fleet/tier metadata, enabled status, and whether the local SSH identity file exists.",
    inputSchema: {
      type: "object",
      properties: {},
      additionalProperties: false,
    },
  },
  {
    name: "host_overview",
    description:
      "Inspect uptime, load, memory, disk usage, kernel TCP/network sysctls (congestion control, qdisc, somaxconn), listening sockets, top processes, and recent kernel OOM events on a host.",
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
      },
      required: ["host"],
      additionalProperties: false,
    },
  },
  {
    name: "docker_ps",
    description: "List Docker containers on a host (optionally including stopped containers or filtering by name).",
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
        all: { type: "boolean", description: "Include exited/stopped containers when true." },
        name_filter: { type: "string", description: "Optional container name filter (/^[a-zA-Z0-9_.-]{1,128}$/)." },
      },
      required: ["host"],
      additionalProperties: false,
    },
  },
  {
    name: "docker_stats",
    description: "Show single-shot CPU/memory/network/block I/O stats for running containers or one specific container.",
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
        container: { type: "string", description: "Optional container name or ID." },
      },
      required: ["host"],
      additionalProperties: false,
    },
  },
  {
    name: "docker_logs",
    description: "Fetch bounded Docker container logs (1..500 lines, optional since window and literal grep filter).",
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
        container: { type: "string", description: "Container name or ID." },
        lines: { type: "number", description: "Tail line count, clamped to 1..500 (default 100)." },
        since: { type: "string", description: "Relative time window such as '15m', '2h', or '1d'." },
        grep: { type: "string", description: "Optional literal substring filter (max 120 chars)." },
      },
      required: ["host", "container"],
      additionalProperties: false,
    },
  },
  {
    name: "docker_inspect",
    description:
      "Inspect a container's sanitized metadata (state, image, mounts, networks, limits, writable layer size SizeRw/SizeRootFs, env var names only).",
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
        container: { type: "string", description: "Container name or ID." },
      },
      required: ["host", "container"],
      additionalProperties: false,
    },
  },
  {
    name: "systemd_status",
    description: "Inspect systemd unit status and recent journalctl lines (clamped to 1..200, default 50).",
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
        unit: { type: "string", description: "Systemd unit name (e.g. 'caddy.service' or 'nginx')." },
        lines: { type: "number", description: "Journal line count, clamped to 1..200 (default 50)." },
      },
      required: ["host", "unit"],
      additionalProperties: false,
    },
  },
  {
    name: "proxy_logs",
    description: "Tail Caddy or Nginx proxy logs with optional stream and status class filter (4xx/5xx).",
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
        proxy: { type: "string", enum: ["caddy", "nginx"], description: "Reverse proxy flavor." },
        stream: {
          type: "string",
          enum: ["access", "error", "container"],
          description: "Log stream to read.",
        },
        lines: { type: "number", description: "Tail line count, clamped to 1..300 (default 100)." },
        status_filter: {
          type: "string",
          enum: ["all", "4xx", "5xx"],
          description: "Optional HTTP status filter.",
        },
      },
      required: ["host", "proxy"],
      additionalProperties: false,
    },
  },
  {
    name: "read_config",
    description:
      `Read a non-secret config file or list a directory tree under allowlisted infra roots (${ALLOWED_CONFIG_ROOTS.join(", ")}).`,
    inputSchema: {
      type: "object",
      properties: {
        host: { type: "string", description: "Configured host ID." },
        path: { type: "string", description: "Absolute config file or directory path under an allowlisted root." },
        mode: { type: "string", enum: ["read", "tree"], description: "Operation mode (default 'read')." },
      },
      required: ["host", "path"],
      additionalProperties: false,
    },
  },
];

function errorResult(message: string): CallToolResult {
  return {
    isError: true,
    content: [{ type: "text", text: redactSecrets(message) }],
  };
}

function textResult(text: string): CallToolResult {
  return {
    content: [{ type: "text", text: redactSecrets(text) }],
  };
}

function requireHost(args: Record<string, unknown>): string | { error: string } {
  const host = args["host"];
  if (typeof host !== "string" || !HOST_ID_RE.test(host)) {
    return { error: `invalid host ${JSON.stringify(host)}: must match ${HOST_ID_RE}` };
  }
  return host;
}

function requirePattern(
  args: Record<string, unknown>,
  field: string,
  pattern: RegExp,
): string | { error: string } {
  const value = args[field];
  if (typeof value !== "string" || !pattern.test(value)) {
    return { error: `invalid ${field} ${JSON.stringify(value)}: must match ${pattern}` };
  }
  return value;
}

function optionalPattern(
  args: Record<string, unknown>,
  field: string,
  pattern: RegExp,
): string | undefined | { error: string } {
  const value = args[field];
  if (value === undefined) return undefined;
  if (typeof value !== "string" || !pattern.test(value)) {
    return { error: `invalid ${field} ${JSON.stringify(value)}: must match ${pattern}` };
  }
  return value;
}

function clampLines(
  args: Record<string, unknown>,
  defaultValue: number,
  min: number,
  max: number,
): number | { error: string } {
  const raw = args["lines"];
  if (raw === undefined) return defaultValue;
  if (typeof raw !== "number" || !Number.isFinite(raw)) {
    return { error: `invalid lines ${JSON.stringify(raw)}: must be a finite number` };
  }
  return Math.min(max, Math.max(min, Math.trunc(raw)));
}

function isErrorObj(value: unknown): value is { error: string } {
  return typeof value === "object" && value !== null && "error" in value;
}

async function executeRemote(
  host: string,
  action: OpsAction,
  params: Record<string, unknown>,
): Promise<CallToolResult> {
  const { stdout, stderr } = await runRemoteOpsAction(host, action, params);
  const trimmedOut = stdout.trimEnd();
  const trimmedErr = stderr.trim();
  const combined =
    trimmedOut && trimmedErr
      ? `${trimmedOut}\n\n[stderr]\n${trimmedErr}`
      : trimmedOut || trimmedErr || "(no output)";
  return textResult(combined);
}

export async function handleOpsToolCall(
  name: string,
  args: Record<string, unknown>,
): Promise<CallToolResult> {
  try {
    if (name === "list_hosts") {
      const hosts = await listConfiguredHosts();
      return textResult(JSON.stringify({ hosts }, null, 2));
    }

    const host = requireHost(args);
    if (isErrorObj(host)) return errorResult(host.error);

    switch (name) {
      case "host_overview":
        return await executeRemote(host, "host_overview", {});

      case "docker_ps": {
        const all = args["all"];
        if (all !== undefined && typeof all !== "boolean") {
          return errorResult(`invalid all ${JSON.stringify(all)}: must be a boolean`);
        }
        const nameFilter = optionalPattern(args, "name_filter", NAME_FILTER_RE);
        if (isErrorObj(nameFilter)) return errorResult(nameFilter.error);

        const params: Record<string, unknown> = {};
        if (all !== undefined) params["all"] = all;
        if (nameFilter !== undefined) params["name_filter"] = nameFilter;
        return await executeRemote(host, "docker_ps", params);
      }

      case "docker_stats": {
        const container = optionalPattern(args, "container", CONTAINER_RE);
        if (isErrorObj(container)) return errorResult(container.error);
        return await executeRemote(
          host,
          "docker_stats",
          container !== undefined ? { container } : {},
        );
      }

      case "docker_logs": {
        const container = requirePattern(args, "container", CONTAINER_RE);
        if (isErrorObj(container)) return errorResult(container.error);

        const lines = clampLines(args, 100, 1, 500);
        if (isErrorObj(lines)) return errorResult(lines.error);

        const since = optionalPattern(args, "since", SINCE_RE);
        if (isErrorObj(since)) return errorResult(since.error);

        const grep = args["grep"];
        if (grep !== undefined) {
          if (typeof grep !== "string" || grep.length > MAX_GREP_LENGTH || /[\x00\r\n]/.test(grep)) {
            return errorResult(
              `invalid grep: must be a single-line string of at most ${MAX_GREP_LENGTH} characters`,
            );
          }
        }

        const params: Record<string, unknown> = { container, lines };
        if (since !== undefined) params["since"] = since;
        if (grep !== undefined) params["grep"] = grep;
        return await executeRemote(host, "docker_logs", params);
      }

      case "docker_inspect": {
        const container = requirePattern(args, "container", CONTAINER_RE);
        if (isErrorObj(container)) return errorResult(container.error);
        return await executeRemote(host, "docker_inspect", { container });
      }

      case "systemd_status": {
        const unit = requirePattern(args, "unit", UNIT_RE);
        if (isErrorObj(unit)) return errorResult(unit.error);

        const lines = clampLines(args, 50, 1, 200);
        if (isErrorObj(lines)) return errorResult(lines.error);

        return await executeRemote(host, "systemd_status", { unit, lines });
      }

      case "proxy_logs": {
        const proxy = args["proxy"];
        if (typeof proxy !== "string" || !PROXY_VALUES.has(proxy)) {
          return errorResult(`invalid proxy ${JSON.stringify(proxy)}: must be "caddy" or "nginx"`);
        }
        const stream = args["stream"];
        if (stream !== undefined && (typeof stream !== "string" || !STREAM_VALUES.has(stream))) {
          return errorResult(
            `invalid stream ${JSON.stringify(stream)}: must be "access", "error", or "container"`,
          );
        }
        const lines = clampLines(args, 100, 1, 300);
        if (isErrorObj(lines)) return errorResult(lines.error);

        const statusFilter = args["status_filter"];
        if (
          statusFilter !== undefined &&
          (typeof statusFilter !== "string" || !STATUS_FILTER_VALUES.has(statusFilter))
        ) {
          return errorResult(
            `invalid status_filter ${JSON.stringify(statusFilter)}: must be "all", "4xx", or "5xx"`,
          );
        }

        const params: Record<string, unknown> = {
          proxy,
          lines,
          status_filter: statusFilter ?? "all",
        };
        if (stream !== undefined) params["stream"] = stream;
        return await executeRemote(host, "proxy_logs", params);
      }

      case "read_config": {
        const rawPath = args["path"];
        const validated = validateReadConfigPath(typeof rawPath === "string" ? rawPath : "");
        if (!validated.ok) return errorResult(validated.reason);

        const mode = args["mode"];
        if (mode !== undefined && (typeof mode !== "string" || !READ_MODE_VALUES.has(mode))) {
          return errorResult(`invalid mode ${JSON.stringify(mode)}: must be "read" or "tree"`);
        }

        return await executeRemote(host, "read_config", {
          path: validated.normalizedPath,
          mode: mode ?? "read",
        });
      }

      default:
        return errorResult(`unknown ops tool ${JSON.stringify(name)}`);
    }
  } catch (cause) {
    return errorResult(cause instanceof Error ? cause.message : String(cause));
  }
}

export function createOpsServer(): Server {
  const server = new Server(
    { name: "kido-ops-readonly", version: "0.1.0" },
    { capabilities: { tools: {} } },
  );

  server.setRequestHandler(ListToolsRequestSchema, async () => ({
    tools: OPS_TOOLS,
  }));

  server.setRequestHandler(CallToolRequestSchema, async (request) => {
    const args = (request.params.arguments ?? {}) as Record<string, unknown>;
    return handleOpsToolCall(request.params.name, args);
  });

  return server;
}
