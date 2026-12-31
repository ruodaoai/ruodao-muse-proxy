/* Muse 反代工作台：只做宿主调用与状态展示，反代逻辑在 bin/ + muse2api/。 */
(function () {
  "use strict";

  var COMMANDS = {
    status: "com.ruodao.muse-proxy.status",
    install: "com.ruodao.muse-proxy.setup",
    start: "com.ruodao.muse-proxy.start",
    stop: "com.ruodao.muse-proxy.stop",
    restart: "com.ruodao.muse-proxy.restart",
    register: "com.ruodao.muse-proxy.register",
    doctor: "com.ruodao.muse-proxy.doctor",
    log: "com.ruodao.muse-proxy.log",
  };

  var state = { status: null, busy: "", pollTimer: null, installedOnce: false };
  var host = null;

  function $(id) { return document.getElementById(id); }
  function esc(text) { return String(text == null ? "" : text).replace(/[&<>"]/g, function (c) { return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]; }); }

  function notice(message, kind) {
    var el = $("notice");
    if (!message) { el.hidden = true; el.textContent = ""; return; }
    el.hidden = false;
    el.className = "notice" + (kind ? " " + kind : "");
    el.textContent = message;
  }

  function setBusy(action, on) {
    state.busy = on ? action : "";
    ["install", "start", "stop", "restart", "register"].forEach(function (id) {
      var el = $(id);
      if (el) el.disabled = Boolean(state.busy);
    });
    if (!state.busy) syncButtons();
  }

  function syncButtons() {
    var s = state.status;
    var running = Boolean(s && s.server && s.server.running);
    var managed = Boolean(s && s.server && s.server.managed);
    var installed = Boolean(s && s.installed && s.installed.ready);
    var installing = Boolean(s && s.installed && s.installed.installing);
    $("install").disabled = Boolean(state.busy) || installing || !s;
    $("start").disabled = Boolean(state.busy) || running || !installed;
    $("stop").disabled = Boolean(state.busy) || !managed;
    $("restart").disabled = Boolean(state.busy) || !installed;
    $("register").disabled = Boolean(state.busy) || !installed || (running && !managed);
    $("install").textContent = installed ? "重装依赖" : installing ? "安装中…" : "安装依赖";
  }

  function render(s) {
    state.status = s;
    var running = Boolean(s && s.server && s.server.running);
    var managed = Boolean(s && s.server && s.server.managed);
    var external = Boolean(s && s.server && s.server.external);
    var pill = $("status-pill");
    var label = s ? ({ running: "运行中", stopped: "已停止", installing: "安装中", external: "端口被占用", "not-installed": "未安装" }[s.status] || s.status) : "读取中";
    pill.className = "pill " + (s && s.status === "installing" ? "busy" : managed ? "running" : s && (s.status === "not-installed" || s.status === "external") ? "error" : "");
    pill.textContent = label;

    $("server-state").textContent = external ? "外部实例占用 :" + s.server.port : managed ? "运行中 :" + s.server.port : (s && s.installed && s.installed.installing ? "安装中" : "未启动");
    $("base-url").textContent = running ? s.server.baseUrl + "/v1" : "启动后可用";
    $("api-key").textContent = s && s.server && s.server.apiKey ? s.server.apiKey : external ? "外部实例的 Key 未知" : "首次启动自动生成";
    $("accounts").textContent = running ? (s.server.accounts ? s.server.accounts + " 个可用账号" : "当前无可用账号，请到管理台查看状态") : "—";
    $("browser").textContent = running ? (s.server.browserRunning ? "运行中" : "空闲（首次生成时启动）") : "—";
    if (external && !state.busy) {
      state.portNotice = true;
      notice("端口 " + s.server.port + " 上已有一个不是本插件启动的 Muse 反代。请到插件配置把「本地 API 端口」改成其它值（如 18611），再回来启动；或先停掉原服务。", "err");
    } else if (state.portNotice && !state.busy) {
      state.portNotice = false;
      notice("");
    }
    $("python").textContent = s && s.python ? "Python " + s.python.version : "未找到 Python 3";
    $("deps").textContent = s && s.installed
      ? (s.installed.ready ? "已安装（" + (s.installed.mode === "portable" ? "私有依赖目录" : "独立虚拟环境") + "）"
        : s.installed.installing ? "安装中…" : "未安装")
      : "—";

    var progress = $("progress");
    if (s && s.installed && s.installed.installing) {
      progress.hidden = false;
      $("progress-bar").style.width = Math.max(2, Math.min(100, Number(s.installed.percent) || 5)) + "%";
      $("progress-text").textContent = s.installed.step || "正在安装依赖…";
    } else {
      progress.hidden = true;
    }
    syncButtons();
    maybeOpenAdmin(s);
  }

  function parseCommandResult(response) {
    var stdout = String((response && response.stdout) || "");
    var lines = stdout.trim().split(/\r?\n/).reverse();
    for (var i = 0; i < lines.length; i += 1) {
      var line = lines[i].trim();
      if (!line || line[0] !== "{") continue;
      try { return JSON.parse(line); } catch (_) { /* 继续往前找 */ }
    }
    throw new Error("插件命令没有返回可解析的结果" + (stdout ? "：" + stdout.slice(0, 400) : ""));
  }

  async function run(mode, payload, timeoutMs) {
    var result = await host.command.run(COMMANDS[mode], payload || {}, timeoutMs || 60000);
    return parseCommandResult(result);
  }

  async function refreshStatus(silent) {
    if (!host) return;
    if (state.busy) return;
    try {
      var data = await run("status", {}, 30000);
      if (data.state === "failed") throw new Error(data.error || "状态读取失败");
      render(data);
      if (!silent) notice("");
    } catch (error) {
      if (!silent) notice("读取状态失败：" + (error && error.message ? error.message : error), "err");
    }
  }

  async function refreshLog() {
    try {
      var data = await run("log", {}, 30000);
      var text = [data.serverLog, data.installLog].filter(Boolean).join("\n");
      $("log").textContent = text || "暂无日志";
    } catch (error) {
      $("log").textContent = "读取日志失败：" + (error && error.message ? error.message : error);
    }
  }

  async function action(mode, successText) {
    setBusy(mode, true);
    notice("");
    try {
      var data = await run(mode, {}, mode === "install" || mode === "restart" || mode === "register" ? 30 * 60 * 1000 : 150000);
      if (data.state === "failed") throw new Error(data.error || data.message || "操作失败");
      notice(successText || data.message || "完成", "ok");
      await refreshStatus(true);
      await refreshLog();
      return data;
    } catch (error) {
      notice((error && error.message ? error.message : String(error)), "err");
      return null;
    } finally {
      setBusy(mode, false);
    }
  }

  async function installDeps() {
    var data = await action("install", "");
    if (!data) return;
    notice("运行依赖已安装；正在启动服务…", "ok");
    await action("start", "依赖已安装，服务已启动。可以「接入 Agent」了。");
  }

  async function registerProvider() {
    setBusy("register", true);
    notice("");
    $("register-result").hidden = true;
    try {
      var data = await run("register", {}, 150000);
      if (data.state === "failed") throw new Error(data.error || "服务启动失败");
      var provider = data.provider;
      if (!provider) throw new Error("没有拿到供应商配置");
      var saved;
      if (window.codex && typeof window.codex.saveCustomModel === "function") {
        saved = await window.codex.saveCustomModel(provider);
      } else if (window.ruodao && window.ruodao.bridge && typeof window.ruodao.bridge.invoke === "function") {
        saved = await window.ruodao.bridge.invoke("saveCustomModel", [provider]);
      } else {
        throw new Error("当前客户端没有开放 saveCustomModel（需要若道桌面端 0.0.36 以上）");
      }
      void saved;
      var result = $("register-result");
      result.hidden = false;
      result.className = "result";
      result.textContent = "已接入若道 Agent（muse-spark / muse-image / muse-video）。到「模型管理」选择 muse 模型即可；保持本服务运行。";
      notice("Muse 反代已接入模型管理", "ok");
      await refreshStatus(true);
    } catch (error) {
      var box = $("register-result");
      box.hidden = false;
      box.className = "result err";
      box.textContent = String(error && error.message ? error.message : error);
    } finally {
      setBusy("register", false);
    }
  }

  async function copyText(id) {
    var text = $(id).textContent;
    if (!text || text === "—" || text.indexOf("启动后") === 0) return;
    try {
      await host.clipboard.writeText(text);
      notice("已复制", "ok");
    } catch (error) {
      notice("复制失败：" + (error && error.message ? error.message : error), "err");
    }
  }

  function adminUrl(s) {
    var base = s && s.server ? s.server.baseUrl : "";
    var key = s && s.server ? s.server.apiKey : "";
    if (!base) return "";
    return "admin.html?base=" + encodeURIComponent(base) + (key ? "#key=" + encodeURIComponent(key) : "");
  }

  function openAdmin() {
    var s = state.status;
    if (!s || !s.server || !s.server.running) { notice("请先启动服务", "err"); return; }
    location.href = adminUrl(s);
  }

  /** 服务就绪后插件页直接就是管理台；?console=1 时保留控制台。 */
  function maybeOpenAdmin(s) {
    if (state.busy) return;
    if (new URLSearchParams(location.search).has("console")) return;
    if (!(s && s.installed && s.installed.ready && s.server && s.server.running)) return;
    location.replace("studio.html");
  }

  async function loadAutostart() {
    try {
      var startup = await host.storage.get("startup");
      var value = !(startup && startup.autoStart === false);
      $("autostart").checked = value;
    } catch (_) {
      $("autostart").checked = true;
    }
  }

  async function saveAutostart() {
    var enabled = $("autostart").checked;
    try {
      await host.storage.set("startup", { autoStart: enabled });
      notice(enabled ? "已开启：启动若道 Agent 时自动启动 Muse 反代" : "已关闭随若道启动；下次需要在本页手动启动", "ok");
    } catch (error) {
      notice("保存失败：" + (error && error.message ? error.message : error), "err");
    }
  }

  function bind() {
    $("refresh").addEventListener("click", function () { refreshStatus(false); refreshLog(); });
    $("refresh-log").addEventListener("click", refreshLog);
    $("install").addEventListener("click", installDeps);
    $("start").addEventListener("click", function () { action("start", "服务已启动，可以「接入 Agent」了。"); });
    $("stop").addEventListener("click", function () { action("stop", "服务已停止。"); });
    $("restart").addEventListener("click", function () { action("restart", "服务已重启。"); });
    $("register").addEventListener("click", registerProvider);
    $("open-admin").addEventListener("click", openAdmin);
    $("autostart").addEventListener("change", saveAutostart);
    document.querySelectorAll(".copy").forEach(function (button) {
      button.addEventListener("click", function () { copyText(button.getAttribute("data-copy")); });
    });
  }

  function startPolling() {
    if (state.pollTimer) return;
    state.pollTimer = setInterval(function () {
      var s = state.status;
      // 安装中或服务未就绪时勤查；稳定运行后降低频率。
      if (s && s.installed && s.installed.installing) refreshStatus(true);
      else refreshStatus(true);
    }, 5000);
  }

  async function start() {
    host = window.ruodao;
    if (!host) {
      $("boot").textContent = "未检测到若道宿主。请在若道桌面端里打开本插件。";
      return;
    }
    try { if (host.ready && typeof host.ready.then === "function") await host.ready; } catch (_) { /* 旧宿主 */ }
    $("boot").hidden = true;
    $("app").hidden = false;
    bind();
    await loadAutostart();
    await refreshStatus(false);
    await refreshLog();
    startPolling();
  }

  if (window.ruodao && window.ruodao.ready) start();
  else document.addEventListener("ruodao:host-client", start, { once: true });
  // 兜底：宿主已注入但事件已错过
  setTimeout(function () { if (!host && window.ruodao) start(); }, 800);
})();
