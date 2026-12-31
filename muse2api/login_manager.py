"""Muse 登录：在插件内嵌浏览器里打开官网登录页，确认登录态后保存账号。

流程：
1. 用独立 profile 启动有头 Chrome（不影响生成用的 headless 实例）；
2. 打开 muse.ai，由用户在插件内嵌的官方页面里完成登录。
3. 每 0.5 秒读取 Cookie，并通过官网 /api/auth/check 确认登录态后才保存；
4. 自动写入账号池或更新原账号，并关闭登录浏览器。
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid

from urllib.parse import urlsplit
from proxy import HTTPProxyRelay
from cdp import CDP, http_json
from store import provider_of, site_url_of

SITE = "https://muse.ai/"
ESSENTIAL = "hatch_sess"
# 非 Muse 站点没有统一的登录 Cookie 名，按常见站点提示 + 新增 Cookie 判定已登录。
AUTH_COOKIE_HINTS = {
    "chatgpt": ("__Secure-next-auth.session-token", "__Secure-authjs.session-token", "oai-session"),
    "claude": ("sessionKey", "__Secure-next-auth.session-token", "lastActiveOrg"),
    "gemini": ("__Secure-1PSID", "__Secure-3PSID", "__Secure-1PSIDTS", "SID"),
    "deepseek": ("userToken", "ds_session_id"),
    "kimi": ("kimi-auth", "refresh_token"),
    "grok": ("sso", "sso-rw"),
}
_TRACKING_COOKIES = frozenset({"_ga", "_gid", "_gat", "_fbp", "__cf_bm", "_cfuvid",
                              "cf_clearance", "ajs_anonymous_id", "_tt_enable_cookie"})
LOGIN_TIMEOUT = 300
VIEW_WIDTH = 1120
VIEW_HEIGHT = 760
_KEY_CODES = {
    "Enter": ("Enter", 13, "\r"), "Tab": ("Tab", 9, ""),
    "Backspace": ("Backspace", 8, ""), "Escape": ("Escape", 27, ""),
    "Delete": ("Delete", 46, ""), "ArrowLeft": ("ArrowLeft", 37, ""),
    "ArrowUp": ("ArrowUp", 38, ""), "ArrowRight": ("ArrowRight", 39, ""),
    "ArrowDown": ("ArrowDown", 40, ""),
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _kill_tree(proc) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        else:
            proc.terminate()
            proc.wait(timeout=5)
    except Exception:
        pass


def _loads(raw):
    import json
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
    return None


def _coord(value, limit):
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError('坐标格式不正确')
    if not (0 <= n <= limit):
        raise ValueError('坐标超出页面范围')
    return n


class LoginSession:
    def __init__(self, cfg, store, label: str = '', profile: str | None = None, *, proxy=None, relogin_id='', target_profile: str = '', provider='muse', site_url=''):
        self.provider = provider_of({'provider': provider})
        self.site_url = site_url_of(None, self.provider, site_url) or SITE
        self.address = self.display_name = ''
        self.relogin_id = relogin_id or ''
        self.target_profile = os.path.normpath(target_profile) if target_profile else ''
        self._frame_lock = threading.Lock()
        self.proxy = proxy
        self._relay = None
        self._finish_lock = threading.Lock()
        self.cfg = cfg
        self.store = store
        self.label = (label or "").strip()
        self.state = "starting"
        self.message = "正在打开浏览器…"
        self.account = None
        self.error = ""
        self._promote_id = ""
        self._proc = None
        self._page = None
        self._stop = threading.Event()
        self._thread = None
        self._port = _free_port()
        self._ephemeral = profile is None
        self._profile = profile or os.path.join(
            store.profiles_root(), '.login-' + uuid.uuid4().hex)
        # 登录在独立可见 Chrome 窗口里进行，视口随真实窗口大小动态读取
        self._view_w = VIEW_WIDTH
        self._view_h = VIEW_HEIGHT

    @property
    def running(self) -> bool:
        return self.state in ("starting", "waiting")

    def snapshot(self) -> dict:
        return {"state": self.state, "message": self.message,
                "provider": self.provider, "site_url": self.site_url,
                "label": self.label, "account": self.account, "relogin_id": self.relogin_id,
                "proxy_server": (self.proxy or {}).get('server'),
                "error": self.error, "running": self.running,
                "frame_width": self._view_w, "frame_height": self._view_h,
                "windowed": True, "relogin": bool(self.relogin_id)}

    def start(self) -> None:
        os.makedirs(self._profile, exist_ok=True)
        # 可见独立窗口：验证码、密码、人机验证、跳转、粘贴都能完整交互
        args = [
            self.cfg.chromium,
            f"--remote-debugging-port={self._port}",
            f"--user-data-dir={self._profile}",
            "--new-window", "--window-size=1140,880", "--window-position=110,30",
            "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", "--lang=zh-CN",
            self.site_url,
        ]
        cwd = self.cfg.home_dir if os.path.isdir(self.cfg.home_dir) else None
        try:
            if self.proxy:
                self._relay = HTTPProxyRelay(self.proxy)
                args.insert(-1, '--proxy-server=' + self._relay.url)
            self._proc = subprocess.Popen(args, cwd=cwd, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL)
        except Exception:
            self._close()
            if self._ephemeral:
                self._cleanup_profile()
            raise
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    # ---------------- 内部 ----------------
    def _connect(self) -> None:
        deadline = time.time() + 30
        last = None
        while time.time() < deadline and not self._stop.is_set():
            try:
                targets = http_json(f"http://127.0.0.1:{self._port}/json", timeout=2)
                pages = [t for t in targets if t.get("type") == "page"
                         and (t.get("url") or "").startswith(("http://", "https://"))]
                if pages:
                    # 启动时常有 about:blank，优先连当前站点页面
                    host = (urlsplit(self.site_url).hostname or "").lower()
                    pages.sort(key=lambda t: 0 if (host and host in (t.get("url") or "")) else 1)
                    self._page = CDP(pages[0]["webSocketDebuggerUrl"], timeout=20)
                    return
            except Exception as exc:  # noqa: BLE001
                last = exc
            if self._proc is not None and self._proc.poll() is not None and not self._stop.wait(0.4):
                # Chromium can hand off to another process. Only a dead CDP endpoint confirms exit.
                try:
                    http_json(f"http://127.0.0.1:{self._port}/json/version", timeout=1)
                except Exception:
                    raise ChildProcessError from None
            self._stop.wait(0.5)
        raise RuntimeError(f"浏览器界面未就绪: {last}")

    def _run(self) -> None:
        try:
            self._connect()
            if self._stop.is_set():
                return
            self._prepare_view()
            self.message = "已打开独立登录窗口，请在窗口中完成登录，确认后会自动保存"
            self.state = "waiting"
            started = time.time()
            deadline = started + LOGIN_TIMEOUT
            baseline = ({n: c.get('value') for n, c in self._read_cookies().items()}
                        if self.provider != 'muse' else {})
            while time.time() < deadline and not self._stop.is_set():
                cookies = self._read_cookies()
                has_login = (bool((cookies.get(ESSENTIAL) or {}).get('value'))
                             if self.provider == 'muse'
                             else self._generic_logged_in(cookies, baseline))
                if has_login:
                    verified = self._verify_auth()
                    if verified is True:
                        with self._finish_lock:
                            if not self._stop.is_set():
                                try:
                                    self._save(cookies)
                                except ValueError as exc:
                                    self.error = str(exc)
                                    self.message = str(exc)
                                    self.state = "error"
                                    return
                        return
                    if isinstance(verified, str) and verified:
                        self.message = verified
                        self._stop.wait(0.5)
                        continue
                    self.message = "已收到登录会话，等待官网确认登录完成…"
                else:
                    self.message = (f"等待你在登录窗口完成登录…已等待 "
                                    f"{int(time.time() - started)} 秒"
                                    f"（最多 {LOGIN_TIMEOUT} 秒）")
                self._stop.wait(0.5)
            if not self._stop.is_set():
                self.state = "timeout"
                self.message = "等待登录超时，请重试"
        except ChildProcessError:
            if not self._stop.is_set():
                self.message = ('窗口已关闭，未确认登录。此账号仍可重试' if self.state == 'waiting'
                                else '浏览器提前退出，请检查浏览器安装和网络设置')
                self.state = 'cancelled' if self.state == 'waiting' else 'error'
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.state = "error"
                self.message = f"登录失败：{exc}"
                self.error = str(exc)
        finally:
            self._close()
            if self._promote_id:
                # 新登录成功：把登录用到的浏览器环境保留为该账号的持久独立环境
                self._promote_profile()
            elif self._ephemeral:
                # 失败的登录用临时 profile，清理避免带上前一个账号的登录态
                threading.Thread(target=self._cleanup_profile, daemon=True).start()

    def _prepare_view(self) -> None:
        if not self._page:
            return
        try:
            reply = self._page.send("Page.getLayoutMetrics", {}, timeout=6)
            result = reply.get("result") or {}
            vp = (result.get("cssLayoutViewport")
                  or result.get("layoutViewport") or {})
            w = int(float(vp.get("clientWidth") or 0))
            h = int(float(vp.get("clientHeight") or 0))
            if w >= 320 and h >= 240:
                self._view_w, self._view_h = min(w, 4000), min(h, 4000)
        except Exception:  # noqa: BLE001
            pass

    def _generic_logged_in(self, cookies: dict, baseline: dict) -> bool:
        names = {n for n, c in cookies.items() if (c or {}).get('value')}
        hints = AUTH_COOKIE_HINTS.get(self.provider)
        if hints:
            return any(n in names for n in hints)
        # 自定义站点没有固定 Cookie 名：等待出现/变更一个像认证凭据的 Cookie
        authish = re.compile(r'token|sess|sid|auth|login|jwt|user|key|cred', re.I)
        for n in names:
            if n in _TRACKING_COOKIES or not authish.search(n):
                continue
            if n not in baseline or baseline.get(n) != cookies[n].get('value'):
                return True
        return False

    def _verify_auth(self) -> bool | str:
        if self.provider != 'muse':
            return True
        if not self._page:
            return False
        try:
            raw = self._page.js("""(async () => {
              try {
                const r = await fetch('/api/auth/check', {method:'POST', headers:{'content-type':'application/json'}, body:'{}'});
                const t = await r.text();
                let auth = {};
                try { auth = JSON.parse(t) || {}; } catch (e) {}
                const user = auth.user || auth.data?.user || auth.data || auth;
                return JSON.stringify({status:r.status, ok:auth.ok === true, html:t.trim().startsWith('<'),
                  email:user.email || auth.email, name:user.displayName || user.name || user.username});
              } catch (e) { return JSON.stringify({error:String(e)}); }
            })()""", await_promise=True, timeout=8)
            data = _loads(raw)
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(data, dict):
            return False
        status = data.get("status")
        if status == 403 and data.get("html"):
            return "官网风控拦截了登录校验，请给该账号配置代理后重试"
        if status == 200 and data.get("ok") is True:
            self._set_identity(data)
            return True
        return False

    def frame(self) -> bytes | None:
        with self._frame_lock:
            if not self.running or not self._page:
                return None
            try:
                reply = self._page.send("Page.captureScreenshot",
                                        {"format": "jpeg", "quality": 72,
                                         "captureBeyondViewport": False}, timeout=6)
                data = (reply.get("result") or {}).get("data")
                return base64.b64decode(data) if data else None
            except Exception:  # noqa: BLE001
                return None

    def send_input(self, payload: dict) -> bool:
        if not self.running or not self._page:
            raise ValueError('登录页面尚未打开')
        if not isinstance(payload, dict):
            raise ValueError('输入格式不正确')
        kind = payload.get('type')
        page = self._page
        try:
            if kind == 'click':
                x = _coord(payload.get('x'), self._view_w)
                y = _coord(payload.get('y'), self._view_h)
                for event in ('mouseMoved', 'mousePressed', 'mouseReleased'):
                    page.send('Input.dispatchMouseEvent', {
                        'type': event, 'x': x, 'y': y, 'button': 'left',
                        'buttons': 1 if event == 'mousePressed' else 0, 'clickCount': 1})
            elif kind == 'wheel':
                x = _coord(payload.get('x'), self._view_w)
                y = _coord(payload.get('y'), self._view_h)
                dy = max(-2000, min(2000, float(payload.get('deltaY') or 0)))
                page.send('Input.dispatchMouseEvent', {
                    'type': 'mouseWheel', 'x': x, 'y': y, 'deltaX': 0, 'deltaY': dy})
            elif kind == 'text':
                text = str(payload.get('text') or '')
                if not text or len(text) > 2000:
                    raise ValueError('每次输入 1 至 2000 个字符')
                page.send('Input.insertText', {'text': text})
            elif kind == 'key':
                key = str(payload.get('key') or '')
                if key not in _KEY_CODES:
                    raise ValueError('不支持的按键')
                name, code, text = _KEY_CODES[key]
                params = {'key': name, 'code': name, 'windowsVirtualKeyCode': code,
                          'nativeVirtualKeyCode': code}
                if text:
                    params['text'] = text
                page.send('Input.dispatchKeyEvent', {'type': 'keyDown', **params})
                page.send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': name,
                                                      'code': name, 'windowsVirtualKeyCode': code,
                                                      'nativeVirtualKeyCode': code})
            else:
                raise ValueError('不支持的输入类型')
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ValueError('操作未送达登录页面，请刷新后重试') from exc
        return True

    def reload(self) -> bool:
        if not self.running or not self._page:
            raise ValueError('登录页面尚未打开')
        try:
            self._page.send('Page.reload')
            return True
        except Exception as exc:  # noqa: BLE001
            raise ValueError('刷新登录页面失败') from exc

    def _cleanup_profile(self) -> None:
        """Chrome 退出后文件句柄才释放，重试几秒再删。"""
        for _ in range(20):
            if not os.path.isdir(self._profile):
                return
            try:
                shutil.rmtree(self._profile)
                return
            except OSError:
                time.sleep(0.5)

    def _read_cookies(self) -> dict:
        if not self._page:
            return {}
        try:
            reply = self._page.send("Network.getAllCookies", {}, timeout=10)
            items = reply.get("result", {}).get("cookies", [])
        except Exception:  # noqa: BLE001
            # 页面导航后 WS 可能失效，重连一次
            try:
                self._page.close()
            except Exception:  # noqa: BLE001
                pass
            self._page = None
            self._connect()
            return {}
        host = (urlsplit(self.site_url).hostname or "muse.ai").lower()
        def _ok(domain: str) -> bool:
            d = (domain or "").lstrip(".").lower()
            return bool(d) and (host == d or host.endswith("." + d))
        return {c["name"]: c for c in items if c.get("name") and _ok(c.get("domain"))}

    def _set_identity(self, data):
        email, name = data.get('email'), data.get('name')
        if isinstance(email, str) and re.fullmatch(r'[^@\s]+@[^@\s]+', email.strip()):
            self.address = email.strip()[:254]
        if isinstance(name, str):
            self.display_name = ' '.join(name.split())[:50]

    def _save(self, cookies: dict) -> None:
        if self._page and not self.address and not self.display_name:
            try:
                # 只读取当前站点的账号控件，避免把对话正文或表单里的邮箱当成登录身份。
                info = _loads(self._page.js(r"""(() => {
                  const el = document.querySelector('[data-testid="profile-button"], [data-testid="account-menu-button"], [data-user-email], [aria-label*="Google Account"], [aria-label*="Google 账号"]');
                  if (!el) return '{}';
                  const text = [el.dataset.userEmail, el.ariaLabel, el.title, el.innerText].join(' ');
                  return JSON.stringify({email:text.match(/[\w.+-]+@[\w.-]+\.[a-z]{2,}/i)?.[0], name:el.dataset.userName});
                })()""", timeout=2))
                if isinstance(info, dict):
                    self._set_identity(info)
            except Exception:
                pass  # 登录已确认，页面跳转或关闭不影响保存。

        values = {name: c.get("value", "") for name, c in cookies.items()
                  if c.get("value")}
        expires = {name: int(c["expires"]) for name, c in cookies.items()
                   if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0}
        if self.relogin_id:
            existing = self.store.get_account(self.relogin_id)
            if not existing:
                raise ValueError("要重新登录的账号不存在")
            provider = provider_of(existing)
            if provider == 'muse':
                dup = any(a['id'] != self.relogin_id and provider_of(a) == 'muse'
                          and a['cookies'].get('hatch_sess') == values.get('hatch_sess')
                          for a in self.store.accounts)
            else:
                dup = any(a['id'] != self.relogin_id and provider_of(a) == provider
                          and (a.get('cookies') or {}) == values
                          for a in self.store.accounts)
            if dup:
                raise ValueError("该登录会话属于其他账号")
            acc = self.store.update_account(
                self.relogin_id, cookies=values, cookies_exp=expires,
                login_address=self.address or None,
                expiry_anchor=int(time.time()), ok=True, hold_until=0)
            if not acc:
                raise ValueError("无法更新账号登录态")
            self.store.report(self.relogin_id, '重新登录', '登录成功')
            try:
                from engine import engine as generation_engine
                generation_engine._last_http_renew.pop(self.relogin_id, None)
                if getattr(generation_engine, 'current_acc_id', None) == self.relogin_id:
                    generation_engine.close_current_page()
            except Exception:  # noqa: BLE001
                pass
            self.account = {"id": acc["id"], "label": acc["label"],
                            "cookie_count": len(values)}
            self.message = "重新登录成功，账号已恢复"
        else:
            acc = self.store.add_account(values, self.label or self.address or self.display_name,
                                         cookies_exp=expires,
                                         login_address=self.address, proxy=self.proxy,
                                         profile_dir=self.target_profile,
                                         provider=self.provider, site_url=self.site_url)
            self._promote_id = acc["id"]
            self.account = {"id": acc["id"], "label": acc["label"],
                            "cookie_count": len(values)}
            self.message = "登录成功，账号已加入账号池"
        self.state = "success"

    def _promote_profile(self) -> None:
        """Chrome 退出后把本次登录用的临时目录移动为账号持久环境目录。"""
        acc = self.store.get_account(self._promote_id)
        if not acc:
            return
        target = self.store.account_profile_dir(acc)
        src = os.path.normpath(self._profile)
        dst = os.path.normpath(target)
        if os.path.normcase(src) == os.path.normcase(dst):
            return
        for _ in range(20):
            try:
                if os.path.isdir(dst):
                    # 已有该账号环境目录则保留旧目录，只清掉临时登录目录
                    shutil.rmtree(src, ignore_errors=True)
                    return
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                return
            except OSError:
                time.sleep(0.5)
        # 目录被占用/无法移动时保留原目录，把它登记为该账号的环境目录，确保登录态不丢
        if os.path.isdir(src):
            self.store.update_account(self._promote_id, profile_dir=src)

    def cancel(self) -> None:
        with self._finish_lock:
            self._stop.set()
            if self.running:
                self.message = "已取消登录，仍可重试"
                self.state = "cancelled"

    def _close(self) -> None:
        page, self._page = self._page, None
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        proc, self._proc = self._proc, None
        _kill_tree(proc)
        if self._relay:
            self._relay.close()
            self._relay = None


class LoginManager:
    """同一时间只允许一个由用户发起的登录窗口。"""

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self._lock = threading.Lock()
        self._session: LoginSession | None = None

    def start(self, label: str = '', *, proxy=None, relogin_id: str = '',
              profile_dir: str = '', provider: str = 'muse', site_url: str = '') -> dict:
        with self._lock:
            if self._session and self._session.running:
                raise ValueError('已有登录窗口，请先完成或取消登录')
            profile = None
            if relogin_id:
                acc = self.store.get_account(relogin_id)
                if not acc:
                    raise ValueError('要重新登录的账号不存在')
                label = acc.get('label') or label
                if proxy is None:
                    proxy = acc.get('proxy')
                # 重新登录直接使用该账号的持久环境目录，登录后浏览器环境原样保留
                profile = self.store.account_profile_dir(acc)
                provider = provider_of(acc)
                site_url = site_url_of(acc)
            profile_dir = (profile_dir or '').strip()
            if profile_dir and not os.path.isabs(profile_dir):
                raise ValueError('环境保存目录必须是绝对路径')
            provider = provider_of({'provider': provider})
            site_url = site_url_of(None, provider, site_url)
            if not site_url or not site_url.lower().startswith('https://'):
                raise ValueError('站点地址需以 https:// 开头')
            session = LoginSession(self.cfg, self.store, label,
                                   proxy=proxy, relogin_id=relogin_id, profile=profile,
                                   target_profile=profile_dir, provider=provider,
                                   site_url=site_url)
            session.start()
            self._session = session
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        if not self._session:
            out = {"state": "idle", "message": "", "label": "", "account": None,
                   "error": "", "running": False}
        else:
            out = self._session.snapshot()
        return out

    def status(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def cancel(self) -> dict:
        with self._lock:
            session = self._session
        if session is not None:
            session.cancel()
        return {"state": "cancelled"}

    def frame(self) -> bytes | None:
        with self._lock:
            session = self._session
        return session.frame() if session is not None else None

    def send_input(self, payload: dict) -> bool:
        with self._lock:
            session = self._session
        if session is None or not session.running:
            raise ValueError('登录页面尚未打开')
        return session.send_input(payload)

    def reload(self) -> bool:
        with self._lock:
            session = self._session
        if session is None or not session.running:
            raise ValueError('登录页面尚未打开')
        return session.reload()
