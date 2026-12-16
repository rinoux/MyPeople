// Upstream modules in workbuddian/ are transpiled from jiang198012/workbuddian
// e4bebc5a8d0368cb737ba760c6218db42fa78686, with MyPeople as the client ID.
import { WorkbuddyHostConnection } from "./workbuddian/workbuddyHost.mjs";
// Desktop account delegation adapted from Workbuddian (see workbuddian/LICENSE).
import { connectWorkbuddyBroker } from "./workbuddian/workbuddyBroker.mjs";
import { loadWorkbuddyModelConfig } from "./workbuddian/workbuddyModels.mjs";
import { createServer } from "node:http";
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { readFileSync, mkdirSync, copyFileSync } from "node:fs";
import { homedir } from "node:os";
import { join, dirname } from "node:path";
import { createInterface } from "node:readline";

const password = randomBytes(32).toString("hex");
let host;
const script = process.argv[2];
const args = [
  "--setting-sources",
  "none",
  "--settings",
  JSON.stringify({ disableAllHooks: true }),
  "--strict-mcp-config",
  "--tools",
  "",
  "--permission-mode",
  "dontAsk",
  "--mcp-config",
  JSON.stringify({ mcpServers: {} }),
];
const cwd = process.cwd();
const root = join(cwd, "worker");
const nonce = randomBytes(32).toString("hex");
let broker,
  worker,
  answer = "",
  sessionId;
const server = createServer(async (req, res) => {
  try {
    if (req.headers.origin || req.headers.authorization !== "Bearer " + nonce)
      return res.writeHead(403).end();
    const url = new URL(req.url, "http://127.0.0.1");
    if (req.method === "GET" && url.pathname === "/v3/config") {
      const response = await broker.requestFetch(
        { method: "GET", path: "/v3/config", query: Object.fromEntries(url.searchParams) },
        AbortSignal.timeout(10000),
      );
      return res
        .writeHead(response.status, { "content-type": "application/json" })
        .end(Buffer.from(response.body_b64, "base64"));
    }
    if (req.method !== "POST" || req.url !== "/v2/chat/completions") return res.writeHead(403).end();
    const chunks = [];
    let size = 0;
    for await (const chunk of req) {
      if ((size += chunk.length) > 655360) return res.writeHead(413).end();
      chunks.push(chunk);
    }
    const body = Buffer.concat(chunks);
    // Only the Python broker may execute tools after checking the task scope.
    if (JSON.parse(body).tools?.length) return res.writeHead(403).end();
    const response = await broker.requestFetch(
      {
        method: "POST",
        path: req.url,
        headers: { "content-type": "application/json", accept: req.headers.accept || "*/*" },
        body_b64: body.toString("base64"),
      },
      AbortSignal.timeout(Math.max(1, deadline - Date.now())),
    );
    if (response.status >= 300 && response.status < 400) return res.writeHead(502).end();
    res.writeHead(response.status, {
      "content-type": response.headers["content-type"] || "application/json",
    });
    res.end(Buffer.from(response.body_b64, "base64"));
  } catch {
    res.writeHead(502).end();
  }
});

