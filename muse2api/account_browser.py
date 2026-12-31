"""每个 Muse 账号的持久隔离浏览器环境。

所有账号按编号分配 Chrome 目录。Muse 新会话和历史通过原生连接读取，
旧 /thread/ 记录继续绑定独立浏览器页面。
"""
from __future__ import annotations

import base64
import json
import muse_session
import os
import re
import subprocess
import threading
import time
from urllib.parse import urlencode, urlsplit

from cdp import CDP, http_json
from engine import MuseGenerationError, MuseProxyError
from login_manager import (_KEY_CODES, _coord, _free_port, _kill_tree, _loads,
                           VIEW_HEIGHT, VIEW_WIDTH)
from proxy import HTTPProxyRelay, public_proxy
from store import (EPHEMERAL_AUTH_COOKIES, clean_auth_cookies,
                   provider_of, site_url_of)

SITE = "https://muse.ai/"
# 各服务商登录/跳转可能经过的额外域名（子域自动放行）。
PROVIDER_EXTRA_HOSTS = {
    "muse": ("muse.ai",),
    "chatgpt": ("chatgpt.com", "openai.com"),
    "claude": ("claude.ai", "anthropic.com"),
    "gemini": ("gemini.google.com", "google.com"),
    "deepseek": ("deepseek.com",),
    "kimi": ("kimi.com", "moonshot.cn"),
    "grok": ("grok.com", "x.ai"),
}
MAX_OPEN = 3
_THREAD_PATH = re.compile(r"/thread/[a-fA-F0-9-]{16,64}")


def _field(entry: dict, key: str) -> str:
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    for obj in (entry, payload):
        val = obj.get(key) if isinstance(obj, dict) else None
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _value_text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [_value_text(v) for v in value]
        return "\n".join(p for p in parts if p)
    if isinstance(value, dict):
        for key in ("display_text", "content", "text", "markdown",
                    "fallback_text", "fallbackText", "message", "value"):
            if key in value:
                text = _value_text(value.get(key))
                if text:
                    return text
    return ""


def _entry_role(entry: dict) -> str:
    event = (_field(entry, "event") or _field(entry, "event_name")).lower()
    role = (_field(entry, "role") or event or _field(entry, "type")).lower()
    if not role:
        return ""
    if event == "message.user" or role.endswith(".user") or role == "user":
        return "user"
    if role.endswith(".assistant") or role in ("assistant", "model", "agent"):
        return "assistant"
    return ""


def _entry_text(entry: dict) -> str:
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    for obj in (entry, payload):
        for key in ("display_text", "content", "text"):
            text = _value_text(obj.get(key))
            if text:
                return text
    return ""


def parse_history_payload(raw) -> dict:
    """把 muse.ai /chat/history 响应转成 {messages, session_id, title}。

    结构参考 multi-agent-account-manager：根节点可能是 data/result，
    消息数组在 chat_events / messages / items 中，按 seq 排序，role 取
    role / event / type，文本优先 display_text。
    """
    value = _loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, (dict, list)):
        raise MuseGenerationError("官网历史返回的不是 JSON")
    container = value
    if isinstance(value, dict) and value.get("ok") is False:
        detail = value.get("error") or value.get("message") or "ok=false"
        raise MuseGenerationError(f"官网历史接口返回错误：{detail}")
    if isinstance(value, dict):
        for key in ("result", "data"):
            node = value.get(key)
            if isinstance(node, (dict, list)):
                container = node
                break
    if isinstance(container, dict) and container.get("ok") is False:
        detail = container.get("error") or container.get("message") or "ok=false"
        raise MuseGenerationError(f"官网历史接口返回错误：{detail}")

    entries = None
    if isinstance(container, list):
        entries = container
    elif isinstance(container, dict):
        for key in ("chat_events", "messages", "items", "events"):
            if isinstance(container.get(key), list):
                entries = container[key]
                break
        if entries is None and isinstance(container.get("data"), list):
            entries = container["data"]
    entries = [e for e in (entries or []) if isinstance(e, dict)]

    seqs = [e.get("seq") for e in entries if isinstance(e.get("seq"), (int, float))]
    if len(seqs) == len(entries) and len(seqs) >= 2:
        entries.sort(key=lambda e: e["seq"])
    elif len(seqs) >= 2 and seqs[0] > seqs[-1]:
        entries.sort(key=lambda e: e.get("seq") if isinstance(e.get("seq"), (int, float)) else 1 << 62)

    messages: list[dict] = []
    for entry in entries:
        event = (_field(entry, "event") or _field(entry, "event_name")).lower()
        if "subagent" in event:
            continue
        role = _entry_role(entry)
        if role not in ("user", "assistant"):
            continue
        text = _entry_text(entry)
        if not text:
            continue
        if messages and messages[-1]["role"] == role:
            if text not in messages[-1]["content"]:
                messages[-1]["content"] += "\n\n" + text
        else:
            messages.append({"role": role, "content": text})

    def pick(*keys):
        for obj in (container, value):
            if isinstance(obj, dict):
                for key in keys:
                    v = obj.get(key)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
                    if isinstance(v, dict):
                        for sub in ("id", "title", "name"):
                            if isinstance(v.get(sub), str) and v[sub].strip():
                                return v[sub].strip()
        return ""

    sid = pick("session_id")
    if not sid and isinstance(container, dict) and isinstance(container.get("session"), dict):
        sid = str(container["session"].get("id") or "")
    title = pick("title")
    if not title and isinstance(container, dict) and isinstance(container.get("session"), dict):
        title = str(container["session"].get("title") or "")
    return {"messages": messages, "session_id": sid, "title": title}


