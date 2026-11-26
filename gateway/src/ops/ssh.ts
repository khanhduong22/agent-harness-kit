/**
 * Hardened SSH transport for the read-only `ops` MCP upstream.
 *
 * Reads the operator's host registry, validates host IDs and enabled state
 * before spawning SSH, and passes a single forced action + base64url-encoded
 * JSON payload to the remote gatekeeper without invoking a local shell.
 */

import { execFile } from "node:child_process";
import { access, readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

import { redactSecrets } from "./redact.js";
import type { OpsAction, OpsHostConfig, OpsHostSummary, OpsHostsFile, SshExecutionResult } from "./types.js";

const execFileAsync = promisify(execFile);

export const HOST_ID_RE = /^[a-z0-9][a-z0-9_-]{0,62}$/;
const SSH_TIMEOUT_MS = 15_000;
const SSH_MAX_BUFFER_BYTES = 2 * 1024 * 1024;

export function getHostsConfigPath(): string {
  return process.env["OPS_HOSTS_CONFIG"] || join(homedir(), ".config/kido-mcp-gateway/ops-hosts.json");
}

export function expandTildePath(filePath: string): string {
  const withEnv = filePath.replace(/\$\{HOME\}/g, homedir());
  if (withEnv === "~") return homedir();
  if (withEnv.startsWith("~/")) return join(homedir(), withEnv.slice(2));
  return withEnv;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function validateHostEntry(hostId: string, raw: unknown): OpsHostConfig {
  if (!HOST_ID_RE.test(hostId)) {
    throw new Error(`invalid host id ${JSON.stringify(hostId)} in ops hosts config`);
  }
  if (!isPlainObject(raw)) {
    throw new Error(`host ${hostId} entry must be an object`);
  }
  const { fleet, tier, hostname, port, user, identityFile, description, enabled } = raw;
  if (typeof fleet !== "string" || fleet.length === 0) {
    throw new Error(`host ${hostId} is missing string field "fleet"`);
  }
  if (typeof tier !== "string" || tier.length === 0) {
    throw new Error(`host ${hostId} is missing string field "tier"`);
  }
  if (typeof hostname !== "string" || hostname.length === 0 || hostname.startsWith("-") || /\s/.test(hostname)) {
    throw new Error(`host ${hostId} has invalid "hostname"`);
  }
  if (port !== undefined && (typeof port !== "number" || !Number.isInteger(port) || port < 1 || port > 65535)) {
    throw new Error(`host ${hostId} has invalid "port"`);
  }
  if (typeof user !== "string" || user.length === 0 || user.startsWith("-") || /\s/.test(user)) {
    throw new Error(`host ${hostId} has invalid "user"`);
  }
  if (typeof identityFile !== "string" || identityFile.length === 0) {
    throw new Error(`host ${hostId} is missing string field "identityFile"`);
  }
  if (description !== undefined && typeof description !== "string") {
    throw new Error(`host ${hostId} has non-string "description"`);
  }
  if (typeof enabled !== "boolean") {
    throw new Error(`host ${hostId} is missing boolean field "enabled"`);
  }
  return {
    fleet,
    tier,
    hostname,
    ...(port !== undefined ? { port } : {}),
    user,
    identityFile,
    ...(description !== undefined ? { description } : {}),
    enabled,
  };
}

export async function loadHostsConfig(): Promise<Record<string, OpsHostConfig>> {
  const configPath = getHostsConfigPath();
  let rawText: string;
  try {
    rawText = await readFile(configPath, "utf8");
  } catch (cause) {
    throw new Error(
      `unable to read ops hosts config at ${configPath}: ${cause instanceof Error ? cause.message : String(cause)}`,
    );
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(rawText);
  } catch (cause) {
    throw new Error(
      `ops hosts config at ${configPath} is not valid JSON: ${cause instanceof Error ? cause.message : String(cause)}`,
    );
  }

  if (!isPlainObject(parsed)) {
    throw new Error(`ops hosts config at ${configPath} must be a JSON object`);
  }

  const rawHosts = "hosts" in parsed ? (parsed as unknown as OpsHostsFile).hosts : parsed;
  if (!isPlainObject(rawHosts)) {
    throw new Error(`ops hosts config at ${configPath} must contain a "hosts" object`);
  }

  const hosts: Record<string, OpsHostConfig> = {};
  for (const [hostId, entry] of Object.entries(rawHosts)) {
    hosts[hostId] = validateHostEntry(hostId, entry);
  }
  return hosts;
}

async function fileExists(path: string): Promise<boolean> {
  try {
    await access(path);
    return true;
  } catch {
    return false;
  }
}

export async function listConfiguredHosts(): Promise<OpsHostSummary[]> {
  const hosts = await loadHostsConfig();
  return Promise.all(
    Object.entries(hosts).map(async ([host, cfg]) => {
      const expandedIdentity = expandTildePath(cfg.identityFile);
      return {
        host,
        fleet: cfg.fleet,
        tier: cfg.tier,
        hostname: cfg.hostname,
        port: cfg.port ?? 22,
        user: cfg.user,
        identityFile: cfg.identityFile,
        identityFileExists: await fileExists(expandedIdentity),
        ...(cfg.description !== undefined ? { description: cfg.description } : {}),
        enabled: cfg.enabled,
      };
    }),
  );
}

export function buildSshArgs(
  hostConfig: OpsHostConfig,
  action: OpsAction,
  params: Record<string, unknown>,
): string[] {
  const port = hostConfig.port ?? 22;
  const expandedIdentityFile = expandTildePath(hostConfig.identityFile);
  const payloadBase64Url = Buffer.from(JSON.stringify(params), "utf8").toString("base64url");

  return [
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
    "ConnectTimeout=8",
    "-p",
    String(port),
    "-l",
    hostConfig.user,
    "-i",
    expandedIdentityFile,
    "--",
    hostConfig.hostname,
    action,
    payloadBase64Url,
  ];
}

export async function runRemoteOpsAction(
  host: string,
  action: OpsAction,
  params: Record<string, unknown>,
): Promise<SshExecutionResult> {
  if (typeof host !== "string" || !HOST_ID_RE.test(host)) {
    throw new Error(`invalid host identifier ${JSON.stringify(host)}`);
  }

  const hosts = await loadHostsConfig();
  const entry = hosts[host];
  if (!entry) {
    throw new Error(`unknown host ${JSON.stringify(host)}`);
  }
  if (!entry.enabled) {
    throw new Error(`host ${JSON.stringify(host)} is disabled in ops hosts config`);
  }

  const sshBin = process.env["OPS_SSH_BIN"] || "ssh";
  const sshArgs = buildSshArgs(entry, action, params);

  try {
    const { stdout, stderr } = await execFileAsync(sshBin, sshArgs, {
      shell: false,
      timeout: SSH_TIMEOUT_MS,
      maxBuffer: SSH_MAX_BUFFER_BYTES,
    });
    return {
      stdout: redactSecrets(stdout),
      stderr: redactSecrets(stderr),
    };
  } catch (cause) {
    const err = cause as Error & {
      code?: number | string;
      signal?: string;
      killed?: boolean;
      stdout?: string;
      stderr?: string;
    };
    const detail = [
      `ssh action ${action} on ${host} failed`,
      err.code !== undefined ? `code=${String(err.code)}` : undefined,
      err.signal ? `signal=${err.signal}` : undefined,
      err.stderr ? `stderr=${redactSecrets(err.stderr.trim())}` : undefined,
      err.stdout ? `stdout=${redactSecrets(err.stdout.trim())}` : undefined,
      !err.stderr && !err.stdout ? err.message : undefined,
    ]
      .filter((part): part is string => Boolean(part))
      .join(" ");
    throw new Error(redactSecrets(detail));
  }
}
