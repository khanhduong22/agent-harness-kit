/**
 * The `cloudflare__graphql_query` tool: read-only access to Cloudflare's
 * GraphQL Analytics API through a read-only Cloudflare mount.
 *
 * Cloudflare only accepts GraphQL over POST, and the read-only guard rejects
 * every POST a caller writes into `execute`. This tool keeps that guard intact
 * and instead owns the request itself: it accepts a GraphQL document, refuses
 * anything but queries, and generates the `execute` code with a fixed
 * `POST /graphql`. The caller's text only ever reaches the code as a JSON
 * literal, so it is data, never code.
 */

import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";

import type { MountRegistry } from "./upstream.js";

/** The mount this tool rides on, and the upstream tool it calls. */
export const CLOUDFLARE_MOUNT = "cloudflare";
export const CLOUDFLARE_EXECUTE_TOOL = "execute";
export const GRAPHQL_QUERY_TOOL_NAME = `${CLOUDFLARE_MOUNT}__graphql_query`;

const ZONE_NAME_RE = /^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$/i;

/**
 * Returns the forbidden operation type (`mutation` | `subscription`) if the
 * document contains one, ignoring string literals and comments.
 *
 * Deliberately conservative: the keyword anywhere outside a string or comment
 * rejects the document, so an alias or field that happens to be named
 * `mutation` is refused too. Cloudflare's analytics schema has no mutations,
 * so a false refusal costs nothing.
 */
export function findForbiddenGraphqlOperation(query: string): string | undefined {
  const stripped = query
    .replace(/"""[\s\S]*?"""/g, '""')
    .replace(/"(?:\\.|[^"\\\n\r])*"/g, '""')
    .replace(/#[^\n\r]*/g, "");
  const match = /\b(mutation|subscription)\b/i.exec(stripped);
  return match?.[1]?.toLowerCase();
}

export interface GraphqlQueryInput {
  query: string;
  variables: Record<string, unknown>;
  zone?: string;
}

/**
 * Validates raw tool arguments. Returns the input, or an error message the
 * gateway returns without making any upstream call.
 */
export function parseGraphqlQueryArgs(args: Record<string, unknown>): GraphqlQueryInput | { error: string } {
  const { query, variables, zone } = args;
  if (typeof query !== "string" || query.trim() === "") {
    return { error: `${GRAPHQL_QUERY_TOOL_NAME} requires a non-empty string "query"` };
  }
  const forbidden = findForbiddenGraphqlOperation(query);
  if (forbidden) {
    return {
      error: `${GRAPHQL_QUERY_TOOL_NAME} is read-only: refused a GraphQL ${forbidden}; only query operations are permitted`,
    };
  }
  if (variables !== undefined && (typeof variables !== "object" || variables === null || Array.isArray(variables))) {
    return { error: `${GRAPHQL_QUERY_TOOL_NAME} "variables" must be a JSON object` };
  }
  if (zone !== undefined && (typeof zone !== "string" || !ZONE_NAME_RE.test(zone))) {
    return { error: `${GRAPHQL_QUERY_TOOL_NAME} "zone" must be a zone name such as "example.com"` };
  }
  return {
    query,
    variables: (variables as Record<string, unknown> | undefined) ?? {},
    ...(zone ? { zone } : {}),
  };
}

/**
 * The code handed to the upstream `execute` tool.
 *
 * The only POST it can make is to `/graphql`, and the input is embedded with
 * `JSON.stringify`, so no caller text is ever evaluated. With `zone`, the zone
 * is resolved by name (a GET) and passed as `$zoneTag`, so callers never need
 * to handle zone IDs.
 */
export function buildGraphqlExecuteCode(input: GraphqlQueryInput): string {
  return [
    "async () => {",
    `  const input = ${JSON.stringify(input)};`,
    "  const variables = { ...input.variables };",
    "  if (input.zone) {",
    '    const zones = await cloudflare.request({ method: "GET", path: "/zones", query: { name: input.zone } });',
    "    const found = zones.result && zones.result[0];",
    '    if (!found) throw new Error("zone " + input.zone + " is not visible to this connection");',
    "    variables.zoneTag = found.id;",
    "  }",
    '  return cloudflare.request({ method: "POST", path: "/graphql", body: { query: input.query, variables } });',
    "}",
  ].join("\n");
}

export function graphqlQueryToolDefinition(environments: string[]) {
  const properties: Record<string, object> = {
    query: {
      type: "string",
      description:
        "A GraphQL query document for Cloudflare's GraphQL Analytics API. Mutations and subscriptions are refused.",
    },
    variables: {
      type: "object",
      description: "Variables for the query, as a JSON object.",
    },
    zone: {
      type: "string",
      description:
        'Optional zone name, e.g. "example.com". Resolved to its zone ID and passed as the $zoneTag variable.',
    },
    truncate: {
      type: "boolean",
      description: "Caps the result at about 6,000 tokens.",
    },
  };
  if (environments.length > 0) {
    properties["environment"] = {
      type: "string",
      enum: environments,
      description: `Connection environment. One of: ${environments.join(", ")}.`,
    };
  }
  return {
    name: GRAPHQL_QUERY_TOOL_NAME,
    description:
      "[Read-Only Guarded] Run a read-only query against Cloudflare's GraphQL Analytics API " +
      "(https://developers.cloudflare.com/analytics/graphql-api/) through the read-only Cloudflare mount. " +
      "Only query operations are accepted. Pass zone to have $zoneTag filled in.",
    annotations: { readOnlyHint: true, destructiveHint: false },
    inputSchema: { type: "object" as const, properties, required: ["query"] },
  };
}

export async function runGraphqlQuery(
  registry: MountRegistry,
  args: Record<string, unknown>,
  environment: string | undefined,
): Promise<CallToolResult> {
  const parsed = parseGraphqlQueryArgs(args);
  if ("error" in parsed) {
    return { isError: true, content: [{ type: "text", text: parsed.error }] };
  }
  const upstreamArgs: Record<string, unknown> = { code: buildGraphqlExecuteCode(parsed) };
  if (typeof args["truncate"] === "boolean") upstreamArgs["truncate"] = args["truncate"];
  return registry.callTool(CLOUDFLARE_MOUNT, environment, CLOUDFLARE_EXECUTE_TOOL, upstreamArgs);
}
