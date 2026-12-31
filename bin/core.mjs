import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import net from "node:net";
import { fileURLToPath } from "node:url";

export const BIN_DIR = path.dirname(fileURLToPath(import.meta.url));
export const PLUGIN_ROOT = path.dirname(BIN_DIR);
export const MUSE_DIR = path.join(PLUGIN_ROOT, "muse2api");
export const REQUIREMENTS = path.join(MUSE_DIR, "requirements.txt");

const env = (key, fallback = "") => String(process.env[key] ?? fallback).trim();
export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** 插件数据目录：与宿主 plugin-services 一致，命令进程和服务进程都能落到同一处。 */
function resolveHome() {
  const explicit = env("RUODAO_MUSE_HOME");
  if (explicit) return explicit;
  const userData = env("RUODAO_USER_DATA_DIR") ||
    path.join(process.env.APPDATA || path.join(os.homedir(), ".config"), "Ruodao Agent");
  return path.join(userData, "muse-proxy");
}
export const HOME = resolveHome();
export const VENV_DIR = path.join(HOME, "venv");
export const VENV_PY = path.join(VENV_DIR, process.platform === "win32" ? "Scripts" : "bin",
  process.platform === "win32" ? "python.exe" : "python");
export const SITE_DIR = path.join(HOME, "site-packages");
export const STATE_FILE = path.join(HOME, "runtime.json");
export const INSTALL_LOG = path.join(HOME, "install.log");
export const SERVER_LOG = path.join(HOME, "server.log");
export const ENV_FILE = path.join(HOME, ".env");

export function ensureHome() {
  fs.mkdirSync(HOME, { recursive: true });
}

export function readJson(file, fallback = null) {
  try { return JSON.parse(fs.readFileSync(file, "utf8")); } catch { return fallback; }
}

export function writeJson(file, data) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const temp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(temp, JSON.stringify(data, null, 2), "utf8");
  fs.renameSync(temp, file);
}

export function tail(file, maxLines = 40, maxChars = 20000) {
  try {
    const text = fs.readFileSync(file, "utf8");
    return text.split(/\r?\n/).filter(Boolean).slice(-maxLines).join("\n").slice(-maxChars);
  } catch {
    return "";
  }
}

export function appendLog(line) {
  try {
    fs.appendFileSync(INSTALL_LOG, `${new Date().toISOString()} ${line}\n`, "utf8");
  } catch { /* 日志失败不影响主流程 */ }
}

export function run(cmd, args, { timeout = 60000, cwd, env: extraEnv, onLine } = {}) {
  return new Promise((resolve) => {
    let stdout = "";
    let stderr = "";
    let settled = false;
    const child = spawn(cmd, args, {
      cwd,
      env: { ...process.env, ...(extraEnv || {}) },
      windowsHide: true,
      stdio: ["ignore", "pipe", "pipe"],
    });
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      try { child.kill(); } catch { /* 已退出 */ }
      resolve({ ok: false, code: null, stdout, stderr: `${stderr}\n命令超时（${timeout}ms）`.trim() });
    }, timeout);
    const collect = (chunk, into) => {
      const text = chunk.toString("utf8");
      if (into === "out") stdout += text; else stderr += text;
      if (onLine) for (const line of text.split(/\r?\n/)) if (line.trim()) onLine(line.trim(), into);
    };
    child.stdout.on("data", (chunk) => collect(chunk, "out"));
    child.stderr.on("data", (chunk) => collect(chunk, "err"));
    child.on("error", (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({ ok: false, code: null, stdout, stderr: String(error?.message || error) });
    });
    child.on("close", (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({ ok: code === 0, code, stdout: stdout.trim(), stderr: stderr.trim() });
    });
  });
}

function pythonWorks(cmd, prefix) {
  const result = spawnSync(cmd, [...prefix, "-c", "import sys; print(sys.version.split()[0])"], { encoding: "utf8", windowsHide: true, timeout: 8000 });
  const version = String(result.stdout || "").trim();
  return result.status === 0 && /^\d+\.\d+/.test(version) ? version : "";
}

/** 依次尝试宿主随包 Python（PATH 已由 toolchainEnv 注入）、系统 python/python3/py。 */
export function findPython() {
  const configured = env("RUODAO_MUSE_PYTHON");
  const candidates = configured
    ? [{ cmd: configured, prefix: [] }]
    : [{ cmd: "python", prefix: [] }, { cmd: "python3", prefix: [] }, { cmd: "py", prefix: ["-3"] }];
  for (const candidate of candidates) {
    const version = pythonWorks(candidate.cmd, candidate.prefix);
    if (version) return { ...candidate, version };
  }
  return null;
}

