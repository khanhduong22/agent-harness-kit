/**
 * Shared types for the read-only `ops` MCP upstream.
 */

export interface OpsHostConfig {
  fleet: string;
  tier: string;
  hostname: string;
  port?: number;
  user: string;
  identityFile: string;
  socks5Proxy?: string;
  description?: string;
  enabled: boolean;
}

export interface OpsHostsFile {
  hosts: Record<string, OpsHostConfig>;
}

export interface OpsHostSummary {
  host: string;
  fleet: string;
  tier: string;
  hostname: string;
  port: number;
  user: string;
  identityFile: string;
  identityFileExists: boolean;
  socks5Proxy?: string;
  description?: string;
  enabled: boolean;
}

export type OpsAction =
  | "host_overview"
  | "docker_ps"
  | "docker_stats"
  | "docker_logs"
  | "docker_inspect"
  | "systemd_status"
  | "proxy_logs"
  | "read_config";

export interface SshExecutionResult {
  stdout: string;
  stderr: string;
}
