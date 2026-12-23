import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { fileURLToPath } from "node:url";
import { Readable, Writable } from "node:stream";
import readline from "node:readline";

import * as acp from "@agentclientprotocol/sdk";

const MAX_INPUT_LINE_BYTES = 64 * 1024;
const ALLOWED_DECISIONS = new Set(["allow_once", "allow_always", "reject_once"]);
const pendingDecisions = new Map();
let inputClosed = false;

function emit(message) {
  process.stdout.write(`${JSON.stringify(message)}\n`);
}

function log(message, error) {
  const suffix = error instanceof Error ? `: ${error.message}` : "";
  process.stderr.write(`[codex-acp-bridge] ${message}${suffix}\n`);
}

function failPendingDecisions() {
  for (const resolve of pendingDecisions.values()) {
    resolve({ outcome: { outcome: "cancelled" } });
  }
  pendingDecisions.clear();
}

function readControlMessages() {
  const reader = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  const queue = [];
  const waiters = [];

  reader.on("line", (line) => {
    if (Buffer.byteLength(line, "utf8") > MAX_INPUT_LINE_BYTES) {
      log("ignored oversized control message");
      return;
    }
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      log("ignored malformed control message");
      return;
    }

    if (message?.type === "decision") {
      const resolve = pendingDecisions.get(message.request_id);
      if (!resolve || !ALLOWED_DECISIONS.has(message.decision)) {
        return;
      }
      pendingDecisions.delete(message.request_id);
      resolve({
        outcome: { outcome: "selected", optionId: message.decision },
      });
      return;
    }

    const waiter = waiters.shift();
    if (waiter) {
      waiter(message);
    } else {
      queue.push(message);
    }
  });

  reader.on("close", () => {
    inputClosed = true;
    failPendingDecisions();
    for (const waiter of waiters.splice(0)) {
      waiter(null);
    }
  });

  async function nextMessage() {
    if (queue.length > 0) {
      return queue.shift();
    }
    if (inputClosed) {
      return null;
    }
    return new Promise((resolve) => waiters.push(resolve));
  }

  // The readline.Interface keeps the event loop alive for as long as it is
  // listening on stdin. Nothing else in this file ever closes it, so once a
  // turn finishes the process hangs forever even though the ACP session
  // itself already ended. Exposing close() lets main() release stdin as
  // part of its normal cleanup so the process can exit naturally.
  nextMessage.close = () => {
    if (!inputClosed) {
      reader.close();
    }
  };

  return nextMessage;
}

function boundedText(value, maxLength) {
  return typeof value === "string" ? value.slice(0, maxLength) : null;
}

async function requestPermission(params) {
  if (params?.toolCall?.kind !== "execute") {
    const reject = params?.options?.find((option) => option.optionId === "reject_once");
    return reject
      ? { outcome: { outcome: "selected", optionId: reject.optionId } }
      : { outcome: { outcome: "cancelled" } };
  }

  const allowedOptions = (params.options ?? [])
    .filter((option) => ALLOWED_DECISIONS.has(option.optionId))
    .map((option) => ({
      option_id: option.optionId,
      name: boundedText(option.name, 128) ?? option.optionId,
      kind: option.kind,
    }));
  if (!allowedOptions.some((option) => option.option_id === "reject_once")) {
    return { outcome: { outcome: "cancelled" } };
  }

  const requestId = randomUUID();
  const rawInput = params.toolCall.rawInput;
  const codexParams = params?._meta?.codex?.params;
  emit({
    type: "interaction_requested",
    request_id: requestId,
    command: boundedText(rawInput?.command, 4096),
    cwd: boundedText(rawInput?.cwd, 4096),
    reason: boundedText(codexParams?.reason, 2000),
    options: allowedOptions,
  });

  return new Promise((resolve) => pendingDecisions.set(requestId, resolve));
}