export function readState() {
  return readJson(STATE_FILE, {}) || {};
}

export function writeState(patch) {
  const next = { ...readState(), ...patch, updatedAt: new Date().toISOString() };
  writeJson(STATE_FILE, next);
  return next;
}

/** 安装状态：venv 优先，Windows 随包 embeddable Python 没有 venv 时退到 pip --target。 */
export function installInfo() {
  const state = readState();
  const python = String(state.python || "");
  const mode = String(state.mode || "");
  // The data directory can move with the desktop. A portable install belongs
  // to this service home even if runtime.json still points at an older copy.
  const sitePackages = mode === "portable" &&
    ["uvicorn", "fastapi", "websocket", "pydantic", "requests", "multipart"]
      .every(module => fs.existsSync(path.join(SITE_DIR, module, "__init__.py")))
    ? SITE_DIR : String(state.sitePackages || "");
  const ready = Boolean(state.installed && python && fs.existsSync(python));
  return {
    ready,
    python,
    pythonPrefix: Array.isArray(state.pythonPrefix) ? state.pythonPrefix : [],
    mode,
    sitePackages,
    version: String(state.museVersion || ""),
    pythonVersion: String(state.pythonVersion || ""),
    installedAt: state.installedAt || null,
    mirror: String(state.mirror || ""),
    error: String(state.installError || ""),
    installing: state.installing === true &&
      Date.now() - (Date.parse(state.installStartedAt || "") || Date.now()) < 30 * 60 * 1000,
    step: String(state.installStep || ""),
    percent: Number(state.installPercent) || 0,
  };
}

export function serviceEnv(extra = {}) {
  const state = installInfo();
  const merged = { ...process.env, ...extra };
  if (state.mode === "portable" && state.sitePackages) {
    merged.PYTHONPATH = [state.sitePackages, merged.PYTHONPATH].filter(Boolean).join(path.delimiter);
  }
  return merged;
}

export function readEnvFile() {
  const result = {};
  try {
    for (const line of fs.readFileSync(ENV_FILE, "utf8").split(/\r?\n/)) {
      const text = line.trim();
      if (!text || text.startsWith("#") || !text.includes("=")) continue;
      const index = text.indexOf("=");
      result[text.slice(0, index).trim()] = text.slice(index + 1).trim();
    }
  } catch { /* 未生成 */ }
  return result;
}

export function config() {
  // 用户显式填端口就固定；否则沿用上次实际端口（首次 18610）。品牌端口被别的程序占用时，
  // startServer 会自动漂移到下一个空闲端口并记住，避免开箱就卡在 10048。
  const state = readState();
  const configured = Number(env("RUODAO_MUSE_PORT"));
  const saved = Number(state.port);
  // 运行中的端口是唯一事实：显式端口被占用时 startServer 会顺延并写回 runtime.json，
  // 之后所有命令/服务都必须认这个实际端口，否则状态会显示「未启动」。
  const port = (state.running && saved) || configured || saved || 18610;
  const host = env("RUODAO_MUSE_HOST", "127.0.0.1") || "127.0.0.1";
  const apiKey = env("RUODAO_MUSE_API_KEY") || readEnvFile().MUSE2API_KEY || "";
  return {
    port,
    host,
    apiKey,
    chromium: env("RUODAO_MUSE_CHROMIUM"),
    mirror: env("RUODAO_MUSE_PIP_MIRROR"),
    concurrency: env("RUODAO_MUSE_CONCURRENCY", "2") || "2",
  };
}

export function localHost(host) {
  return host === "0.0.0.0" || host === "::" ? "127.0.0.1" : host;
}

export async function fetchJson(url, { timeout = 2500, apiKey = "" } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(url, {
      signal: controller.signal,
      headers: apiKey ? { authorization: `Bearer ${apiKey}` } : {},
    });
    const body = await response.json().catch(() => null);
    return { ok: response.ok, status: response.status, body };
  } catch {
    return { ok: false, status: 0, body: null };
  } finally {
    clearTimeout(timer);
  }
}

/** 用 /healthz + /readyz 的组合认领端口：避免把别人的 18610 当成 muse2api。 */
export async function probe(port, host = "127.0.0.1") {
  if (!port) return null;
  const target = localHost(host);
  const health = await fetchJson(`http://${target}:${port}/healthz`, { timeout: 1500 });
  if (!health.ok || health.body?.status !== "ok") return null;
  const ready = await fetchJson(`http://${target}:${port}/readyz`, { timeout: 1500 });
  if (!ready.ok || !ready.body || !("accounts" in ready.body)) return null;
  return { health: health.body, ready: ready.body };
}