class AccountBrowser:
    def __init__(self, manager: "AccountBrowserManager", aid: str):
        self.manager = manager
        self.cfg = manager.cfg
        self.store = manager.store
        self.aid = aid
        self._lock = threading.RLock()
        self._frame_lock = threading.Lock()
        self._proc = None
        self._page = None
        self._port = 0
        self._relay = None
        self._profile = ""
        self._last_used = time.time()
        self._message = ""
        self._last_error = ""
        self._chatting = False
        self._log = None

    # ---------- 生命周期 ----------
    def _account(self) -> dict:
        acc = self.store.get_account(self.aid)
        if not acc:
            raise ValueError("账号不存在")
        return acc

    def _stop_process(self) -> None:
        page, self._page = self._page, None
        if page:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        proc, self._proc = self._proc, None
        _kill_tree(proc)
        if self._log:
            try:
                self._log.close()
            except Exception:  # noqa: BLE001
                pass
            self._log = None
        relay, self._relay = self._relay, None
        if relay:
            try:
                relay.close()
            except Exception:  # noqa: BLE001
                pass
        self._port = 0

    def close(self) -> None:
        with self._lock:
            self._stop_process()
            self._message = "已关闭浏览器（环境目录保留）"

    def profile_dir(self) -> str:
        return self.store.account_profile_dir(self._account())

    def _site(self) -> tuple[str, str, str]:
        acc = self._account() or {}
        provider = provider_of(acc) if acc else 'muse'
        site = site_url_of(acc) if acc else SITE
        return provider, site or SITE, (urlsplit(site or SITE).hostname or "muse.ai").lower()

    def _allowed_hosts(self) -> set[str]:
        provider, _, host = self._site()
        allowed = {host}
        for extra in PROVIDER_EXTRA_HOSTS.get(provider, ()):
            allowed.add(extra.lower())
        return allowed

    def ensure(self, url: str | None = None, refresh: bool = False):
        with self._lock:
            self._last_used = time.time()
            alive = bool(self._proc and self._proc.poll() is None and self._page)
            if alive:
                try:
                    current = self._page.js("location.href") or ""
                except Exception:  # noqa: BLE001
                    current = ""
                if not current:
                    self._stop_process()
                    alive = False
            if not alive:
                self._launch()
            self._ensure_auth_cookies()
            _, site, host = self._site()
            target = site if not url else self._safe_url(url)
            current = ""
            try:
                current = self._page.js("location.href") or ""
            except Exception:  # noqa: BLE001
                pass
            if url:
                if refresh or current != target:
                    self._navigate_unlocked(target)
            elif refresh or not current or not any(
                    (urlsplit(current).hostname or '').lower() == h or
                    (urlsplit(current).hostname or '').lower().endswith('.' + h) for h in self._allowed_hosts()):
                self._navigate_unlocked(site)
            return self._page

    def _ensure_auth_cookies(self) -> None:
        acc = self._account()
        provider, site, host = self._site()
        origin = f"{urlsplit(site).scheme or 'https'}://{host}/"
        stored = dict(acc.get("cookies") or {})
        live = self._profile_cookies()
        if provider == "muse":
            if (live.get("hatch_sess") or {}).get("value"):
                return  # 浏览器里已有登录态，优先保留（它是更新的一方）
        elif any(name in live for name in stored):
            return  # 浏览器环境里已有该账号 Cookie，优先保留浏览器侧的更新
        if not stored:
            return
        exps = acc.get("cookies_exp") or {}
        written = 0
        for name, value in stored.items():
            if not value:
                continue
            params = {"name": name, "value": value, "url": origin, "secure": True}
            exp = exps.get(name)
            if isinstance(exp, (int, float)) and exp > 0:
                params["expires"] = float(exp)
            try:
                self._page.send("Network.setCookie", params, timeout=10)
                written += 1
            except Exception:  # noqa: BLE001
                continue
        if written:
            try:
                self._page.send("Page.navigate", {"url": site})
                self._wait_ready(10.0)
            except Exception:  # noqa: BLE001
                pass
            self._message = f"已写入 {written} 项账号 Cookie，正在打开官网…"

    def _profile_cookies(self) -> dict:
        try:
            reply = self._page.send("Network.getAllCookies", {}, timeout=10)
            items = (reply.get("result") or {}).get("cookies") or []
        except Exception:  # noqa: BLE001
            return {}
        allowed = self._allowed_hosts()
        out = {}
        for c in items:
            name = c.get("name")
            dom = (c.get("domain") or "").lstrip(".").lower()
            if not name or not dom:
                continue
            if any(dom == h or dom.endswith("." + h) for h in allowed):
                out[name] = c
        return out

    def sync_cookies(self) -> dict:
        """把独立浏览器里的最新 Cookie 合并回账号池（不把过期/空值写回）。"""
        if not self._page:
            return {"synced": 0, "running": False}
        live = self._profile_cookies()
        if not live:
            return {"synced": 0, "running": True}
        acc = self._account()
        cur = dict(acc.get("cookies") or {})
        exps = dict(acc.get("cookies_exp") or {})
        core = {"hatch_sess", "hatch_vml", "__Host-hatch_one_tap",
                "hatch_native_auth_device", "hatch_gw"}
        new_vals = {}
        changed = 0
        for name, c in live.items():
            if name in EPHEMERAL_AUTH_COOKIES:
                continue
            val = c.get("value")
            if not val:
                continue
            new_vals[name] = val
            if cur.get(name) != val:
                changed += 1
            exp = c.get("expires")
            if isinstance(exp, (int, float)) and exp > 0:
                if not (name in core and name in exps and cur.get(name) == val):
                    exps[name] = int(exp)
        merged_ck, merged_exp = clean_auth_cookies({**cur, **new_vals}, exps)
        if merged_ck != cur or merged_exp != (acc.get("cookies_exp") or {}):
            self.store.update_account(self.aid, cookies=merged_ck, cookies_exp=merged_exp,
                                      synced_at=int(time.time()))
        return {"synced": len(new_vals), "changed": changed, "running": True}

    # ---------- 启动与连接 ----------
    def _launch(self) -> None:
        acc = self._account()
        profile = self.store.account_profile_dir(acc)
        os.makedirs(profile, exist_ok=True)
        proxy = acc.get("proxy") or None
        self._profile = profile
        for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            lp = os.path.join(profile, lock_name)
            if os.path.exists(lp) or os.path.islink(lp):
                try:
                    os.unlink(lp)
                except Exception:  # noqa: BLE001
                    pass
        self._stop_process()
        self._port = _free_port()
        args = [
            self.cfg.chromium,
            "--headless=new", "--disable-gpu", "--disable-dev-shm-usage",
            "--disable-background-networking", "--no-first-run",
            "--no-default-browser-check", "--lang=zh-CN",
            f"--window-size={VIEW_WIDTH},{VIEW_HEIGHT}",
            f"--remote-debugging-port={self._port}",
            f"--user-data-dir={profile}",
        ]
        cwd = self.cfg.home_dir if os.path.isdir(self.cfg.home_dir) else None
        try:
            if proxy and proxy.get("server"):
                self._relay = HTTPProxyRelay(proxy)
                args.append("--proxy-server=" + self._relay.url)
                args.append("--proxy-bypass-list=<-loopback>")
            else:
                self._message = "独立浏览器环境已启动（默认网络）"
        except Exception as exc:  # noqa: BLE001
            self._stop_process()
            raise MuseProxyError(f"账号代理配置无效：{exc}") from exc
        args.append(site_url_of(acc) or SITE)
        try:
            self._log = open(os.path.join(self.cfg.data_dir, "account-browser.log"), "ab", buffering=0)
            self._proc = subprocess.Popen(args, cwd=cwd, stdout=self._log,
                                          stderr=subprocess.STDOUT)
        except Exception as exc:  # noqa: BLE001
            self._stop_process()
            raise MuseGenerationError(f"无法启动账号独立浏览器：{exc}") from exc
        self._connect()
        self._wait_ready()
        if proxy and proxy.get("server"):
            self._message = "独立浏览器环境已启动（独立代理）"

    def _connect(self) -> None:
        deadline = time.time() + 30
        last = None
        while time.time() < deadline:
            if self._proc and self._proc.poll() is not None:
                raise MuseGenerationError("账号浏览器进程提前退出")
            try:
                targets = http_json(f"http://127.0.0.1:{self._port}/json/list", timeout=3)
                pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if pages:
                    self._page = CDP(pages[0]["webSocketDebuggerUrl"], timeout=60)
                    self._page.send("Network.enable")
                    self._page.send("Page.enable")
                    self._page.send("Runtime.enable")
                    try:
                        self._page.send("Emulation.setDeviceMetricsOverride", {
                            "width": VIEW_WIDTH, "height": VIEW_HEIGHT,
                            "deviceScaleFactor": 1, "mobile": False})
                    except Exception:  # noqa: BLE001
                        pass
                    return
            except Exception as exc:  # noqa: BLE001
                last = exc
            time.sleep(0.35)
        self._stop_process()
        raise MuseGenerationError(f"账号浏览器调试接口未就绪：{last}")

    def _wait_ready(self, timeout: float = 12.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                ready = self._page.js(
                    "document.readyState === 'complete' && (!!document.querySelector('textarea')"
                    " || /log in|sign in|登录|use another account/i.test(document.body ? document.body.innerText.slice(0,600) : ''))"
                )
                if ready:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)

    def _safe_url(self, raw: str) -> str:
        raw = (raw or "").strip()
        p = urlsplit(raw)
        host = (p.hostname or "").lower()
        if p.username or p.password:
            raise ValueError("会话地址不能包含账号信息")
        allowed = self._allowed_hosts()
        if p.scheme != "https" or not any(host == h or host.endswith("." + h) for h in allowed):
            raise ValueError("仅支持打开当前账号对应的官网页面")
        return raw

    def _navigate_unlocked(self, url: str) -> None:
        self._page.send("Page.navigate", {"url": url})
        self._wait_ready(10.0)

    def navigate(self, url: str) -> dict:
        with self._lock:
            self.ensure()
            target = self._safe_url(url)
            self._navigate_unlocked(target)
            return self.status(include_text=True)

    # ---------- 视图交互 ----------
    def frame(self) -> bytes | None:
        with self._frame_lock:
            if not self._page:
                return None
            try:
                reply = self._page.send("Page.captureScreenshot",
                                        {"format": "jpeg", "quality": 72,
                                         "captureBeyondViewport": False}, timeout=6)
                data = (reply.get("result") or {}).get("data")
                return base64.b64decode(data) if data else None
            except Exception:  # noqa: BLE001
                return None

    def status(self, include_text: bool = False) -> dict:
        acc = self.store.get_account(self.aid) or {}
        running = bool(self._proc and self._proc.poll() is None and self._page)
        url = title = ""
        text = ""
        if running:
            try:
                url = self._page.js("location.href") or ""
                title = self._page.js("document.title") or ""
                if include_text:
                    text = self._page.js("document.body ? document.body.innerText.slice(-1200) : ''") or ""
            except Exception:  # noqa: BLE001
                pass
        provider, site, _ = self._site()
        return {
            "running": running,
            "account_id": self.aid,
            "provider": provider,
            "site_url": site,
            "label": acc.get("label") or self.aid,
            "state": "chatting" if self._chatting else "ready" if running else "stopped",
            "message": self._message,
            "error": self._last_error,
            "url": url,
            "title": title,
            "text": text,
            "profile_dir": self.store.account_profile_dir(acc) if acc else self._profile,
            "proxy": public_proxy(acc.get("proxy")),
            "viewport": {"width": VIEW_WIDTH, "height": VIEW_HEIGHT},
            "busy": self._chatting,
        }

    def input(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("输入格式不正确")
        with self._lock:
            self.ensure()
            kind = payload.get("type")
            page = self._page
            try:
                if kind == "click":
                    x = _coord(payload.get("x"), VIEW_WIDTH)
                    y = _coord(payload.get("y"), VIEW_HEIGHT)
                    for event in ("mouseMoved", "mousePressed", "mouseReleased"):
                        page.send("Input.dispatchMouseEvent", {
                            "type": event, "x": x, "y": y, "button": "left",
                            "buttons": 1 if event == "mousePressed" else 0, "clickCount": 1})
                elif kind == "wheel":
                    x = _coord(payload.get("x"), VIEW_WIDTH)
                    y = _coord(payload.get("y"), VIEW_HEIGHT)
                    dy = max(-2000, min(2000, float(payload.get("deltaY") or 0)))
                    page.send("Input.dispatchMouseEvent", {
                        "type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": dy})
                elif kind == "text":
                    text = str(payload.get("text") or "")
                    if not text or len(text) > 2000:
                        raise ValueError("每次输入 1 至 2000 个字符")
                    page.send("Input.insertText", {"text": text})
                elif kind == "key":
                    key = str(payload.get("key") or "")
                    if key not in _KEY_CODES:
                        raise ValueError("不支持的按键")
                    name, code, text = _KEY_CODES[key]
                    params = {"key": name, "code": name, "windowsVirtualKeyCode": code,
                              "nativeVirtualKeyCode": code}
                    if text:
                        params["text"] = text
                    page.send("Input.dispatchKeyEvent", {"type": "keyDown", **params})
                    page.send("Input.dispatchKeyEvent", {
                        "type": "keyUp", "key": name, "code": name,
                        "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code})
                elif kind == "reload":
                    page.send("Page.reload")
                    self._wait_ready(8.0)
                elif kind == "navigate":
                    _, site, _ = self._site()
                    self._navigate_unlocked(self._safe_url(payload.get("url") or site))
                elif kind == "back":
                    page.js("history.back()")
                else:
                    raise ValueError("不支持的输入类型")
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)[:300]
                raise ValueError("操作未送达账号浏览器，请刷新后重试") from exc
            return {"ok": True}

    # ---------- 官网历史 ----------
    def _require_muse(self) -> None:
        provider = provider_of(self._account())
        if provider != "muse":
            raise MuseGenerationError("当前仅 Muse 账号支持官网历史与在线对话，请在该账号的浏览器标签页操作")

    def fetch_history(self, session_id: str | None = None, limit: int = 60,
                      path: str | None = None) -> dict:
        self._require_muse()
        if path and path.startswith(muse_session.PREFIX):
            result, = muse_session.events(self._account(), 'history', path=path)
            parsed = parse_history_payload(result['history'])
            if parsed.get('session_id') and muse_session.session_path(parsed['session_id']) != path:
                raise MuseGenerationError('官网返回了其他会话的历史，本次未写入')
            parsed['path'] = path
            return parsed
        with self._lock:
            if self._chatting:
                raise MuseGenerationError("账号浏览器正在对话，请稍后再刷新官网历史")
            self.ensure()
            if path:
                clean = path.strip()
                if not _THREAD_PATH.fullmatch(clean):
                    raise ValueError("无效的会话地址")
                current = self._page.js("location.pathname") or ""
                if current != clean:
                    self._navigate_unlocked("https://muse.ai" + clean)
            sid = (session_id or "").strip()
            if not sid and path:
                sid = path.strip().split("/")[-1]
            qs = {"limit": str(max(1, min(200, int(limit or 60))))}
            if sid:
                qs["session_id"] = sid
            url = "/chat/history?" + urlencode(qs)
            expr = """(async () => {
              try {
                const r = await fetch(%s, {credentials: 'include', headers: {accept: 'application/json'}});
                const t = await r.text();
                return JSON.stringify({status: r.status, ct: r.headers.get('content-type') || '', body: t});
              } catch (e) {
                return JSON.stringify({error: String((e && e.message) || e)});
              }
            })()""" % json.dumps(url)
            try:
                raw = self._page.js(expr, await_promise=True, timeout=25)
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"读取官网历史失败：{exc}"[:300]
                raise MuseGenerationError(self._last_error) from exc
            data = _loads(raw)
            if not isinstance(data, dict):
                raise MuseGenerationError("读取官网历史失败：页面没有返回结果")
            if data.get("error"):
                self._last_error = f"读取官网历史失败：{data['error']}"[:300]
                raise MuseGenerationError(self._last_error)
            status = int(data.get("status") or 0)
            body = data.get("body") or ""
            if status in (401, 403):
                msg = ("登录已失效，请重新登录 Muse" if status == 401
                       else "官网返回 403（登录失效或被风控拦截），请检查代理/重新登录")
                self._last_error = msg
                raise MuseGenerationError(msg)
            if status < 200 or status >= 300:
                hint = body[:160] if body.lstrip().startswith("<") else ""
                msg = f"官网历史接口返回 HTTP {status}" + (f"（{hint}）" if hint else "")
                self._last_error = msg
                raise MuseGenerationError(msg)
            parsed = parse_history_payload(body)
            current_path = ""
            try:
                current_path = self._page.js("location.pathname") or ""
            except Exception:  # noqa: BLE001
                pass
            if sid and not parsed.get("session_id"):
                parsed["session_id"] = sid
            if current_path and _THREAD_PATH.fullmatch(current_path):
                parsed["path"] = current_path
            elif sid:
                parsed["path"] = "/thread/" + sid
            else:
                parsed["path"] = current_path
            self._last_error = ""
            return parsed

    def list_threads(self, timeout: float = 15.0) -> list[dict]:
        self._require_muse()
        if muse_session.HELPER.is_file():
            result, = muse_session.events(self._account(), 'list')
            return [{'path': muse_session.session_path(row['id']),
                     'title': str(row.get('title') or '官网会话')[:120]}
                    for row in result['sessions']]
        with self._lock:
            if self._chatting:
                raise MuseGenerationError("账号浏览器正在对话，请稍后再刷新官网历史")
            self.ensure()
            expr = r"""(() => {
              const links = [...document.querySelectorAll('a[href*="/thread/"]')]
                .filter(a => a.origin === 'https://muse.ai' && /^\/thread\/[a-f0-9-]{16,64}$/i.test(a.pathname))
                .map(a => ({path: a.pathname, title: (a.innerText || a.title || '').trim().slice(0, 120)}));
              return JSON.stringify({path: location.pathname, links});
            })()"""
            last, stable = None, 0
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    data = json.loads(self._page.js(expr) or "{}")
                except Exception:  # noqa: BLE001
                    data = {}
                links = data.get("links") or []
                if links and links == last:
                    stable += 1
                    if stable >= 2:
                        self._last_error = ""
                        return links
                else:
                    last, stable = links, 0
                time.sleep(0.45)
            if last:
                self._last_error = ""
                return last
            self._last_error = "未读到官网会话列表，请确认已登录并稍后重试"
            raise MuseGenerationError(self._last_error)

    # ---------- 使用持久页面进行对话 ----------
    def chat_stream(self, prompt: str, timeout: int, stop_event=None,
                    reference_images: list[str] | None = None, studio: dict | None = None):
        """借用 MuseEngine 的页面驱动逻辑，但页面来自本账号持久隔离浏览器。"""
        self._require_muse()
        path = (studio or {}).get('path') or ''
        native = path.startswith(muse_session.PREFIX) or (not path and muse_session.HELPER.is_file())
        with self._lock:
            if self._chatting:
                raise MuseGenerationError("该账号正在处理上一条消息")
            if not native:
                self.ensure()
            self._chatting = True
        if native:
            try:
                for event in muse_session.events(self._account(), 'send', path=path, text=prompt, timeout=timeout, stop_event=stop_event):
                    if 'session' in event:
                        bound = muse_session.session_path(event['session'])
                        if path and path != bound:
                            raise MuseGenerationError('会话编号不匹配')
                        if studio is not None:
                            studio['path'] = bound
                        yield {'status': '已连接 Muse，正在等待回复…'}
                    if 'progress' in event or 'text' in event:
                        yield {'content': event.get('progress', event.get('text') or ''), 'media': event.get('media') or []}
                self._last_error = ''
            finally:
                self._chatting = False
                self._last_used = time.time()
            return
        eng = self.manager.engine
        prev_page = getattr(eng, "page", None)
        prev_ctx = getattr(eng, "current_context_id", None)
        try:
            eng.page = self._page
            eng.current_context_id = None
            if studio and studio.get("path"):
                eng.studio_history(studio["path"])
            else:
                eng.reset_thread(for_chat=True)
            refs = list(reference_images or [])
            upload = eng._attach_images(refs) if refs else None
            try:
                yield from eng._chat_stream_turn(prompt, timeout, stop_event)
                if studio is not None:
                    path = eng.page.js("location.pathname") or ""
                    if _THREAD_PATH.fullmatch(path):
                        studio["path"] = path
                self._last_error = ""
            finally:
                if upload:
                    import shutil
                    shutil.rmtree(upload["dir"], ignore_errors=True)
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)[:400]
            raise
        finally:
            eng.page = prev_page
            eng.current_context_id = prev_ctx
            self._chatting = False
            try:
                self.sync_cookies()
            except Exception:  # noqa: BLE001
                pass
            self._last_used = time.time()


class AccountBrowserManager:
    def __init__(self, cfg, store, engine):
        self.cfg = cfg
        self.store = store
        self.engine = engine
        self._lock = threading.RLock()
        self._browsers: dict[str, AccountBrowser] = {}

    def get(self, aid: str) -> AccountBrowser:
        with self._lock:
            if not self.store.get_account(aid):
                raise ValueError("账号不存在")
            br = self._browsers.get(aid)
            if br is None:
                br = AccountBrowser(self, aid)
                self._browsers[aid] = br
            return br

    def start(self, aid: str, url: str | None = None, refresh: bool = False) -> dict:
        br = self.get(aid)
        br.ensure(url=url, refresh=refresh)
        self._trim(keep=aid)
        return br.status(include_text=True)

    def frame(self, aid: str) -> bytes | None:
        return self.get(aid).frame()

    def input(self, aid: str, payload: dict) -> dict:
        return self.get(aid).input(payload)

    def status(self, aid: str, include_text: bool = False) -> dict:
        with self._lock:
            br = self._browsers.get(aid)
        if br is None:
            acc = self.store.get_account(aid)
            if not acc:
                raise ValueError("账号不存在")
            return {
                "running": False, "account_id": aid, "label": acc.get("label") or aid,
                "state": "stopped", "message": "", "error": "", "url": "", "title": "",
                "text": "", "profile_dir": self.store.account_profile_dir(acc),
                "proxy": public_proxy(acc.get("proxy")),
                "viewport": {"width": VIEW_WIDTH, "height": VIEW_HEIGHT}, "busy": False,
            }
        return br.status(include_text=include_text)

    def sync(self, aid: str) -> dict:
        return self.get(aid).sync_cookies()

    def history(self, aid: str, **kw) -> dict:
        return self.get(aid).fetch_history(**kw)

    def list_threads(self, aid: str, **kw) -> list[dict]:
        return self.get(aid).list_threads(**kw)

    def close(self, aid: str) -> dict:
        with self._lock:
            br = self._browsers.pop(aid, None)
        if br:
            br.close()
            return {"closed": True, "id": aid}
        return {"closed": False, "id": aid}

    def any_busy(self) -> bool:
        with self._lock:
            return any(br._chatting for br in self._browsers.values())

    def close_all(self) -> None:
        with self._lock:
            browsers = list(self._browsers.values())
            self._browsers.clear()
        for br in browsers:
            try:
                br.close()
            except Exception:  # noqa: BLE001
                pass

    def _trim(self, keep: str | None = None) -> None:
        with self._lock:
            if len(self._browsers) <= MAX_OPEN:
                return
            items = sorted(self._browsers.items(), key=lambda kv: kv[1]._last_used)
            for aid, br in items:
                if len(self._browsers) <= MAX_OPEN:
                    break
                if aid == keep or br._chatting:
                    continue
                self._browsers.pop(aid, None)
                br.close()
