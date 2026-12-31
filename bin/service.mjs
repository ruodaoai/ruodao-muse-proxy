#!/usr/bin/env node
/**
 * Muse 反代常驻服务：随若道启动时把 muse2api 拉起来并守着它。
 * 协议见 product/ruodao-desktop/electron/plugin-service.ts：stdin/stdout 一行一个 JSON。
 */
import fs from "node:fs";
import path from "node:path";
import {
  HOME, SERVER_LOG, config, installDependencies, installInfo, probe, providerPayload,
  readState, startServer, statusPayload, stopServer, tail, writeState,
} from "./core.mjs";

const write = (value) => process.stdout.write(`${JSON.stringify(value)}\n`);
const log = (line) => { try { fs.appendFileSync(path.join(HOME, "service.log"), `${new Date().toISOString()} ${line}\n`, "utf8"); } catch { /* 日志失败不阻塞 */ } };

let stopping = false;

async function shutdown(reason, code = 0) {
  if (stopping) return;
  stopping = true;
  try { await stopServer(); } catch (error) { log(`stop on ${reason} failed: ${String(error?.message || error)}`); }
  process.exit(code);
}

async function boot(reason) {
  const installed = installInfo();
  if (!installed.ready) {
    log(`${reason}: dependencies missing, waiting for install`);
    return;
  }
  // 已经健康（上次异常残留或用户自己启动）就沿用，不重复拉起。
  const cfg = config();
  if (await probe(cfg.port, cfg.host)) {
    writeState({ running: true, port: cfg.port, host: cfg.host });
    log(`${reason}: already healthy on ${cfg.port}`);
    return;
  }
  const result = await startServer();
  log(`${reason}: start ${result.ok ? "ok" : "failed"} ${result.ok ? `port=${result.port}` : result.error}`);
}

const methods = {
  status: () => statusPayload(),
  start: () => startServer(),
  stop: () => stopServer(),
  log: () => ({ serverLog: tail(SERVER_LOG, 80, 50000), state: readState() }),
  register: async () => {
    let status = await statusPayload();
    if (!status.server.running) {
      const started = await startServer();
      if (!started.ok) throw new Error(started.error || "服务启动失败");
      status = await statusPayload();
    }
    return { provider: providerPayload({ port: status.server.port, apiKey: status.server.apiKey }), status };
  },
  install: async () => installDependencies((message, percent) => log(`install ${percent}% ${message}`)),
};

let buffer = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  let index = buffer.indexOf("\n");
  while (index >= 0) {
    const line = buffer.slice(0, index).trim();
    buffer = buffer.slice(index + 1);
    if (line) handle(line);
    index = buffer.indexOf("\n");
  }
});
process.stdin.on("end", () => void shutdown("stdin closed"));
process.on("SIGTERM", () => void shutdown("SIGTERM"));
process.on("SIGINT", () => void shutdown("SIGINT", 130));

async function handle(line) {
  let message;
  try { message = JSON.parse(line); } catch { log(`non-json: ${line.slice(0, 200)}`); return; }
  if (message?.type === "init") {
    write({ type: "ready", payload: { home: HOME, version: installInfo().version } });
    void boot("autostart");
    return;
  }
  if (message?.type === "shutdown") {
    await shutdown("shutdown");
    return;
  }
  if (message?.type === "request") {
    const id = String(message.id || "");
    const method = String(message.method || "");
    const handler = methods[method];
    if (!handler) {
      write({ type: "response", id, ok: false, error: `未知方法：${method}` });
      return;
    }
    try {
      const result = await handler(message.params && typeof message.params === "object" ? message.params : {});
      write({ type: "response", id, ok: true, result });
    } catch (error) {
      write({ type: "response", id, ok: false, error: String(error?.message || error) });
    }
  }
}
