/**
 * The gateway server: one endpoint in front of many upstreams.
 *
 * Three jobs, per Decision 1 in design.md — environment switching, composite
 * tools, and one registration line per harness. Everything else is proxied
 * through untouched.
 */

import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import {
  CallToolRequestSchema,
  ListToolsRequestSchema,
  type CallToolResult,
  type Tool,
} from "@modelcontextprotocol/sdk/types.js";

import {
  CLOUDFLARE_EXECUTE_TOOL,
  CLOUDFLARE_MOUNT,
  GRAPHQL_QUERY_TOOL_NAME,
  graphqlQueryToolDefinition,
  runGraphqlQuery,
} from "./cloudflare-graphql.js";
import { VERIFY_UI_TOOL_NAME, runVerifyUiAgainstFigma, verifyUiToolDefinition } from "./composite.js";
import {
  type GatewayConfig,
  type UpstreamSpec,
  exportedToolName,
  parseExportEntry,
  validateConfig,
} from "./config.js";
import { redactSecrets } from "./ops/redact.js";
import { MountRegistry, type MountStatus } from "./upstream.js";

export const GATEWAY_STATUS_TOOL = "gateway_status";

/** Key under which `tools/list` reports mount health back to the client. */
export const MOUNTS_META_KEY = "kido-mcp-gateway/mounts";

const ENVIRONMENT_ARG = "environment";

export interface GatewayHandle {
  server: Server;
  registry: MountRegistry;
  /** Health of every mount, as of the last connection attempt. */
  status(): MountStatus[];
  close(): Promise<void>;
}

function environmentProperty(environments: string[]) {
  return {
    type: "string",
    enum: environments,
    description: `Connection environment. One of: ${environments.join(", ")}.`,
  };
}

const MUTATING_METHOD_PROP_RE = /\bmethod['"]?\s*:\s*['"`]\s*(POST|PUT|PATCH|DELETE)\b/i;
const MUTATING_CF_HELPER_RE = /\bcloudflare\s*\.\s*(post|put|patch|delete)\s*\(/i;

/**
 * Detects mutating HTTP verbs inside arguments forwarded to a read-only mount
 * (e.g. Cloudflare Code-Mode `execute` payloads) so writes are rejected locally.
 */
export function findMutatingVerbInReadOnlyCall(args: unknown): string | undefined {
  if (typeof args === "string") {
    const methodMatch = MUTATING_METHOD_PROP_RE.exec(args);
    if (methodMatch?.[1]) return methodMatch[1].toUpperCase();
    const helperMatch = MUTATING_CF_HELPER_RE.exec(args);
    if (helperMatch?.[1]) return helperMatch[1].toUpperCase();
    return undefined;
  }
  if (Array.isArray(args)) {
    for (const item of args) {
      const found = findMutatingVerbInReadOnlyCall(item);
      if (found) return found;
    }
    return undefined;
  }
  if (typeof args === "object" && args !== null) {
    for (const value of Object.values(args)) {
      const found = findMutatingVerbInReadOnlyCall(value);
      if (found) return found;
    }
  }
  return undefined;
}

function scrubStructuredValue(value: unknown): unknown {
  if (typeof value === "string") return redactSecrets(value);
  if (Array.isArray(value)) return value.map((item) => scrubStructuredValue(item));
  if (typeof value === "object" && value !== null) {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value)) {
      out[k] = scrubStructuredValue(v);
    }
    return out;
  }
  return value;
}

function scrubCallToolResult(result: CallToolResult): CallToolResult {
  return {
    ...result,
    content: result.content.map((block) =>
      block.type === "text" ? { ...block, text: redactSecrets(block.text) } : block,
    ),
    ...(result.structuredContent !== undefined
      ? { structuredContent: scrubStructuredValue(result.structuredContent) as Record<string, unknown> }
      : {}),
  };
}

