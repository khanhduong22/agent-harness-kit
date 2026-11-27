/**
 * Client-side path validation for `read_config` and second-pass secret redaction.
 *
 * The remote gatekeeper enforces these same invariants independently; checking
 * them here too prevents unnecessary SSH calls for forbidden paths and scrubs
 * any secret patterns that leak into remote stdout/stderr before returning to
 * the MCP client.
 */

import { posix } from "node:path";

export const ALLOWED_CONFIG_ROOTS = [
  "/opt/",
  "/etc/caddy/",
  "/etc/nginx/",
  "/etc/systemd/system/",
  "/www/wwwroot/",
  "/www/server/nginx/",
  "/www/server/panel/vhost/nginx/",
  "/www/wwwlogs/",
] as const;

export type PathValidationResult =
  | { ok: true; normalizedPath: string }
  | { ok: false; reason: string };

function isBlockedSegment(segment: string): boolean {
  const lower = segment.toLowerCase();
  if (
    lower === ".env" ||
    lower.startsWith(".env.") ||
    lower.startsWith(".env") ||
    lower === "authorized_keys" ||
    lower === "shadow" ||
    lower === "gshadow" ||
    lower === "sudoers" ||
    lower === ".git"
  ) {
    return true;
  }
  if (
    lower.endsWith(".pem") ||
    lower.endsWith(".key") ||
    lower.endsWith(".p12") ||
    lower.endsWith(".pfx") ||
    lower.endsWith(".kdbx") ||
    lower.endsWith(".db") ||
    lower.endsWith(".sqlite")
  ) {
    return true;
  }
  if (lower.startsWith("id_")) {
    return true;
  }
  if (lower.includes("secret") || lower.includes("credential")) {
    return true;
  }
  return false;
}

/**
 * Validates and normalizes a remote config path before invoking SSH.
 */
export function validateReadConfigPath(rawPath: string): PathValidationResult {
  if (typeof rawPath !== "string" || rawPath.length === 0) {
    return { ok: false, reason: "path must be a non-empty string" };
  }
  if (/[\x00-\x1f\x7f]/.test(rawPath) || rawPath.includes("\\")) {
    return { ok: false, reason: "path contains forbidden control characters or backslashes" };
  }
  if (!rawPath.startsWith("/")) {
    return { ok: false, reason: "path must be absolute" };
  }
  if (rawPath.split("/").some((segment) => segment === "..")) {
    return { ok: false, reason: "path must not contain '..' segments" };
  }

  const normalized = posix.normalize(rawPath);
  if (normalized.split("/").some((segment) => segment === "..")) {
    return { ok: false, reason: "normalized path must not contain '..' segments" };
  }

  const underAllowedRoot = ALLOWED_CONFIG_ROOTS.some(
    (root) => normalized === root.slice(0, -1) || normalized.startsWith(root),
  );
  if (!underAllowedRoot) {
    return {
      ok: false,
      reason: `path ${JSON.stringify(normalized)} is outside allowed roots (${ALLOWED_CONFIG_ROOTS.join(", ")})`,
    };
  }

  const segments = normalized.split("/").filter((segment) => segment.length > 0);
  for (const segment of segments) {
    if (isBlockedSegment(segment)) {
      return {
        ok: false,
        reason: `path segment ${JSON.stringify(segment)} is blocked by the secret-file policy`,
      };
    }
  }

  return { ok: true, normalizedPath: normalized };
}

/**
 * Second-pass secret redactor applied to all remote output before returning.
 */
export function redactSecrets(input: string): string {
  if (input.length === 0) return input;

  return (
    input
      // PEM / OpenSSH private key blocks (and truncated BEGIN headers)
      .replace(
        /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)/g,
        "[REDACTED]",
      )
      // Authorization: Bearer <token> and bare Bearer <token>
      .replace(/(Authorization\s*:\s*Bearer\s+)[^\s"'\r\n]+/gi, "$1[REDACTED]")
      .replace(/\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}/gi, "$1[REDACTED]")
      // URLs embedding user:pass@
      .replace(/([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)([^:\s/@]+):([^@\s/]+)@/g, "$1$2:[REDACTED]@")
      // Known token prefixes
      .replace(/\bghp_[A-Za-z0-9]{10,}\b/g, "[REDACTED]")
      .replace(/\bgithub_pat_[A-Za-z0-9_]{10,}\b/g, "[REDACTED]")
      .replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, "[REDACTED]")
      .replace(/\bAIza[0-9A-Za-z_-]{12,}\b/g, "[REDACTED]")
      .replace(/\bxox[a-zA-Z]-[0-9A-Za-z-]{6,}\b/g, "[REDACTED]")
      .replace(/\bcfut_[A-Za-z0-9_-]{16,}\b/g, "[REDACTED]")
      .replace(/\bcfat_[A-Za-z0-9_-]{16,}\b/g, "[REDACTED]")
      // Wirefilter request-header equality/substring checks (plain text or JSON-escaped quotes)
      .replace(
        /(http\.request\.headers\[[^\]]*\](?:\[\*\])?\s*(?:eq|ne|contains)\s*\\?")([^"\\\r\n]+)(\\?")/gi,
        "$1[REDACTED]$3",
      )
      // JSON string assignments: preserve surrounding double quotes so JSON stays parseable
      .replace(
        /("[^"\r\n]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|DATABASE_URL|REDIS_URL)[^"\r\n]*"\s*:\s*)"[^"\r\n]*"/gi,
        '$1"[REDACTED]"',
      )
      // Unquoted/env/YAML KEY / TOKEN / SECRET / PASSWORD / PASSWD / DATABASE_URL / REDIS_URL assignments
      .replace(
        /\b([A-Za-z0-9_.-]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|DATABASE_URL|REDIS_URL)[A-Za-z0-9_.-]*\s*[:=]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}\]\r\n]+)/gi,
        "$1[REDACTED]",
      )
  );
}
