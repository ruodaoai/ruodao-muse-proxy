#!/usr/bin/env node
/**
 * Muse 反代插件 CLI：安装依赖、启停本地 OpenAI 兼容服务、生成接入 Agent 的供应商配置。
 * 业务实体是 muse2api（MIT，vendor 在 ../muse2api），这里只做插件侧生命周期管理。
 */
import fs from "node:fs";
import path from "node:path";
import {
  HOME, MUSE_DIR, SERVER_LOG, config, emit, findPython, installDependencies, installInfo,
  probe, providerPayload, readStdin, readState, startServer, statusPayload, stopServer, tail,
} from "./core.mjs";
import { run } from "./core.mjs";

const command = String(process.argv[2] || "status").trim();

function chromeCandidates() {
  const local = process.env.LOCALAPPDATA || "";
  const pf = process.env.PROGRAMFILES || "C:\\Program Files";
  const pf86 = process.env["PROGRAMFILES(X86)"] || "C:\\Program Files (x86)";
  return [
    config().chromium,
    path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
    path.join(local, "Chromium", "Application", "chrome.exe"),
    path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
    path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
    path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
    path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  ].filter(Boolean);
}

function detectChrome() {
  return chromeCandidates().find((candidate) => {
    try { return fs.statSync(candidate).isFile(); } catch { return false; }
  }) || "";
}

async function doctor() {
  const payload = await statusPayload();
  let portConflict = false;
  if (!payload.server.running) {
    const cfg = config();
    // healthz 不是 muse2api 但端口可连，说明端口被别的程序占用。
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 1200);
      const response = await fetch(`http://${cfg.host === "0.0.0.0" ? "127.0.0.1" : cfg.host}:${cfg.port}/healthz`, { signal: controller.signal }).catch(() => null);
      clearTimeout(timer);
      portConflict = Boolean(response) && !payload.server.running;
    } catch { portConflict = false; }
  }
  const checks = [
    { id: "python", ok: Boolean(payload.python), label: payload.python ? `Python ${payload.python.version}` : "未找到 Python 3" },
    { id: "installed", ok: payload.installed.ready, label: payload.installed.ready ? `依赖已安装（${payload.installed.mode}）` : (payload.installed.installing ? "依赖安装中" : "依赖未安装") },
    { id: "chrome", ok: Boolean(detectChrome()), label: detectChrome() ? "已找到 Chrome / Edge" : "未找到 Chrome / Edge（生成图片/视频需要）" },
    { id: "server", ok: payload.server.running, label: payload.server.running ? `服务运行中 :${payload.server.port}` : "服务未启动" },
    { id: "apikey", ok: Boolean(payload.server.apiKey), label: payload.server.apiKey ? "API Key 已生成" : "API Key 尚未生成（首次启动自动生成）" },
    { id: "port", ok: !portConflict, label: portConflict ? `端口 ${config().port} 被其他程序占用` : `端口 ${config().port} 可用` },
  ];
  return { state: "succeeded", checks, ...payload };
}

async function main() {
  if (command === "status") {
    return { state: "succeeded", ...(await statusPayload()) };
  }
  if (command === "doctor") {
    return await doctor();
  }
  if (command === "install") {
    try {
      const installed = await installDependencies((message, percent) => {
        process.stderr.write(`[install ${percent}%] ${message}\n`);
      });
      return { state: "succeeded", installed, message: "依赖安装完成，可以启动服务" };
    } catch (error) {
      return { state: "failed", error: String(error?.message || error), install: installInfo(), log: tail(SERVER_LOG, 20) };
    }
  }
  if (command === "start") {
    const result = await startServer();
    if (!result.ok) return { state: "failed", error: result.error, log: result.log || "" };
    const status = await statusPayload();
    return { state: "succeeded", ...status };
  }
  if (command === "stop") {
    const result = await stopServer();
    return { state: result.ok ? "succeeded" : "failed", ...result, message: result.ok ? "服务已停止" : result.error };
  }
  if (command === "restart") {
    await stopServer();
    const result = await startServer();
    if (!result.ok) return { state: "failed", error: result.error, log: result.log || "" };
    return { state: "succeeded", ...(await statusPayload()) };
  }
  if (command === "models" || command === "register") {
    const payload = await statusPayload();
    if (!payload.server.running) {
      const started = await startServer();
      if (!started.ok) return { state: "failed", error: started.error, log: started.log || "" };
    }
    const fresh = await statusPayload();
    const provider = providerPayload({ port: fresh.server.port, apiKey: fresh.server.apiKey });
    return { state: "succeeded", provider, ...fresh };
  }
  if (command === "log") {
    return { state: "succeeded", serverLog: tail(SERVER_LOG, 60, 40000), installLog: tail(path.join(HOME, "install.log"), 30, 20000) };
  }
  if (command === "uninstall") {
    const input = await readStdin();
    await stopServer();
    if (input.purge === true) {
      fs.rmSync(HOME, { recursive: true, force: true });
      return { state: "succeeded", message: "已删除运行数据（含账号、任务、密钥与依赖）" };
    }
    return { state: "succeeded", message: "服务已停止；运行数据保留，可随时重新启动" };
  }
  if (command === "chmod-check") {
    return { state: "succeeded", home: HOME, museDir: MUSE_DIR, state: readState() };
  }
  return { state: "failed", error: `未知命令：${command}` };
}

try {
  const result = await main();
  emit(result);
  if (result.state === "failed") process.exitCode = 1;
} catch (error) {
  emit({ state: "failed", error: String(error?.stack || error?.message || error) });
  process.exitCode = 1;
}