export function portAvailable(port) {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.unref();
    server.once("error", () => resolve(false));
    server.listen({ port, host: "127.0.0.1" }, () => server.close(() => resolve(true)));
  });
}

export async function findFreePort(start) {
  for (let port = start; port < start + 80; port += 1) {
    if (!(await portAvailable(port))) continue;
    if (await probe(port)) continue; // 端口上已有 muse2api，也不抢
    return port;
  }
  return 0;
}

export function pidAlive(pid) {
  const value = Number(pid);
  if (!Number.isFinite(value) || value <= 0) return false;
  try {
    process.kill(value, 0);
    return true;
  } catch {
    return false;
  }
}

/** 私有依赖目录：embeddable Python 的 ._pth 会忽略 PYTHONPATH，必须显式注入 sys.path。 */
function pythonCodeArgs({ pythonPrefix }, sitePackages, code) {
  const script = sitePackages
    ? `import sys; sys.path.insert(0, ${JSON.stringify(sitePackages)}); ${code}`
    : code;
  return [...pythonPrefix, "-c", script];
}

async function waitHealthy(port, host, timeoutMs) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const result = await probe(port, host);
    if (result) return result;
    await sleep(500);
  }
  return null;
}

function spawnServer({ python, pythonPrefix, mode, sitePackages }, { port, host, apiKey, chromium, concurrency }) {
  const out = fs.openSync(SERVER_LOG, "a");
  const serverEnv = serviceEnv({
    PYTHONUNBUFFERED: "1",
    PYTHONDONTWRITEBYTECODE: "1",
    PYTHONIOENCODING: "utf-8",
    MUSE2API_HOME: HOME,
    MUSE2API_HOST: host,
    MUSE2API_PORT: String(port),
    MUSE2API_CONCURRENCY: concurrency,
  });
  if (apiKey) serverEnv.MUSE2API_KEY = apiKey;
  if (chromium) serverEnv.MUSE2API_CHROMIUM = chromium;
  fs.writeSync(out, `\n[${new Date().toISOString()}] start ${host}:${port} python=${python} ${pythonPrefix.join(" ")}\n`);
  const args = mode === "portable" && sitePackages
    ? pythonCodeArgs({ pythonPrefix }, sitePackages,
      `import os; sys.path.insert(0, os.getcwd()); import uvicorn; uvicorn.run("app:app", host=${JSON.stringify(host)}, port=${Number(port)}, log_level="info")`)
    : [...pythonPrefix, "-m", "uvicorn", "app:app", "--host", host, "--port", String(port), "--log-level", "info"];
  const child = spawn(python, args, {
    cwd: MUSE_DIR,
    env: serverEnv,
    windowsHide: true,
    // detached：CLI / 常驻服务退出后 Python 仍在跑（Windows 上非 detached 子进程会随父进程结束）。
    detached: true,
    stdio: ["ignore", out, out],
  });
  // 父进程（CLI / 常驻服务）只负责拉起，不陪着 Python 一起被回收；Windows 上需要 unref。
  if (typeof child.unref === "function") child.unref();
  child.on("exit", (code, signal) => {
    try { fs.writeSync(out, `[${new Date().toISOString()}] exit code=${code} signal=${signal}\n`); } catch { /* 日志已关 */ }
    const state = readState();
    if (Number(state.pid) === child.pid) writeState({ pid: null, running: false, lastExitAt: new Date().toISOString() });
  });
  fs.closeSync(out);
  return child;
}

export function managedInstance(health, cfg) {
  if (!health) return false;
  const state = readState();
  if (Number(state.port) !== Number(cfg.port)) return false;
  if (pidAlive(state.pid)) return true;
  // venv 的 python.exe 是 launcher，真正跑 uvicorn 的是子进程；pid 可能已消失但服务仍在。
  // 端口是我们上次记住的，且这次启动过同一端口，就认作自身上次实例，而不是外部占用。
  return Boolean(state.startedAt);
}

