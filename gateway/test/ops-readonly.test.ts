/**
 * Tests for the read-only `ops` MCP upstream, secret redaction, path validation,
 * SSH hardening flags, and `upstream.ts` env reference expansion in `args`/`cwd`.
 */

import assert from "node:assert/strict";
import { chmod, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";

import type { GatewayConfig } from "../src/config.js";
import { createGateway } from "../src/gateway.js";
import { redactSecrets, validateReadConfigPath } from "../src/ops/redact.js";
import { createOpsServer } from "../src/ops/server.js";
import { buildSshArgs, expandTildePath, loadHostsConfig } from "../src/ops/ssh.js";
import type { OpsHostConfig } from "../src/ops/types.js";
import { resolveEnvReferences } from "../src/upstream.js";

const here = fileURLToPath(new URL(".", import.meta.url));
const STUB = join(here, "stubs", "stub-upstream.js");
const OPS_CLI = join(here, "..", "src", "ops", "cli.js");

function resultText(result: CallToolResult): string {
  return result.content.map((block) => (block.type === "text" ? block.text : "")).join("\n");
}

interface MockInvocation {
  argv: string[];
  action: string;
  payload: Record<string, unknown>;
}

describe("redact.ts path validation and secret scrubbing", () => {
  it("allows normalized paths under allowlisted infra roots", () => {
    const allowed = [
      "/opt/app/docker-compose.yml",
      "/etc/caddy/Caddyfile",
      "/etc/nginx/nginx.conf",
      "/etc/nginx//sites-enabled/default.conf",
      "/etc/systemd/system/index-api.service",
      "/www/wwwroot/site/config.json",
      "/www/server/nginx/conf/nginx.conf",
      "/www/server/panel/vhost/nginx/index.vn.conf",
      "/www/wwwlogs/index.vn.log",
      "/etc/nginx",
    ];
    for (const candidate of allowed) {
      const res = validateReadConfigPath(candidate);
      assert.equal(res.ok, true, `expected ${candidate} to be allowed`);
    }
  });

  it("rejects traversal, non-absolute paths, and non-allowlisted roots", () => {
    const rejected = [
      "",
      "opt/app/docker-compose.yml",
      "/opt/../etc/passwd",
      "/opt/app/../../etc/shadow",
      "/etc/passwd",
      "/etc/nginx2/nginx.conf",
      "/var/log/syslog",
      "/opt/app\\config.yml",
      "/www/server/panel/data/default.db",
      "/www/server/panel/data/config.json",
    ];
    for (const candidate of rejected) {
      const res = validateReadConfigPath(candidate);
      assert.equal(res.ok, false, `expected ${candidate} to be rejected`);
    }
  });

  it("hard-blocks secret files and directories across any path segment", () => {
    const blocked = [
      "/opt/app/.env",
      "/opt/app/.env.production",
      "/etc/nginx/ssl/cert.pem",
      "/etc/caddy/private.key",
      "/opt/app/keystore.p12",
      "/opt/app/cert.pfx",
      "/opt/app/vault.kdbx",
      "/opt/app/id_ed25519",
      "/opt/app/authorized_keys",
      "/opt/app/my-secrets/config.json",
      "/opt/app/credentials.yaml",
      "/etc/systemd/system/shadow",
      "/etc/systemd/system/gshadow",
      "/etc/systemd/system/sudoers",
      "/opt/app/.git/config",
      "/www/wwwroot/app/data.db",
      "/www/wwwroot/app/local.sqlite",
    ];
    for (const candidate of blocked) {
      const res = validateReadConfigPath(candidate);
      assert.equal(res.ok, false, `expected secret path ${candidate} to be blocked`);
    }
  });

  it("scrubs assignments, bearer headers, URL passwords, tokens, and PEM keys", () => {
    const ghToken = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456";
    const patToken = "github_pat_" + "11ABCDEFG_0123456789abcdef";
    const skToken = "sk-proj-" + "TestOpenAiKey1234567890";
    const googleToken = "AIza" + "SyDummyGoogleApiKey123456";
    const slackToken = "xoxb-" + "1234567890-1234567890-AbCdEfGh";
    const cfToken = "cfut_" + "AbCdEfGhIjKlMnOpQrStUvWx123456";
    const cfatToken = "cfat_" + "AbCdEfGhIjKlMnOpQrStUvWx123456";
    const wirefilterPlain = '(any(http.request.headers["x-health-check"][*] eq "otelSecretHeaderVal123="))';
    const wirefilterJson = JSON.stringify({
      expression: '(any(http.request.headers["x-health-check"][*] eq "otelJsonSecretVal456="))',
    });
    const pemHeader = "-----BEGIN " + "RSA PRIVATE KEY-----";
    const pemFooter = "-----END " + "RSA PRIVATE KEY-----";

    const raw = [
      "API_KEY=super_secret_api_key",
      "JWT_SECRET: another_secret_value",
      'DATABASE_URL="postgres://appuser:db_secret_pass@10.0.0.5:5432/prod"',
      "REDIS_URL=redis://default:redis_secret@127.0.0.1:6379/0",
      "DB_PASSWORD='quoted_pass'",
      "AUTH_TOKEN=tok_val_12345",
      "PASSWD=legacy_pass",
      "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig",
      "curl https://svc:url_secret_pw@internal.example.com/hook",
      `gh=${ghToken}`,
      `pat=${patToken}`,
      `openai=${skToken}`,
      `google=${googleToken}`,
      `slack=${slackToken}`,
      `cf=${cfToken}`,
      `cfat=${cfatToken}`,
      wirefilterPlain,
      wirefilterJson,
      pemHeader,
      "MIIEowIBAAKCAQEAtestkeymaterial",
      pemFooter,
    ].join("\n");

    const scrubbed = redactSecrets(raw);
    for (const leak of [
      "super_secret_api_key",
      "another_secret_value",
      "db_secret_pass",
      "redis_secret",
      "quoted_pass",
      "tok_val_12345",
      "legacy_pass",
      "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
      "url_secret_pw",
      ghToken,
      patToken,
      skToken,
      googleToken,
      slackToken,
      cfToken,
      cfatToken,
      "otelSecretHeaderVal123=",
      "otelJsonSecretVal456=",
      "MIIEowIBAAKCAQEAtestkeymaterial",
    ]) {
      assert.ok(!scrubbed.includes(leak), `leak remained in output: ${leak}`);
    }
    const scrubbedWireJson = JSON.parse(scrubbed.split("\n").find((line) => line.startsWith('{"expression"'))!) as {
      expression: string;
    };
    assert.ok(scrubbedWireJson.expression.includes('"[REDACTED]"'));
    assert.ok(scrubbed.includes("[REDACTED]"));
    assert.ok(scrubbed.includes("https://svc:[REDACTED]@internal.example.com/hook"));
  });

  it("preserves valid JSON when redacting JSON secret fields", () => {
    const inspectJson = JSON.stringify({
      Id: "abc123",
      Config: {
        Labels: {
          "app.api_secret": "raw_secret_123",
          "com.example/auth_token": "[REDACTED]",
          "app.env": "production",
        },
        EnvKeysOnly: ["API_KEY", "PORT"],
      },
    });
    const scrubbed = redactSecrets(inspectJson);
    const parsed = JSON.parse(scrubbed) as {
      Config: { Labels: Record<string, string>; EnvKeysOnly: string[] };
    };
    assert.equal(parsed.Config.Labels["app.api_secret"], "[REDACTED]");
    assert.equal(parsed.Config.Labels["com.example/auth_token"], "[REDACTED]");
    assert.equal(parsed.Config.Labels["app.env"], "production");
    assert.deepEqual(parsed.Config.EnvKeysOnly, ["API_KEY", "PORT"]);
  });
});

describe("ops MCP server with hardened mock SSH", () => {
  let workDir: string;
  let hostsConfigPath: string;
  let mockSshPath: string;
  let logPath: string;
  let existingKeyPath: string;
  let client: Client;
  let closeServer: () => Promise<void>;

  const prevHostsConfig = process.env["OPS_HOSTS_CONFIG"];
  const prevSshBin = process.env["OPS_SSH_BIN"];

  async function readInvocations(): Promise<MockInvocation[]> {
    try {
      const content = await readFile(logPath, "utf8");
      return content
        .trim()
        .split("\n")
        .filter(Boolean)
        .map((line) => JSON.parse(line) as MockInvocation);
    } catch {
      return [];
    }
  }

  before(async () => {
    workDir = await mkdtemp(join(tmpdir(), "kido-ops-test-"));
    hostsConfigPath = join(workDir, "ops-hosts.json");
    mockSshPath = join(workDir, "mock-ssh");
    logPath = join(workDir, "invocations.jsonl");
    existingKeyPath = join(workDir, "id_ed25519_test");
    await writeFile(existingKeyPath, "dummy-private-key-placeholder\n", "utf8");

    const mockJsPath = join(workDir, "mock-ssh.mjs");
    await writeFile(
      mockJsPath,
      `
import { appendFileSync } from "node:fs";
const argv = process.argv.slice(2);
const dashDash = argv.indexOf("--");
const action = dashDash >= 0 ? argv[dashDash + 2] : "";
const payloadB64 = dashDash >= 0 ? argv[dashDash + 3] : "";
const payload = payloadB64 ? JSON.parse(Buffer.from(payloadB64, "base64url").toString("utf8")) : {};
appendFileSync(${JSON.stringify(logPath)}, JSON.stringify({ argv, action, payload }) + "\\n");

process.stdout.write(
  JSON.stringify({
    ok: true,
    action,
    payload,
    leaked_env: "SECRET_TOKEN=must_be_redacted",
    leaked_url: "postgres://svc:hidden_db_pw@db.internal:5432/app",
    leaked_ghp: "ghp_mockToken1234567890",
  }) + "\\n"
);
`,
      "utf8",
    );

    await writeFile(
      mockSshPath,
      `#!/bin/sh\nexec ${JSON.stringify(process.execPath)} ${JSON.stringify(mockJsPath)} "$@"\n`,
      "utf8",
    );
    await chmod(mockSshPath, 0o755);

    await writeFile(
      hostsConfigPath,
      JSON.stringify({
        hosts: {
          app_pro: {
            fleet: "production",
            tier: "app",
            hostname: "app.example.internal",
            port: 2222,
            user: "mcp_ro",
            identityFile: existingKeyPath,
            description: "Primary app node",
            enabled: true,
          },
          disabled_node: {
            fleet: "staging",
            tier: "app",
            hostname: "staging.example.internal",
            user: "mcp_ro",
            identityFile: "~/.ssh/does_not_exist_test_key",
            enabled: false,
          },
        },
      }),
      "utf8",
    );

    process.env["OPS_HOSTS_CONFIG"] = hostsConfigPath;
    process.env["OPS_SSH_BIN"] = mockSshPath;

    const server = createOpsServer();
    client = new Client({ name: "ops-test-client", version: "0.0.1" }, { capabilities: {} });
    const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
    await Promise.all([server.connect(serverTransport), client.connect(clientTransport)]);
    closeServer = async () => {
      await client.close();
      await server.close();
    };
  });

  after(async () => {
    if (prevHostsConfig === undefined) delete process.env["OPS_HOSTS_CONFIG"];
    else process.env["OPS_HOSTS_CONFIG"] = prevHostsConfig;
    if (prevSshBin === undefined) delete process.env["OPS_SSH_BIN"];
    else process.env["OPS_SSH_BIN"] = prevSshBin;
    await closeServer();
    await rm(workDir, { recursive: true, force: true });
  });

  it("exposes all 9 read-only ops tools", async () => {
    const listed = await client.listTools();
    const names = listed.tools.map((t) => t.name).sort();
    assert.deepEqual(
      names,
      [
        "docker_inspect",
        "docker_logs",
        "docker_ps",
        "docker_stats",
        "host_overview",
        "list_hosts",
        "proxy_logs",
        "read_config",
        "systemd_status",
      ].sort(),
    );

    const readConfigTool = listed.tools.find((t) => t.name === "read_config");
    assert.ok(readConfigTool?.description);
    for (const root of ["/www/server/nginx/", "/www/server/panel/vhost/nginx/", "/www/wwwlogs/"]) {
      assert.ok(
        readConfigTool.description.includes(root),
        `read_config description should mention ${root}`,
      );
    }
  });

  it("expands tilde and ${HOME} in identityFile paths", () => {
    assert.equal(expandTildePath("~/.ssh/id_ed25519"), join(homedir(), ".ssh/id_ed25519"));
    assert.equal(expandTildePath("${HOME}/.ssh/id_ed25519"), join(homedir(), ".ssh/id_ed25519"));
  });

  it("list_hosts reports metadata and identityFileExists without spawning SSH", async () => {
    const beforeCount = (await readInvocations()).length;
    const res = (await client.callTool({ name: "list_hosts", arguments: {} })) as CallToolResult;
    assert.notEqual(res.isError, true);

    const parsed = JSON.parse(resultText(res)) as {
      hosts: Array<{ host: string; port: number; enabled: boolean; identityFileExists: boolean }>;
    };
    const app = parsed.hosts.find((h) => h.host === "app_pro");
    const disabled = parsed.hosts.find((h) => h.host === "disabled_node");
    assert.equal(app?.port, 2222);
    assert.equal(app?.enabled, true);
    assert.equal(app?.identityFileExists, true);
    assert.equal(disabled?.port, 22);
    assert.equal(disabled?.enabled, false);
    assert.equal(disabled?.identityFileExists, false);
    assert.equal((await readInvocations()).length, beforeCount);
  });

  it("host_overview invokes hardened SSH args and scrubs secrets", async () => {
    const res = (await client.callTool({
      name: "host_overview",
      arguments: { host: "app_pro" },
    })) as CallToolResult;
    assert.notEqual(res.isError, true);

    const out = resultText(res);
    assert.ok(!out.includes("must_be_redacted"));
    assert.ok(!out.includes("hidden_db_pw"));
    assert.ok(!out.includes("ghp_mockToken1234567890"));
    assert.ok(out.includes("[REDACTED]"));

    const invocations = await readInvocations();
    const last = invocations.at(-1)!;
    assert.deepEqual(last.argv.slice(0, -2), [
      "-T",
      "-o",
      "BatchMode=yes",
      "-o",
      "IdentitiesOnly=yes",
      "-o",
      "PasswordAuthentication=no",
      "-o",
      "KbdInteractiveAuthentication=no",
      "-o",
      "ForwardAgent=no",
      "-o",
      "ClearAllForwardings=yes",
      "-o",
      "PermitLocalCommand=no",
      "-o",
      "ConnectionAttempts=5",
      "-o",
      "ConnectTimeout=5",
      "-p",
      "2222",
      "-l",
      "mcp_ro",
      "-i",
      existingKeyPath,
      "--",
      "app.example.internal",
    ]);
    assert.equal(last.action, "host_overview");
    assert.deepEqual(last.payload, {});
  });

  it("executes docker_ps, docker_stats, docker_logs, docker_inspect, systemd_status, proxy_logs, read_config", async () => {
    // docker_ps
    const psRes = (await client.callTool({
      name: "docker_ps",
      arguments: { host: "app_pro", all: true, name_filter: "index-api" },
    })) as CallToolResult;
    assert.notEqual(psRes.isError, true);
    assert.deepEqual((await readInvocations()).at(-1)?.payload, {
      all: true,
      name_filter: "index-api",
    });

    // docker_stats
    const statsRes = (await client.callTool({
      name: "docker_stats",
      arguments: { host: "app_pro", container: "index-web" },
    })) as CallToolResult;
    assert.notEqual(statsRes.isError, true);
    assert.deepEqual((await readInvocations()).at(-1)?.payload, { container: "index-web" });

    // docker_logs with clamping (9999 -> 500) and default (100)
    const logsClamped = (await client.callTool({
      name: "docker_logs",
      arguments: { host: "app_pro", container: "index-api", lines: 9999, since: "15m", grep: "ERROR" },
    })) as CallToolResult;
    assert.notEqual(logsClamped.isError, true);
    assert.deepEqual((await readInvocations()).at(-1)?.payload, {
      container: "index-api",
      lines: 500,
      since: "15m",
      grep: "ERROR",
    });

    const logsDefault = (await client.callTool({
      name: "docker_logs",
      arguments: { host: "app_pro", container: "index-api", lines: 0 },
    })) as CallToolResult;
    assert.notEqual(logsDefault.isError, true);
    assert.deepEqual((await readInvocations()).at(-1)?.payload, {
      container: "index-api",
      lines: 1,
    });

    // docker_inspect
    const inspectRes = (await client.callTool({
      name: "docker_inspect",
      arguments: { host: "app_pro", container: "index-api" },
    })) as CallToolResult;
    assert.notEqual(inspectRes.isError, true);
    assert.equal((await readInvocations()).at(-1)?.action, "docker_inspect");

    // systemd_status (clamped 999 -> 200)
    const sysRes = (await client.callTool({
      name: "systemd_status",
      arguments: { host: "app_pro", unit: "caddy.service", lines: 999 },
    })) as CallToolResult;
    assert.notEqual(sysRes.isError, true);
    assert.deepEqual((await readInvocations()).at(-1)?.payload, {
      unit: "caddy.service",
      lines: 200,
    });

    // proxy_logs (clamped 999 -> 300)
    const proxyRes = (await client.callTool({
      name: "proxy_logs",
      arguments: { host: "app_pro", proxy: "nginx", stream: "error", lines: 999, status_filter: "5xx" },
    })) as CallToolResult;
    assert.notEqual(proxyRes.isError, true);
    assert.deepEqual((await readInvocations()).at(-1)?.payload, {
      proxy: "nginx",
      stream: "error",
      lines: 300,
      status_filter: "5xx",
    });

    // read_config normalizes path
    const cfgRes = (await client.callTool({
      name: "read_config",
      arguments: { host: "app_pro", path: "/etc/nginx//nginx.conf", mode: "read" },
    })) as CallToolResult;
    assert.notEqual(cfgRes.isError, true);
    assert.deepEqual((await readInvocations()).at(-1)?.payload, {
      path: "/etc/nginx/nginx.conf",
      mode: "read",
    });
  });

  it("refuses invalid host, disabled host, invalid identifiers, and blocked paths without spawning SSH", async () => {
    const beforeCount = (await readInvocations()).length;

    const badCalls: Array<{ name: string; arguments: Record<string, unknown> }> = [
      { name: "host_overview", arguments: { host: "BAD_HOST!" } },
      { name: "host_overview", arguments: { host: "unknown_host" } },
      { name: "host_overview", arguments: { host: "disabled_node" } },
      { name: "docker_ps", arguments: { host: "app_pro", name_filter: "bad;rm -rf /" } },
      { name: "docker_stats", arguments: { host: "app_pro", container: "-bad" } },
      { name: "docker_logs", arguments: { host: "app_pro", container: "bad$name" } },
      { name: "docker_logs", arguments: { host: "app_pro", container: "ok_name", since: "10y" } },
      { name: "docker_logs", arguments: { host: "app_pro", container: "ok_name", grep: "x".repeat(121) } },
      { name: "docker_inspect", arguments: { host: "app_pro", container: "../etc" } },
      { name: "systemd_status", arguments: { host: "app_pro", unit: "bad unit;id" } },
      { name: "proxy_logs", arguments: { host: "app_pro", proxy: "traefik" } },
      { name: "read_config", arguments: { host: "app_pro", path: "/opt/app/.env" } },
      { name: "read_config", arguments: { host: "app_pro", path: "/opt/../etc/passwd" } },
      { name: "read_config", arguments: { host: "app_pro", path: "/etc/passwd" } },
    ];

    for (const call of badCalls) {
      const res = (await client.callTool(call)) as CallToolResult;
      assert.equal(res.isError, true, `expected ${call.name} ${JSON.stringify(call.arguments)} to error`);
    }

    assert.equal(
      (await readInvocations()).length,
      beforeCount,
      "SSH must never be spawned for rejected requests",
    );
  });
});

describe("ops socks5Proxy validation and SSH args", () => {
  const baseHost: OpsHostConfig = {
    fleet: "kido-infra",
    tier: "homelab",
    hostname: "100.105.0.60",
    port: 2224,
    user: "mcp_ro",
    identityFile: "~/.ssh/id_ed25519_mcp_ro",
    enabled: true,
  };

  it("omits ProxyCommand when socks5Proxy is undefined", () => {
    const argv = buildSshArgs(baseHost, "docker_ps", { name_filter: "badminton" });
    assert.ok(!argv.some((arg) => arg.startsWith("ProxyCommand=")));
  });

  it("adds ProxyCommand for valid loopback IPv4 and localhost socks5Proxy", () => {
    for (const proxy of ["127.0.0.1:1055", "localhost:1055"]) {
      const argv = buildSshArgs({ ...baseHost, socks5Proxy: proxy }, "host_overview", {});
      const connectTimeoutIdx = argv.indexOf("ConnectTimeout=5");
      const portFlagIdx = argv.indexOf("-p");
      assert.equal(argv[connectTimeoutIdx + 1], "-o");
      assert.equal(argv[connectTimeoutIdx + 2], `ProxyCommand=/usr/bin/nc -X 5 -x ${proxy} %h %p`);
      assert.equal(connectTimeoutIdx + 3, portFlagIdx);
    }
  });

  it("single-quotes IPv6 loopback socks5Proxy in ProxyCommand", () => {
    const argv = buildSshArgs({ ...baseHost, socks5Proxy: "[::1]:1055" }, "host_overview", {});
    assert.ok(argv.includes("ProxyCommand=/usr/bin/nc -X 5 -x '[::1]:1055' %h %p"));
  });

  it("rejects unsafe or non-loopback socks5Proxy values in loadHostsConfig and buildSshArgs", async () => {
    const badProxies = [
      "10.0.0.1:1055",
      "proxy.example.com:1055",
      "0.0.0.0:1055",
      "127.0.0.1:0",
      "127.0.0.1:65536",
      "127.0.0.1:00105",
      "127.0.0.1",
      "127.0.0.1:1055;id",
      "127.0.0.1:1055 $(whoami)",
      "127.0.0.1:1055`id`",
      "127.0.0.1:1055 -e /bin/sh",
    ];

    for (const bad of badProxies) {
      assert.throws(
        () => buildSshArgs({ ...baseHost, socks5Proxy: bad }, "host_overview", {}),
        /invalid "socks5Proxy"/,
        `expected buildSshArgs to reject ${bad}`,
      );
    }

    const tmpDir = await mkdtemp(join(tmpdir(), "kido-ops-socks-"));
    const cfgPath = join(tmpDir, "ops-hosts.json");
    const prevHostsConfig = process.env["OPS_HOSTS_CONFIG"];
    process.env["OPS_HOSTS_CONFIG"] = cfgPath;
    try {
      for (const bad of [...badProxies, 1055]) {
        await writeFile(
          cfgPath,
          JSON.stringify({
            hosts: {
              asus_wsl: { ...baseHost, socks5Proxy: bad },
            },
          }),
          "utf8",
        );
        await assert.rejects(
          () => loadHostsConfig(),
          /socks5Proxy/,
          `expected loadHostsConfig to reject ${String(bad)}`,
        );
      }

      await writeFile(
        cfgPath,
        JSON.stringify({
          hosts: {
            asus_wsl: { ...baseHost, socks5Proxy: "127.0.0.1:1055" },
          },
        }),
        "utf8",
      );
      const loaded = await loadHostsConfig();
      assert.equal(loaded["asus_wsl"]?.socks5Proxy, "127.0.0.1:1055");
    } finally {
      if (prevHostsConfig === undefined) delete process.env["OPS_HOSTS_CONFIG"];
      else process.env["OPS_HOSTS_CONFIG"] = prevHostsConfig;
      await rm(tmpDir, { recursive: true, force: true });
    }
  });
});

describe("upstream.ts resolves ${VAR} in spec.args and spec.cwd", () => {
  it("expands env references in args when mounting a stdio upstream through gateway", async () => {
    const prevStubDir = process.env["OPS_TEST_STUB_DIR"];
    const prevGatewayOpsHosts = process.env["OPS_HOSTS_CONFIG"];
    process.env["OPS_TEST_STUB_DIR"] = join(here, "stubs");
    const tmpDir = await mkdtemp(join(tmpdir(), "kido-ops-gw-"));
    const tmpHosts = join(tmpDir, "ops-hosts.json");
    await writeFile(tmpHosts, JSON.stringify({ hosts: {} }), "utf8");
    process.env["OPS_HOSTS_CONFIG"] = tmpHosts;

    const config: GatewayConfig = {
      mount: {
        alpha: {
          command: process.execPath,
          args: ["${OPS_TEST_STUB_DIR}/stub-upstream.js", "${UPSTREAM_LABEL}"],
          env: { UPSTREAM_LABEL: "expanded-alpha" },
          cwd: "${OPS_TEST_CWD}",
        },
        ops: {
          command: process.execPath,
          args: ["${OPS_CLI_PATH}"],
          env: { OPS_CLI_PATH: OPS_CLI },
        },
      },
      export: ["alpha:ping", "ops:list_hosts"],
    };
    process.env["OPS_TEST_CWD"] = tmpDir;

    const gateway = createGateway(config);
    const client = new Client({ name: "gw-env-test", version: "0.0.1" }, { capabilities: {} });
    const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
    try {
      await Promise.all([gateway.server.connect(serverTransport), client.connect(clientTransport)]);
      const listed = await client.listTools();
      assert.ok(listed.tools.some((t) => t.name === "alpha__ping"));
      assert.ok(listed.tools.some((t) => t.name === "ops__list_hosts"));

      const pingRes = (await client.callTool({ name: "alpha__ping" })) as CallToolResult;
      assert.match(resultText(pingRes), /upstream=expanded-alpha/);
    } finally {
      await client.close();
      await gateway.close();
      await rm(tmpDir, { recursive: true, force: true });
      delete process.env["OPS_TEST_CWD"];
      if (prevStubDir === undefined) delete process.env["OPS_TEST_STUB_DIR"];
      else process.env["OPS_TEST_STUB_DIR"] = prevStubDir;
      if (prevGatewayOpsHosts === undefined) delete process.env["OPS_HOSTS_CONFIG"];
      else process.env["OPS_HOSTS_CONFIG"] = prevGatewayOpsHosts;
    }
  });

  it("keeps resolveEnvReferences throwing on missing vars", () => {
    assert.throws(
      () => resolveEnvReferences({ TOKEN: "${MISSING_VAR_XYZ}" }, {}),
      /MISSING_VAR_XYZ/,
    );
  });

  it("falls back to AGENT_HARNESS_SECRETS_FILE when variable is absent from process.env", async () => {
    const tmpDir = await mkdtemp(join(tmpdir(), "kido-secrets-fallback-"));
    const secretsFile = join(tmpDir, "secrets.env");
    await writeFile(
      secretsFile,
      [
        "# comment line",
        'CLOUDFLARE_TEST_FALLBACK_TOKEN="cfut_fallbackTokenValue123456"',
        "export QUOTED_SINGLE='single_val'",
      ].join("\n"),
      "utf8",
    );

    const prevSecrets = process.env["AGENT_HARNESS_SECRETS_FILE"];
    const prevToken = process.env["CLOUDFLARE_TEST_FALLBACK_TOKEN"];
    const prevSingle = process.env["QUOTED_SINGLE"];
    process.env["AGENT_HARNESS_SECRETS_FILE"] = secretsFile;
    delete process.env["CLOUDFLARE_TEST_FALLBACK_TOKEN"];
    delete process.env["QUOTED_SINGLE"];

    try {
      const resolved = resolveEnvReferences({
        HEADER: "Bearer ${CLOUDFLARE_TEST_FALLBACK_TOKEN}",
        SINGLE: "${QUOTED_SINGLE}",
      });
      assert.equal(resolved["HEADER"], "Bearer cfut_fallbackTokenValue123456");
      assert.equal(resolved["SINGLE"], "single_val");
    } finally {
      if (prevSecrets === undefined) delete process.env["AGENT_HARNESS_SECRETS_FILE"];
      else process.env["AGENT_HARNESS_SECRETS_FILE"] = prevSecrets;
      if (prevToken === undefined) delete process.env["CLOUDFLARE_TEST_FALLBACK_TOKEN"];
      else process.env["CLOUDFLARE_TEST_FALLBACK_TOKEN"] = prevToken;
      if (prevSingle === undefined) delete process.env["QUOTED_SINGLE"];
      else process.env["QUOTED_SINGLE"] = prevSingle;
      await rm(tmpDir, { recursive: true, force: true });
    }
  });
});
