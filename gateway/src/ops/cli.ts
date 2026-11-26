#!/usr/bin/env node
/**
 * Stdio entrypoint for the read-only `ops` MCP upstream.
 */

import { realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";

import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";

import { createOpsServer } from "./server.js";

export async function runOpsStdioServer(): Promise<void> {
  const server = createOpsServer();
  await server.connect(new StdioServerTransport());
}

function isInvokedDirectly(): boolean {
  if (!process.argv[1]) return false;
  try {
    const realArgv1 = realpathSync(process.argv[1]);
    return import.meta.url === pathToFileURL(realArgv1).href;
  } catch {
    return import.meta.url === new URL(`file://${process.argv[1]}`).href;
  }
}

if (isInvokedDirectly()) {
  await runOpsStdioServer();
}
