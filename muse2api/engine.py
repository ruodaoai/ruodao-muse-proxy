"""Muse 生成引擎：用真实网页会话驱动 muse.ai 完成生图/生视频。

已验证流程：
  注入 cookie -> 打开 https://muse.ai/ -> 定位 textarea(placeholder=消息)
  -> Input.insertText 填入 -> 点「发送」
  -> 等待新的附件容器 [data-testid^=hatch-chat-attachment-presentation-]
  -> 从该容器内的 img/video 取 blob 字节 -> 落盘
"""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import http.client
import ipaddress
import mimetypes
import math
import urllib.error
import urllib.parse
import urllib.request
import json
import logging
import os
import re
import shutil
import struct
import socket
import subprocess
import tempfile
import threading
import time
import uuid
import unicodedata

from cdp import CDP, http_json
from proxy import HTTPProxyRelay, request_proxy_context

log = logging.getLogger("muse2api")

ATT_SEL = '[data-testid^="hatch-chat-attachment-presentation-"]'
# 参考素材上限对齐 muse.ai 网页端（maxFilesPerUpload=10 / maxFileSize=40 MiB /
# maxVideoDurationSeconds=120）。常量名沿用 *_IMAGES，但统计的是全部素材。
MAX_REFERENCE_IMAGES = 10
MAX_REFERENCE_IMAGE_BYTES = 40 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 100 * 1024 * 1024
MAX_REFERENCE_VIDEO_SECONDS = 120
_MIB = 1024 * 1024

# 允许上传到 muse 输入框的素材类型 -> 落盘扩展名。
# 图片/视频/文档取自 muse 前端白名单；音频不在白名单里，但输入框接受，
# 且实测模型能读出 wav 的内容，所以一并放开。
REFERENCE_MIME_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/heic": ".heic", "image/heif": ".heif",
    "image/avif": ".avif",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/3gpp": ".3gp",
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/mp4": ".m4a",
    "audio/ogg": ".ogg", "audio/flac": ".flac", "audio/aac": ".aac",
    "audio/opus": ".opus",
    "application/pdf": ".pdf", "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}
_MIME_ALIASES = {
    "image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg",
    "video/x-m4v": "video/mp4", "video/mov": "video/quicktime",
    "audio/mp3": "audio/mpeg", "audio/x-mp3": "audio/mpeg", "audio/mpeg3": "audio/mpeg",
    "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/vnd.wave": "audio/wav",
    "audio/x-m4a": "audio/mp4", "audio/m4a": "audio/mp4", "audio/x-flac": "audio/flac",
    "audio/x-aac": "audio/aac", "audio/aacp": "audio/aac",
}
# 这些声明类型不可信，按文件头识别
_GENERIC_MIMES = {"", "application/octet-stream", "binary/octet-stream",
                  "application/binary", "application/unknown"}


def reference_kind(mime: str) -> str:
    """image / video / audio / document。"""
    head = (mime or "").split("/", 1)[0]
    return head if head in ("image", "video", "audio") else "document"


def _sniff_mime(data: bytes) -> str | None:
    """按文件头识别素材类型；识别不了返回 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4"
        if brand in (b"heic", b"heix", b"hevc", b"heim", b"heis"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand.startswith(b"3g"):
            return "video/3gpp"
        return "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if data[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "audio/aac"
    if data.startswith(b"OggS"):
        return "audio/opus" if b"OpusHead" in data[:64] else "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return None


def _mp4_duration(data: bytes) -> float | None:
    """读 mp4/mov 的 moov/mvhd 时长（秒）；解析不了返回 None。"""
    def boxes(start: int, end: int):
        pos = start
        while pos + 8 <= end:
            size = int.from_bytes(data[pos:pos + 4], "big")
            kind = data[pos + 4:pos + 8]
            header = 8
            if size == 1 and pos + 16 <= end:
                size = int.from_bytes(data[pos + 8:pos + 16], "big")
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                return
            yield kind, pos + header, pos + size
            pos += size

    for kind, body, end in boxes(0, len(data)):
        if kind != b"moov":
            continue
        for sub, sbody, send in boxes(body, end):
            if sub != b"mvhd" or send - sbody < 20:
                continue
            if data[sbody] == 1:
                if send - sbody < 32:
                    return None
                scale = int.from_bytes(data[sbody + 20:sbody + 24], "big")
                duration = int.from_bytes(data[sbody + 24:sbody + 32], "big")
            else:
                scale = int.from_bytes(data[sbody + 12:sbody + 16], "big")
                duration = int.from_bytes(data[sbody + 16:sbody + 20], "big")
            return duration / scale if scale else None
    return None


def _webm_duration(data: bytes) -> float | None:
    """Read EBML Segment/Info duration; unknown or malformed metadata fails closed."""
    def vint(pos, end, keep_marker=False):
        if pos >= end or not data[pos]:
            raise ValueError("invalid EBML integer")
        width = 1
        while width <= 8 and not (data[pos] & (0x80 >> (width - 1))):
            width += 1
        if width > 8 or pos + width > end:
            raise ValueError("truncated EBML integer")
        value = int.from_bytes(data[pos:pos + width], "big")
        if not keep_marker:
            value &= (1 << (7 * width)) - 1
            if value == (1 << (7 * width)) - 1:
                value = None
        return value, pos + width

    def elements(start, end):
        while start < end:
            tag, pos = vint(start, end, True)
            size, body = vint(pos, end)
            stop = end if size is None else body + size
            if stop > end or stop <= start:
                raise ValueError("invalid EBML element size")
            yield tag, body, stop
            start = stop

    try:
        for tag, body, end in elements(0, len(data)):
            if tag != 0x18538067:  # Segment
                continue
            for tag, body, end in elements(body, end):
                if tag != 0x1549A966:  # Info
                    continue
                scale, duration = 1000000, None
                for tag, body, end in elements(body, end):
                    if tag == 0x2AD7B1 and 0 < end - body <= 8:
                        scale = int.from_bytes(data[body:end], "big")
                    elif tag == 0x4489 and end - body in (4, 8):
                        duration = struct.unpack(">f" if end - body == 4 else ">d", data[body:end])[0]
                return duration * scale / 1e9 if duration is not None and scale else None
    except (ValueError, struct.error):
        return None
    return None


# 决定账号生死的核心 cookie（缺失或过期 = 会话失效）
# hatch_sess 是登录凭据；hatch_vml 可由工作区签发，缺少不阻止导入
ESSENTIAL_COOKIES = ("hatch_sess",)


class MuseAuthError(RuntimeError):
    pass


class MuseGenerationError(RuntimeError):
    pass


class MuseVideoDeliveryError(MuseGenerationError):
    """已有本轮视频卡片，取片失败不能再提交一次生成。"""


class MuseProxyError(MuseGenerationError):
    """The account's configured proxy failed; this is not Cookie invalidation."""


class MuseSessionUnavailable(MuseGenerationError):
    """/api/session returned 200 without an assigned workspace.

    muse.ai may rotate hatch_sess / hatch_gw in that same response and revoke the old
    values, so the merged cookies are carried here and callers must keep using them.
    """

    def __init__(self, message: str, cookies: dict | None = None,
                 cookies_exp: dict | None = None, rotated: bool = False):
        super().__init__(message)
        self.cookies = cookies or {}
        self.cookies_exp = cookies_exp or {}
        self.rotated = rotated


class MuseModelRefusalError(MuseGenerationError):
    """Muse completed the turn with text instead of the requested media."""


class MuseServiceBusyError(MuseGenerationError):
    """Muse's own media backend reported a temporary outage (overload / HTTP 503).

    Unlike a refusal this says nothing about the prompt or the account, so the
    generation is retried after a short pause while the time budget allows.
    """


class MuseQuotaExhaustedError(MuseGenerationError):
    """The account must pause until quota is verified."""


class RefImageSafetyError(MuseGenerationError):
    """A reference image source is forbidden by the configured input policy."""


class _RefImageHTTPHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def __init__(self, address: str):
        super().__init__()
        self.address = address

    def _connection(self, host, connection_type, **kwargs):
        connection = connection_type(host, **kwargs)

        def create_connection(address, timeout, source_address):
            return socket.create_connection((self.address, address[1]), timeout, source_address)

        # Keep the original host for Host, TLS SNI and certificate validation;
        # only the socket destination is pinned to the checked address.
        connection._create_connection = create_connection
        return connection

    def http_open(self, req):
        return self.do_open(lambda host, **kw: self._connection(
            host, http.client.HTTPConnection, **kw), req)

    def https_open(self, req):
        return self.do_open(lambda host, **kw: self._connection(
            host, http.client.HTTPSConnection, **kw), req)


