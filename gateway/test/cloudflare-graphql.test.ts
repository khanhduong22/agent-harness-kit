/**
 * Tests for the read-only `cloudflare__graphql_query` tool.
 *
 * Unit tests run the generated `execute` code against a recording fake of
 * `cloudflare.request`, proving which HTTP calls it can make. Integration tests
 * mount the stub upstream as a read-only `cloudflare` mount and drive the real
 * gateway through an MCP client.
 */

import assert from "node:assert/strict";
import { join } from "node:path";
import { after, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";

import {
  GRAPHQL_QUERY_TOOL_NAME,
  buildGraphqlExecuteCode,
  findForbiddenGraphqlOperation,
  parseGraphqlQueryArgs,
  type GraphqlQueryInput,
} from "../src/cloudflare-graphql.js";
import type { GatewayConfig, UpstreamSpec } from "../src/config.js";
import { createGateway } from "../src/gateway.js";

const here = fileURLToPath(new URL(".", import.meta.url));
const STUB = join(here, "stubs", "stub-upstream.js");

function stub(name: string): UpstreamSpec {
  return { command: process.execPath, args: [STUB, name] };
}

const openGateways: Array<{ close: () => Promise<void> }> = [];
after(async () => {
  await Promise.all(openGateways.map((gateway) => gateway.close()));
});

async function connect(config: GatewayConfig): Promise<Client> {
  const gateway = createGateway(config);
  openGateways.push(gateway);
  const client = new Client({ name: "test-client", version: "0.0.1" }, { capabilities: {} });
  const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
  await Promise.all([gateway.server.connect(serverTransport), client.connect(clientTransport)]);
  return client;
}

function text(result: CallToolResult): string {
  return result.content.map((block) => (block.type === "text" ? block.text : "")).join("\n");
}

interface RecordedRequest {
  method: string;
  path: string;
  query?: Record<string, unknown>;
  body?: { query: string; variables: Record<string, unknown> };
}

/** Runs generated code against a fake `cloudflare.request`, recording every call. */
async function runGenerated(input: GraphqlQueryInput): Promise<RecordedRequest[]> {
  const calls: RecordedRequest[] = [];
  const cloudflare = {
    request: async (options: RecordedRequest) => {
      calls.push(options);
      if (options.method === "GET" && options.path === "/zones") return { result: [{ id: "zone-id-1" }] };
      return { data: { ok: true } };
    },
  };
  const code = buildGraphqlExecuteCode(input);
  const fn = new Function("cloudflare", `return (${code});`)(cloudflare) as () => Promise<unknown>;
  await fn();
  return calls;
}

describe("findForbiddenGraphqlOperation", () => {
  it("accepts query documents, including shorthand and fragments", () => {
    assert.equal(findForbiddenGraphqlOperation("{ viewer { zones { settings { x } } } }"), undefined);
    assert.equal(findForbiddenGraphqlOperation("query Q($z: string!) { viewer { a } } fragment F on T { b }"), undefined);
  });

  it("refuses mutations and subscriptions, whatever the case or spacing", () => {
    assert.equal(findForbiddenGraphqlOperation("mutation { deleteZone(id: 1) }"), "mutation");
    assert.equal(findForbiddenGraphqlOperation("  MUTATION\n{ x }"), "mutation");
    assert.equal(findForbiddenGraphqlOperation("query A { a } subscription B { b }"), "subscription");
  });

  it("ignores the keywords inside strings and comments", () => {
    assert.equal(findForbiddenGraphqlOperation('{ a(filter: { userAgent_like: "%mutation%" }) { b } }'), undefined);
    assert.equal(findForbiddenGraphqlOperation('{ a(note: """subscription""") { b } }'), undefined);
    assert.equal(findForbiddenGraphqlOperation("# mutation in a comment\n{ a }"), undefined);
  });

  it("is not fooled by an escaped quote ending a string early", () => {
    assert.equal(findForbiddenGraphqlOperation('{ a(x: "\\"") } mutation { b }'), "mutation");
  });
});

describe("parseGraphqlQueryArgs", () => {
  it("rejects a missing query, non-object variables and malformed zones", () => {
    assert.ok("error" in parseGraphqlQueryArgs({}));
    assert.ok("error" in parseGraphqlQueryArgs({ query: "{ a }", variables: [1] }));
    assert.ok("error" in parseGraphqlQueryArgs({ query: "{ a }", variables: "x" }));
    assert.ok("error" in parseGraphqlQueryArgs({ query: "{ a }", zone: "bad zone/../x" }));
  });

  it("accepts a query with variables and a zone name", () => {
    const parsed = parseGraphqlQueryArgs({ query: "{ a }", variables: { n: 1 }, zone: "example.com" });
    assert.deepEqual(parsed, { query: "{ a }", variables: { n: 1 }, zone: "example.com" });
  });
});

describe("generated execute code", () => {
  it("makes exactly one POST, to /graphql, with the query unchanged", async () => {
    const query = "query Q($n: Int) { viewer { a(limit: $n) } }";
    const calls = await runGenerated({ query, variables: { n: 5 } });
    assert.equal(calls.length, 1);
    assert.equal(calls[0]?.method, "POST");
    assert.equal(calls[0]?.path, "/graphql");
    assert.deepEqual(calls[0]?.body, { query, variables: { n: 5 } });
  });

  it("resolves a zone name with a GET and passes it as $zoneTag", async () => {
    const calls = await runGenerated({ query: "{ a }", variables: {}, zone: "example.com" });
    assert.deepEqual(
      calls.map((call) => `${call.method} ${call.path}`),
      ["GET /zones", "POST /graphql"],
    );
    assert.deepEqual(calls[0]?.query, { name: "example.com" });
    assert.deepEqual(calls[1]?.body?.variables, { zoneTag: "zone-id-1" });
  });

  it("keeps an injection attempt inside the JSON literal as data", async () => {
    const query =
      '{ a }"}); cloudflare.request({ method: "DELETE", path: "/zones/1" }); ({"' + "`${process.exit(1)}`</script> ";
    const calls = await runGenerated({ query, variables: {} });
    assert.deepEqual(
      calls.map((call) => `${call.method} ${call.path}`),
      ["POST /graphql"],
    );
    assert.equal(calls[0]?.body?.query, query);
  });
});

describe("cloudflare__graphql_query through the gateway", () => {
  const cfToken = "cfut_" + "MockTokenValueForGatewayTest123";
  const config: GatewayConfig = {
    mount: { cloudflare: { ...stub("cloudflare"), readOnly: true, redactOutput: true } },
    export: ["cloudflare:execute"],
  };

  it("is listed as read-only next to a read-only cloudflare mount that exports execute", async () => {
    const client = await connect(config);
    const tool = (await client.listTools()).tools.find((candidate) => candidate.name === GRAPHQL_QUERY_TOOL_NAME);
    assert.ok(tool);
    assert.equal(tool.annotations?.readOnlyHint, true);
    assert.equal(tool.annotations?.destructiveHint, false);
    assert.deepEqual(tool.inputSchema.required, ["query"]);
  });

  it("is not listed when the cloudflare mount is not read-only, or does not export execute", async () => {
    const writable = await connect({ mount: { cloudflare: stub("cloudflare") }, export: ["cloudflare:execute"] });
    assert.ok(!(await writable.listTools()).tools.some((tool) => tool.name === GRAPHQL_QUERY_TOOL_NAME));

    const noExecute = await connect({
      mount: { cloudflare: { ...stub("cloudflare"), readOnly: true } },
      export: ["cloudflare:ping"],
    });
    assert.ok(!(await noExecute.listTools()).tools.some((tool) => tool.name === GRAPHQL_QUERY_TOOL_NAME));
  });

  it("refuses a mutation without calling the upstream", async () => {
    const client = await connect(config);
    const result = (await client.callTool({
      name: GRAPHQL_QUERY_TOOL_NAME,
      arguments: { query: "mutation { purgeEverything }" },
    })) as CallToolResult;
    assert.equal(result.isError, true);
    assert.match(text(result), /refused a GraphQL mutation/);
    assert.ok(!text(result).includes("executed"), "the upstream execute tool must not run");
  });

  it("forwards a query as generated execute code, passing truncate through", async () => {
    const client = await connect(config);
    const query = "{ viewer { zones(filter: { zoneTag: $zoneTag }) { settings { x } } } }";
    const result = (await client.callTool({
      name: GRAPHQL_QUERY_TOOL_NAME,
      arguments: { query, zone: "example.com", truncate: true },
    })) as CallToolResult;
    assert.notEqual(result.isError, true);
    const echoed = JSON.parse(text(result)) as { executed: string; truncate: boolean };
    assert.equal(echoed.executed, buildGraphqlExecuteCode({ query, variables: {}, zone: "example.com" }));
    assert.equal(echoed.truncate, true);
  });

  it("scrubs secrets from the result", async () => {
    const client = await connect(config);
    const result = (await client.callTool({
      name: GRAPHQL_QUERY_TOOL_NAME,
      arguments: { query: `{ a(note: "${cfToken}") }` },
    })) as CallToolResult;
    assert.ok(!text(result).includes(cfToken), "cfut_ token must be scrubbed");
  });

  it("still blocks a caller-written POST through execute", async () => {
    const client = await connect(config);
    const result = (await client.callTool({
      name: "cloudflare__execute",
      arguments: { code: 'async () => cloudflare.request({ method: "POST", path: "/graphql" })' },
    })) as CallToolResult;
    assert.equal(result.isError, true);
    assert.match(text(result), /blocked mutating HTTP method POST/);
  });
});