/**
 * Re-describes an upstream tool under its exported name.
 *
 * The upstream's own schema is preserved; the only addition is the
 * `environment` parameter, which is what lets one tool serve local, dev, and
 * staging instead of three near-identical registrations.
 */
function reexport(tool: Tool, mount: string, environments: string[], spec?: UpstreamSpec): Tool {
  const schema = tool.inputSchema ?? { type: "object" as const };
  const properties: Record<string, object> = { ...(schema.properties ?? {}) };
  if (environments.length > 0) {
    properties[ENVIRONMENT_ARG] = environmentProperty(environments);
  }
  const baseDescription = tool.description ?? `Proxied from upstream ${mount}.`;
  const description =
    spec?.readOnly && !baseDescription.startsWith("[Read-Only Guarded] ")
      ? `[Read-Only Guarded] ${baseDescription}`
      : baseDescription;
  const annotations = spec?.readOnly
    ? { ...(tool.annotations ?? {}), readOnlyHint: true, destructiveHint: false }
    : tool.annotations;
  return {
    ...tool,
    description,
    ...(annotations ? { annotations } : {}),
    name: exportedToolName(mount, tool.name),
    inputSchema: { ...schema, type: "object", properties },
  };
}

function statusText(statuses: MountStatus[]): string {
  return statuses
    .map((status) => {
      const where = status.environment ? `${status.name}@${status.environment}` : status.name;
      return status.ok
        ? `ok      ${where} (${status.toolCount ?? 0} tools)`
        : `FAILED  ${where}: ${status.error ?? "unknown error"}`;
    })
    .join("\n");
}

/**
 * Resolves the environment for one call.
 *
 * Returns an error message instead of throwing so the caller can refuse the
 * call *before* any upstream is touched — an unknown environment must make no
 * upstream call at all.
 */
export function resolveEnvironment(
  registry: MountRegistry,
  args: Record<string, unknown>,
): { environment: string | undefined; rest: Record<string, unknown> } | { error: string } {
  const { [ENVIRONMENT_ARG]: requested, ...rest } = args;
  const configured = registry.configuredEnvironments;

  if (requested === undefined) {
    return { environment: registry.defaultEnvironment, rest };
  }
  if (configured.length === 0) {
    return { error: `no environments are configured, so "${ENVIRONMENT_ARG}" cannot be set` };
  }
  if (typeof requested !== "string" || !configured.includes(requested)) {
    return {
      error:
        `unknown environment ${JSON.stringify(requested)}; ` +
        `configured environments are: ${configured.join(", ")}`,
    };
  }
  return { environment: requested, rest };
}