class _NoRefImageRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_public_ref_image(url: str):
    """Open one public HTTP(S) URL with DNS rebinding and redirect checks."""
    for _ in range(11):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RefImageSafetyError("参考图重定向仅允许有效的 http(s) URL")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        checked = []
        for address in addresses:
            ip = ipaddress.ip_address(address[4][0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if not ip.is_global:
                raise RefImageSafetyError(
                    "参考图地址被拒绝：仅允许公网地址；如确需私网抓取，请显式设置 "
                    "MUSE2API_REF_IMAGE_PRIVATE_FETCH=1")
            checked.append(str(ip))
        if not checked:
            raise urllib.error.URLError("参考图域名未解析到地址")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRefImageRedirect(),
            _RefImageHTTPHandler(checked[0]))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            return opener.open(req, timeout=20)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location")
            if exc.code not in (301, 302, 303, 307, 308) or not location:
                raise
            exc.close()
            url = urllib.parse.urljoin(url, location)
    raise urllib.error.URLError("参考图重定向次数过多")


class MuseEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.browser: CDP | None = None
        self._local = threading.local()
        self._start_lock = threading.Lock()
        self._active_contexts: set[str] = set()
        self._contexts_lock = threading.Lock()
        self._proxy_relays: set[HTTPProxyRelay] = set()
        self._download_dirs: set[str] = set()
        self.proxy_resolver = None
        self._last_http_renew: dict[str, float] = {}
        self._log = None
        # 最近交付过的媒体哈希：同一段旧视频重新出现在附件区时必须继续等新结果，
        # 不能把上一轮成片原样交回去（字节完全相同说明是复用，不是重新生成）。
        self._delivered_file = os.path.join(
            getattr(cfg, "data_dir", None) or cfg.profile_dir, "delivered-hashes.json")
        self._delivered_hashes: list[str] = []
        self._delivered_lock = threading.Lock()
        try:
            with open(self._delivered_file, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, list):
                self._delivered_hashes = [str(item) for item in saved][-200:]
        except Exception:  # noqa: BLE001
            pass
        os.makedirs(cfg.profile_dir, exist_ok=True)

    def _remember_delivered(self, digest: str) -> None:
        """记录已交付媒体的哈希，重启后也能识别旧片被复用。"""
        if not digest:
            return
        with self._delivered_lock:
            if digest in self._delivered_hashes:
                return
            self._delivered_hashes.append(digest)
            del self._delivered_hashes[:-200]
            try:
                tmp = self._delivered_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._delivered_hashes, f)
                os.replace(tmp, self._delivered_file)
            except Exception:  # noqa: BLE001
                pass

    def _ensure_local(self):
        local = getattr(self, "_local", None)
        if local is None:
            local = threading.local()
            self._local = local
        return local

    @property
    def page(self) -> CDP | None:
        return getattr(self._ensure_local(), "page", None)

    @page.setter
    def page(self, val: CDP | None):
        self._ensure_local().page = val

    @property
    def current_acc_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_acc_id", None)

    @current_acc_id.setter
    def current_acc_id(self, val: str | None):
        self._ensure_local().current_acc_id = val

    @property
    def current_context_id(self) -> str | None:
        return getattr(self._ensure_local(), "current_context_id", None)

    @current_context_id.setter
    def current_context_id(self, val: str | None):
        self._ensure_local().current_context_id = val

    # ---------------- 浏览器生命周期 ----------------
    def _debug_url(self):
        return f"http://127.0.0.1:{self.cfg.cdp_port}/json/version"

    def start(self):
        with self._start_lock:
            if self.proc and self.proc.poll() is None and self.browser:
                return
            env = dict(os.environ)
            env.setdefault("HOME", self.cfg.home_dir)
            env["PATH"] = (self.cfg.extra_path + os.pathsep + env.get("PATH", "")) if self.cfg.extra_path else env.get("PATH", "")
            args = [
                self.cfg.chromium,
                "--headless=new", "--no-sandbox", "--disable-gpu",
                "--disable-dev-shm-usage", "--disable-background-networking",
                "--no-first-run", "--no-default-browser-check",
                "--autoplay-policy=no-user-gesture-required",
                "--window-size=1440,2400",
                f"--remote-debugging-port={self.cfg.cdp_port}",
                f"--user-data-dir={self.cfg.profile_dir}",
                "about:blank",
            ]
            # 不接管其他浏览器进程的调试接口，避免误读或关闭其他会话。
            with socket.socket() as probe:
                try:
                    probe.bind(('127.0.0.1', self.cfg.cdp_port))
                except OSError as exc:
                    raise MuseGenerationError('浏览器调试端口已占用，已停止加载会话') from exc

            # 清理残留锁
            for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                lp = os.path.join(self.cfg.profile_dir, lock_name)
                if os.path.exists(lp) or os.path.islink(lp):
                    try:
                        os.unlink(lp)
                    except Exception:
                        pass

            if self.proc is not None or getattr(self, "_log", None) is not None:
                self._reap_proc()

            os.makedirs(self.cfg.data_dir, exist_ok=True)
            self._log = open(os.path.join(self.cfg.data_dir, "chromium.log"), "ab", buffering=0)
            cwd_dir = self.cfg.home_dir if (self.cfg.home_dir and os.path.isdir(self.cfg.home_dir)) else None
            self.proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT,
                                         env=env, cwd=cwd_dir)
            last = None
            for _ in range(90):
                try:
                    v = http_json(self._debug_url(), timeout=2)
                    self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                    return
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    time.sleep(1)
            self._reap_proc()
            raise MuseGenerationError(f"Chromium 启动失败: {last}")

    def _reap_proc(self, terminate_timeout: float = 10, kill_timeout: float = 5):
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            if os.name == "nt":
                # Windows: Chromium 会派生 crashpad 等子进程，terminate 只结束主进程，
                # 残留进程会占住 CDP 端口，所以整棵树一起结束。
                try:
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   capture_output=True, timeout=terminate_timeout)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=kill_timeout)
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    proc.terminate()
                    proc.wait(timeout=terminate_timeout)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        proc.wait(timeout=kill_timeout)
                    except Exception:  # noqa: BLE001
                        pass
        log_f = getattr(self, "_log", None)
        self._log = None
        if log_f is not None:
            try:
                log_f.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        with self._start_lock:
            self._close_page()
            if self.browser:
                with self._contexts_lock:
                    for ctx_id in list(self._active_contexts):
                        try:
                            self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
                        except Exception:
                            pass
                    self._active_contexts.clear()
                try:
                    self.browser.close()
                except Exception:
                    pass
                self.browser = None
            self._reap_proc()
            with self._contexts_lock:
                relays = list(self._proxy_relays)
                self._proxy_relays.clear()
            for relay in relays:
                relay.close()
            with self._contexts_lock:
                download_dirs = list(self._download_dirs)
                self._download_dirs.clear()
            for directory in download_dirs:
                shutil.rmtree(directory, ignore_errors=True)

    # ---------------- 页面 ----------------
    @property
    def download_dir(self) -> str:
        return getattr(self._ensure_local(), "download_dir", None) or self.cfg.download_dir

    def _new_download_dir(self) -> str:
        os.makedirs(self.cfg.download_dir, exist_ok=True)
        directory = tempfile.mkdtemp(prefix="context-", dir=self.cfg.download_dir)
        self._ensure_local().download_dir = directory
        with self._contexts_lock:
            self._download_dirs.add(directory)
        return directory

    def _close_page(self):
        """关闭当前线程专属的页面并销毁隔离的 BrowserContext，彻底释放内存与 Session。"""
        p = self.page
        ctx_id = self.current_context_id
        if p:
            try:
                p.close()
            except Exception:
                pass
            self.page = None
        if ctx_id and self.browser:
            try:
                self.browser.send("Target.disposeBrowserContext", {"browserContextId": ctx_id})
            except Exception:
                pass
            with self._contexts_lock:
                self._active_contexts.discard(ctx_id)
            self.current_context_id = None
        self.current_acc_id = None
        local = self._ensure_local()
        relay = getattr(local, "proxy_relay", None)
        if relay:
            relay.close()
            with self._contexts_lock:
                self._proxy_relays.discard(relay)
            local.proxy_relay = None
        local.proxy_config = None
        directory = getattr(local, "download_dir", None)
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
            with self._contexts_lock:
                self._download_dirs.discard(directory)
            local.download_dir = None

    def _open_page(self, proxy: dict | None = None):
        """Create an isolated account context; never fall back to shared cookies."""
        if not self.browser:
            error = MuseProxyError if proxy else MuseGenerationError
            raise error("浏览器未连接，无法创建独立账号会话；未回退共享标签页")
        page = None
        try:
            if proxy:
                relay = HTTPProxyRelay(proxy)
                self._ensure_local().proxy_relay = relay
                with self._contexts_lock:
                    self._proxy_relays.add(relay)
                res = self.browser.send("Target.createBrowserContext", {
                    "proxyServer": relay.url,
                    "proxyBypassList": "<-loopback>",
                })
            else:
                res = self.browser.send("Target.createBrowserContext")
            ctx_id = res.get("result", {}).get("browserContextId")
            if not ctx_id:
                raise MuseGenerationError("Chromium 未返回独立上下文 ID")
            self.current_context_id = ctx_id
            with self._contexts_lock:
                self._active_contexts.add(ctx_id)
            t_res = self.browser.send("Target.createTarget", {
                "url": "about:blank", "browserContextId": ctx_id,
            })
            target_id = t_res.get("result", {}).get("targetId")
            if not target_id:
                raise MuseGenerationError("Chromium 未返回独立页面 ID")
            ws_url = f"ws://127.0.0.1:{self.cfg.cdp_port}/devtools/page/{target_id}"
            page = CDP(ws_url, timeout=180)
            page.send("Network.enable")
            page.send("Page.enable")
            page.send("Runtime.enable")
            page.send("Browser.setDownloadBehavior", {
                "behavior": "allow", "downloadPath": self._new_download_dir(),
                "browserContextId": ctx_id,
            })
            return page
        except Exception:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
            self._close_page()
            error = MuseProxyError if proxy else MuseGenerationError
            raise error("无法创建该账号的独立浏览器会话；未回退共享标签页或直连") from None

    @staticmethod
    def _harvest_response_cookies(resp, cur_cookies: dict, cur_exp: dict,
                                  ignore_deletions: bool = False) -> bool:
        """按原始 Set-Cookie 顺序提取轮换 Cookie（兼容同响应先 Max-Age=0 清旧域再下发新值，及测试桩 CookieJar）。"""
        from email.utils import parsedate_to_datetime
        from http.cookies import SimpleCookie
        from store import EPHEMERAL_AUTH_COOKIES

        rotated = False
        raw_list: list[str] = []
        raw_obj = getattr(resp, "raw", None)
        raw_headers = getattr(raw_obj, "headers", None)
        if raw_headers is not None:
            if hasattr(raw_headers, "getlist"):
                raw_list = list(raw_headers.getlist("Set-Cookie") or [])
            elif hasattr(raw_headers, "get_all"):
                raw_list = list(raw_headers.get_all("Set-Cookie") or [])

        if raw_list:
            now_ts = int(time.time())
            for header in raw_list:
                sc = SimpleCookie()
                try:
                    sc.load(header)
                except Exception:
                    continue
                for name, morsel in sc.items():
                    val = morsel.value
                    max_age = str(morsel["max-age"] or "").strip()
                    expires_raw = str(morsel["expires"] or "").strip()
                    is_delete = (
                        val == ""
                        or max_age == "0"
                        or (max_age.lstrip("-").isdigit() and int(max_age) <= 0)
                    )
                    if is_delete:
                        if not ignore_deletions:
                            cur_cookies.pop(name, None)
                            cur_exp.pop(name, None)
                        continue
                    if cur_cookies.get(name) != val and name not in EPHEMERAL_AUTH_COOKIES:
                        rotated = True
                    cur_cookies[name] = val
                    exp_ts = None
                    if max_age.isdigit():
                        exp_ts = now_ts + int(max_age)
                    elif expires_raw:
                        try:
                            exp_ts = int(parsedate_to_datetime(expires_raw).timestamp())
                        except Exception:
                            exp_ts = None
                    if exp_ts and exp_ts > 0:
                        cur_exp[name] = exp_ts
            return rotated

        for c in (getattr(resp, "cookies", None) or []):
            if getattr(c, "value", None):
                if cur_cookies.get(c.name) != c.value and c.name not in EPHEMERAL_AUTH_COOKIES:
                    rotated = True
                cur_cookies[c.name] = c.value
            if getattr(c, "expires", None):
                cur_exp[c.name] = int(float(c.expires))
        return rotated

    @staticmethod
    def needs_one_tap_renewal(cookies: dict | None,
                              expires: dict | None = None,
                              now: float | None = None) -> bool:
        from store import needs_one_tap_renewal as _needs
        return _needs(cookies, expires, now)

    @staticmethod
    def _renew_one_tap_with_proxy(cookies: dict, expires: dict | None,
                                  proxy: dict | None, proxy_options: dict) -> dict:
        """通过 muse.ai 原生 One-Tap 协议静默续签 hatch_sess (+30d) / __Host-hatch_one_tap (+90d) / device (+30d)。"""
        import requests
        from store import EPHEMERAL_AUTH_COOKIES, ONE_TAP_COOKIE, clean_auth_cookies

        base_cookies, base_exp = clean_auth_cookies(cookies, expires)
        if not base_cookies.get(ONE_TAP_COOKIE):
            raise MuseAuthError("账号缺少 __Host-hatch_one_tap 免密凭据，无法自动免密续签")

        # 构造未登录态握手 Cookie 罐（剥离旧 hatch_sess / hatch_vml，保留 __Host-hatch_one_tap / device / datr）
        flow_jar = {k: v for k, v in base_cookies.items() if k not in ("hatch_sess", "hatch_vml")}
        flow_exp = {k: v for k, v in base_exp.items() if k in flow_jar}

        base_headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/login",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }

        def _post_native(endpoint: str, payload: dict, csrf_token: str | None = None, timeout: int = 15):
            hdrs = dict(base_headers)
            if csrf_token:
                hdrs["X-Hatch-CSRF-Token"] = csrf_token
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in flow_jar.items() if v)
            try:
                resp = requests.post(
                    f"https://muse.ai/api/auth/native/{endpoint}",
                    headers=hdrs,
                    data=json.dumps(payload),
                    timeout=timeout,
                    allow_redirects=False,
                    **proxy_options,
                )
            except requests.RequestException as exc:
                if proxy:
                    raise MuseProxyError(
                        f"账号代理请求 One-Tap /{endpoint} 失败 ({type(exc).__name__})；未回退直连") from None
                raise MuseGenerationError(
                    f"One-Tap /{endpoint} 网络请求失败 ({type(exc).__name__})") from None
            if proxy and resp.status_code == 407:
                raise MuseProxyError("账号代理认证失败 (HTTP 407)，One-Tap 免密续签中止")
            MuseEngine._harvest_response_cookies(resp, flow_jar, flow_exp)
            return resp

        r_restart = _post_native("restart", {})
        if r_restart.status_code not in (200, 201):
            raise MuseGenerationError(f"One-Tap /restart 返回 HTTP {r_restart.status_code}")
        try:
            j_restart = r_restart.json()
        except ValueError:
            raise MuseGenerationError("One-Tap /restart 返回非 JSON") from None
        csrf = j_restart.get("csrf_token") if isinstance(j_restart, dict) else None
        if not isinstance(csrf, str) or not csrf:
            raise MuseGenerationError("One-Tap /restart 未返回有效 csrf_token")

        saved_accounts = j_restart.get("saved_accounts") if isinstance(j_restart, dict) else None
        if not isinstance(saved_accounts, list) or not saved_accounts:
            r_saved = _post_native("saved-accounts", {}, csrf_token=csrf)
            if r_saved.status_code != 200:
                raise MuseGenerationError(f"One-Tap /saved-accounts 返回 HTTP {r_saved.status_code}")
            try:
                j_saved = r_saved.json()
            except ValueError:
                raise MuseGenerationError("One-Tap /saved-accounts 返回非 JSON") from None
            saved_accounts = j_saved.get("saved_accounts") if isinstance(j_saved, dict) else None

        candidate = next(
            (item for item in (saved_accounts or [])
             if isinstance(item, dict)
             and isinstance(item.get("saved_account_id"), str)
             and item["saved_account_id"]
             and item.get("one_tap_available", True) is not False),
            None,
        )
        if not candidate:
            raise MuseAuthError("One-Tap 免密卡片不可用或已失效，请在官网重新登录一次")

        r_login = _post_native(
            "one-tap-login",
            {"saved_account_id": candidate["saved_account_id"], "security_key_related_origins": False},
            csrf_token=csrf,
            timeout=20,
        )
        if r_login.status_code not in (200, 201, 302, 303):
            raise MuseAuthError(f"One-Tap 免密续签被拒 (HTTP {r_login.status_code})")
        if r_login.status_code in (200, 201):
            try:
                j_login = r_login.json()
            except ValueError:
                j_login = {}
            if isinstance(j_login, dict):
                if j_login.get("one_tap") == "unavailable":
                    raise MuseAuthError(f"One-Tap 免密续签不可用 ({j_login.get('reason') or 'unavailable'})")
                if j_login.get("registration_state") == "two_factor_required":
                    raise MuseAuthError("One-Tap 免密续签需二次验证 (2FA)")
                if j_login.get("reactivation_required") is True:
                    raise MuseAuthError("账号需在官网确认重新激活 (reactivation_required)")

        if not flow_jar.get("hatch_sess"):
            raise MuseAuthError("One-Tap 免密续签未下发新 hatch_sess")

        merged_cookies = {
            **{k: v for k, v in base_cookies.items() if k not in EPHEMERAL_AUTH_COOKIES},
            **{k: v for k, v in flow_jar.items() if v and k not in EPHEMERAL_AUTH_COOKIES},
        }
        merged_exp = {
            **{k: v for k, v in base_exp.items() if k not in EPHEMERAL_AUTH_COOKIES},
            **{k: v for k, v in flow_exp.items() if k not in EPHEMERAL_AUTH_COOKIES},
        }
        merged_cookies, merged_exp = clean_auth_cookies(merged_cookies, merged_exp)
        return {
            "ok": True,
            "one_tap_renewed": True,
            "cookies": merged_cookies,
            "cookies_exp": merged_exp,
            "display_label": candidate.get("display_label"),
        }

    @staticmethod
    def renew_one_tap_http(cookies: dict, expires: dict | None = None,
                           proxy: dict | None = None) -> dict:
        """独立调用 One-Tap 静默免密续签（严格遵循账号独立代理上下文）。"""
        with request_proxy_context(proxy) as proxy_options:
            return MuseEngine._renew_one_tap_with_proxy(cookies, expires, proxy, proxy_options)

    @staticmethod
    def renew_session_http(cookies: dict, expires: dict | None = None,
                           wake_vm: bool = True, proxy: dict | None = None,
                           allow_one_tap: bool = False) -> dict:
        """双层静默保活续签：
        1. 当 hatch_sess(<15d) / device(<15d) / one_tap(<30d) 进入续签窗口，或 /api/session 返回 401 时，
           自动调用原生 One-Tap 免密协议续签 hatch_sess (+30d) 与 __Host-hatch_one_tap (+90d)；
        2. 调用 muse.ai/api/session 续签 hatch_vml (+48h)，并按需调用 /api/hatch/vm/wake 唤醒工作区 VM。"""
        import requests
        from store import EPHEMERAL_AUTH_COOKIES, ONE_TAP_COOKIE, clean_auth_cookies

        with request_proxy_context(proxy) as proxy_options:
            cur_cookies, cur_exp = clean_auth_cookies(cookies, expires)
            one_tap_renewed = False
            one_tap_pruned = False
            one_tap_attempted = False

            if allow_one_tap and MuseEngine.needs_one_tap_renewal(cur_cookies, cur_exp):
                one_tap_attempted = True
                try:
                    ot_res = MuseEngine._renew_one_tap_with_proxy(
                        cur_cookies, cur_exp, proxy, proxy_options)
                    cur_cookies = ot_res["cookies"]
                    cur_exp = ot_res["cookies_exp"]
                    one_tap_renewed = True
                    log.info("【One-Tap 免密续签】已自动续签 30 天 hatch_sess 与 90 天 one_tap (%s)",
                             ot_res.get("display_label") or "ok")
                except MuseProxyError:
                    raise
                except MuseAuthError as ot_auth_exc:
                    # 免密凭据本身已被上游判定失效（如 invalidNonce / 2FA / 无可用卡片），剔除死令牌避免每 15 分钟重复空刷
                    cur_cookies.pop(ONE_TAP_COOKIE, None)
                    cur_exp.pop(ONE_TAP_COOKIE, None)
                    one_tap_pruned = True
                    if not cur_cookies.get("hatch_sess"):
                        raise
                    log.warning("【One-Tap 预续签】免密令牌已失效并自动剔除，继续使用现有 hatch_sess: %s", ot_auth_exc)
                except Exception as ot_exc:
                    if not cur_cookies.get("hatch_sess"):
                        raise
                    log.warning("【One-Tap 预续签】免密刷新未成功，继续使用现有 hatch_sess 检测: %s", ot_exc)

            def _fetch_session():
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
                    "Origin": "https://muse.ai",
                    "Referer": "https://muse.ai/thread/new",
                    "Sec-Fetch-Site": "same-origin",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Dest": "empty",
                    "Cookie": "; ".join(f"{k}={v}" for k, v in cur_cookies.items()
                                        if v and k not in EPHEMERAL_AUTH_COOKIES),
                }
                try:
                    return hdrs, requests.get("https://muse.ai/api/session", headers=hdrs,
                                              timeout=12, allow_redirects=False, **proxy_options)
                except requests.RequestException as exc:
                    # 不回显请求内容：异常可能包含带凭据的代理 URL。
                    if proxy:
                        raise MuseProxyError(
                            f"账号代理请求失败 ({type(exc).__name__})；请检查代理连接或认证，未回退直连") from None
                    raise MuseGenerationError(
                        f"/api/session 网络请求失败 ({type(exc).__name__})；请检查服务器网络/代理后重试") from None

            headers, r = _fetch_session()
            if proxy and r.status_code == 407:
                raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")

            # 被动自愈：hatch_sess 已满 30 天过期返回 401 时，若持有 __Host-hatch_one_tap 立即静默免密重登一次
            if r.status_code == 401 and allow_one_tap and not one_tap_attempted and cur_cookies.get(ONE_TAP_COOKIE):
                one_tap_attempted = True
                try:
                    ot_res = MuseEngine._renew_one_tap_with_proxy(
                        cur_cookies, cur_exp, proxy, proxy_options)
                    cur_cookies = ot_res["cookies"]
                    cur_exp = ot_res["cookies_exp"]
                    one_tap_renewed = True
                    log.info("【One-Tap 401 自愈】账号 hatch_sess 已过期，免密自动重登成功 (%s)",
                             ot_res.get("display_label") or "ok")
                    headers, r = _fetch_session()
                    if proxy and r.status_code == 407:
                        raise MuseProxyError("账号代理认证失败 (HTTP 407)，请检查代理用户名和密码")
                except MuseProxyError:
                    raise
                except Exception as ot_exc:
                    log.warning("【One-Tap 401 自愈】免密重登未通过: %s", ot_exc)

            if r.status_code == 401:
                raise MuseAuthError("会话认证失败 (/api/session HTTP 401)，请在官网确认登录后重新导入 cookie")
            if r.status_code != 200:
                hint = ("访问被拒绝，请检查服务器出口/地区/访问限制；不能据此判定 Cookie 失效"
                        if r.status_code == 403 else "上游请求未成功，请稍后重试并检查服务器网络")
                raise MuseGenerationError(f"/api/session HTTP {r.status_code}：{hint}")
            try:
                sj = r.json()
            except ValueError:
                raise MuseGenerationError("/api/session HTTP 200 返回非 JSON；会话状态未确认") from None
            if not isinstance(sj, dict):
                raise MuseGenerationError("/api/session HTTP 200 未返回 assigned 会话；请在官网检查账号/工作区状态")
            # A genuine session answer may rotate credentials even when no workspace is
            # assigned. Harvest Set-Cookie before evaluating the workspace status.
            rotated = MuseEngine._harvest_response_cookies(
                r, cur_cookies, cur_exp, ignore_deletions=True) or one_tap_renewed or one_tap_pruned
            cur_cookies, cur_exp = clean_auth_cookies(cur_cookies, cur_exp)
            if sj.get("status") != "assigned":
                status = sj.get("status")
                raise MuseSessionUnavailable(
                    f"/api/session HTTP 200 未返回 assigned 会话（status={status}）；"
                    f"工作区暂未分配，已保留 muse.ai 轮换下发的新 cookie",
                    cur_cookies, cur_exp, rotated)
            vm_id = sj.get("vm_id")
            vm_state = sj.get("vm_state")
            wake_ok = False
            wake_requested = False
            if wake_vm and vm_id and vm_state != "DISABLED":
                try:
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                    rw = requests.post("https://muse.ai/api/hatch/vm/wake", headers=headers, json={
                        "vm_id": vm_id,
                        "retry_count": 0,
                        "connect_attempt_id": str(uuid.uuid4()),
                    }, timeout=8, allow_redirects=False, **proxy_options)
                    if rw.status_code in (401, 403, 429):
                        raise MuseGenerationError(f'VM HTTP {rw.status_code}')
                    if proxy and rw.status_code == 407:
                        raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成 VM 唤醒")
                    wake_requested = rw.status_code == 200
                    MuseEngine._harvest_response_cookies(
                        rw, cur_cookies, cur_exp, ignore_deletions=True)
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                    if wake_requested:
                        # HTTP 200 acknowledges the request; only session state confirms the VM woke.
                        verify = requests.get("https://muse.ai/api/session", headers=headers,
                                              timeout=12, allow_redirects=False, **proxy_options)
                        if verify.status_code in (401, 403, 429):
                            raise MuseGenerationError(f'Session HTTP {verify.status_code}')
                        if proxy and verify.status_code == 407:
                            raise MuseProxyError("账号代理认证失败 (HTTP 407)，未完成 VM 状态确认")
                        MuseEngine._harvest_response_cookies(
                            verify, cur_cookies, cur_exp, ignore_deletions=True)
                        if verify.status_code == 200:
                            verified_session = verify.json()
                            if isinstance(verified_session, dict) and verified_session.get("status") == "assigned":
                                vm_state = verified_session.get("vm_state") or vm_state
                                wake_ok = vm_state == "RUNNING"
                except MuseGenerationError:
                    raise
                except requests.RequestException as exc:
                    if proxy:
                        raise MuseProxyError(
                            f"经账号代理唤醒或确认 VM 失败 ({type(exc).__name__})；未回退直连") from None
                except Exception:
                    pass
            cur_cookies, cur_exp = clean_auth_cookies(cur_cookies, cur_exp)
            return {
                "ok": sj.get("status") == "assigned",
                "status": sj.get("status"),
                "vm_id": vm_id,
                "vm_state": vm_state,
                "wake_ok": wake_ok,
                "wake_requested": wake_requested,
                "one_tap_renewed": one_tap_renewed,
                "cookies": cur_cookies,
                "cookies_exp": cur_exp,
            }

    def _apply_cookies(self, page: CDP, cookies: dict, expires: dict | None = None):
        """注入 cookie。彻底清空旧账号 cookie 保证隔离；__Host- 前缀按 RFC 注入无 domain 主机级凭据；未知 expires 不伪造 7 天有效期。"""
        from store import EPHEMERAL_AUTH_COOKIES
        try:
            page.send("Network.clearBrowserCookies")
        except Exception:
            pass
        now = time.time()
        for name, value in cookies.items():
            if not value or name in EPHEMERAL_AUTH_COOKIES:
                continue
            exp = (expires or {}).get(name)
            exp_val = None
            if exp:
                try:
                    raw_exp = float(exp)
                    if raw_exp > 0:
                        exp_val = raw_exp if raw_exp > now + 300 else (now + 300)
                except (TypeError, ValueError):
                    exp_val = None
            if name.startswith("__Host-"):
                params = {
                    "name": name,
                    "value": value,
                    "url": "https://muse.ai/",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                    "sameSite": "Strict",
                }
                if exp_val is not None:
                    params["expires"] = exp_val
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass
                continue
            for dom in (".muse.ai", "muse.ai"):
                params = {
                    "name": name,
                    "value": value,
                    "domain": dom,
                    "path": "/",
                    "secure": True,
                }
                if exp_val is not None:
                    params["expires"] = exp_val
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass

    def read_cookies(self) -> dict[str, dict]:
        """从当前页面读回 cookie（**包含 httpOnly**，这是网页 JS 做不到的）。

        返回 {name: {"value":..., "expires": unix秒 或 -1}}。
        用途：muse.ai 在访问时会续期部分 cookie，生成完读回来写进账号池，
        账号就不容易过期。
        """
        if not self.page:
            return {}
        try:
            msg = self.page.send("Network.getCookies",
                                 {"urls": [self.cfg.site_url]}, timeout=20)
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, dict] = {}
        for c in (msg.get("result", {}).get("cookies") or []):
            name = c.get("name")
            if not name:
                continue
            try:
                exp = int(float(c.get("expires", -1)))
            except (TypeError, ValueError):
                exp = -1
            out[name] = {"value": c.get("value", ""), "expires": exp}
        return out

    _AUTH_PROBE_JS = """(async()=>{try{
      const r=await fetch('/api/auth/check',{method:'POST',headers:{'content-type':'application/json'},body:'{}'});
      const t=await r.text();let ok=false;try{ok=JSON.parse(t).ok===true}catch(e){}
      return JSON.stringify({status:r.status,ok,html:t.trim().startsWith('<')});
    }catch(e){return JSON.stringify({error:String(e)});}})()"""

    def _quick_auth_state(self, page: CDP) -> str | None:
        try:
            raw = page.js(self._AUTH_PROBE_JS, await_promise=True, timeout=4)
            data = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(data, dict):
            return None
        status = data.get('status')
        if status == 200 and data.get('ok') is True:
            return 'ok'
        if status in (401, 403):
            return 'blocked' if data.get('html') else 'auth'
        return None

    def _wait_ws_ready(self, page: CDP, timeout: float = 15.0) -> bool:
        """等待 muse.ai 页面就绪；登录页或失效会话立即报错，避免卡到超时。"""
        deadline = time.time() + timeout
        started = time.time()
        last_probe = 0.0
        while time.time() < deadline:
            try:
                st = page.js("""(function(){
                    if (document.readyState !== 'complete') return 'loading';
                    if (!document.querySelector('textarea')) return 'no-ta';
                    var h = document.querySelector('[data-hatch-shell-hydration-state]');
                    if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
                    var b = document.body ? (document.body.innerText || '') : '';
                    if (b.indexOf('Connecting...') !== -1) return 'connecting';
                    // Empty composers may not render Send until text has been entered.
                    if (document.querySelector('textarea').disabled) return 'input-disabled';
                    return 'ready';
                })()""")
                if st == "ready":
                    return True
                if st != "ready" and time.time() - started > 1.0 and time.time() - last_probe > 0.8:
                    last_probe = time.time()
                    body = page.js("(document.body && document.body.innerText || '').slice(0,1200)") or ''
                    if re.search(r"登录或创建账户|手机号或邮箱|log in|sign in|create an account|use another account", body, re.I):
                        raise MuseAuthError("会话已被 muse.ai 登出，请重新登录")
                    probe = self._quick_auth_state(page)
                    if probe == 'blocked':
                        raise MuseAuthError("muse.ai 拒绝了当前登录态，请检查代理或重新登录")
                    if probe in ('auth', 'blocked'):
                        raise MuseAuthError("登录态已失效，请重新登录")
            except MuseAuthError:
                raise
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.1)
        return False

    _NEW_THREAD_READY_JS = """(function(){
        return document.readyState === 'complete'
            && !!document.querySelector('textarea')
            && document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length === 0;
    })()"""

    def _wait_new_thread_ready(self, timeout: float = 30.0) -> bool:
        """导航回 /thread/new 后等到输入框可用。

        导航瞬间旧文档已销毁、新文档可能还没就绪，page.js 会抛
        "Execution context was destroyed" 之类的异常；必须重试而不是直接放弃，
        否则后续上传参考素材时页面还没渲染出 composer，会误报找不到上传控件。
        """
        deadline = time.time() + timeout
        for attempt in range(2):
            try:
                self.page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
            except Exception:  # noqa: BLE001
                pass
            wait_until = deadline if attempt else min(deadline, time.time() + timeout * 0.4)
            while time.time() < wait_until:
                time.sleep(0.15)
                try:
                    ready = self.page.js(self._NEW_THREAD_READY_JS)
                except Exception:  # noqa: BLE001
                    continue
                if not ready:
                    continue
                try:
                    if self._wait_ws_ready(self.page, timeout=max(1.0, wait_until - time.time())):
                        return True
                except MuseAuthError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                break
            if attempt == 0 and time.time() < deadline:
                log.warning("muse.ai 新建会话页未就绪，重发 Page.navigate（剩余 %.0fs）...",
                            max(0.0, deadline - time.time()))
        return False

    def reset_thread(self, for_chat: bool = False):
        """关闭残留弹窗并确保处于干净会话且 WebSocket 已就绪。
        对于纯文本对话（for_chat=True），若当前热页面无附件、无卡死且气泡数较少，直接复用现有热连接以实现 2s 级秒回。"""
        if not self.page:
            return
        try:
            needs_nav = self.page.js("""(function(forChat){
                var d = document.querySelector('[role="dialog"]');
                if (d) {
                    // 优先点明确的关闭按钮；视频查看器里第一个按钮可能是「下载」，不能盲点
                    var c = d.querySelector('button[aria-label*="close" i], button[aria-label*="关闭"], [data-testid*="close" i]');
                    if (c) c.click();
                    else if (d.querySelector('video')) {
                        var t = document.activeElement || document.body;
                        t.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', code:'Escape', keyCode:27, which:27, bubbles:true, cancelable:true}));
                    } else {
                        var b = d.querySelector('button');
                        if (b) b.click();
                    }
                }
                var scope = document.querySelector('main,[class*="chat-scroll"],[class*="hatch-chat-scroll"]') || document.body;
                var bubbleCount = scope ? scope.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length : 0;
                var hasAtts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]').length > 0;
                var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                    || document.querySelector('button[aria-label*="Stop" i]')
                    || document.querySelector('button[aria-label*="停止"]'));
                var bodyTxt = document.body ? (document.body.innerText || '') : '';
                var hasStuck = bodyTxt.indexOf('Still sending') !== -1 || bodyTxt.indexOf('Connecting...') !== -1;
                if (hasStop || hasStuck || hasAtts) return true;
                if (forChat) {
                    return bubbleCount >= 24;
                }
                return (window.location.pathname !== '/thread/new') || bubbleCount > 0;
            })(%s)""" % ("true" if for_chat else "false"))
        except Exception:
            needs_nav = True
        if needs_nav:
            if not self._wait_new_thread_ready(timeout=45.0):
                raise MuseGenerationError("muse.ai 新建会话页未就绪（未出现聊天输入框），请稍后重试")

    # Set by the app: persist cookies that muse.ai rotated during an engine-side renewal.
    cookie_sink = None

    def _report_rotated_cookies(self, account_id, cookies: dict, expires: dict | None):
        sink = self.cookie_sink
        if not (sink and account_id and cookies):
            return
        try:
            sink(account_id, dict(cookies), dict(expires or {}))
        except Exception as e:  # noqa: BLE001
            log.warning("保存轮换后的 cookie 失败 %s: %s", account_id, e)

    def ensure_page(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        resolver = getattr(self, "proxy_resolver", None)
        local = self._ensure_local()
        # A lease snapshots routing; a concurrent config edit must never change its exit.
        proxy = copy.deepcopy(local.proxy_snapshot if hasattr(local, "proxy_snapshot")
                              else resolver(account_id) if resolver and account_id else None)
        if (self.page is not None
                and getattr(self._ensure_local(), "proxy_config", None) == proxy
                and (account_id is None or getattr(self, "current_acc_id", None) == account_id)):
            try:
                if self.page.js("!!document.querySelector('textarea')") and self._wait_ws_ready(self.page, timeout=8.0):
                    return self.page
            except Exception:
                pass
        self._close_page()
        # 仅当距离上次 HTTP 续签超过 10 分钟时才在主链路调用 /api/session，避免每次切号重复阻塞
        last_map = getattr(self, "_last_http_renew", None)
        if last_map is None:
            last_map = {}
            self._last_http_renew = last_map
        now_ts = time.time()
        if not account_id or (now_ts - last_map.get(account_id, 0) > 600):
            try:
                renewed = self.renew_session_http(cookies, expires, wake_vm=True,
                                                  **({"proxy": proxy} if proxy else {}))
                if renewed.get("cookies"):
                    cookies = renewed["cookies"]
                if renewed.get("cookies_exp"):
                    expires = renewed["cookies_exp"]
                if account_id:
                    last_map[account_id] = now_ts
            except (MuseAuthError, MuseProxyError):
                raise
            except MuseSessionUnavailable as e:
                if e.cookies:
                    cookies = e.cookies
                    expires = e.cookies_exp or expires
                    if e.rotated:
                        self._report_rotated_cookies(account_id, cookies, expires)
                if account_id:
                    last_map[account_id] = now_ts
                log.warning("预续签 /api/session 未分配工作区（继续用%s cookie 加载页面）: %s",
                            "轮换后的新" if e.rotated else "现有", e)

        page = self._open_page(proxy=proxy) if proxy else self._open_page()
        self.page = page  # Cleanup must also own pages that never become ready.
        self._ensure_local().proxy_config = proxy
        self._apply_cookies(page, cookies, expires)
        page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
        _raw_lw = getattr(self.cfg, "login_wait", None)
        login_wait = 60.0 if _raw_lw is None else float(_raw_lw)
        if login_wait > 20.0:
            first_wait = min(45.0, login_wait * 0.5)
            if self._wait_ws_ready(page, timeout=first_wait):
                self.current_acc_id = account_id
                return page
            try:
                early_body = (page.js("document.body ? document.body.innerText.slice(0,1200) : ''") or "").lower()
            except Exception:
                early_body = ""
            fast_fail = (
                (proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", early_body, re.I))
                or re.search(r"log in|sign in|create an account|登录|use another account", early_body)
            )
            if not fast_fail:
                rest_wait = max(15.0, login_wait - first_wait)
                log.warning("muse.ai 首轮导航 %.0fs 未就绪，正在重发 Page.navigate（剩余预算 %.0fs）...",
                            first_wait, rest_wait)
                try:
                    page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                except Exception:
                    pass
                if self._wait_ws_ready(page, timeout=rest_wait):
                    self.current_acc_id = account_id
                    return page
        elif self._wait_ws_ready(page, timeout=login_wait):
            self.current_acc_id = account_id
            return page
        try:
            body = (page.js("document.body ? document.body.innerText.slice(0,1200) : ''") or "").lower()
        except Exception:
            body = ""
        self._close_page()
        if proxy and re.search(r"err_(?:proxy|tunnel)|proxy authentication|代理认证失败", body, re.I):
            raise MuseProxyError("账号代理浏览器连接失败，请检查节点或认证；未回退直连")
        if "connecting..." in body:
            raise MuseGenerationError("页面网关连接超时 (Connecting...)，已停止本次请求")
        # Distinguish an expired session from a page that never became ready.
        if re.search(r"log in|sign in|create an account|登录|use another account", body):
            raise MuseAuthError("会话已被 muse.ai 登出（可能被其它登录挤掉或触发风控），"
                                "请用浏览器扩展重新导入 cookie")
        raise MuseGenerationError("muse.ai 页面加载超时（未出现聊天输入框），请检查服务器网络后重试；未确认会话失效")

    def close_current_page(self):
        """显式释放当前线程所持有的页面和隔离上下文。"""
        self._close_page()

    def refresh(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        self._close_page()
        return self.ensure_page(cookies, expires, account_id=account_id)

    # ---------------- 额度查询（Settings 面板） ----------------
    # muse.ai 的额度在底部 Settings 菜单 → Settings 项 → 设置面板的
    # General → Usage 区块里，形如：
    #   Free plan
    #   Weekly limit resets on Sep 30
    #   1% used
    #   Additional tokens / Never expires / 0% used (2B tokens left)
    def _click_point(self, x: int, y: int):
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": x, "y": y,
                            "button": "left", "clickCount": 1})

    _CLICK_JS = (
        "(function(){var sel=%s;"
        "var b=[...document.querySelectorAll(sel)]"
        ".filter(function(x){return x.offsetParent!==null;})[0];"
        "if(!b)return null;var r=b.getBoundingClientRect();"
        "return JSON.stringify({x:Math.round(r.x+r.width/2),"
        "y:Math.round(r.y+r.height/2)});})()")

    _QUOTA_SETTINGS_JS = r"""(() => {
        const visible = e => e.getClientRects().length > 0
            && getComputedStyle(e).visibility !== 'hidden';
        const labels = ['Settings', '設定', '设置'];
        const b = [...document.querySelectorAll('[data-testid="hatch-dock-more"]')].find(visible)
            || [...document.querySelectorAll('button,[role=button]')].find(e =>
                visible(e) && labels.includes((e.getAttribute('aria-label') || '').trim()));
        if (!b) return null;
        const r = b.getBoundingClientRect();
        return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});
    })()"""

    _QUOTA_MENU_JS = r"""(() => {
        const visible = e => e.getClientRects().length > 0
            && getComputedStyle(e).visibility !== 'hidden';
        const labels = ['Settings', '設定', '设置'];
        const exact = e => labels.includes((e.textContent || '').trim());
        // Menu items include a shortcut suffix (for example 設定Ctrl+,).
        const b = [...document.querySelectorAll('[role=menuitem]')].find(e =>
            visible(e) && (exact(e) || [...e.querySelectorAll('span,div')].some(exact)))
            || [...document.querySelectorAll('[role=menu] button,[role=menu] span,[role=menu] div')]
                .find(e => visible(e) && exact(e));
        if (!b) return null;
        const r = b.getBoundingClientRect();
        return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});
    })()"""

    _QUOTA_DIALOG_JS = r"""(() => {
        const d = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')]
            .find(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden');
        return d ? (d.innerText || '') : '';
    })()"""

    def _quota_click(self, expr: str, error: str, timeout: float = 8.0, *, allow_dialog=False):
        deadline = time.monotonic() + timeout
        while True:
            # Some Muse accounts open Settings directly with no intervening menu.
            if allow_dialog and self.page.js(self._QUOTA_DIALOG_JS):
                return
            raw = self.page.js(expr)
            if raw:
                pt = json.loads(raw)
                self._click_point(pt['x'], pt['y'])
                return
            if time.monotonic() >= deadline:
                raise MuseGenerationError(error)
            time.sleep(0.15)

    def _dismiss_quota_ui(self):
        # A failed lookup can leave a menu open; clean up menus and dialogs.
        for _ in range(2):
            for typ in ('keyDown', 'keyUp'):
                self.page.send('Input.dispatchKeyEvent',
                               {'type': typ, 'key': 'Escape', 'code': 'Escape',
                                'windowsVirtualKeyCode': 27, 'nativeVirtualKeyCode': 27})
            time.sleep(0.1)  # Let the UI finish closing before the next interaction.

    def quota(self, cookies: dict, expires: dict | None = None,
              account_id: str | None = None) -> dict:
        """Read one account's quota in a fresh, disposable browser context."""
        # Muse's Settings menu can remain in a half-closed React state after a read.
        # A disposable context is slower, but prevents consecutive reads from
        # inheriting stale UI and keeps account cookies strictly isolated.
        self._close_page()
        try:
            self.ensure_page(cookies, expires, account_id=account_id)
            self._quota_click(self._QUOTA_SETTINGS_JS, '找不到设置入口（Settings／設定／设置）')
            self._quota_click(self._QUOTA_MENU_JS, '设置菜单未出现可识别的设置项', allow_dialog=True)
            deadline = time.monotonic() + 12.0
            while True:
                parsed = self._parse_quota(self.page.js(self._QUOTA_DIALOG_JS) or '')
                if parsed['found']:
                    return parsed
                if time.monotonic() >= deadline:
                    raise MuseGenerationError('官网设置未显示可识别的周用量，保留上次查询结果')
                time.sleep(0.2)
        finally:
            self._close_page()

    @staticmethod
    def _parse_quota(txt: str) -> dict:
        from quota_usage import parse_quota
        return parse_quota(txt)

    # ---------------- 附件（生成结果） ----------------
    _ATT_JS = (
        "(function(){"
        "var list = []; var seen = new Set();"
        "function addEl(el, tid){"
        "  if(!el || seen.has(el)) return;"
        "  seen.add(el);"
        "  if(el.closest('form, [class*=chat-user-bubble], [class*=\"group/msg\"], .hatch-muse-charm-view,"
        "    [data-hatch-media-owner=avatar-layer], [data-testid=hatch-status-panel-sliding-surface]')) return;"
        "  var v = el.querySelector('video') || (el.tagName === 'VIDEO' ? el : null);"
        "  var img = el.querySelector('img') || (el.tagName === 'IMG' ? el : null);"
        "  var isVid = (tid || '').includes('video') || !!v;"
        "  var wrap = el.querySelector('[data-hatch-video-wrapper]');"
        r"  var name = wrap && wrap.getAttribute('aria-label')?.match(/[\w.-]+\.(?:mp4|mov|webm)\b/i)?.[0];"
        "  var poster = (wrap && wrap.dataset.hatchVideoPoster) || (img && (img.currentSrc || img.src)) || '';"
        "  var primary = isVid ? (v || img) : (img || v);"
        "  var src = (primary && (primary.currentSrc || primary.src)) || poster;"
        "  var key = src || name;"
        "  if(key && !seen.has(key)){"
        "    seen.add(key);"
        "    list.push({"
        "      tid: tid || el.getAttribute('data-testid') || (isVid ? 'video' : 'image'),"
        "      vName: name || '',"
        "      hasVideo: !!v,"
        "      hasImg: !!img,"
        "      src: src,"
        "      vSrc: v ? (v.currentSrc || v.src || '') : '',"
        "      iSrc: poster,"
        "      w: primary ? (primary.videoWidth || primary.naturalWidth || 0) : 0,"
        "      h: primary ? (primary.videoHeight || primary.naturalHeight || 0) : 0,"
        "      videoWrapper: !!wrap,"
        "      videoReady: wrap ? (wrap.getAttribute('data-hatch-video-ready') || '') : '',"
        "      videoSrc: wrap ? (wrap.getAttribute('data-hatch-video-src') || '') : '',"
        "      label: (wrap || el).getAttribute('aria-label') || ''"
        "    });"
        "  }"
        "}"
        "document.querySelectorAll('[data-testid^=\"hatch-chat-attachment-presentation-\"]').forEach(function(a){ addEl(a, a.getAttribute('data-testid')); });"
        "document.querySelectorAll('div[class*=\"hatch-agent-bubble-bg\"] img, div[class*=\"hatch-agent-bubble-bg\"] video').forEach(function(m){"
        "  var s = m.currentSrc || m.src || '';"
        "  if(s && !s.includes('avatar') && !s.includes('emoji')) addEl(m.parentElement || m, 'agent-media');"
        "});"
        "return JSON.stringify(list);"
        "})()"
    )

    def attachments(self) -> list[dict]:
        try:
            raw = self.page.js(self._ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            return []

    # ---------------- 发送 ----------------
    # 检查「文字真的进了输入框 + Send 按钮真的被渲染出来」。
    # 两个条件缺一不可：Send 按钮只有 React state 里有文字才会渲染 ——
    # 它在，就说明 React 真的收到了输入（不是 DOM value 被改了而已）。
    _SEND_BUTTON_JS = r"""(function(){
        function visible(e){
            return e.getClientRects().length > 0
                && getComputedStyle(e).visibility !== 'hidden';
        }
        var ta = document.activeElement;
        if (!ta || !ta.matches('textarea') || !visible(ta)) {
            ta = Array.from(document.querySelectorAll('textarea')).find(visible);
        }
        if (!ta) return null;
        var label = /^(?:send(?:\s+message)?|发送(?:消息)?|發送(?:訊息)?|傳送(?:訊息)?|送出)$/i;
        var testId = /^(?:hatch-composer-send-button|composer-send-button|send-button)$/i;
        function isSend(b){
            // The Send button itself uses the bg-chat-user-bubble color class.
            // Exclude message containers, not buttons carrying that color token.
            if (!visible(b) || b.closest('aside,nav,[role="navigation"],'
                + 'div[class*="chat-user-bubble"],div[class*="group/msg"],'
                + 'div[class*="hatch-chat-groupable-bubble"]')) return false;
            return label.test((b.getAttribute('aria-label') || '').trim())
                || testId.test((b.getAttribute('data-testid') || '').trim())
                || label.test((b.innerText || '').trim());
        }
        // Search the nearest composer first. Never search the whole document:
        // a history preview may itself contain "send", "Resend" or "Send feedback".
        for (var r = ta.parentElement; r && r !== document.body; r = r.parentElement) {
            var b = Array.from(r.querySelectorAll('button,[role="button"]')).find(isSend);
            if (b) return b;
            if (r.matches('form,main,[role="main"]')) break;
        }
        return null;
    })()"""
    _SEND_DISABLED_JS = (
        "b.disabled || b.matches(':disabled')"
        " || b.getAttribute('aria-disabled') === 'true' || b.closest('[inert]')"
    )
    _SEND_STATE_JS = (
        "(function(){var ta=document.querySelector('textarea');"
        "var b=" + _SEND_BUTTON_JS + ";"
        "return JSON.stringify({v:ta?ta.value:'',btn:b?("
        + _SEND_DISABLED_JS + "?2:1):0});})()"
    )
    _CLICK_SEND_JS = (
        "(function(){var b=" + _SEND_BUTTON_JS + ";"
        "if(!b)return 'no-button';"
        "if(" + _SEND_DISABLED_JS + ")return 'disabled';"
        "b.click();return 'clicked';})()"
    )

    def _send(self, prompt: str):
        # 1. 确保 textarea 滚动到视口中央并获得真实焦点
        try:
            self.page.js("""(function(){
                var ta = document.querySelector('textarea');
                if (ta) {
                    ta.scrollIntoView({block: 'center', inline: 'nearest'});
                    ta.focus();
                }
            })()""")
        except Exception:
            pass
        time.sleep(0.1)

        rect = self.page.js(
            "(function(){var t=document.querySelector('textarea');if(!t)return null;"
            "var r=t.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),"
            "y:Math.round(r.top+r.height/2)});})()")
        if not rect:
            raise MuseGenerationError("找不到聊天输入框")
        c = json.loads(rect)
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": c["x"], "y": c["y"],
                            "button": "left", "clickCount": 1})
        time.sleep(0.1)

        # 触发 React 18 原型 setter 以及 input/change 事件以同步发送按钮状态
        # （对于 DeepSeek/Codex 等 100KB+ 超长上下文，直接走原型 setter 仅需 <1s，避免 Input.insertText 逐字注入卡死）
        _SETTER_JS = (
            "(function(t){var ta=document.querySelector('textarea');"
            "if(!ta) return 0;"
            "ta.focus();"
            "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
            "s.call(ta,t);"
            "ta.dispatchEvent(new Event('input',{bubbles:true}));"
            "ta.dispatchEvent(new Event('change',{bubbles:true}));"
            "return (ta.value||'').length;})(%s)")
        val_len = self.page.js(_SETTER_JS % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            self.page.send("Input.insertText", {"text": prompt})
            self.page.js(_SETTER_JS % json.dumps(prompt))

        # 等待发送按钮就绪并点击
        clicked = "no-button"
        t_deadline = time.time() + 3.0
        while time.time() < t_deadline:
            res = self._click_send()
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            # 兜底：Ctrl+Enter 或普通 Enter
            for combo in ({"modifiers": 1}, {}):
                for t in ("keyDown", "char", "keyUp"):
                    params = {"type": t, "key": "Enter", "code": "Enter",
                              "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                              "modifiers": combo.get("modifiers", 0)}
                    if t == "char":
                        params["text"] = "\r"
                        params["unmodifiedText"] = "\r"
                    self.page.send("Input.dispatchKeyEvent", params)
                time.sleep(1.0)
                try:
                    if self.page.js("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:
                    pass
        time.sleep(0.3)
        return clicked

    def _composer_unsent(self) -> str:
        """输入框里还留着什么（没发出去的附件 / 文字）；空串 = 输入框是空的。读不到时按空处理（不误判）。"""
        try:
            n = int(self.page.js(self._ATTACHED_COUNT_JS) or 0)
            t = int(self.page.js("(document.querySelector('textarea')||{value:''}).value.length") or 0)
        except Exception:  # noqa: BLE001
            return ""
        parts = []
        if n:
            parts.append("%d 个附件" % n)
        if t:
            parts.append("%d 字提示词" % t)
        return "、".join(parts)

    def _click_send(self) -> str:
        """只点当前输入框的发送按钮（不重新填字），不把点击等同于上游送达。"""
        try:
            return str(self.page.js(self._CLICK_SEND_JS))
        except Exception:  # noqa: BLE001
            return "error"

    # ---------------- 等待生成 ----------------
    def _last_attachment(self) -> dict | None:
        atts = self.attachments()
        return atts[-1] if atts else None

    def _scroll_bottom(self):
        """滚到聊天底部。muse.ai 的聊天滚动容器是内层 div（不是 document），
        虚拟列表按滚动位置渲染节点 —— 不滚到底，新消息根本不在 DOM 里。"""
        try:
            self.page.js(
                "(function(){"
                "var els=[...document.querySelectorAll('*')].filter(function(e){"
                "var s=getComputedStyle(e);"
                "return (s.overflowY==='auto'||s.overflowY==='scroll')"
                "&&e.scrollHeight>e.clientHeight+100;});"
                "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
                "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
                "var s=document.scrollingElement||document.body;"
                "s.scrollTop=s.scrollHeight;"
                "var el=document.querySelector('textarea');"
                "if(el)el.scrollIntoView({block:'end'});return 1;})()")
        except Exception:  # noqa: BLE001
            pass

    # 仅点击与本轮封面匹配的卡片。记录点击前的媒体，避免误取已有播放器和头像。
    _VIDEO_OPEN_JS = r"""(function(src, file){
      for (const card of document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-video"]')) {
        if (card.closest('form,[class*=chat-user-bubble],[class*="group/msg"]')) continue;
        const wrapper=card.querySelector('[data-hatch-video-wrapper=true]');
        const img=card.querySelector('img');
        const label=wrapper?.getAttribute('aria-label') || '';
        if (file ? label.match(/[\w.-]+\.(?:mp4|mov|webm)\b/i)?.[0]!==file :
            (!src || (wrapper?.dataset.hatchVideoPoster!==src && (img?.currentSrc||img?.src)!==src))) continue;
        const button=wrapper || img?.closest('button,[role=button]') || card.querySelector('[role=button]');
        if (!button || !card.contains(button) || button.matches(':disabled,[aria-disabled=true]')) continue;
        const before=Array.from(document.querySelectorAll('video'),v=>v.currentSrc||v.src).filter(Boolean);
        const name=button.getAttribute('aria-label')?.match(/[\w.-]+\.(?:mp4|mov|webm)\b/i)?.[0];
        button.click();
        return JSON.stringify({before,name,thread:location.pathname});
      }
      return null;
    })(%s, %s)"""
    _VIDEO_VIEWER_JS = r"""(function(){
      const lightbox=document.querySelector('[data-hatch-media-lightbox=true]');
      const boxes=lightbox ? [lightbox] : document.querySelectorAll('[role=dialog],[aria-modal=true]');
      const videos=[];
      for (const box of boxes) {
        for (const v of box.querySelectorAll('video')) {
          if (v.closest('form,[aria-hidden=true],[data-hatch-media-owner=avatar-layer],.hatch-muse-charm-view,' +
                        '[data-testid=hatch-status-panel-sliding-surface],[class*="group/msg"]')) continue;
          if (!v.error && v.videoWidth && v.videoHeight && v.getClientRects().length)
            videos.push({src:v.currentSrc||v.src,w:v.videoWidth,h:v.videoHeight});
        }
      }
      const more=lightbox?.querySelector('button[data-pel-click=media_lightbox_options_open],button[aria-label="更多选项"],button[aria-label="More options" i]');
      const canSave=!!more && !more.matches(':disabled,[aria-disabled=true]');
      const status=lightbox?.innerText||'';
      const failed=/(?:影音内容|媒体|视频)(?:无法显示|无法播放|加载失败)|无法(?:显示|加载|播放)(?:影音内容|媒体|视频)|(?:media|video) (?:is unavailable|cannot be displayed|can['’]t be displayed|failed to load)|(?:unable to|couldn['’]t|can['’]t) (?:display|load|play) (?:this )?(?:media|video)/i.test(status)
        || !!lightbox?.querySelector('video')?.error;
      const names=status.match(/[\w.-]+\.(?:mp4|webm|mov)\b/ig)||[];
      return JSON.stringify({open:boxes.length>0,lightbox:!!lightbox,canSave,failed,videos,names});
    })()"""

    def _wait_attachment(self, baseline_src: str, timeout: int, expect: str,
                         on_progress=None, base_agent_cnt: int = 0,
                         base_att_cnt: int = 0, stop_event=None, baseline_sources=None) -> dict | None:
        baseline_sources = set(baseline_sources or ()) | {baseline_src}
        # 页面卡死时默认 CDP 超时会干等很久；缩短本阶段的单次 JS 超时，尽快识别并重开。
        if hasattr(self.page, "timeout"):
            self.page.timeout = min(self.page.timeout, 30.0)
        deadline = time.time() + timeout
        t_start = time.time()
        stable_src, stable_n = "", 0
        last_txt, txt_stable = "", 0
        refusal_last, refusal_stable = "", 0
        quota_last, quota_stable = "", 0
        seen_stop = False
        cover = None
        viewer_before = None
        viewer_name = None
        viewer_thread = ""
        viewer_retries = 0
        error_since = None
        save_attempts = 0
        next_save = 0.0
        opened = False
        next_click = 0.0
        previous_state = None
        last_activity = t_start
        progress_sent = 0
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("客户端已断开连接，终止生成任务")
            time.sleep(0.6)
            if not opened:
                self._scroll_bottom()
            atts = self.attachments()
            # 只认发送前不存在的附件：历史消息里的旧成片会在懒加载/重排后冒出来，
            # 索引切片会因懒加载数量抖动而错位，按 baseline 源过滤才稳定。
            new_atts = [a for a in atts
                        if not ({a.get(k) for k in ("src", "vSrc", "iSrc", "vName") if a.get(k)}
                                & baseline_sources)]
            # 严格按期望类型挑选附件，绝不接受跨模态兜底（如将视频请求降级为图片封面）
            matching_atts = []
            for a in new_atts:
                if cover and cover.get("vName") and a.get("vName") and a.get("vName") != cover["vName"]:
                    continue
                tid = (a.get("tid") or "").lower()
                has_video = bool(a.get("hasVideo"))
                src = a.get("src") or ""
                v_src = a.get("vSrc") or ""
                if expect == "video":
                    # tid 含 "video" 不足以命中：muse 会先把 data-testid 标成
                    # ...-presentation-video，此时 <video> 可能尚未挂上，_ATT_JS 的
                    # primary = v || img 会退回封面 img，src/w/h 全是静帧。
                    # 只认真正的视频源（vSrc / hasVideo / 视频扩展名）。
                    # 2026-12-13 起新版页面在聊天里只画封面（data-hatch-video-wrapper，
                    # <video> 要点开查看器才挂载）：这类附件先收为候选，真源由查看器取。
                    is_match = (
                        has_video
                        or bool(v_src)
                        or src.endswith((".mp4", ".webm", ".mov"))
                        or bool(a.get("videoWrapper"))
                    )
                else:
                    is_match = "video" not in tid and not has_video and not src.endswith((".mp4", ".webm", ".mov"))
                if is_match:
                    matching_atts.append(a)

            att = matching_atts[-1] if matching_atts else None
            if att:
                src = att.get("src") or ""
                v_src = att.get("vSrc") or ""
                w = att.get("w", 0) or 0
                h = att.get("h", 0) or 0
                # 视频任务禁止用封面 src 冒充成品；无 vSrc 时仅接受显式视频后缀的 src
                if expect == "video":
                    check_src = v_src if v_src else (
                        src if src.endswith((".mp4", ".webm", ".mov")) else ""
                    )
                else:
                    check_src = src
                if check_src and check_src not in baseline_sources:
                    if w > 0 and h > 0:
                        return att
                    if check_src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = check_src, 0
                    if stable_n >= 1:
                        return att
            # 播放器打开后原卡片可能被卸载。继续在同一轮等待中查找，不依赖封面一直存在。
            if expect == "video" and cover is None:
                cover = next((a for a in reversed(new_atts)
                              if (a.get("tid") or "").startswith("hatch-chat-attachment-presentation-video")
                              and not a.get("vSrc") and (a.get("iSrc") or a.get("src") or a.get("vName"))), None)
                if cover:
                    cover_since = opened_at = time.time()
                    # 正常出片后 100s 内就能取到；长视频（24s 竖版编辑）渲染更慢，留 360s 缓冲，超时按「Muse 未产出」记录错误。
                    viewer_deadline = min(deadline, cover_since + 360.0)
                    poster = cover.get("iSrc") or cover.get("src") or ""
            if cover:
                opened = False
                viewer = {}
                wrong_file = False
                viewer_err = False
                try:
                    if viewer_before is not None:
                        viewer = json.loads(self.page.js(self._VIDEO_VIEWER_JS))
                        opened = viewer["open"]
                        candidates = {v["src"]: v for v in viewer["videos"] if v.get("src")
                                      and v["src"] not in viewer_before and v["src"] not in baseline_sources}
                        wrong_file = viewer_name and viewer.get("names") and viewer_name not in viewer["names"]
                        if wrong_file:
                            viewer["failed"] = True
                        if opened and len(candidates) == 1 and not wrong_file:
                            v = next(iter(candidates.values()))
                            log.info("从本轮视频查看器取得视频 %sx%s", v["w"], v["h"])
                            return {**cover, **v, "vSrc": v["src"], "iSrc": poster,
                                    "hasVideo": True, "viewerOpen": True}
                        # 部分查看器只显示文件名和静帧，播放流未挂载时从该文件的菜单保存。
                        if (not wrong_file and viewer.get("canSave") and viewer_name and save_attempts < 2
                                and time.time() >= max(opened_at + 8, next_save)):
                            save_attempts += 1
                            next_save = time.time() + 12
                            path = self._save_viewer_video(viewer_name, viewer_deadline, stop_event)
                            if path:
                                log.info("已从本轮查看器的保存菜单取回视频")
                                return {**cover, "downloadPath": path, "viewerOpen": True, "w": 0, "h": 0}
                    if not opened and time.time() >= next_click:
                        next_click = time.time() + 6.0
                        raw = self.page.js(self._VIDEO_OPEN_JS % (json.dumps(poster), json.dumps(cover.get("vName"))))
                        if raw:
                            card = json.loads(raw)
                            viewer_before = set(card["before"]) | {poster}
                            viewer_name = card.get("name")
                            thread = card.get("thread") or ""
                            if not viewer_thread and re.fullmatch(r"/thread/[a-fA-F0-9-]{16,64}", thread):
                                viewer_thread = thread
                except MuseGenerationError:
                    raise
                except Exception as exc:
                    viewer_err = True
                    log.debug("视频查看器检查失败 (%s)", type(exc).__name__)
                # 保存菜单在加载期间也会禁用。明确报错时尽快恢复，静默加载则给足缓冲时间。
                now = time.time()
                if viewer.get("lightbox") or (viewer_err and now - opened_at >= 90):
                    if on_progress and progress_sent < 75:
                        progress_sent = 75
                        try:
                            on_progress(75)
                        except Exception:
                            pass
                    error_since = (error_since or now) if viewer.get("failed") else None
                    failed = error_since is not None and now - error_since >= 2
                    stalled = now - opened_at >= 90
                    if (failed or stalled) and viewer_retries < 2 and now + 5 < viewer_deadline:
                        viewer_retries += 1
                        log.warning("视频查看器%s，第 %d 次重开同一附件，不重新生成",
                                    "显示播放错误" if failed else "加载停滞", viewer_retries)
                        self._close_viewer()
                        # 第二次恢复只刷新已确认的原会话，刷新后仍按原文件名找卡片。
                        if viewer_retries == 2 and viewer_thread and cover.get("vName"):
                            try:
                                if self.page.js("location.pathname") == viewer_thread:
                                    self.page.send("Page.reload", {"ignoreCache": True}, timeout=5)
                            except Exception as exc:
                                log.warning("原会话刷新失败 (%s)，继续核对同一视频", type(exc).__name__)
                        error_since = None
                        opened = False
                        viewer_before = None  # 重开后重新记录页面已有视频，防止把历史播放器当成结果。
                        opened_at = next_click = now + 2 * viewer_retries
                        continue
                    if not failed and now + 0.6 < viewer_deadline:
                        continue
                    reason = ("查看器文件名与本次附件不符" if wrong_file else
                              "影音内容无法显示" if failed else "查看器加载超时，未取得视频文件")
                    self._close_viewer()
                elif (viewer_before is not None and now - opened_at >= 40) or now + 0.6 >= viewer_deadline:
                    reason = ("未找到可点击的视频卡片" if viewer_before is None else
                              "弹窗内未找到唯一的新视频" if opened else "点击后未检测到播放器")
                else:
                    continue
                hint = f"https://muse.ai{viewer_thread}" if viewer_thread else "Muse 原会话"
                if not cover.get("videoSrc") and cover.get("videoReady") != "true":
                    # 页面只有封面、从未出现视频源：Muse 侧没产出视频文件，不是取回失败。
                    # 抛 MuseGenerationError 让上层记录错误（MuseVideoDeliveryError 不重试）。
                    raise MuseGenerationError(
                        f"Muse 未产出视频文件（只有封面，{reason}），请先核对原任务：{hint}")
                raise MuseVideoDeliveryError(f"视频取回失败（{reason}），未重复生成，请检查 {hint}")
            elapsed = time.time() - t_start
            cur_cnt = base_agent_cnt
            cur_txt = ""
            has_stop = False
            tail = ""
            try:
                st_raw = self.page.js("""(function(){
                    var bs=[].slice.call(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
                        .filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});
                    var lastTxt = bs.length ? (bs[bs.length-1].innerText||'').trim() : '';
                    var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                        || document.querySelector('button[aria-label*="Stop" i]')
                        || document.querySelector('button[aria-label*="停止"]'));
                    var tail = document.body ? (document.body.innerText||'').slice(-1200) : '';
                    return JSON.stringify({cnt: bs.length, txt: lastTxt, stop: hasStop, tail: tail,
                        path: location.pathname || '', href: location.href || ''});
                })()""")
                st = json.loads(st_raw) if st_raw else {}
            except Exception:
                st = {}
            tail = st.get("tail") or ""
            cur_cnt = int(st.get("cnt") or 0)
            cur_txt = st.get("txt") or ""
            has_stop = bool(st.get("stop"))
            path = st.get("path") or ""
            seen_stop = seen_stop or has_stop
            state = (cur_cnt, cur_txt, len(atts), has_stop, path)
            if previous_state is None or state != previous_state:
                last_activity = time.time()
                previous_state = state

            if on_progress:
                milestone = 25 if seen_stop else 20
                if cur_cnt > base_agent_cnt:
                    milestone = 40
                if milestone > progress_sent:
                    try:
                        on_progress(milestone)
                        progress_sent = milestone
                    except Exception:
                        pass

            if elapsed > 60.0 and cur_cnt == base_agent_cnt and self._composer_unsent():
                raise MuseGenerationError('未能确认提示词送达，已停止发送')

            if re.search(r"额度不足|积分不足|out of credits|达到上限|token limit|达到[^。！？!?\n]{0,16}上限|每周(?:视频|图片|媒体)?(?:生成)?(?:数量)?上限|video generation limit|weekly video limit", tail, re.I):
                raise MuseQuotaExhaustedError("账号额度不足")
            # A Stop button is also shown for messages never acknowledged by the gateway.
            if elapsed > 30.0 and cur_cnt == base_agent_cnt and re.search(
                    r"Still sending|Delivery not confirmed|正在发送|未确认送达", tail, re.I):
                raise MuseGenerationError(
                    "提示词未成功送达后端（Still sending / Delivery not confirmed），已停止本次请求")

            if cur_cnt > base_agent_cnt and cur_txt:
                if re.search(r'HTTP 429|too many requests|rate limit exceeded|请求过于频繁', cur_txt, re.I):
                    raise MuseGenerationError('请求过于频繁')
                if re.search(r'HTTP 403|account (?:suspended|banned|disabled)|账号已?被?封禁', cur_txt, re.I):
                    raise MuseGenerationError('账号受限')

            if cur_cnt > base_agent_cnt and cur_txt and not has_stop and not new_atts and not cover:
                # Fast-fail when Muse explicitly says this account's rolling/weekly quota is
                # exhausted (including "额度恢复后自动生成" / "每周视频生成数量上限").
                if self._media_quota_exhausted(cur_txt):
                    if cur_txt == quota_last:
                        quota_stable += 1
                    else:
                        quota_last, quota_stable = cur_txt, 0
                    if quota_stable >= 3 and elapsed > 5.0:
                        clean = self._clean_model_text(cur_txt)
                        raise MuseQuotaExhaustedError(f"账号视频/媒体额度已耗尽: {clean}")
                else:
                    quota_last, quota_stable = "", 0

            refusal_source = cur_txt if cur_cnt > base_agent_cnt else (
                tail if seen_stop and not has_stop and elapsed > 20.0 else "")
            refusal = self._media_refusal_text(refusal_source, expect)
            if refusal and not has_stop and not new_atts:
                if refusal == refusal_last:
                    refusal_stable += 1
                else:
                    refusal_last, refusal_stable = refusal, 0
                if refusal_stable >= 4 and elapsed > 8.0:
                    raise MuseModelRefusalError(f"模型未生成媒体，仅返回文本: {refusal}")
            else:
                refusal_last, refusal_stable = "", 0

            if cur_cnt > base_agent_cnt and cur_txt and not has_stop and not new_atts and not cover:
                # Media-status text can precede a real attachment; do not fail on it.
                is_media_report = self._media_status_pending(cur_txt)
                if cur_txt == last_txt:
                    txt_stable += 1
                else:
                    last_txt, txt_stable = cur_txt, 0
                if txt_stable >= 15 and elapsed > 8.0:
                    clean = self._clean_model_text(cur_txt)
                    # 页面上只剩发送前就存在的附件，模型却已收尾：Muse 把旧成片当新结果
                    # 返回了（实测同一文件冒充 5 秒成片）。30 秒仍无新附件就明确失败，
                    # 不要干等到 10 分钟总超时。
                    # 媒体报告（“核对/已生成”）后面通常还有附件挂载，给 120 秒；
                    # 其余“只回文字”30 秒就明确失败，不干等到总超时。
                    if atts and elapsed > (120.0 if is_media_report else 30.0):
                        raise MuseModelRefusalError(
                            f"模型没有生成新视频，只重复返回了页面中已有的旧媒体: {clean}")
                    if self._media_quota_exhausted(cur_txt):
                        raise MuseQuotaExhaustedError(f"账号视频/媒体额度已耗尽: {clean}")
                    if not is_media_report:
                        if self._media_service_busy(cur_txt):
                            raise MuseServiceBusyError(
                                f"Muse 媒体服务暂时不可用（上游过载/503），本次未生成媒体: {clean}")
                        raise MuseModelRefusalError(
                            f"模型未生成媒体，仅返回文本: {clean}")
            else:
                txt_stable = 0
                quota_last, quota_stable = "", 0

            # Muse accepted the click but never created a thread. Requiring a completed
            # Stop-button lifecycle, an idle page, no messages/attachments and /thread/new
            # avoids treating ordinary long video rendering as failure.
            if (expect == "video" and seen_stop and not has_stop
                    and path.rstrip("/").endswith("/thread/new")
                    and cur_cnt <= base_agent_cnt and not new_atts
                    and elapsed >= 180.0 and time.time() - last_activity >= 90.0):
                raise MuseGenerationError(
                    "Muse 未建立视频任务线程，页面在提交结束后持续无响应（已提前停止等待）")
            # 发送后页面被重置回空白新线程：消息没有落地，别在空页面上干等到总超时。
            if (not seen_stop and path.rstrip("/").endswith("/thread/new")
                    and cur_cnt <= base_agent_cnt and not atts and not has_stop
                    and elapsed >= 90.0):
                log.warning("发送后页面仍停留在空白新线程（消息未落地），已停止本次请求")
                raise MuseGenerationError(
                    "发送后页面仍停留在空白新线程（消息未落地），已停止本次请求")
        return None

    @staticmethod
    def _clean_model_text(text: str, limit: int = 240) -> str:
        clean = re.sub(r"\s+", " ", text or "").strip()
        return clean[:limit]

    _QUOTA_EXHAUSTED_RE = re.compile(
        r"(?:滚动\s*24\s*小时[^。！？!?\n]{0,40}(?:已耗尽|耗尽|已用完|用完|用尽|达到上限|上限|已满|不足|限额|耗尽周期|同一额度周期|没法|无法|不能|没能|恢复后)|"
        r"(?:视频|内置视频|图片|媒体|生成)?(?:通道|额度|配额|限额|积分)[^。！？!?\n]{0,24}(?:已耗尽|已用完|用尽|达到上限|已满|不足|仍在耗尽周期)|"
        r"额度恢复后(?:再|自动)?(?:生成|交付|重试|处理)|"
        r"(?:今日|今天|24\s*小时|每日|每天)[^。！？!?\n]{0,18}(?:额度|配额|次数|限额)[^。！？!?\n]{0,14}(?:耗尽|用完|上限|已满|不足)|"
        r"返回了?限额|仍在耗尽周期|仍在同一额度周期|没有重复探额度|不再重复探额度|"
        r"(?:本周|每周|本週|每週|每星期)[^。！？!?\n]{0,18}(?:上限|限额|用尽|用完|耗尽)|"
        r"(?:达到?|超出|超过)[^。！？!?\n]{0,12}(?:本周|每周|本週|每週|每星期)[^。！？!?\n]{0,16}(?:上限|限额)|"
        r"(?:视频|图片|媒体)(?:生成)?数量上限|"
        r"(?:rolling\s*24[\s-]*h(?:our)?|daily|24[\s-]*h(?:our)?)\s*(?:video\s*)?(?:quota|limit|allowance|credits?)\s*(?:is\s*)?(?:exhausted|reached|used\s*up|exceeded|depleted)|"
        r"quota\s*(?:is\s*)?(?:exhausted|exceeded|reached|depleted|used\s*up)|"
        r"out\s*of\s*(?:credits?|quota)|\blimit\s*reached\b|"
        r"(?:reached|hit|exceeded|used\s+up)\s+(?:your\s+|the\s+)?(?:weekly|daily|monthly)[^.\n]{0,40}\blimit\b|"
        r"\b(?:weekly|daily|monthly)\s+(?:video\s+|image\s+|generation\s+)*(?:limit|quota)\b[^.\n]{0,24}\b(?:reached|exceeded|exhausted|used\s+up|hit)\b|"
        r"upgrade\s+to\s+(?:create|generate|make)\s+more\s+(?:videos?|images?|clips?))",
        re.I,
    )

    @classmethod
    def _media_quota_exhausted(cls, text: str) -> bool:
        clean = cls._clean_model_text(text, limit=2000)
        return bool(clean and cls._QUOTA_EXHAUSTED_RE.search(clean))

    @classmethod
    def _media_status_pending(cls, text: str) -> bool:
        """A success claim can precede an attachment; it is never delivery proof."""
        if cls._media_quota_exhausted(text):
            return False
        if re.search(
                r"(?:未|没(?:有)?|无法|不能|未能)[^。！？!?\n]{0,16}(?:生成|制作|提供|完成)|"
                r"(?:生成|制作|渲染|处理)[^。！？!?\n]{0,12}(?:失败|未成功)|"
                r"\b(?:not|never|hasn['’]t|wasn['’]t|isn['’]t)\s+(?:(?:be|been|successfully)\s+){0,3}"
                r"(?:generated|created|completed|ready)|"
                r"\b(?:no|without)\s+(?:video|clip|image|picture|animation)\b"
                r"[^.\n]{0,60}\b(?:generated|created|ready)|"
                r"\b(?:failed|cannot|can['’]t|could not|couldn['’]t|unable to)\b"
                r"[^.\n]{0,60}\b(?:generat(?:e|ed|ing)|creat(?:e|ed|ing)|render|provide|video|image)\b|"
                r"\b(?:video|image|render|upload)\b[^.\n]{0,32}\bfailed\b",
                text, re.I):
            return False
        return bool(re.search(
            r"\.(?:webp|png|jpe?g|mp4|webm)|imagine_media|deliverable|"
            r"generated\s+.*image|verified\s+generated|artifact|"
            r"(?:^|[。.!！\n])\s*我?已经?按照?[^，,。.!！？?；;\n]{1,48}(?:作为|用作)"
            r"(?:第一帧|首帧)(?:参考图)?生成了?(?:视频)?(?=\s*(?:[，,。.!！；;]|$))|"
            r"^(?:核对|复核|复查|检查)[：:]|"
            r"(?:约)?\d+(?:\s*[-–~至]\s*\d+)?\s*秒[^。\n]{0,48}(?:画面|镜头|尾帧)|"
            r"尾帧[^。\n]{0,16}(?:是|为)|偏差[：:]|"
            r"本镜按纯文本(?:全新)?生成|全新生成（纯文本|"
            r"^(?:已(?:经)?(?:成功)?生成|生成好了|生成完毕|已完成|做好了)(?:[，。！\s]|$)|"
            r"(?:视频|影片|短片|图片|图像)[^。！？!?\n]{0,40}"
            r"(?:已(?:经)?(?:成功)?生成|生成(?:成功|好了|完毕|完成)|已(?:经)?完成|做好了)|"
            r"(?:已(?:经)?(?:成功)?生成|生成好了|生成完毕|已完成|做好了)"
            r"[^。！？!?\n]{0,32}(?:视频|影片|短片|图片|图像)|"
            r"\b(?:video|clip|image|picture|animation)\b[^.\n]{0,60}"
            r"\b(?:generated|created|rendered|completed|ready)\b|"
            r"\b(?:generated|created|rendered|completed)\b[^.\n]{0,32}"
            r"\b(?:video|clip|image|picture|animation)\b", text, re.I))

    # Muse's agent reports its own media-backend outages in prose, e.g.
    # "视频服务那边暂时过载了（503）" / "视频生成服务暂时不可用" / "video service is overloaded".
    _SERVICE_BUSY_RE = re.compile(
        r"(?:\b50[234]\b|过载|超载|繁忙|拥挤|"
        r"(?:服务|接口|后端|那边)[^。！？!?\n]{0,12}(?:暂时)?(?:不可用|无法使用|出错|返回(?:了)?(?:错误|不可用))|"
        r"暂时不可用|暂不可用|"
        r"\boverload(?:ed)?\b|\btemporarily unavailable\b|\bservice unavailable\b|"
        r"\b(?:service|server|backend)\b[^.\n]{0,40}\b(?:unavailable|down|busy|error)\b)",
        re.I)
    # Content/policy/region problems are not transient even if the reply also says "try again".
    _SERVICE_BUSY_EXCLUDE_RE = re.compile(
        r"国家|地区|country|region|违规|政策|policy|安全|safety|不允许|not allowed|"
        r"额度|积分|credits?\b|quota|上限|limit reached",
        re.I)

    @classmethod
    def _media_service_busy(cls, text: str) -> bool:
        """True only when the reply blames a temporary outage of Muse's media service."""
        clean = cls._clean_model_text(text, limit=2000)
        if not clean or cls._SERVICE_BUSY_EXCLUDE_RE.search(clean):
            return False
        return bool(cls._SERVICE_BUSY_RE.search(clean))

    @classmethod
    def _media_refusal_text(cls, text: str, expect: str) -> str:
        """Return only an explicit media refusal line, never an arbitrary page tail."""
        if not text:
            return ""
        patterns = [
            r"^(?:没生成成|视频没生成成功|视频未生成成功|视频生成失败)[^\n]{0,240}"
            r"(?:国家|地区|country|region)[^\n]{0,160}(?:不支持|不可用|无法|not available|unavailable|not supported)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}video[^\n]{0,160}"
            r"(?:country|region|not available|unavailable|not supported)",
        ] if expect == "video" else [
            r"^(?:图片没生成成功|图片未生成成功|图片生成失败|无法生成图片)",
            r"^(?:could not|couldn't|cannot|can't|unable to)[^\n]{0,120}image",
        ]
        for line in reversed((text or "").splitlines()):
            clean = cls._clean_model_text(line)
            if clean and any(re.search(pattern, clean, re.I) for pattern in patterns):
                return clean
        return ""

    # ---------------- 取字节 ----------------
    _EXTRACT_JS = r"""
    (async function(src, expect){
      try{
        var u = src;
        if(!u) return JSON.stringify({ok:false,err:'no-media-src'});
        var r = await fetch(u, expect==='video' ? {signal:AbortSignal.timeout(30000)} : {});
        if(!r.ok) return JSON.stringify({ok:false,err:'media-http-'+r.status});
        var b = await r.blob();
        var ab = await b.arrayBuffer();
        var bytes = new Uint8Array(ab);
        var s = '';
        for(var i=0; i<bytes.length; i+=65536){
          s += String.fromCharCode.apply(null, bytes.subarray(i, i+65536));
        }
        return JSON.stringify({ok:true, mime:b.type||'', size:b.size, url:u, b64:btoa(s)});
      }catch(e){
        return JSON.stringify({ok:false, err:String(e)});
      }
    })(%s, %s)
    """

    # ---------------- 文本 / 代码对话 ----------------
    _AGENT_TEXT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "for(var i=bs.length-1;i>=0;i--){"
        "var cs=bs[i].className||'';"
        "if(/hatch-agent-bubble-bg/.test(cs))return bs[i].innerText||'';}"
        "return '';})()"
    )
    _USER_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/chat-user-bubble/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _AGENT_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/hatch-agent-bubble-bg/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _POLL_CHAT_JS = (
        "(function(){"
        "var els=[...document.querySelectorAll('*')].filter(function(e){"
        "var s=getComputedStyle(e);"
        "return (s.overflowY==='auto'||s.overflowY==='scroll')&&e.scrollHeight>e.clientHeight+100;});"
        "els.sort(function(a,b){return b.scrollHeight-a.scrollHeight;});"
        "if(els[0])els[0].scrollTop=els[0].scrollHeight;"
        "var scope=document.querySelector('main,[class*=\"chat-scroll\"],[class*=\"hatch-chat-scroll\"]')||document.body;"
        "var bs=[].slice.call(scope.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]'))"
        ".filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});"
        "var nonEmpty=bs.filter(function(b){return ((b.innerText||'').trim().length)>0;});"
        "var txt=nonEmpty.length?(nonEmpty[nonEmpty.length-1].innerText||'').trim():'';"
        "var stop=!!(document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
        "||document.querySelector('button[aria-label*=\"Stop\" i]')"
        "||document.querySelector('button[aria-label*=\"停止\"]'));"
        "return JSON.stringify({cnt:nonEmpty.length,total:bs.length,txt:txt,stop:stop});})()"
    )

    def _agent_text(self) -> str:
        """最后一个助手气泡的文本（取不到就返回空串）。"""
        try:
            return (self.page.js(self._AGENT_TEXT_JS) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _agent_count(self) -> int:
        try:
            return int(self.page.js(self._AGENT_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _user_count(self) -> int:
        try:
            return int(self.page.js(self._USER_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _poll_chat(self) -> tuple[int, str, bool]:
        try:
            raw = self.page.js(self._POLL_CHAT_JS)
            if raw:
                d = json.loads(raw)
                return int(d.get("cnt") or 0), (d.get("txt") or "").strip(), bool(d.get("stop"))
        except Exception:
            pass
        return 0, "", False

    def studio_history(self, path=None):
        if path:
            if not re.fullmatch(r'/thread/[a-fA-F0-9-]{16,64}', path):
                raise MuseGenerationError('无效的会话地址')
            self.page.send('Page.navigate', {'url':'https://muse.ai'+path})
        last = None
        for _ in range(32):
            time.sleep(.45)
            data = json.loads(self.page.js(r"""(() => {
              const links = [...document.querySelectorAll('a[href*="/thread/"]')]
                .filter(a=>a.origin==='https://muse.ai' && /^\/thread\/[a-f0-9-]{16,64}$/i.test(a.pathname))
                .map(a=>({path:a.pathname,title:(a.innerText||a.title||'').trim().slice(0,120)}));
              const rows=[...document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]')]
                .map(b=>({role:b.className.includes('chat-user-bubble')?'user':b.className.includes('hatch-agent-bubble-bg')?'assistant':'',content:b.innerText.trim()}))
                .filter(m=>m.role&&m.content);
              return JSON.stringify({url:location.origin+location.pathname,links,rows});
            })()""") or '{}')
            if path and data.get('url') != 'https://muse.ai'+path:
                continue
            items=data.get('rows' if path else 'links')
            if items and last==items:
                return items
            last=items
        raise MuseGenerationError('未读取到官网已加载的会话，请检查登录状态或稍后重试')

    def chat_stream(self, cookies: dict, prompt: str, expires: dict | None = None,
                    timeout: int | None = None, account_id: str | None = None,
                    stop_event=None, reference_images: list[str] | None = None, studio=None):
        """发一条消息，流式 yield 增量文本。

        reference_images 非空时先把图片附件传进输入框（复用生图的参考素材管线），
        回复结束/中断后清理临时文件；纯文本调用保持原路径、零额外开销。
        """
        timeout = int(timeout or getattr(self.cfg, "chat_timeout", 300))
        self.ensure_page(cookies, expires, account_id=account_id)
        if studio and studio.get('path'):
            self.studio_history(studio['path'])
        else:
            self.reset_thread(for_chat=True)
        refs = list(reference_images or [])
        upload = self._attach_images(refs) if refs else None
        try:
            yield from self._chat_stream_turn(prompt, timeout, stop_event)
            if studio is not None:
                path = self.page.js('location.pathname') or ''
                if re.fullmatch(r'/thread/[a-fA-F0-9-]{16,64}', path):
                    studio['path'] = path
        finally:
            if upload:
                shutil.rmtree(upload["dir"], ignore_errors=True)

    def _chat_stream_turn(self, prompt: str, timeout: int, stop_event):
        base_agent, base_text, _ = self._poll_chat()
        self._send(prompt)

        t_sent = time.time()
        deadline = t_sent + timeout
        first_token_deadline = min(deadline, t_sent + 40.0)
        sent, last, stable = "", None, 0
        got_first = False

        # 1. 等待助手生成并开始吐字（高频 60ms 采样，捕获到首批增量文字瞬间 yield 出去）
        while time.time() < first_token_deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur or (cnt <= base_agent and cur == base_text):
                if time.time() - t_sent > 14.0:
                    try:
                        tail = self.page.js("document.body.innerText.slice(-500)") or ""
                    except Exception:
                        tail = ""
                    if "Still sending" in tail or "Connecting..." in tail:
                        raise MuseGenerationError("云端 VM 连接超时 (Still sending)")
                continue

            delta = cur[len(sent):] if cur.startswith(sent) else cur
            if delta:
                sent = cur
                yield delta
                last = cur
                got_first = True
                break

        if not got_first:
            raise MuseGenerationError("等待助手首字响应超时")

        # 2. 持续捕获增量文本
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.06)
            cnt, cur, has_stop = self._poll_chat()
            if not cur:
                continue

            if cur != last:
                delta = cur[len(sent):] if cur.startswith(sent) else cur
                if delta:
                    sent = cur
                    yield delta
                last, stable = cur, 0
            else:
                stable += 1
                # Stop 按钮消失说明前端生成结束；放宽至连续 10 次（约 0.6s）消抖，避免多气泡切换瞬间误断流 (#85)
                if not has_stop and stable >= 10:
                    return
                # Stop 按钮仍在时助手可能处于后台检索/多阶段思考，允许等待至 stable >= 1500（约 90s，总时长仍受 deadline 约束）(#85)
                if has_stop and stable >= 1500:
                    return

        raise MuseGenerationError("等待助手回复超时")

    def chat(self, cookies: dict, prompt: str, expires: dict | None = None,
             timeout: int | None = None, account_id: str | None = None) -> str:
        """发一条消息，返回完整回复文本（非流式）。"""
        out = ""
        for chunk in self.chat_stream(cookies, prompt, expires, timeout, account_id=account_id):
            out += chunk
        return out

    def extract_bytes(self, src: str, expect: str = "image", retries: int = 4):
        last = "未知"
        for _ in range(retries):
            raw = self.page.js(self._EXTRACT_JS % (json.dumps(src), json.dumps(expect)),
                               await_promise=True, timeout=600)
            try:
                info = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:  # noqa: BLE001
                info = {"ok": False, "err": f"解析失败 {str(raw)[:150]}"}
            if info.get("ok"):
                return base64.b64decode(info["b64"]), info.get("mime", ""), info.get("url", "")
            last = info.get("err", "未知")
            time.sleep(2)
        raise MuseGenerationError(f"未能取回生成结果: {last}")

    # ---------------- 原图（#62）----------------
    # muse.ai 2026-11-19 起聊天气泡里只画一张约 498px 宽的缩略图（blob:，usage=thumbnail），
    # 原图要等用户点开图片查看器时才经网关取回。图片任务在这里点开查看器、取更大的那张，再关掉。
    # 只对看起来是缩略图的结果做（长边 < 1000）；查看器打不开或没有更大的图就退回缩略图并记日志。
    _OPEN_VIEWER_JS = r"""(function(src){
      var img=[...document.querySelectorAll('img')].find(function(m){return (m.currentSrc||m.src||'')===src;});
      if(!img) return 'no-thumbnail';
      var box=img.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
      var b=img.closest('button,[role=button]');
      if(!b||!box||!box.contains(b)) return 'no-button';
      if(b.disabled||b.getAttribute('aria-disabled')==='true') return 'disabled';
      b.click(); return 'clicked';
    })(%s)"""
    _VIEWER_IMG_JS = r"""(function(src, minW){
      var best=null;
      document.querySelectorAll('img').forEach(function(m){
        var s=m.currentSrc||m.src||'';
        if(!s||s===src||!m.complete||!(m.naturalWidth>minW)) return;
        if(m.closest('[data-testid^="hatch-chat-attachment-presentation-"]')) return;
        var area=m.naturalWidth*m.naturalHeight;
        if(!best||area>best.area) best={src:s,w:m.naturalWidth,h:m.naturalHeight,area:area,
          dialog:!!m.closest('[role=dialog],[aria-modal=true]')};
      });
      return JSON.stringify(best);
    })(%s, %s)"""
    _CLOSE_VIEWER_JS = (
        "(function(){var t=document.activeElement||document.body;"
        "['keydown','keyup'].forEach(function(k){t.dispatchEvent(new KeyboardEvent(k,"
        "{key:'Escape',code:'Escape',keyCode:27,which:27,bubbles:true,cancelable:true}));});return 1;})()"
    )

    def _full_image_src(self, att: dict, timeout: float = 20.0) -> dict | None:
        """{src, w, h} of the full-size picture behind a chat thumbnail, or None (keep the thumbnail)."""
        src = att.get("src") or ""
        w, h = int(att.get("w") or 0), int(att.get("h") or 0)
        if not src or not w or max(w, h) >= 1000:
            return None
        try:
            opened = self.page.js(self._OPEN_VIEWER_JS % json.dumps(src))
        except Exception as exc:  # noqa: BLE001
            opened = "error: %s" % type(exc).__name__
        if opened != "clicked":
            log.warning("图片只有 %sx%s 缩略图，没能打开查看器取原图（%s），先返回缩略图", w, h, opened)
            return None
        best, stable = None, 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = self.page.js(self._VIEWER_IMG_JS % (json.dumps(src), w))
                cur = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                cur = None
            if not cur:
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
            else:
                best, stable = cur, 0
            if stable >= 2:     # the same larger picture for about a second: fully loaded
                break
        if not best:
            log.warning("查看器里没有出现比 %sx%s 更大的图片，先返回缩略图", w, h)
        return best

    _CLOSE_VIEWER_BTN_JS = (
        "(function(){var d=document.querySelector('[data-hatch-media-lightbox=true]')"
        "||document.querySelector('[role=dialog],[aria-modal=true]');"
        "if(!d)return 'none';"
        "var b=d.querySelector('button[data-pel-click=media_close],button[aria-label=\"Close\" i],"
        "button[aria-label*=\"close\" i],button[aria-label*=\"关闭\"]');"
        "if(!b)return 'no-button';b.click();return 'clicked';})()"
    )
    _DIALOG_OPEN_JS = "!!document.querySelector('[role=dialog],[aria-modal=true]')"

    def _close_viewer(self):
        """关掉媒体查看器。

        视频查看器（data-hatch-media-lightbox）只认真实按键：JS 合成的 Escape 对它无效，
        所以先点对话框里的 Close，没关掉再补一次真实 Escape 键，最后才退回旧的合成事件。
        """
        if not self.page:
            return
        try:
            state = self.page.js(self._CLOSE_VIEWER_BTN_JS)
        except Exception:  # noqa: BLE001
            state = "error"
        if state == "none":
            return
        for attempt in ("button", "key"):
            if attempt == "key":
                try:
                    for kind in ("keyDown", "keyUp"):
                        self.page.send("Input.dispatchKeyEvent",
                                       {"type": kind, "key": "Escape", "code": "Escape",
                                        "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27})
                except Exception:  # noqa: BLE001
                    pass
            deadline = time.time() + 2.0
            while time.time() < deadline:
                try:
                    if not self.page.js(self._DIALOG_OPEN_JS):
                        return
                except Exception:  # noqa: BLE001
                    return
                time.sleep(0.2)
        try:
            # Muse 视频灯箱可能忽略合成 Escape，优先用自身关闭按钮。
            video = self.page.js("""(()=>{
              const box=document.querySelector('[data-hatch-media-lightbox=true]');
              if(!box) return false;
              box.querySelector('button[data-pel-click=media_close],button[aria-label="关闭"],button[aria-label="Close" i]')?.click();
              return true;
            })()""")
            if video is True:
                time.sleep(0.3)
                if self.page.js("!!document.querySelector('[data-hatch-media-lightbox=true]')"):
                    for kind in ("keyDown", "keyUp"):
                        self.page.send("Input.dispatchKeyEvent", {"type": kind, "key": "Escape", "code": "Escape",
                                                                  "windowsVirtualKeyCode": 27})
                return
            self.page.js(self._CLOSE_VIEWER_JS)
        except Exception:  # noqa: BLE001
            pass

    def _save_viewer_video(self, name, deadline, stop_event):
        # 只操作与点击卡片文件名一致的查看器，禁止点击全局下载或其他附件的菜单。
        point = self.page.js(r"""(name=>{
          const boxes=document.querySelectorAll('[data-hatch-media-lightbox=true]');
          const box=boxes[0];
          if(boxes.length!==1 || !box.innerText.includes(name) || document.querySelector('[role=menu]')) return null;
          const more=box.querySelector('button[aria-label="更多选项"],button[aria-label="More options" i],button[data-pel-click=media_lightbox_options_open]');
          if(!more || more.matches(':disabled,[aria-disabled=true]')) return null;
          const r=more.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
          return more.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
        })(%s)""" % json.dumps(name))
        if not point or 'x' not in point:
            return None
        before = set(os.listdir(self.download_dir))
        self._click_point(point['x'], point['y'])
        clicked = self.page.js(r"""(async name=>{
          for(let i=0;i<15;i++){
            await new Promise(r=>setTimeout(r,100));
            const box=document.querySelector('[data-hatch-media-lightbox=true]');
            if(!box?.innerText.includes(name)) return false;
            const menus=[...document.querySelectorAll('[role=menu]')].filter(m=>m.getClientRects().length);
            if(menus.length!==1) continue;
            const save=[...menus[0].querySelectorAll('[role=menuitem],button,a')].find(el=>
              /^(下载|保存|保存视频|下载视频|save|download|save video|download video)$/i.test((el.innerText||el.ariaLabel||'').trim())
              && !el.matches(':disabled,[aria-disabled=true]'));
            if(save){save.click();return true;}
          }
          return false;
        })(%s)""" % json.dumps(name), await_promise=True, timeout=4)
        if clicked is not True:
            log.warning("视频查看器内未找到本次文件的保存菜单，继续等待播放源")
            return None
        return self._wait_download(before, min(deadline, time.time()+60), stop_event, name)

    # ---------------- 下载兜底 ----------------
    def _download_fallback(self, src: str, timeout: int = 180) -> str | None:
        directory = self.download_dir
        before = set(os.listdir(directory))
        # ponytail: fail closed when the selected result has no local download;
        # never click an unrelated/global button that can return the upload.
        clicked = self.page.js("""(function(src){
            var media=[...document.querySelectorAll('img,video,[data-hatch-video-wrapper=true]')]
                .find(m=>src && (m.currentSrc||m.src||m.dataset.hatchVideoPoster)===src
                    && m.closest('[data-testid^="hatch-chat-attachment-presentation-"]')
                    && !m.closest('form,[class*=chat-user-bubble],[class*="group/msg"]'));
            var node=media && media.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
            if(!node) return 'none';
            node=node.closest('[class*="group/widget-presentation"]')||node;
            var b=[...node.querySelectorAll('button,[role=button]')]
                .find(x=>/下载|保存|download/i.test(x.getAttribute('aria-label')||''));
            if(!b) return 'none';
            b.click();return 'ok';
        })(%s)""" % json.dumps(src))
        if clicked != "ok":
            return None
        return self._wait_download(before, time.time() + timeout)

    def _wait_download(self, before, deadline, stop_event=None, filename=None):
        directory = self.download_dir
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("任务已取消")
            time.sleep(0.5)
            new = [f for f in (set(os.listdir(directory)) - before)
                   if not f.endswith(".crdownload") and (not filename or f == filename)]
            if new:
                p = os.path.join(directory, max(
                    new, key=lambda f: os.path.getmtime(os.path.join(directory, f))))
                if os.path.getsize(p) > 0:
                    return p
        return None

    def _normalize_image(self, img: str) -> tuple[str, str]:
        """Normalize one reference file (image/video/audio/document) and enforce
        source, MIME, size and video-duration policy."""
        if not img:
            return "", "image/png"
        img = str(img).strip()

        def checked(data: bytes, mime: str, fallback: str = "image/png",
                    name: str = "") -> tuple[str, str]:
            mime = (mime or "").split(";", 1)[0].strip().lower()
            mime = _MIME_ALIASES.get(mime, mime)
            if mime in _GENERIC_MIMES:
                mime = (_sniff_mime(data)
                        or _MIME_ALIASES.get(mimetypes.guess_type(name)[0] or "",
                                             mimetypes.guess_type(name)[0] or "")
                        or "")
            if mime not in REFERENCE_MIME_EXT:
                raise MuseGenerationError(
                    f"参考文件类型不受支持（{mime or 'unknown'}）；"
                    "支持图片、视频(mp4/mov/webm/3gp)、音频(mp3/wav/m4a/ogg/flac/aac/opus)与 PDF/Word")
            if len(data) > MAX_REFERENCE_IMAGE_BYTES:
                raise MuseGenerationError(
                    f"单个参考素材超过 {MAX_REFERENCE_IMAGE_BYTES // _MIB} MiB 限制")
            if mime.startswith("video/"):
                seconds = _webm_duration(data) if mime == "video/webm" else _mp4_duration(data)
                if seconds is None or not math.isfinite(seconds) or seconds <= 0:
                    raise MuseGenerationError("无法确认参考视频时长，请提供带有效时长信息的 MP4/MOV/WebM/3GP 文件")
                if seconds > MAX_REFERENCE_VIDEO_SECONDS:
                    raise MuseGenerationError(
                        f"参考视频时长 {seconds:.0f} 秒，超过 {MAX_REFERENCE_VIDEO_SECONDS} 秒限制")
            return base64.b64encode(data).decode("ascii"), mime

        if img.startswith("data:"):
            head, sep, payload = img.partition(",")
            if not sep:
                raise MuseGenerationError("参考图 Data URL 格式无效")
            mime = head[5:].split(";", 1)[0]
            try:
                data = (base64.b64decode(payload.strip(), validate=True)
                        if ";base64" in head.lower()
                        else urllib.parse.unquote_to_bytes(payload))
            except (binascii.Error, ValueError) as exc:
                raise MuseGenerationError("参考图 Data URL 编码无效") from exc
            return checked(data, mime)

        if img.startswith(("http://", "https://")):
            try:
                req = urllib.request.Request(img, headers={"User-Agent": "Mozilla/5.0"})
                response = (urllib.request.urlopen(req, timeout=20)
                            if self.cfg.ref_image_private_fetch
                            else _open_public_ref_image(img))
                with response as resp:
                    declared = resp.headers.get("Content-Type")
                    mime = resp.headers.get_content_type() if declared else ""
                    data = resp.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                return checked(data, mime, name=urllib.parse.urlsplit(img).path)
            except (RefImageSafetyError, MuseGenerationError):
                raise
            except Exception as exc:
                raise MuseGenerationError(
                    f"下载远程参考图失败: {type(exc).__name__}") from exc

        # Raw Base64 contains no server-side path and remains safe in restricted mode.
        try:
            return checked(base64.b64decode(img, validate=True), "")
        except (binascii.Error, ValueError):
            pass

        if not self.cfg.ref_image_local_files:
            raise RefImageSafetyError(
                "参考图本地路径被拒绝；如确需读取服务器文件，请显式设置 "
                "MUSE2API_REF_IMAGE_LOCAL_FILES=1")
        if os.path.isfile(img):
            try:
                if os.path.getsize(img) > MAX_REFERENCE_IMAGE_BYTES:
                    raise MuseGenerationError(
                        f"单个参考素材超过 {MAX_REFERENCE_IMAGE_BYTES // _MIB} MiB 限制")
                with open(img, "rb") as f:
                    return checked(f.read(MAX_REFERENCE_IMAGE_BYTES + 1),
                                   mimetypes.guess_type(img)[0] or "", name=img)
            except MuseGenerationError:
                raise
            except Exception as exc:
                raise MuseGenerationError(
                    f"读取本地参考图失败: {type(exc).__name__}") from exc
        raise MuseGenerationError("参考图必须是 URL、Data URL、本地图片或有效 Base64")

    def _attached_count(self) -> int:
        """输入框里当前挂着的附件数；读取失败按 0 处理，避免误报。"""
        if not self.page:
            return 0
        try:
            return max(0, int(self.page.js(self._ATTACHED_COUNT_JS) or 0))
        except Exception:  # noqa: BLE001
            return 0

    def _clear_attachments(self) -> int:
        """清除聊天输入框里遗留的附件，返回清理后剩余数量（0 才算干净）。

        纯文本视频如果带着上一轮的图发出，Muse 会把那张图当首帧起幅；
        所以这里不能只点一次删除就算完，必须确认计数归零。
        """
        if not self.page:
            return 0
        end = time.time() + 3.0
        remaining = self._attached_count()
        while remaining > 0:
            try:
                self.page.js(self._CLEAR_ATTACHMENTS_JS)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.15)
            remaining = self._attached_count()
            if time.time() >= end:
                break
        if remaining == 0:
            return 0
        # 草稿附件可能跟着线程存在：强制开新线程再验一次。
        try:
            if self._wait_new_thread_ready(timeout=15.0):
                # 草稿附件可能在页面就绪后才被前端恢复，留一个稳定窗口再确认。
                time.sleep(0.5)
                remaining = self._attached_count()
                if remaining == 0:
                    return 0
        except Exception:  # noqa: BLE001
            pass
        return remaining

    # 新版 muse 页面已没有 hatch-composer-placeholder-overlay，也不包 <form>：
    # 输入框所在容器是 textarea 往上第二层，附件的「Remove attachment」按钮在那里。
    # 旧结构（overlay / form）优先，新结构从 textarea 逐级向上找最近的一层。
    _COMPOSER_ROOTS_JS = """
        function __composerRoots(){
            var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
            var legacy = null;
            if (ov) {
                legacy = ov.closest('form') ||
                    (ov.parentElement && ov.parentElement.parentElement && ov.parentElement.parentElement.parentElement) || null;
            }
            if (legacy) return [legacy];
            var ta = document.querySelector('textarea');
            if (!ta) return [];
            var form = ta.closest('form');
            if (form) return [form];
            var out = [], el = ta.parentElement;
            for (var i = 0; i < 6 && el && el !== document.body; i++) { out.push(el); el = el.parentElement; }
            return out;
        }
    """

    _FILE_INPUT_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
        if (!inputs.length) return null;
        function score(inp) {
            var accept = (inp.getAttribute('accept') || '').toLowerCase();
            var s = /image|video/.test(accept) ? 10 : (accept ? 0 : 5);
            if (inp.multiple) s += 1;
            return s;
        }
        var roots = __composerRoots();
        var scoped = [];
        for (var r of roots) {
            scoped = scoped.concat(inputs.filter(function(x){ return r.contains(x); }));
        }
        if (scoped.length) {
            scoped.sort(function(a, b){ return score(b) - score(a); });
            return scoped[0];
        }
        // 新版页面可能把上传控件挂在 composer 之外（固定在 body 末尾等），
        // 兜底全局查找：优先 accept 图片/视频，其次离 textarea 最近的。
        var ta = document.querySelector('textarea');
        function dist(inp) {
            if (!ta) return 999;
            var cur = inp, depth = 0;
            while (cur && depth < 60) {
                if (cur.contains(ta)) return depth;
                cur = cur.parentElement; depth++;
            }
            return 999;
        }
        inputs.sort(function(a, b){
            var d = score(b) - score(a);
            return d !== 0 ? d : dist(a) - dist(b);
        });
        return inputs[0];
    })()"""

    _UPLOAD_DIAGNOSTIC_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var ta = document.querySelector('textarea');
        var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
        var roots = __composerRoots();
        var buttons = Array.from(document.querySelectorAll('button,[role=button],label')).map(function(b){
            return (b.getAttribute('aria-label') || b.getAttribute('title') || b.textContent || '').trim();
        }).filter(Boolean).slice(0, 8);
        return JSON.stringify({
            ready: document.readyState,
            path: location.pathname,
            textarea: !!ta,
            roots: roots.length,
            files: inputs.map(function(x){
                return {accept: x.getAttribute('accept') || '', multiple: !!x.multiple};
            }),
            buttons: buttons
        });
    })()"""

    _ATTACHED_COUNT_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var rx = /remove\\s*attachment|移除附件|删除附件/i;
        var bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
        function pick(scope) {
            return Array.from(scope.querySelectorAll('button,[role=button]')).filter(function(b){
                var label = (b.getAttribute('aria-label') || '') + ' ' + (b.textContent || '');
                return rx.test(label) && !b.closest(bubble);
            });
        }
        var roots = __composerRoots();
        for (var r of roots) {
            var n = pick(r).length;
            if (n) return n;
        }
        // 已定位到输入框时，不把页面其他区域的删除按钮算作参考素材。
        return roots.length ? 0 : pick(document).length;
    })()"""

    _CLEAR_ATTACHMENTS_JS = "(function(){" + _COMPOSER_ROOTS_JS + """
        var rx = /remove\\s*attachment|移除附件|删除附件/i;
        var bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
        function pick(scope) {
            return Array.from(scope.querySelectorAll('button,[role=button]')).filter(function(b){
                var label = (b.getAttribute('aria-label') || '') + ' ' + (b.textContent || '');
                return rx.test(label) && !b.closest(bubble);
            });
        }
        var roots = __composerRoots();
        var targets = [];
        roots.forEach(function(r){ targets = targets.concat(pick(r)); });
        if (!roots.length) targets = pick(document);
        targets.forEach(function(b){ b.click(); });
        Array.from(document.querySelectorAll('input[type="file"]')).forEach(function(inp){ inp.value = ''; });
        return targets.length;
    })()"""

    _UPLOAD_CONTROL_WAIT_SECONDS = 8.0

    def _upload_diagnostic(self) -> str:
        try:
            raw = self.page.js(self._UPLOAD_DIAGNOSTIC_JS)
            if isinstance(raw, str) and raw:
                try:
                    data = json.loads(raw)
                except ValueError:
                    return raw[:400]
                return json.dumps(data, ensure_ascii=False, separators=(",", ":"))[:400]
        except Exception as exc:  # noqa: BLE001
            return f"diagnostics unavailable: {type(exc).__name__}"
        return "diagnostics unavailable"

    def _set_input_files(self, paths: list[str]):
        """用 CDP 直接把磁盘文件交给上传控件（大视频不再经 base64 注入页面）。

        上传控件可能晚于 textarea 挂载，或在 composer 外层/全局；轮询等待并
        全局兜底，避免刚进入页面就误报「找不到上传控件」。
        """
        deadline = time.monotonic() + self._UPLOAD_CONTROL_WAIT_SECONDS
        object_id = None
        last_error = ""
        while True:
            try:
                res = self.page.send("Runtime.evaluate", {
                    "expression": self._FILE_INPUT_JS, "returnByValue": False})
                object_id = (res.get("result", {}).get("result", {}) or {}).get("objectId")
                last_error = ""
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
            if object_id or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        if not object_id:
            suffix = f"；{last_error}" if last_error else ""
            raise MuseGenerationError(
                f"找不到上传控件，已停止生成{suffix}（诊断：{self._upload_diagnostic()}）")
        try:
            self.page.send("DOM.setFileInputFiles",
                           {"files": paths, "objectId": object_id}, timeout=60)
        except Exception as exc:
            raise MuseGenerationError(
                f"上传控件无法接收文件，已停止生成（{type(exc).__name__}: {exc}）") from exc

    def _attach_images(self, image_data: list[str]) -> dict | None:
        """逐个附加参考素材（图片/视频/音频/文档），并确认全部进入输入框。

        返回 {"dir": 临时目录, "hashes": 素材 sha256 集合}；调用方在生成结束后
        删除临时目录（Chromium 在发送时才读取文件内容），并用 hashes 防止把
        刚上传的素材当成生成结果交付。
        """
        if len(image_data) > MAX_REFERENCE_IMAGES:
            raise MuseGenerationError(f"参考素材最多 {MAX_REFERENCE_IMAGES} 个")
        files = []
        total_bytes = 0
        for index, value in enumerate(image_data):
            if not value:
                continue
            b64, mime = self._normalize_image(value)
            if not b64:
                raise MuseGenerationError(f"第 {index + 1} 个参考素材读取失败，已停止生成")
            try:
                data = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise MuseGenerationError(f"第 {index + 1} 个参考素材编码无效") from exc
            total_bytes += len(data)
            if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
                raise MuseGenerationError(
                    f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // _MIB} MiB 限制")
            files.append((index + 1, data, mime))
        if not files:
            return None

        remaining = self._clear_attachments()
        if remaining:
            raise MuseGenerationError(
                f"输入框里仍残留 {remaining} 个历史附件，无法确认本次上传的素材顺序，已停止生成")
        # Snap Chromium cannot read the host's /tmp; profile_dir is shared with it.
        os.makedirs(self.cfg.profile_dir, exist_ok=True)
        upload_dir = tempfile.mkdtemp(prefix="muse2api-refs-", dir=self.cfg.profile_dir)
        hashes = set()
        file_paths = []
        try:
            for index, data, mime in files:
                path = os.path.join(
                    upload_dir, f"reference_{index}{REFERENCE_MIME_EXT.get(mime, '.bin')}")
                with open(path, "wb") as f:
                    f.write(data)
                hashes.add(hashlib.sha256(data).hexdigest())
                file_paths.append(path)
        except Exception as e:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise MuseGenerationError("附加参考素材失败，已停止生成") from e

        try:
            # A remove button proves attachment presence, not upstream processing success.
            # Wait for each file to mount before feeding the next one so rapid consecutive
            # DOM.setFileInputFiles calls do not overwrite React's in-flight upload state.
            deadline = time.monotonic() + max(30.0, 15.0 * len(file_paths))
            attached_count = 0
            for expected, path in enumerate(file_paths, 1):
                try:
                    self._set_input_files([path])
                except MuseGenerationError:
                    raise
                except Exception as e:
                    raise MuseGenerationError("附加参考素材失败，已停止生成") from e
                retry_at = time.monotonic() + 8.0
                retried = False
                while time.monotonic() < deadline:
                    attached_count = int(self.page.js(self._ATTACHED_COUNT_JS) or 0)
                    if attached_count >= expected:
                        break
                    if not retried and time.monotonic() >= retry_at:
                        retried = True
                        try:
                            self._set_input_files([path])
                        except MuseGenerationError:
                            raise
                        except Exception as e:
                            raise MuseGenerationError("附加参考素材失败，已停止生成") from e
                    time.sleep(0.3)
                else:
                    raise MuseGenerationError(
                        f"参考素材上传未确认（{attached_count}/{len(file_paths)}），已停止生成")
                if expected < len(file_paths):
                    time.sleep(0.25)
            time.sleep(0.5)
            return {"dir": upload_dir, "hashes": hashes}
        except Exception:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise

    def _attach_image(self, image_data: str):
        """Backward-compatible single-reference wrapper."""
        self._attach_images([image_data])
    # ---------------- 主流程 ----------------
    def generate(self, cookies: dict, prompt: str, expect: str = "image",
                 timeout: int = 240, expires: dict | None = None, account_id: str | None = None,
                 on_progress=None, reference_image: str | None = None,
                 reference_images: list[str] | None = None,
                 stop_event=None) -> dict:
        deadline = time.monotonic() + timeout
        self.ensure_page(cookies, expires, account_id=account_id)
        self.reset_thread(for_chat=False)
        self._scroll_bottom()
        refs = list(reference_images or ([] if not reference_image else [reference_image]))
        if refs:
            upload = self._attach_images(refs)
        else:
            remaining = self._clear_attachments()
            if remaining:
                raise MuseGenerationError(
                    f"输入框里仍残留 {remaining} 个历史附件，已停止生成，避免把旧参考图当成本次素材")
            upload = None
        try:
            return self._generate_attached(prompt, expect, deadline, on_progress,
                                           stop_event, (upload or {}).get("hashes") or set())
        finally:
            if upload:
                shutil.rmtree(upload["dir"], ignore_errors=True)

    def _generate_attached(self, prompt: str, expect: str, deadline: float,
                           on_progress, stop_event, upload_hashes: set) -> dict:
        atts_before = self.attachments()
        baseline_sources = {a.get(k) for a in atts_before for k in ("src", "vSrc", "iSrc", "vName") if a.get(k)}
        base = atts_before[-1] if atts_before else {}
        baseline_src = base.get("src") or ""
        base_agent_cnt = self._agent_count()
        if time.monotonic() >= deadline:
            raise MuseGenerationError("任务准备超时，已停止发送")
        if self._send(prompt) not in ("clicked", "enter-sent"):
            raise MuseGenerationError("提示词发送未确认，已停止生成")
        os.makedirs(self.cfg.media_dir, exist_ok=True)
        # 页面若把刚上传的素材渲染成"结果"，按哈希识别出来并继续等待真正的成品
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("任务已取消")
            att = self._wait_attachment(
                baseline_src, max(0, deadline - time.monotonic()), expect, on_progress=on_progress,
                base_agent_cnt=base_agent_cnt, base_att_cnt=len(atts_before),
                stop_event=stop_event, baseline_sources=baseline_sources
            )
            if not att:
                self._debug_dump("no-attachment")
                raise MuseGenerationError("等待生成超时，未出现新的生成结果")

            data = mime = url = None
            selected_src = (att.get("vSrc") if expect == "video" else None) or att.get("src") or ""
            out_w, out_h = att.get("w"), att.get("h")
            full = self._full_image_src(att) if expect == "image" else None
            if full:
                try:
                    data, mime, url = self.extract_bytes(full["src"], expect=expect)
                    out_w, out_h = full["w"], full["h"]
                    log.info("取到原图 %sx%s（聊天里的缩略图 %sx%s）", full["w"], full["h"], att.get("w"), att.get("h"))
                except Exception:  # noqa: BLE001
                    data = mime = url = None
                    log.warning("原图读取失败，改用缩略图")
                self._close_viewer()
            path = att.get("downloadPath")
            try:
                if not data and not path:
                    data, mime, url = self.extract_bytes(selected_src, expect=expect)
            except Exception:  # noqa: BLE001
                self._debug_dump("extract-fail")
                if att.get("viewerOpen") and att.get("vName") and time.monotonic() < deadline:
                    try:
                        path = self._save_viewer_video(att["vName"], time.time() + deadline - time.monotonic(), stop_event)
                    except MuseGenerationError:
                        raise
                    except Exception as exc:
                        log.warning("查看器保存失败 (%s)", type(exc).__name__)
            finally:
                # 播放器打开着是为了让 video 挂载；blob 取完再关，避免 revoke 后取不到。
                if att.get("viewerOpen"):
                    self._close_viewer()

            digest = hashlib.sha256(data).hexdigest() if data else ""
            if data and digest in upload_hashes:
                log.warning("命中的附件是本次上传的参考素材，忽略并继续等待: %s", selected_src[:80])
                baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc", "vName") if att.get(k)}
                time.sleep(0.1)
                continue
            if data and digest in self._delivered_hashes:
                log.warning("命中的是之前已交付过的媒体，忽略并继续等待新结果: %s", selected_src[:80])
                baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc", "vName") if att.get(k)}
                time.sleep(0.1)
                continue

            if data:
                if expect == "video":
                    detected = _sniff_mime(data)
                    mime = detected or mime or ""
                    if not mime.startswith("video/") or (att.get("viewerOpen") and not detected):
                        raise MuseGenerationError("视频附件内容不是可识别的视频，已拒绝交付")
                ext = self._pick_ext(mime, url, expect)
                name = f"{uuid.uuid4().hex}{ext}"
                dst = os.path.join(self.cfg.media_dir, name)
                with open(dst, "wb") as f:
                    f.write(data)
                kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
                if expect == "video" and kind != "video":
                    raise MuseGenerationError(f"期望生成视频，但提取成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
                self._remember_delivered(digest)
                return {"path": dst, "filename": name, "size": len(data), "ext": ext, "mime": mime,
                        "kind": kind,
                        "via": "blob", "attachment": att.get("tid"),
                        "w": out_w, "h": out_h}

            # 关闭查看器后 blob 可能已失效，下载按钮仍在原卡片上。
            download_src = att.get("iSrc") if att.get("viewerOpen") else selected_src
            if not path:
                path = self._download_fallback(download_src, timeout=min(180, max(0, deadline - time.monotonic())))
            if not path:
                if expect == "video":
                    raise MuseVideoDeliveryError("已发现视频，但读取与下载均未成功，未重新提交生成")
                raise MuseGenerationError("已生成但未能取回文件")
            with open(path, "rb") as f:
                if expect == "video":
                    if not (_sniff_mime(f.read(64)) or "").startswith("video/"):
                        raise MuseGenerationError("下载的文件不是视频，已拒绝交付")
                    f.seek(0)
                digest = hashlib.sha256(f.read()).hexdigest()
            if digest in upload_hashes:
                os.remove(path)
                log.warning("下载到的文件是本次上传的参考素材，忽略并继续等待")
                baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc", "vName") if att.get(k)}
                time.sleep(0.1)
                continue
            if digest in self._delivered_hashes:
                os.remove(path)
                log.warning("下载到的是之前已交付过的媒体，忽略并继续等待新结果")
                baseline_sources |= {att.get(k) for k in ("src", "vSrc", "iSrc", "vName") if att.get(k)}
                time.sleep(0.1)
                continue
            ext = os.path.splitext(path)[1].lower() or ".bin"
            name = f"{uuid.uuid4().hex}{ext}"
            dst = os.path.join(self.cfg.media_dir, name)
            shutil.move(path, dst)
            kind = "video" if ext in (".mp4", ".webm", ".mov") else "image"
            if expect == "video" and kind != "video":
                raise MuseGenerationError(f"期望生成视频，但下载成品类型为图片 ({ext})，拒绝以图片冒充视频交付")
            self._remember_delivered(digest)
            return {"path": dst, "filename": name, "size": os.path.getsize(dst), "ext": ext, "mime": "",
                    "kind": kind,
                    "via": "download", "attachment": att.get("tid"),
                    "w": att.get("w"), "h": att.get("h")}
        raise MuseGenerationError("页面只返回了本次上传的参考素材，未出现新的生成结果")

    @staticmethod
    def _pick_ext(mime: str, url: str, expect: str) -> str:
        m = (mime or "").lower()
        for key, ext in (("mp4", ".mp4"), ("webm", ".webm"), ("quicktime", ".mov"), ("png", ".png"),
                         ("jpeg", ".jpg"), ("jpg", ".jpg"), ("webp", ".webp"),
                         ("gif", ".gif")):
            if key in m:
                return ext
        for e in (".mp4", ".webm", ".png", ".jpg", ".webp"):
            if e in (url or "").lower():
                return e
        return ".mp4" if expect == "video" else ".png"

    def _debug_dump(self, tag: str):
        try:
            info = self.page.js(
                "JSON.stringify({atts:[...document.querySelectorAll('" + ATT_SEL + "')]"
                ".map(function(a){var m=a.querySelector('img,video');return {"
                "tid:a.getAttribute('data-testid'),"
                "src:m?(m.currentSrc||m.src||'').slice(0,60):''};}),"
                "buttons:[...document.querySelectorAll('button,[role=button]')]"
                ".filter(b=>b.offsetParent!==null)"
                ".map(b=>b.getAttribute('aria-label')||b.innerText.trim().slice(0,20))"
                ".filter(Boolean).slice(-40),"
                "agentHtml:(()=>{var bs=[...document.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]')]"
                ".filter(b=>/hatch-agent-bubble-bg/.test(b.className||''));"
                "return bs.length?(bs[bs.length-1].outerHTML||'').slice(0,6000):'';})(),"
                "dialogs:[...document.querySelectorAll('[role=dialog],[aria-modal=true]')].length,"
                "tail:document.body.innerText.slice(-500)})")
            with open(os.path.join(self.cfg.data_dir, f"debug-{tag}.json"), "w",
                      encoding="utf-8") as f:
                f.write(str(info))
        except Exception:  # noqa: BLE001
            pass