async function run() {
  broker = await connectWorkbuddyBroker(join(homedir(), ".workbuddy"), AbortSignal.timeout(8000));
  const config = await loadWorkbuddyModelConfig(
    broker,
    JSON.parse(readFileSync(join(dirname(script), "../product.json"))),
    AbortSignal.timeout(12000),
  );
  await new Promise((resolve, reject) => server.once("error", reject).listen(0, "127.0.0.1", resolve));
  const origin = "http://127.0.0.1:" + server.address().port;
  mkdirSync(root, { mode: 0o700 });
  const env = Object.fromEntries(
    Object.entries(process.env).filter(([k]) => /^(HOME|PATH|LANG|TMPDIR|USER|SHELL|LC_ALL|(?:HTTP|HTTPS|ALL|NO)_PROXY)$/i.test(k)),
  );
  Object.assign(env, {
    CODEBUDDY_GATEWAY_AUTH: "password",
    CODEBUDDY_GATEWAY_PASSWORD: password,
    CODEBUDDY_GATEWAY_DISABLE_API_DOCS: "1",
    SERVER__PORT: "0",
    SERVER__HOST: "127.0.0.1",
    ELECTRON_RUN_AS_NODE: "1",
    CODEBUDDY_FORCE_LITE_WB_BUNDLE: "1",
    CODEBUDDY_CONFIG_DIR: root,
    WORKBUDDY_CONFIG_DIR: root,
    CODEBUDDY_AUTH_TOKEN: nonce,
    CODEBUDDY_BASE_URL: origin + "/v2",
    CODEBUDDY_INTERNET_ENVIRONMENT: "external",
    CODEBUDDY_CREDENTIALS_IN_MEMORY: "1",
    CODEBUDDY_DISABLE_LOCAL_STORAGE: "1",
    CODEBUDDY_DISABLE_PRODUCT_CACHE: "1",
    CODEBUDDY_DISABLE_CUSTOM_MODELS_FILE: "1",
    CODEBUDDY_API_KEY_DISABLED: "1",
    CODEBUDDY_API_KEY_HELPER_DISABLED: "1",
    CODEBUDDY_MAX_RETRIES: "0",
    CODEBUDDY_RETRY_WATCHDOG: "0",
    DISABLE_AUTOUPDATER: "1",
    DISABLE_TELEMETRY: "1",
    ACC_PRODUCT_CONFIG_V3: JSON.stringify({
      ...config,
      endpoint: origin,
      networkEnvironment: "external",
      authentication: { type: "custom-token", attributes: { tokenType: "bearerToken", token: nonce } },
    }),
  });
  if (process.argv[3] === "--fork") {
    const [, , , , id, source] = process.argv;
    if (!/^[a-f0-9-]{36}$/.test(id)) throw Error("invalid session");
    // Only the task-local transcript is visible to --resume.
    const dir = join(root, "projects", root.replace(/^\//, "").replaceAll("/", "-"));
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    copyFileSync(source, join(dir, id + ".jsonl"));
    return new Promise((resolve, reject) => {
      worker = spawn(
        join(dirname(script), "../../../../MacOS/Electron"),
        [
          join(dirname(script), "../bin/codebuddy"),
          "-p",
          ...args,
          "--output-format",
          "text",
          "--resume",
          id,
          "--fork-session",
          "--no-session-persistence",
        ],
        { cwd: root, env, stdio: ["pipe", "pipe", "ignore"] },
      );
      let answer = "";
      worker.stdout.setEncoding("utf8").on("data", (part) => {
        answer += part;
      });
      worker.once("error", reject);
      worker.stdin.on("error", reject);
      worker.stdin.end(readFileSync(0));
      worker.once("close", (code) => {
        if (code || !answer.trim()) reject(Error("fork failed"));
        else resolve(answer.trim());
      });
    });
  }
  worker = spawn(
    join(dirname(script), "../../../../MacOS/Electron"),
    [
      join(dirname(script), "../bin/codebuddy"),
      "--serve",
      "--host",
      "127.0.0.1",
      "--port",
      "0",
      ...args,
    ],
    { cwd: root, env, stdio: ["ignore", "pipe", "ignore"] },
  );
  worker.once("error", () => worker.stdout.destroy());
  let endpoint;
  for await (const line of createInterface({ input: worker.stdout })) {
    endpoint = line
      .replace(/\x1b\[[0-9;]*m/g, "")
      .match(/^\s*Endpoint\s+(http:\/\/127\.0\.0\.1:\d+)\/?\s*$/)?.[1];
    if (endpoint) break;
  }
  if (!endpoint) throw Error("no endpoint");
  worker.stdout.resume();
  const { resolve, reject, promise } = Promise.withResolvers();
  const send = (obj) => host.send({ jsonrpc: "2.0", ...obj }).catch(reject);
  host = await WorkbuddyHostConnection.connect(
    endpoint,
    (msg) => {
      try {
        const { id, method, params, result, error } = msg;
        if (error) throw Error("rpc");
        if (method) {
          if (id != null || params?.update?.sessionUpdate === "tool_call") throw Error("isolation");
          if (
            method === "session/update" &&
            params.sessionId === sessionId &&
            params.update.sessionUpdate === "agent_message_chunk"
          )
            answer += params.update.content.text ?? "";
        } else if (id === 1)
          send({ id: 2, method: "session/new", params: { cwd: root, mcpServers: [] } });
        else if (id === 2) {
          sessionId = result.sessionId;
          if (!sessionId) throw Error("missing session");
          send({
            id: 3,
            method: "session/prompt",
            params: {
              sessionId,
              prompt: process.argv[3] === "--picture"
                ? JSON.parse(readFileSync(0, "utf8"))
                : [{ type: "text", text: readFileSync(0, "utf8") }],
            },
          });
        } else if (id === 3 && result.stopReason === "end_turn" && answer.trim()) resolve(answer.trim());
        else throw Error("incomplete");
      } catch (e) {
        reject(e);
      }
    },
    reject,
    { Authorization: "Bearer " + password },
  );
  send({ id: 1, method: "initialize", params: { protocolVersion: 1, clientCapabilities: {} } });
  return promise;
}
// A Python timeout or cancelled MCP may close the parent before the ACP request ends.
const parent = process.ppid;
const deadline =
  Date.now() + Number(process.env.MYPEOPLE_WORKER_MS || 300000);
const watchdog = setInterval(() => {
  if (process.ppid !== parent || parent === 1 || Date.now() >= deadline) {
    worker?.kill("SIGKILL");
    process.exit(Date.now() >= deadline ? 124 : 1);
  }
}, 500);
try {
  console.log(await run());
} catch (e) {
  if (e.code?.startsWith("E_")) console.error("WorkBuddy desktop unavailable");
  process.exitCode = 1;
} finally {
  await host?.dispose().catch(() => {});
  worker?.kill("SIGKILL");
  server.close();
  server.closeAllConnections();
  broker?.dispose();
  clearInterval(watchdog);
}