export async function startServer() {
  ensureHome();
  const installed = installInfo();
  const cfg = config();
  const health = await probe(cfg.port, cfg.host);
  if (health && managedInstance(health, cfg)) {
    writeState({ port: cfg.port, host: cfg.host, running: true });
    return { ok: true, already: true, port: cfg.port, host: cfg.host };
  }
  if (!installed.ready) {
    return { ok: false, error: "尚未安装运行依赖：请先点「安装依赖」", status: "not-installed" };
  }
  // 端口上有别的 Muse 反代（用户的另一个 muse2api）或普通程序：不抢占，顺延到空闲端口并记住。
  if (health || !(await portAvailable(cfg.port))) {
    const free = await findFreePort(cfg.port + 1);
    if (!free) return { ok: false, error: `端口 ${cfg.port} 被占用，且 ${cfg.port + 1}-${cfg.port + 80} 内没有空闲端口` };
    cfg.port = free;
  }
  const child = spawnServer(installed, { ...cfg });
  writeState({ pid: child.pid ?? null, port: cfg.port, host: cfg.host, running: true, startedAt: new Date().toISOString() });
  const ready = await waitHealthy(cfg.port, cfg.host, 45000);
  if (!ready) {
    const alive = child.exitCode === null && child.pid && pidAlive(child.pid);
    writeState({ running: false, pid: alive ? child.pid : null, lastError: tail(SERVER_LOG, 12) });
    return {
      ok: false,
      error: alive ? "服务已启动但 45 秒内未通过健康检查，请查看日志（可能是端口被占用或 Chrome 未安装）" : "服务进程启动后立即退出，请查看日志",
      log: tail(SERVER_LOG, 24),
    };
  }
  writeState({ running: true, pid: child.pid ?? null, lastError: "" });
  return { ok: true, port: cfg.port, host: cfg.host, pid: child.pid ?? null };
}

export async function stopServer() {
  const state = readState();
  let pid = Number(state.pid) || 0;
  if (!pidAlive(pid)) pid = 0;
  if (!pid) {
    const cfg = config();
    const alive = await probe(cfg.port, cfg.host);
    if (alive) {
      writeState({ running: true, pid: null });
      return { ok: false, error: "服务在运行，但 pid 文件丢失（可能是上次异常退出）；请在任务管理器结束该 Python 进程或重启系统" };
    }
    writeState({ running: false, pid: null });
    return { ok: true, already: true };
  }
  // 优先用 taskkill 结束整个进程树：venv 的 python.exe 是 launcher，真正跑 uvicorn 的是它的子进程。
  if (process.platform === "win32") {
    await run("taskkill", ["/PID", String(pid), "/T", "/F"], { timeout: 15000 });
  } else {
    try { process.kill(pid, "SIGTERM"); } catch { /* 已退出 */ }
  }
  for (let i = 0; i < 20; i += 1) {
    if (!pidAlive(pid) && !(await probe(config().port, config().host))) break;
    await sleep(300);
  }
  writeState({ running: false, pid: null, stoppedAt: new Date().toISOString() });
  return { ok: true, pid };
}

export async function installDependencies(onProgress = () => {}) {
  ensureHome();
  const python = findPython();
  if (!python) {
    throw new Error("未找到可用的 Python 3。请先在若道「开发工具」安装 Python，或安装 python.org 完整版并勾选 Add Python to PATH");
  }
  const progress = (message, percent) => {
    onProgress(message, percent);
    appendLog(message);
    writeState({ installing: true, installStartedAt: new Date().toISOString(), installStep: message, installPercent: percent });
  };
  progress(`使用 Python ${python.version}`, 5);

  // 先试 venv；embeddable Python 没有 venv，退到私有依赖目录。
  let pythonTarget = { python: VENV_PY, pythonPrefix: [] };
  let mode = "venv";
  let sitePackages = "";
  try {
    fs.rmSync(VENV_DIR, { recursive: true, force: true });
    const venv = await run(python.cmd, [...python.prefix, "-m", "venv", VENV_DIR], { timeout: 180000, onLine: appendLog });
    if (!venv.ok || !fs.existsSync(VENV_PY)) throw new Error(venv.stderr || "venv 未生成 python");
    progress("已创建独立虚拟环境", 15);
  } catch (error) {
    mode = "portable";
    progress(`venv 不可用（${String(error?.message || error).slice(0, 200)}），改用私有依赖目录`, 15);
    pythonTarget = { python: python.cmd, pythonPrefix: python.prefix };
    sitePackages = SITE_DIR;
    fs.mkdirSync(SITE_DIR, { recursive: true });
  }

  const baseArgs = ["-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--upgrade"];
  if (mode === "portable") baseArgs.push("--target", SITE_DIR);
  baseArgs.push("-r", REQUIREMENTS);
  const mirrors = [];
  const custom = config().mirror;
  if (custom && !/^(none|official|off)$/i.test(custom)) mirrors.push(custom);
  for (const mirror of ["https://pypi.tuna.tsinghua.edu.cn/simple", "https://mirrors.aliyun.com/pypi/simple", "https://pypi.org/simple"]) {
    if (!mirrors.includes(mirror)) mirrors.push(mirror);
  }
  if (/^(none|official|off)$/i.test(custom)) mirrors.splice(0, mirrors.length, "https://pypi.org/simple");

  let lastError = "";
  for (const mirror of mirrors) {
    progress(`正在从 ${mirror.replace(/^https?:\/\//, "").split("/")[0]} 安装 FastAPI / uvicorn 等依赖…`, 30);
    const result = await run(pythonTarget.python, [...pythonTarget.pythonPrefix, ...baseArgs, "-i", mirror], {
      timeout: 20 * 60 * 1000,
      onLine: appendLog,
    });
    if (result.ok) {
      const check = await run(pythonTarget.python, pythonCodeArgs(pythonTarget, sitePackages,
        "import fastapi, uvicorn, requests, websocket, pydantic, multipart; print('ok')"), {
        timeout: 60000,
      });
      if (check.ok && check.stdout.includes("ok")) {
        progress("依赖安装完成", 100);
        const exe = await run(pythonTarget.python, [...pythonTarget.pythonPrefix, "-c", "import sys; print(sys.executable)"], { timeout: 15000 });
        const actualPython = exe.ok && exe.stdout.trim() ? exe.stdout.trim() : pythonTarget.python;
        writeState({
          installed: true,
          installing: false,
          python: actualPython,
          pythonPrefix: pythonTarget.pythonPrefix,
          pythonVersion: python.version,
          mode,
          sitePackages,
          mirror,
          museVersion: String(readJson(path.join(MUSE_DIR, "version.json"), {})?.version || ""),
          installedAt: new Date().toISOString(),
          installError: "",
        });
        return installInfo();
      }
      lastError = check.stderr || check.stdout || "依赖导入校验失败";
    } else {
      lastError = result.stderr || result.stdout || `pip 退出码 ${result.code}`;
    }
    appendLog(`镜像失败 ${mirror}: ${lastError.slice(-400)}`);
  }
  writeState({ installing: false, installError: lastError.slice(-2000) });
  throw new Error(`依赖安装失败：${lastError.slice(-1200)}`);
}