async function main() {
  const nextControlMessage = readControlMessages();
  // Everything below is wrapped in this outer try/finally (rather than only
  // closing stdin after a successful turn) so the bridge exits naturally on
  // every path: an invalid start message, a spawn failure, or an ordinary
  // completed/failed/rejected turn all release stdin the same way.
  try {
    const start = await nextControlMessage();
    if (
      start?.type !== "start" ||
      typeof start.workspace_path !== "string" ||
      typeof start.prompt !== "string"
    ) {
      throw new Error("first control message must be a start request");
    }

    const codexAcpPath = fileURLToPath(
      new URL("./node_modules/@agentclientprotocol/codex-acp/dist/index.js", import.meta.url),
    );
    // Generated Product Root & CraftCore Platform Self-Protection ADR
    // §13.5 (M3): the ACP child gets an explicit allowlist environment, not
    // an unrestricted `{ ...process.env }` spread. The bridge itself is
    // already launched by the backend with a sanitized allowlist
    // environment (product_run_confinement.build_sanitized_environment),
    // so this second explicit pass is defence-in-depth against a future
    // change that widens the bridge's own environment.
    const ACP_ENV_ALLOWLIST = [
      "PATH",
      "HOME",
      "USER",
      "LOGNAME",
      "SHELL",
      "LANG",
      "LANGUAGE",
      "LC_ALL",
      "LC_CTYPE",
      "TERM",
      "TZ",
      "TMPDIR",
      "COLORTERM",
      "XDG_CACHE_HOME",
      "XDG_CONFIG_HOME",
      "XDG_DATA_HOME",
      "XDG_STATE_HOME",
      // Revision 4 (§31.4): the private, writable agent-state HOME the
      // launch boundary points Codex at -- resolves `os error 30`.
      "CODEX_HOME",
      "npm_config_cache",
      "PIP_CACHE_DIR",
      "PNPM_HOME",
      "NODE_EXTRA_CA_CERTS",
      "SSL_CERT_FILE",
      "SSL_CERT_DIR",
      "OPENAI_API_KEY",
      "OPENAI_BASE_URL",
      "CODEX_API_KEY",
      "CODEX_PATH",
      "CODEX_COMMAND",
    ];
    const agentEnv = { INITIAL_AGENT_MODE: "read-only", NO_BROWSER: "1" };
    for (const key of ACP_ENV_ALLOWLIST) {
      if (process.env[key] !== undefined && process.env[key] !== "") {
        agentEnv[key] = process.env[key];
      }
    }
    const agentProcess = spawn(process.execPath, [codexAcpPath], {
      cwd: start.workspace_path,
      env: agentEnv,
      stdio: ["pipe", "pipe", "inherit"],
    });

    const stream = acp.ndJsonStream(
      Writable.toWeb(agentProcess.stdin),
      Readable.toWeb(agentProcess.stdout),
    );

    try {
      const result = await acp
        .client({ name: "ai-platform-codex-acp-bridge" })
        .onRequest(acp.methods.client.session.requestPermission, (ctx) =>
          requestPermission(ctx.params),
        )
        .connectWith(stream, async (ctx) => {
          const initialized = await ctx.request(acp.methods.agent.initialize, {
            protocolVersion: acp.PROTOCOL_VERSION,
            clientCapabilities: {},
          });

          return ctx.buildSession(start.workspace_path).withSession(async (session) => {
            emit({
              type: "session_started",
              acp_session_id: session.sessionId,
              protocol_version: initialized.protocolVersion,
              load_session_supported: Boolean(initialized.agentCapabilities?.loadSession),
            });
            return session.prompt(start.prompt);
          });
        });

      emit({ type: "session_ended", status: "completed", stop_reason: result.stopReason });
    } finally {
      failPendingDecisions();
      if (agentProcess.exitCode === null) {
        const exited = new Promise((resolve) => agentProcess.once("exit", resolve));
        agentProcess.kill("SIGTERM");
        await exited;
      }
    }
  } finally {
    // Release stdin last, after any codex-acp cleanup above and after the
    // bridge's own stdout (the JSON-RPC/protocol channel to Python) has
    // already been fully written — closing it here only lets the process
    // exit naturally instead of hanging, it never truncates output.
    nextControlMessage.close();
  }
}

main().catch((error) => {
  log("bridge failed", error);
  emit({ type: "session_ended", status: "failed", error: boundedText(error?.message, 2000) });
  process.exitCode = 1;
});