export function createGateway(config: GatewayConfig): GatewayHandle {
  validateConfig(config);
  const registry = new MountRegistry(config);
  const composite = config.composite?.verify_ui_against_figma;
  // The GraphQL tool exists only alongside a read-only Cloudflare mount that
  // already exports `execute`, so it never widens what a config grants.
  const graphqlQueryEnabled =
    config.mount[CLOUDFLARE_MOUNT]?.readOnly === true &&
    config.export.includes(`${CLOUDFLARE_MOUNT}:${CLOUDFLARE_EXECUTE_TOOL}`);
  const cloudflareExecuteName = exportedToolName(CLOUDFLARE_MOUNT, CLOUDFLARE_EXECUTE_TOOL);

  const server = new Server(
    { name: "kido-mcp-gateway", version: "0.1.0" },
    { capabilities: { tools: {} } },
  );

  server.setRequestHandler(ListToolsRequestSchema, async () => {
    const statuses = await registry.mountAll();
    const environments = registry.configuredEnvironments;
    const tools: Tool[] = [];

    for (const entry of config.export) {
      const { mount, tool } = parseExportEntry(entry);
      const status = statuses.find((candidate) => candidate.name === mount);
      // A failed mount contributes no tools, but its failure is reported in
      // _meta below and through gateway_status — never silently dropped.
      if (!status?.ok) continue;
      const upstream = await registry.listTools(mount, registry.defaultEnvironment);
      const found = upstream.tools.find((candidate) => candidate.name === tool);
      if (!found) continue;
      tools.push(reexport(found, mount, environments, config.mount[mount]));
    }

    if (composite) {
      tools.push(verifyUiToolDefinition(environments) as Tool);
    }

    // Listed only while the Cloudflare mount is up and its execute tool exists.
    if (graphqlQueryEnabled && tools.some((candidate) => candidate.name === cloudflareExecuteName)) {
      tools.push(graphqlQueryToolDefinition(environments) as Tool);
    }

    tools.push({
      name: GATEWAY_STATUS_TOOL,
      description: "Report each mounted upstream as ok or failed, with its error.",
      inputSchema: { type: "object", properties: {} },
    });

    return { tools, _meta: { [MOUNTS_META_KEY]: statuses } };
  });

  server.setRequestHandler(CallToolRequestSchema, async (request): Promise<CallToolResult> => {
    const name = request.params.name;
    const args = (request.params.arguments ?? {}) as Record<string, unknown>;

    if (name === GATEWAY_STATUS_TOOL) {
      const statuses = await registry.mountAll();
      return {
        isError: statuses.some((status) => !status.ok),
        content: [{ type: "text", text: statusText(statuses) }],
        _meta: { [MOUNTS_META_KEY]: statuses },
      };
    }

    const resolved = resolveEnvironment(registry, args);
    if ("error" in resolved) {
      return { isError: true, content: [{ type: "text", text: resolved.error }] };
    }

    if (composite && name === VERIFY_UI_TOOL_NAME) {
      return runVerifyUiAgainstFigma(registry, composite, resolved.rest, resolved.environment);
    }

    if (graphqlQueryEnabled && name === GRAPHQL_QUERY_TOOL_NAME) {
      try {
        return scrubCallToolResult(await runGraphqlQuery(registry, resolved.rest, resolved.environment));
      } catch (cause) {
        return {
          isError: true,
          content: [
            {
              type: "text",
              text: redactSecrets(
                `upstream ${CLOUDFLARE_MOUNT} failed to handle ${GRAPHQL_QUERY_TOOL_NAME}: ${cause instanceof Error ? cause.message : String(cause)}`,
              ),
            },
          ],
        };
      }
    }

    const entry = config.export.find((candidate) => {
      const { mount, tool } = parseExportEntry(candidate);
      return exportedToolName(mount, tool) === name || candidate === name;
    });
    if (!entry) {
      return {
        isError: true,
        content: [{ type: "text", text: `tool ${JSON.stringify(name)} is not exported by this gateway` }],
      };
    }

    const { mount, tool } = parseExportEntry(entry);
    const spec = config.mount[mount];
    if (spec?.readOnly) {
      const mutatingVerb = findMutatingVerbInReadOnlyCall(resolved.rest);
      if (mutatingVerb) {
        return {
          isError: true,
          content: [
            {
              type: "text",
              text: `read-only mount ${JSON.stringify(mount)} blocked mutating HTTP method ${mutatingVerb} in tool ${JSON.stringify(tool)}; only GET/HEAD reads are permitted`,
            },
          ],
        };
      }
    }
    try {
      const result = await registry.callTool(mount, resolved.environment, tool, resolved.rest);
      return spec?.readOnly || spec?.redactOutput ? scrubCallToolResult(result) : result;
    } catch (cause) {
      return {
        isError: true,
        content: [
          {
            type: "text",
            text: redactSecrets(
              `upstream ${mount} failed to handle ${tool}: ${cause instanceof Error ? cause.message : String(cause)}`,
            ),
          },
        ],
      };
    }
  });

  return {
    server,
    registry,
    status: () => registry.statusReport(),
    close: async () => {
      await registry.close();
      await server.close();
    },
  };
}