export function providerPayload({ port, apiKey }) {
  return {
    provider: "muse",
    name: "Muse 反代",
    model: "muse-spark",
    baseUrl: `http://127.0.0.1:${port}/v1`,
    contextWindow: 128000,
    wireApi: "responses",
    apiKey: apiKey || "",
    models: [
      { id: "muse-spark", contextWindow: 128000, inputTypes: ["text"], outputTypes: ["text"], enabled: true },
      { id: "muse-image", contextWindow: 8000, inputTypes: ["text", "image"], outputTypes: ["image"], enabled: true },
      { id: "muse-video", contextWindow: 8000, inputTypes: ["text", "image"], outputTypes: ["video"], enabled: true },
    ],
    enabled: true,
    activate: false,
  };
}

export async function statusPayload() {
  ensureHome();
  const cfg = config();
  const installed = installInfo();
  const health = await probe(cfg.port, cfg.host);
  const apiKey = cfg.apiKey || readEnvFile().MUSE2API_KEY || "";
  const target = localHost(cfg.host);
  let models = [];
  let accounts = 0;
  if (health) {
    accounts = Number(health.ready?.accounts || 0);
    const list = await fetchJson(`http://${target}:${cfg.port}/v1/models`, { apiKey, timeout: 4000 });
    if (list.ok && Array.isArray(list.body?.data)) models = list.body.data.map((entry) => String(entry?.id || "")).filter(Boolean);
  }
  const state = readState();
  const managed = managedInstance(health, cfg);
  return {
    status: installed.installing ? "installing" : health ? (managed ? "running" : "external") : installed.ready ? "stopped" : "not-installed",
    installed,
    server: {
      running: Boolean(health),
      managed,
      external: Boolean(health) && !managed,
      pid: managed ? Number(state.pid) || null : null,
      host: cfg.host,
      port: cfg.port,
      baseUrl: `http://${target}:${cfg.port}`,
      adminUrl: `http://${target}:${cfg.port}/admin`,
      apiKey,
      accounts,
      browserRunning: Boolean(health?.ready?.browser_running),
      models,
    },
    python: findPython(),
    log: tail(SERVER_LOG, 24),
    installLog: tail(INSTALL_LOG, 12),
  };
}

export function emit(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

export function readStdin() {
  if (process.stdin.isTTY) return Promise.resolve({});
  return new Promise((resolve) => {
    let data = "";
    process.stdin.setEncoding("utf8");
    process.stdin.on("data", (chunk) => { data += chunk; });
    process.stdin.on("end", () => {
      try { resolve(data.trim() ? JSON.parse(data) : {}); } catch { resolve({ prompt: data.trim() }); }
    });
    process.stdin.on("error", () => resolve({}));
  });
}
