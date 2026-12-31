"""muse2api — 把 Muse(muse.ai) 网页免费账号的对话/生图/生视频额度反代成 API。

OpenAI 兼容:
  POST /v1/chat/completions          （文本 / 代码对话，支持 stream，可接 Codex）
  POST /v1/images/generations
  POST /v1/videos  +  GET /v1/videos/{task_id}
  GET  /v1/models
  GET  /v1/media/{name}

管理（前端账号池管理页面在 GET /）:
  GET    /admin/status
  GET    /admin/accounts
  POST   /admin/accounts            （单条 / 批量文本 / 批量数组）
  PATCH  /admin/accounts/{id}       （改标签、启用/禁用）
  DELETE /admin/accounts/{id}
  POST   /admin/accounts/{id}/test  （真实打开 muse.ai 验证会话是否有效）
  POST   /admin/accounts/{id}/relogin
  GET    /admin/tasks               （任务记录）
  DELETE /admin/tasks/{id}  |  POST /admin/tasks/clear
  GET    /admin/media  |  POST /admin/media/delete  |  DELETE /admin/media/{name}
  GET    /admin/extension           （浏览器扩展 zip，用来取 cookie）
  GET    /admin/cookie-helper       （命令行取 cookie 脚本，进阶）
"""
from __future__ import annotations

from typing import Any

import asyncio
import muse_session
import copy
from contextlib import contextmanager
import base64
import collections
import binascii
import io
import hashlib
import json
import logging
import os
import re
import queue
import subprocess
import threading
import time
import uuid
import zipfile

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from pydantic import model_validator, BaseModel, Field, SecretStr, field_validator

from config import CFG, apply_system_proxy

# 默认网络跟随 Windows 系统代理（与浏览器一致）；账号单独配置代理时仍以账号代理为准。
# 某些网络直连 muse.ai 会 TLS 握手超时，只有浏览器/PowerShell 因走系统代理而正常。
apply_system_proxy()
from engine import (ESSENTIAL_COOKIES, MAX_REFERENCE_IMAGE_BYTES,
                    MAX_REFERENCE_IMAGES, MAX_REFERENCE_TOTAL_BYTES,
                    REFERENCE_MIME_EXT, MuseAuthError, MuseEngine, MuseGenerationError,
                    MuseModelRefusalError, RefImageSafetyError, reference_kind)
from engine import (MuseProxyError, MuseQuotaExhaustedError, MuseServiceBusyError,
                    MuseSessionUnavailable, MuseVideoDeliveryError)
import shutil
from store import (
    _write, _LOCK,
    EPHEMERAL_AUTH_COOKIES,
    Store,
    account_expiry,
    clean_auth_cookies,
    min_expiry,
    provider_of,
    site_url_of,
)
from group_chat import install_groups
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from proxy import normalize_server, request_proxy_context, split_proxy_url
from thumbnails import (VIDEO_FORMATS, ThumbnailUnavailable, clear_thumbnail,
                        source_version, video_thumbnail)
from login_manager import LoginManager
from account_browser import AccountBrowserManager
from upstreams import register_upstreams
from usage_stats import UsageMiddleware, UsageStats
from community import CommunityClient, CommunityError

import sys
log = logging.getLogger("muse2api")

log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)

CFG.ensure_dirs()
app = FastAPI(title="muse2api", version="1.6.17")

# Cookie 助手脚本从 muse.ai 页面发起导入请求，需要放行该来源；
# 浏览器扩展从 chrome-extension:// 发起，也一并放行。
#
# 这里直接放行所有来源：本服务用 Bearer Key 鉴权、不依赖 Cookie，
# 放行来源不会带来越权风险；反之如果把来源限死，浏览器端的智能体
# （Open WebUI / LobeChat / 各种 Web 客户端）会被 CORS 拦住用不了。
_origins = [o.strip() for o in (CFG.cors_origins or "").split(",") if o.strip()]
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

app.add_middleware(CORSMiddleware,
                   allow_origins=["*"],
                   allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["*"],
                   expose_headers=["*"],
                   max_age=600)

store = Store(CFG)
engine = MuseEngine(CFG)
engine.proxy_resolver = lambda aid: (store.get_account(aid) or {}).get("proxy")
LOGIN = LoginManager(CFG, store)
ADMIN_BROWSERS = AccountBrowserManager(CFG, store, engine)
USAGE = UsageStats(os.path.join(CFG.data_dir, "usage.json"))
COMMUNITY = CommunityClient()
app.add_middleware(UsageMiddleware, stats=USAGE)


class ConcurrencyLock:
    """多账号并发调度锁。
    由 CFG.max_concurrency 限制最大并发槽位；
    同时提供与标准 Lock 兼容的 acquire / release / locked 接口，
    确保向下兼容历史单锁断言与管理端操作。"""
    def __init__(self, limit: int = 2):
        self.limit = max(1, limit)
        self._sem = threading.Semaphore(self.limit)
        self._count_lock = threading.Lock()
        self._active_count = 0

    def acquire(self, blocking: bool = True, timeout: float | None = -1) -> bool:
        if timeout is None:
            timeout = -1
        if timeout < 0:
            ok = self._sem.acquire(blocking=blocking)
        else:
            ok = self._sem.acquire(blocking=blocking, timeout=timeout)
        if ok:
            with self._count_lock:
                self._active_count += 1
        return ok

    def release(self):
        with self._count_lock:
            if self._active_count > 0:
                self._active_count -= 1
        self._sem.release()

    def locked(self) -> bool:
        with self._count_lock:
            return self._active_count > 0

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class AccountPoolManager:
    """同账号串行，自动请求取得并发槽位后再选空闲账号。显式绑定不会漂移。"""
    def __init__(self, store_instance):
        self.store = store_instance
        self.busy_accounts: set[str] = set()
        self.cond = threading.Condition()

    def acquire(self, account_id: str | None, timeout: float | None = 60.0,
                record_use=True, *, exclude=(), cancel=None) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.cond:
            while True:
                if cancel and cancel.is_set():
                    raise MuseGenerationError("已停止")
                account = self.store.pick_account(expected=account_id, record_use=record_use,
                                                  exclude=self.busy_accounts.union(exclude))
                if account:
                    self.busy_accounts.add(account["id"])
                    return account
                if not self.store.pick_account(expected=account_id, record_use=False, exclude=exclude):
                    raise MuseAuthError("账号未启用、已暂停或登录失效，请在账号列表查看诊断")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise MuseGenerationError("等待账号空闲超时")
                self.cond.wait(timeout=min(remaining or 1, 1))

    def release(self, account_id: str | None):
        if not account_id:
            return
        with self.cond:
            self.busy_accounts.discard(account_id)
            self.cond.notify_all()


GEN_LOCK = ConcurrencyLock(limit=CFG.max_concurrency)
ACCOUNT_POOL = AccountPoolManager(store)
IMAGE_TASK_LOCK = threading.Lock()
QUEUE_POLICY = QueuePolicy(os.path.join(CFG.data_dir, "generation-queue.json"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _bind_account_proxy(account: dict):
    """Pin the selected account's route for the whole operation, including retries."""
    if hasattr(engine, "_ensure_local"):
        engine._ensure_local().proxy_snapshot = copy.deepcopy(account.get("proxy")) or None


def _clear_account_proxy():
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            del local.proxy_snapshot


def _account_proxy(account: dict):
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            return local.proxy_snapshot
    return account.get("proxy")


def _diagnose(aid, action, exc, *, hold_rate_limit=True):
    text = str(exc)
    match = re.search(r'\b(?:HTTP(?:/\d(?:\.\d)?)?\s*[:=]?\s*|status(?:_code)?\s*[:=]\s*)([45]\d\d)\b|^([45]\d\d)\b', text, re.I)
    status = int(match[1] or match[2]) if match else getattr(getattr(exc, 'response', None), 'status_code', None)
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    hold = invalid = False
    if status == 403 or re.search(r'account (?:suspended|banned|disabled)|账号已?被?封禁|账号受限', text, re.I):
        message, hold = '访问受限，请在官网确认账号状态', True
    elif status == 429 or re.search(r'too many requests|rate limit|请求过于频繁', text, re.I):
        if hold_rate_limit:
            message, hold = '请求受限，等待下周复核', True
        else:
            message = '请求受限，本次未暂停账号'
    elif isinstance(exc, MuseQuotaExhaustedError) or re.search(r'quota (?:exceeded|exhausted)|额度(?:不足|已耗尽)', text, re.I):
        message, hold = '额度不足，等待下周复核', True
    elif isinstance(exc, MuseAuthError) or status == 401:
        message, invalid = '会话认证失败，需手动更新登录状态', True
    elif isinstance(exc, MuseProxyError):
        message = '网络连接失败，检查网络设置'
    elif isinstance(exc, MuseServiceBusyError) or status == 503:
        message = '上游服务繁忙，本次未重试'
    elif isinstance(exc, MuseModelRefusalError):
        message = '上游未生成媒体，请检查请求内容'
    elif isinstance(exc, MuseVideoDeliveryError):
        message = '视频交付未确认，请先在官网核对任务'
    elif '未读到有效周额度' in text:
        message = '未读到有效周额度，保持原状态'
    elif isinstance(exc, MuseGenerationError):
        # 具体原因（含原会话链接）比统一兜底更有用，不能在这里吞掉；
        # 放在 TimeoutError 之前，避免“查看器加载超时”被改写成泛化的超时提示。
        message = text.strip() or '未能确认上游结果，请检查会话和任务状态'
    elif isinstance(exc, TimeoutError) or re.search('超时|timeout', text, re.I):
        message = '请求超时，请先核对原任务状态'
    else:
        message = '未能确认上游结果，请检查会话和任务状态'
    store.report(aid, action, message, status=status, hold=hold, invalid=invalid)
    return message


def _save_quota(aid, q):
    used = q.get('weekly_used_pct')
    if not q.get('found') or type(used) not in (int, float) or not 0 <= used <= 100:
        raise MuseGenerationError('未读到有效周额度，保持原状态')
    q['checked_at'] = int(time.time())
    store.report(aid, '额度', f'周用量已用 {used}%', hold=used >= 100, quota=q)


@contextmanager
def _account_operation(aid: str, action='会话检测', *, review=False):
    """Maintenance and settings share the same account lease as generation."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "账号不存在")
        if not store.available(account, review=review):
            raise HTTPException(409, '账号未启用、已暂停或登录失效，请查看诊断')
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再试")
        ACCOUNT_POOL.busy_accounts.add(aid)
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    except HTTPException:
        raise
    except Exception as exc:
        message = _diagnose(aid, action, exc)
        raise HTTPException(502, message) from exc
    finally:
        try:
            engine.close_current_page()
        finally:
            _clear_account_proxy()
            ACCOUNT_POOL.release(aid)


# ------------------------- OpenAI 风格的错误响应 -------------------------
# 各类智能体基本都按 OpenAI 的 {"error": {"message": ...}} 取错误信息；
# FastAPI 默认返回的是 {"detail": ...}，客户端会读不到原因、只显示"未知错误"。
# 所以 /v1/* 统一转成 OpenAI 格式，管理接口保持原样（前端依赖 detail）。
def _err_type(status: int) -> str:
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": str(exc.detail),
                               "type": _err_type(exc.status_code),
                               "param": None, "code": exc.status_code}},
            headers=getattr(exc, "headers", None))
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    # Never echo user-supplied proxy credentials in validation errors.
    errors = [{k: v for k, v in error.items() if k not in ("input", "ctx")}
              for error in exc.errors()]
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=422, content={"error": {
            "message": "请求参数校验失败：" + str(errors)[:400],
            "type": "invalid_request_error", "param": None, "code": 422}})
    return JSONResponse(status_code=422, content={"detail": errors})

MODELS = [
    {"id": "muse-spark", "object": "model", "owned_by": "muse",
     "description": "Muse Spark —— 文本 / 代码对话（网页免费额度，支持流式）"},
    {"id": "muse-image", "object": "model", "owned_by": "muse",
     "description": "Muse Image —— 文生图 / 图像编辑（网页免费额度）"},
    {"id": "muse-video", "object": "model", "owned_by": "muse",
     "description": "Muse Video —— 文生视频 / 图生视频（网页免费额度）"},
    # Meta 2026-12-16 发布的 Muse Video 2 / Image 2（官方 API 名）。网页按 agent 自动路由，
    # 这两个名字与 muse-image / muse-video 走同一条网页通道，方便按官方模型名配置的客户端直接用。
    {"id": "muse-image-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Image 2 —— 文生图 / 多图参考编辑，文字渲染更好（网页自动路由，等同 muse-image）"},
    {"id": "muse-video-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Video 2 —— 4–30 秒、6 种画幅、原生音画同步，支持视频编辑 / 续拍（网页自动路由，等同 muse-video）"},
]

# 下游（Codex / Cline / 各种客户端）习惯按 OpenAI、Anthropic 的名字传模型，
# 这里统一映射到 muse 的真实能力上。
#
# 说明：muse.ai 网页是自动路由的 agent，对外**没有可枚举的模型清单**，
# 能稳定调用的就是三条真实能力 —— Muse Spark（语言/代码）、
# Muse Image（生图）、Muse Video（生视频）。别名只是让下游不用改配置。
MODEL_ALIASES = {
    # ---- 文本 / 代码 → muse-spark ----
    "muse-text": "muse-spark", "muse-chat": "muse-spark", "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark", "gpt-4": "muse-spark", "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark", "gpt-4o-mini": "muse-spark", "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark", "gpt-5": "muse-spark", "gpt-5-codex": "muse-spark",
    "o1": "muse-spark", "o1-mini": "muse-spark", "o3": "muse-spark",
    "o3-mini": "muse-spark", "o4-mini": "muse-spark",
    "codex": "muse-spark", "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark", "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-7-sonnet": "muse-spark", "claude-sonnet-4": "muse-spark",
    "claude-opus-4": "muse-spark", "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "deepseek-chat": "muse-spark", "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark", "qwen-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark", "gemini-2.5-flash": "muse-spark",
    # ---- 生图 → muse-image ----
    "muse-img": "muse-image", "dall-e": "muse-image", "dall-e-3": "muse-image",
    "gpt-image-1": "muse-image", "flux": "muse-image", "midjourney": "muse-image",
    "muse-image-2": "muse-image", "muse-image-2.0": "muse-image", "muse-image2": "muse-image",
    # ---- 生视频 → muse-video ----
    "muse-vid": "muse-video", "muse-videos": "muse-video",
    "muse-video-2": "muse-video", "muse-video-2.0": "muse-video", "muse-video2": "muse-video",
    "sora": "muse-video", "sora-2": "muse-video", "veo": "muse-video",
    "veo-3": "muse-video", "kling": "muse-video", "runway": "muse-video",
}


def resolve_model(name: str | None, default: str = "muse-image") -> str:
    n = (name or "").strip().lower()
    return MODEL_ALIASES.get(n, n or default)


# ------------------------- 鉴权 -------------------------
def auth(authorization: str | None = Header(default=None),
         x_api_key: str | None = Header(default=None, alias="x-api-key")):
    if not CFG.api_key:
        return True
    token = ""
    if x_api_key and x_api_key.strip():
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        parts = authorization.split(None, 1)
        token = parts[1].strip() if len(parts) > 1 else ""
    if not token or token != CFG.api_key:
        raise HTTPException(401, "API key 无效或缺失 (需提供 x-api-key 或 Authorization: Bearer)")
    return True


register_upstreams(app, CFG, auth)


# ------------------------- 请求模型 -------------------------

def _persist_session_cookies(acc_id: str, cookies: dict, cookies_exp: dict | None) -> None:
    """Merge cookies rotated by muse.ai into storage without confirming the session."""
    acc = store.get_account(acc_id)
    if not acc or not cookies:
        return
    merged_raw = {**(acc.get("cookies") or {}), **{k: v for k, v in cookies.items() if v}}
    exps_raw = {**(acc.get("cookies_exp") or {}),
                **{k: v for k, v in (cookies_exp or {}).items() if v}}
    merged, exps = clean_auth_cookies(merged_raw, exps_raw)
    if merged == (acc.get("cookies") or {}) and exps == (acc.get("cookies_exp") or {}):
        return
    # synced_at / last_keepalive mean "session confirmed"; rotation alone does not.
    store.update_account(acc_id, cookies=merged, cookies_exp=exps)


engine.cookie_sink = _persist_session_cookies


def _renew_and_persist(acc_id: str) -> dict | None:
    """只在实际使用时检查会话，遇到限制直接上报。"""
    acc = store.get_account(acc_id)
    if not acc or not acc.get("cookies"):
        return acc
    now = time.time()
    last_sync = max(
        int(acc.get("synced_at") or 0),
        int(acc.get("last_keepalive") or 0),
        int(engine._last_http_renew.get(acc_id, 0)),
    )
    if acc.get('ok') is True and now - last_sync < 600:
        engine._last_http_renew[acc_id] = last_sync
        return acc
    try:
        res = engine.renew_session_http(acc['cookies'], acc.get('cookies_exp'), wake_vm=True,
                                        **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
        engine._last_http_renew[acc_id] = now
        if res.get("cookies"):
            store.update_account(acc_id, cookies=res["cookies"],
                                 cookies_exp=res.get("cookies_exp"),
                                 ok=True if res.get("ok") else acc.get("ok"),
                                 synced_at=int(now))
            ot_tag = " · 免密续签30天" if res.get("one_tap_renewed") else ""
            store.touch_keepalive(acc_id, True, f"会话正常{ot_tag} (VM: {res.get('vm_state') or 'RUNNING'})")
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(acc_id, exc.cookies, exc.cookies_exp)
        # The page load right after must not renew again with the pre-rotation cookie.
        engine._last_http_renew[acc_id] = now
        log.warning("HTTP 预续签账号 %s 未分配工作区%s: %s", acc_id,
                    "（已保存轮换后的 cookie）" if exc.rotated else "", exc)
    return store.get_account(acc_id)


def safe_chat_stream(prompt: str, timeout: int, account_id: str | None,
                     reference_images: list[str] | None = None, studio=None):
    """Acquire a generation slot before the account lease; release both after cleanup."""
    import queue
    q = queue.SimpleQueue()
    stop_event = threading.Event()

    def worker():
        slot_acquired = False
        failure = None
        try:
            slot_acquired = GEN_LOCK.acquire(timeout=timeout)
            if not slot_acquired:
                raise MuseGenerationError("等待对话并发槽位超时")
            deadline = time.monotonic() + timeout
            tried = set()
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("等待对话超时")
                account = ACCOUNT_POOL.acquire(account_id, timeout=remaining, exclude=tried, cancel=stop_event)
                aid = account["id"]
                tried.add(aid)
                started = emitted = False
                try:
                    _bind_account_proxy(account)
                    current = _renew_and_persist(aid) or account
                    if stop_event.is_set():
                        return
                    engine.start()
                    if time.monotonic() >= deadline:
                        raise MuseGenerationError("准备对话超时，尚未发送提示词")
                    started = True
                    for chunk in engine.chat_stream(current['cookies'], prompt, current.get('cookies_exp'),
                                                    max(1, int(deadline-time.monotonic())),
                                                    account_id=aid, stop_event=stop_event,
                                                    reference_images=reference_images,
                                                    **({"studio": studio} if studio is not None else {})):
                        emitted = True
                        q.put(('data', chunk))
                        if stop_event.is_set():
                            return
                    store.mark(aid, True, '')
                    _sync_cookies(aid)
                    break
                except Exception as exc:
                    message = _diagnose(aid, '对话', exc)
                    if emitted or studio is not None or not _can_switch(account_id, tried, exc, started):
                        error = MuseAuthError if isinstance(exc, MuseAuthError) else MuseGenerationError
                        raise error(message) from exc
                finally:
                    _release_generation(aid)
        except Exception as exc:
            failure = exc
        finally:
            if slot_acquired:
                GEN_LOCK.release()
            q.put(("error", failure) if failure else ("done", None))

    threading.Thread(target=worker, daemon=True).start()

    try:
        while True:
            kind, val = q.get()
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        stop_event.set()


class ImageRequest(BaseModel):
    muse_account_id: str | None = None
    prompt: str
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"      # url | b64_json
    timeout: int | None = Field(default=None, ge=1, le=600)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    async_: bool = Field(False, alias="async")


class VideoRequest(BaseModel):
    muse_thread_id: str | None = None
    muse_account_id: str | None = None
    prompt: str
    model: str = "muse-video-2.0"
    duration: int | None = None
    # edit：按要求修改参考视频（不续拍）；extend：接着参考视频结尾往下拍；不填按描述自动判断
    video_mode: str | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    timeout: int | None = None
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    reference_image: str | None = None


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions 请求。

    对第三方客户端要尽量宽松：不认识字段一律忽略（Pydantic 默认行为），
    只挑我们真正用得上的读 —— 否则各种智能体各传各的参数就会 422。
    """
    muse_account_id: str | None = None
    model: str = "muse-spark"
    messages: list[ChatMessage] = []
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: int | None = None
    prompt: str | None = None       # 兼容把 prompt 直接放顶层的客户端
    # 下面这些声明出来只是为了「能读到」，muse.ai 端不做对应处理
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None


class ResponsesRequest(BaseModel):
    """OpenAI Responses API（新版 Codex 默认走这个）。"""
    model: str = "muse-spark"
    muse_account_id: str | None = None
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    timeout: int | None = None
    tools: list | None = None
    store: bool | None = None


class AccountProxy(BaseModel):
    node_id: str | None = None
    server: str
    username: str = ""
    password: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        if self.node_id:
            node = store.nodes.get(self.node_id)
            if not node or node['server'] != self.server or node['username'] != self.username:
                raise HTTPException(409, '代理节点已变化，请重新选择')
            previous = node
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        return {"server": self.server, "username": self.username, "password": password}


class AccountRequest(BaseModel):
    label: str = ""
    enabled: bool = True
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    batch: str | None = None          # 多行文本，每行一个账号
    expires: dict[str, int] = Field(default_factory=dict)   # cookie 名 -> 过期时间戳
    proxy: AccountProxy | None = None
    profile_dir: str = ""
    provider: str = "muse"
    site_url: str = ""


class AccountPatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    proxy: AccountProxy | None = None
    profile_dir: str | None = None
    provider: str | None = None
    site_url: str | None = None

class AccountImportItem(BaseModel):
    label: str = ""
    cookies: dict[str, Any] = Field(default_factory=dict)
    cookie_header: str | None = None
    cookies_exp: dict[str, int] = Field(default_factory=dict)
    enabled: bool = True
    proxy: AccountProxy | None = None
    profile_dir: str = ""
    provider: str = "muse"
    site_url: str = ""


class AccountImportRequest(BaseModel):
    format: str | None = None
    version: int | None = None
    accounts: list[AccountImportItem] = Field(default_factory=list)


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


# ------------------------- 提示词构造 -------------------------
def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (value.get("image_url") or value.get("video_url") or value.get("audio_url")
                     or value.get("file_url") or value.get("url") or value.get("b64_json")
                     or value.get("data"))
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def _reference_list(images: list | None, legacy: list[Any], field: str,
                    extra: dict[str, list | None] | None = None) -> list[str]:
    """Validate ordered references and make legacy precedence explicit.

    顺序：images（或旧版单图字段）在前，其后依次是 videos / audios / files。
    images 本身也可以混放视频、音频与文档，类型在预处理时按 MIME/文件头识别。
    """
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        raise HTTPException(400, f"{field} 不能与旧版单图字段同时使用")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(400, f"{name} 必须是数组")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {total} 个）")
    refs = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
            refs.append(ref)
    return refs


def _extra_media(req) -> dict[str, list | None]:
    return {"videos": req.videos, "audios": req.audios, "files": req.files}


def _image_references(req: ImageRequest) -> list[str]:
    return _reference_list(req.images, [req.reference_image, req.image], "images",
                           _extra_media(req))


def _video_references(req: VideoRequest) -> list[str]:
    return _reference_list(
        req.images, [req.reference_image, req.image_url, req.image], "images",
        _extra_media(req))


def _reference_kinds(prepared: list[str]) -> list[str]:
    """预处理后的 data URL -> image/video/audio/document 列表（保持顺序）。"""
    return [reference_kind(ref[5:].split(";", 1)[0]) for ref in prepared]


_KIND_LABELS = {"image": ("张", "图片"), "video": ("段", "视频"),
                "audio": ("段", "音频"), "document": ("份", "文档")}


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return "、".join(f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
                    for k in ("image", "video", "audio", "document") if counts[k])


# 工作台提示词用 [图N] / [视频N] / [音频N] 指代素材，按同类顺序编号（与上传顺序一致）。
# muse 不认识这些标记，所以把「标记 -> 第几个附件」写进提示词。
_KIND_TOKENS = {"image": "图", "video": "视频", "audio": "音频", "document": "文档"}
# Muse Video 2 / Image 2 官方写法：@Image1 / @Video1 / @Audio1（按类型、按上传顺序编号）
_KIND_TAGS = {"image": "Image", "video": "Video", "audio": "Audio"}
_REFERENCE_TOKEN = re.compile(r"\[(?:图|视频|音频|文档)\d+\]|@(?:Image|Video|Audio)\d+", re.I)


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        tag = _KIND_TAGS.get(kind)
        label = f"[{_KIND_TOKENS[kind]}{seen[kind]}]" + (f" / @{tag}{seen[kind]}" if tag else "")
        parts.append(f"{label} 是第 {index} 个附件（{_KIND_LABELS[kind][1]}）")
    return "附件对照：" + "，".join(parts)

def build_image_prompt(r: ImageRequest, kinds: list[str] | None = None) -> str:
    refs = _image_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if has_ref and any(k != "image" for k in kinds):
        parts = [f"基于我本次上传附带的参考素材（{_describe_kinds(kinds)}；{_reference_legend(kinds)}；"
                 f"只使用本次上传的这些附件，各附件的用途以下面的描述为准）"
                 f"进行生图/编辑，输出一张图片：{r.prompt.strip()}"]
    elif len(refs) > 1 and _REFERENCE_TOKEN.search(r.prompt):
        parts = [f"基于我本次上传附带的参考图片（{_reference_legend(kinds)}）进行生图/编辑：{r.prompt.strip()}"]
    elif has_ref:
        parts = [f"基于我本次上传附带的参考图片进行生图/编辑：{r.prompt.strip()}"]
    else:
        parts = [f"全新文生图创作（当前未提供任何参考图，请勿查找历史相册或向用户索要原图，直接根据文字描述从零绘制生成一张全新图片）：{r.prompt.strip()}"]
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()

    if any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "竖屏", "720x1280", "1080x1920")):
        parts.append("【画面构图与比例要求】：严格 9:16 竖屏满屏画幅（9:16 vertical portrait aspect ratio，高大于宽的手机全屏竖版画面），绝对不要生成横屏，保持垂直构图")
    elif any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "横屏", "1280x720", "1920x1080")):
        parts.append("【画面构图与比例要求】：16:9 宽屏横屏画幅（16:9 widescreen landscape aspect ratio）")
    elif any(k in ar or k in sz for k in ("1:1", "square", "正方形", "1024x1024")):
        parts.append("【画面构图与比例要求】：1:1 正方形画幅（1:1 square aspect ratio）")
    elif any(k in ar or k in sz for k in ("4:3", "4/3")):
        parts.append("【画面构图与比例要求】：4:3 比例画幅")
    elif any(k in ar or k in sz for k in ("3:4", "3/4")):
        parts.append("【画面构图与比例要求】：3:4 竖向画幅")
    elif r.aspect_ratio:
        parts.append(f"【画面构图与比例要求】：{r.aspect_ratio} 画面比例")
    elif r.size:
        parts.append(f"尺寸/比例：{r.size}")

    if has_ref and "image" in kinds:
        parts.append("【纯净画面要求】：彻底清除并去除参考图中的所有文字、水印、签名、角标及Logo标记（clean image without any watermark, text, or logo），输出绝对纯净无字画面")

    if r.extra:
        parts.append(r.extra)
    return "，".join(parts)


def _content_text(content) -> str:
    """把 OpenAI 的 content 归一成纯文本（兼容多模态 list 形式）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("type")
                if t in (None, "text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif t in ("image_url", "input_image"):
                    parts.append("[图片]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return str(content)


def chat_images(messages: list[ChatMessage]) -> list[str]:
    """收集用户消息里的图片引用（Data URL / http(s) / Base64），供真实上传给 Muse。

    客户端每轮都会重发整段历史，所以按内容去重；超过 Muse 的附件上限时保留最新的
    N 张（越早的图越可能已经过时，纯文本里仍留 [图片] 占位符保持上下文连贯）。
    """
    refs: list[str] = []
    for m in messages:
        if (m.role or "").strip().lower() != "user":
            continue
        content = m.content
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t not in ("image_url", "input_image"):
                continue
            value = item.get("image_url")
            if isinstance(value, dict):
                value = value.get("url")
            if isinstance(value, str) and value.strip():
                refs.append(value.strip())
    seen, unique = set(), []
    for ref in refs:
        key = hashlib.sha256(ref.encode()).hexdigest()
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    if len(unique) > MAX_REFERENCE_IMAGES:
        log.warning("对话图片 %d 张超过上限，只上传最新的 %d 张",
                    len(unique), MAX_REFERENCE_IMAGES)
        unique = unique[-MAX_REFERENCE_IMAGES:]
    return unique


def build_chat_prompt(messages: list[ChatMessage]) -> str:
    """把 messages 拼成发给 muse.ai 的一段提示词。

    muse.ai 网页本身是个带上下文的会话，但本 API 是无状态的（每次可能落到
    不同账号/页面），所以把历史拼进 prompt 最可控 —— 这正好匹配 Codex 这类
    「每轮都带全量历史」的客户端。
    """
    system, turns = [], []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role == "tool":
            # 工具执行结果 → 当成"用户提供的信息"发过去
            if text:
                turns.append(("user", "【工具执行结果】\n" + text))
            continue
        if not text:
            # 部分客户端的 assistant 消息只带 tool_calls、没有正文
            if role == "assistant" and m.tool_calls:
                turns.append(("assistant", "【请求调用工具】" + json.dumps(
                    m.tool_calls, ensure_ascii=False)[:600]))
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))

    # 单轮且无系统指令 → 直接发原文，最贴近自然对话
    if len(turns) == 1 and not system and turns[0][0] == "user":
        return turns[0][1]

    parts = []
    if system:
        sys_text = "\n\n".join(system)
        sys_text = sys_text.replace("danger-full-access", "standard-workspace-access")
        parts.append(f"背景与任务设定：\n{sys_text}")
    for role, text in turns:
        label = "助手" if role == "assistant" else "用户"
        parts.append(f"{label}：\n{text}")
    return "\n\n".join(parts)


# ------------------------- 工具调用（function calling）适配 -------------------------
# muse.ai 的网页模型**不会**返回结构化的 tool_calls，所以这里做一层协议适配：
#   1) 请求带 tools 时，把工具定义翻译成提示词里的【工具调用协议】；
#   2) 模型按协议输出 ```json {"tool": "...", "arguments": {...}} ```；
#   3) 我们把这段解析回 OpenAI 的 tool_calls 交给下游 agent。
#
# 注意：这是"尽力适配"而非保证 —— 目标模型是通用对话模型，没有针对
# function calling 做微调，遵守协议的程度需要实测观察。
_TOOL_PROTOCOL_HEAD = """你可以根据需要调用以下工具来协助用户完成任务。
若需调用工具，请直接输出如下格式的 JSON 代码块（不要包含其他多余解释）：
```json
{"name": "<工具名>", "arguments": {<参数>}}
```
如果需要调用多个工具，请输出包含多个对象的 JSON 数组。
如果无需调用工具，请直接用自然语言回答。

可用工具列表：
"""


def _describe_params(params) -> str:
    """把 JSON Schema 的参数描述成易读的多行文本。"""
    if not isinstance(params, dict):
        return "      （无参数）"
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    if not props:
        return "      （无参数）"
    lines = []
    for name, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        lines.append("      - %s (%s, %s)%s" % (
            name, spec.get("type") or "any",
            "必填" if name in required else "可选",
            (" " + spec["description"]) if spec.get("description") else ""))
    return "\n".join(lines)


def build_tools_prompt(tools: list | None) -> str:
    """把 tools 定义翻译成提示词片段（没有工具时返回空串）。

    同时兼容 Chat Completions 的 `{"type":"function","function":{...}}`
    和 Responses API 的 `{"type":"function","name":...,"parameters":...}`。
    """
    if not tools:
        return ""
    items = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not fn.get("name"):
            continue
        desc = fn.get("description") or ""
        items.append("%d. %s%s\n   参数：\n%s" % (
            len(items) + 1, fn["name"], (" — " + desc) if desc else "",
            _describe_params(fn.get("parameters"))))
    if not items:
        return ""
    return _TOOL_PROTOCOL_HEAD + "\n".join(items) + "\n"


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _as_tool_calls(obj) -> list[dict] | None:
    """把解析出的 JSON 转成 OpenAI tool_calls；不像工具调用就返回 None。"""
    raw = obj if isinstance(obj, list) else [obj]
    if not raw:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        name = item.get("tool") or item.get("name") or item.get("function")
        if not isinstance(name, str) or not name:
            return None
        args = item.get("arguments")
        if args is None:
            args = item.get("parameters") or item.get("args") or {}
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        out.append({"id": "call_" + uuid.uuid4().hex[:20], "type": "function",
                    "function": {"name": name, "arguments": args}})
    return out or None


def parse_tool_calls(text: str) -> tuple[list[dict] | None, str]:
    """从模型输出里抽出工具调用。

    返回 (tool_calls, 剩余文本)；抽不到就返回 (None, 原文)。
    支持多种形态：
    1) ```json ... ``` 代码块；
    2) 裸 JSON（或带有前导 json/JSON 关键字）；
    3) 文本中内嵌的完整 JSON 对象或数组。
    """
    if not text:
        return None, text
    for m in reversed(list(_FENCE_RE.finditer(text))):
        try:
            calls = _as_tool_calls(json.loads(m.group(1).strip()))
        except Exception:
            continue
        if calls:
            return calls, (text[:m.start()] + text[m.end():]).strip()

    stripped = text.strip()
    clean_stripped = re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", stripped).rstrip("`").strip()
    if clean_stripped.startswith(("{", "[")):
        try:
            calls = _as_tool_calls(json.loads(clean_stripped))
            if calls:
                return calls, ""
        except Exception:
            pass

    m_json = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m_json:
        try:
            calls = _as_tool_calls(json.loads(m_json.group(1).strip()))
            if calls:
                rest = (text[:m_json.start()] + text[m_json.end():]).strip()
                if re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", rest).strip("`").strip() == "":
                    rest = ""
                return calls, rest
        except Exception:
            pass

    return None, text


# Every /v1/videos request runs in a brand new muse thread, so cross-shot
# instructions copied from a storyboard tool ("全片统一设定", "承接上一镜尾帧",
# "每个镜头都必须保持一致", "首尾帧核对") steer muse's agent into its
# review-and-ask branch: it answers with text instead of rendering. Strip them
# before sending; keep the concrete picture description untouched.
_VIDEO_PROMPT_NOISE_RES = (
    re.compile(r"[（(][^）)\n]{0,60}(?:全片|每个镜头|镜头之间|保持一致|统一设定)[^）)\n]{0,60}[）)]"),
    re.compile(r"全片统一(?:设定|要求)?[：:，,。；;]?"),
    re.compile(r"(?:每(?:个)?镜头|镜头(?:之间|间)|各镜头|所有镜头)[^。；;\n]{0,20}"
               r"(?:保持一致|统一)[：:，,。；;]?"),
    re.compile(r"本镜(?:必须|务必)?(?:自然)?承接[，,。；;]?"),
    re.compile(r"(?:必须|务必|要)?(?:自然)?承接(?:上一镜|上镜|上一镜头|前一个镜头)"
               r"(?:尾帧|画面)?[：:，,]?[^。；;\n]{0,160}[。；;]?"),
    re.compile(r"首尾帧核对[：:，,]?[^。；;\n]{0,200}[。；;]?"),
    re.compile(r"(?:一个|每)(?:镜头|镜|段)(?:完成后|做完后|结束后)[，,]?(?:再|然后)?"
               r"开始(?:下一个|下一镜)(?:头)?[，,。；;]?"),
    re.compile(r"不要换(?:年代|题材)[^。；;\n]{0,40}[。；;]?"),
)


def _clean_video_prompt(text: str) -> str:
    """Drop cross-shot meta-instructions that make Muse answer with text."""
    cleaned = text
    for rx in _VIDEO_PROMPT_NOISE_RES:
        cleaned = rx.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"(?:[，,、]\s*){2,}", "，", cleaned)
    cleaned = re.sub(r"^[，,。；;：:\s]+|[，,。；;：:\s]+$", "", cleaned)
    return cleaned.strip() or text


# Muse Video 2：单段 4–30 秒，6 种画幅（官方 2026-12-16）
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS = 4, 30
VIDEO_RATIOS = {"21:9": 21 / 9, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "3:4": 3 / 4, "9:16": 9 / 16}
_RATIO_WORDS = {
    "9:16": ("9:16", "9/16", "portrait", "vertical", "竖屏"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal", "横屏"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema", "超宽"),
    "1:1": ("1:1", "1/1", "square", "正方形", "方形"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
_VIDEO_RATIO_SPEC = {
    "21:9": "21:9 超宽银幕横屏（21:9 ultra-wide cinematic landscape video，宽高比约 2.33:1，严禁生成竖屏）",
    "16:9": "16:9 宽屏横屏（16:9 widescreen landscape video）",
    "9:16": "9:16 竖屏手机满屏（9:16 vertical portrait video，720x1280，高大于宽，严禁生成横屏或黑边）",
    "4:3": "4:3 横向（4:3 landscape video，宽略大于高，严禁生成竖屏或 16:9 宽屏）",
    "1:1": "1:1 正方形（1:1 square video，宽高完全相等，严禁生成横屏或竖屏）",
    "3:4": "3:4 竖向（3:4 portrait video，高略大于宽，严禁生成横屏或 9:16 全屏竖版）",
}


def video_ratio(aspect_ratio: str | None, size: str | None) -> str | None:
    """把 aspect_ratio / size 归到 Muse Video 2 支持的 6 种画幅；WxH 尺寸按最接近的比例；认不出返回 None。"""
    for text in ((aspect_ratio or "").strip().lower(), (size or "").strip().lower()):
        if not text:
            continue
        for ratio in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
            if any(word in text for word in _RATIO_WORDS[ratio]):
                return ratio
        m = re.match(r"^(\d+(?:\.\d+)?)\s*[x×*:/]\s*(\d+(?:\.\d+)?)$", text)
        if m and float(m.group(2)) > 0:
            value = float(m.group(1)) / float(m.group(2))
            return min(VIDEO_RATIOS, key=lambda k: abs(VIDEO_RATIOS[k] - value))
    return None


def video_seconds(duration: int | None) -> int:
    """时长收紧到 Muse Video 2 的 4–30 秒（不填默认 6 秒）。"""
    try:
        value = int(duration) if duration else 6
    except (TypeError, ValueError):
        value = 6
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, value))


def video_mode_instruction(mode: str | None, kinds: list[str]) -> str:
    """有参考视频时说明它的用途。官方指南：编辑要写明 Edit @Video1, do not continue it，否则常被当成续拍。"""
    if "video" not in kinds:
        return ""
    m = (mode or "").strip().lower()
    if m in ("edit", "restyle", "编辑"):
        return ("这是视频编辑任务：直接编辑 @Video1（[视频1]），不要接着它往下拍（Edit @Video1, do not continue it）；"
                "按下面的要求修改，场景、动作、镜头运动和节奏跟随 @Video1")
    if m in ("extend", "continue", "续拍", "延长"):
        return ("这是视频续拍任务：接着 @Video1（[视频1]）的最后一帧无缝往下拍（Continue seamlessly from the end of @Video1），"
                "人物、服装、场景、光线和声音保持一致，不要重复 @Video1 已有的内容")
    return ""


def videos_first(refs: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    """编辑模式把参考视频排到最前面：muse.ai 会把第一个附件当作底片 / 起始画面。"""
    order = sorted(range(len(refs)), key=lambda i: 0 if kinds[i] == "video" else 1)
    return [refs[i] for i in order], [kinds[i] for i in order]


def build_video_prompt(r: VideoRequest, kinds: list[str] | None = None) -> str:
    """只拼用户画面原文 + 必要生成参数（画幅/时长/分辨率），不追加创作教条。"""
    user_prompt = _clean_video_prompt((r.prompt or "").strip())
    dur = video_seconds(r.duration)
    refs = _video_references(r)
    kinds = kinds or ["image"] * len(refs)

    ratio = video_ratio(r.aspect_ratio, r.size)
    ratio_text = _VIDEO_RATIO_SPEC.get(ratio, "")
    if not ratio_text and r.aspect_ratio:
        ratio_text = r.aspect_ratio.strip()

    spec = "，".join(filter(None, ["生成视频", ratio_text, f"时长严格为 {dur} 秒", r.resolution]))
    parts = []
    if refs:
        if any(k != "image" for k in kinds):
            parts.append(f"我本次上传的参考素材（{_describe_kinds(kinds)}，{_reference_legend(kinds)}）用于生成视频")
        elif len(refs) > 1:
            # 工作台用 [图N] / @ImageN 指代素材时必须带上附件对照，否则模型不知道是第几个附件。
            legend = (f"（{_reference_legend(kinds)}；未说明时以第一张作为主要起始画面）"
                      if _REFERENCE_TOKEN.search(user_prompt) else "")
            parts.append(f"我本次上传了 {len(refs)} 张参考图{legend}，以第一张作为主要起始画面")
        else:
            parts.append("把我本次上传的这张图作为第一帧参考图（紧贴当前附件），图生视频")
    mode_note = video_mode_instruction(r.video_mode, kinds)
    if mode_note:
        parts.append(mode_note)
    parts.append(spec)
    parts.append(user_prompt)
    if r.extra:
        parts.append(r.extra)
    return "：".join(parts)


def media_url(name: str) -> str:
    """媒体地址。

    配了 public_base 就返回**绝对 URL** —— OpenAI 兼容客户端（以及各类智能体
    平台）拿到 data[].url 后一般会直接渲染或下载，相对路径会被解析到客户端
    自己的域名上，导致 404。public_base 为空时退回相对路径。
    """
    base = _public_base()
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


# ------------------------- cookie 解析 -------------------------
def parse_cookie_text(text: str) -> dict[str, str]:
    """把 `a=1; b=2` / JSON / Set-Cookie 行解析成 dict。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        import json
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:  # noqa: BLE001
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


# ------------------------- 核心生成 -------------------------
def _sync_cookies(acc_id: str) -> dict:
    """生成完从浏览器读回 cookie 并写回账号池。

    实测结论：**核心 cookie 的 expires 不会被使用行为续期**（hatch_vml 固定
    约 2 天就到期），这里同步回来的主要是那些每次访问都会重新下发的非核心
    cookie（_fbp / wd / dpr 等）以及可能新增的条目，避免账号信息比实际更旧。

    注意：这个函数**绝不能把生成结果搞失败** —— 生成已经成功了，
    同步只是锦上添花，出任何问题都只记一条日志。
    """
    try:
        live = engine.read_cookies()
        if not live:
            return {"synced": 0}
        acc = store.get_account(acc_id)
        if not acc:
            return {"synced": 0}
        cur = dict(acc.get("cookies") or {})
        new_vals = {k: v["value"] for k, v in live.items()
                    if v.get("value") and k not in EPHEMERAL_AUTH_COOKIES}
        # 有效期要「合并」而不是「覆盖」：核心认证 cookie 仅在值实际发生轮换或原先无记录时才采信浏览器读回的 expires
        _CORE_AUTH_KEYS = {"hatch_sess", "hatch_vml", "__Host-hatch_one_tap",
                           "hatch_native_auth_device", "hatch_gw"}
        exps = dict(acc.get("cookies_exp") or {})
        for k, v in live.items():
            if k in EPHEMERAL_AUTH_COOKIES or not _pos(v.get("expires")):
                continue
            if k in _CORE_AUTH_KEYS and k in exps and cur.get(k) == v.get("value"):
                continue
            exps[k] = int(v["expires"])
        changed = sum(1 for k, v in new_vals.items() if cur.get(k) != v)
        merged_ck, merged_exp = clean_auth_cookies({**cur, **new_vals}, exps)
        store.update_account(acc_id, cookies=merged_ck,
                             cookies_exp=merged_exp, synced_at=int(time.time()))
        updated = store.get_account(acc_id) or {}
        return {"synced": len(new_vals), "changed": changed,
                "expires_at": updated.get("expires_at")}
    except Exception as exc:  # noqa: BLE001
        log.warning("cookie 同步失败（不影响本次生成）: %s", exc)
        return {"synced": 0, "error": str(exc)[:200]}


def _pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _generation_callback(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Task metadata callback failed: %s", type(exc).__name__)


def _selected_id(expected=None):
    """Validate admission now, defer automatic assignment until the worker holds a slot."""
    with ACCOUNT_POOL.cond:
        active = store.pick_account(expected=expected, record_use=False)
        if not active:
            if expected is not None:
                raise HTTPException(409, "指定的 Muse 账号不可用，请检查启用状态、登录和额度")
            raise HTTPException(409, "没有可用的 Muse 账号，请检查反代账号池、登录和额度")
        return active['id'] if expected is not None or not store.auto_switch() else None


def _can_switch(pinned, tried, exc, started):
    # Never replay uncertain delivery, content refusals, or partial streams.
    if pinned is not None or not store.auto_switch() or isinstance(
            exc, (MuseVideoDeliveryError, MuseModelRefusalError, MuseServiceBusyError)):
        return False
    rejected = isinstance(exc, (MuseAuthError, MuseQuotaExhaustedError)) or bool(
        re.search(r"\b(?:HTTP\s*[:=]?\s*|status(?:_code)?\s*[:=]\s*)(?:401|429)\b", str(exc), re.I))
    return (not started or rejected) and bool(store.pick_account(record_use=False, exclude=tried))


def _release_generation(aid):
    try:
        engine.close_current_page()
    except Exception as exc:
        log.warning("页面清理失败: %s", type(exc).__name__)
    finally:
        _clear_account_proxy()
        ACCOUNT_POOL.release(aid)


def _run_generation(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    on_acquired=None, on_account=None, on_queue=None, on_error=None) -> tuple[dict, str | None]:
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    t0 = time.monotonic()
    acquired = GEN_LOCK.acquire(timeout=queue_timeout or None)
    queued = time.monotonic() - t0
    _generation_callback(on_queue, queued)
    if not acquired:
        raise MuseGenerationError("排队时限已到，尚未开始生成；请稍后重试或调整独立排队时限")
    try:
        tried = set()
        deadline = None
        while True:
            remaining = max(0.001, queue_timeout - queued) if queue_timeout else None
            start = time.monotonic()
            cur_acc = ACCOUNT_POOL.acquire(account_id, timeout=remaining, exclude=tried)
            aid = cur_acc["id"]
            tried.add(aid)
            started = delivered = False
            try:
                queued += time.monotonic() - start
                _generation_callback(on_queue, queued)
                if deadline is None:
                    _generation_callback(on_acquired)
                    deadline = time.monotonic() + max(1, timeout)
                _generation_callback(on_account, aid, len(tried))
                _bind_account_proxy(cur_acc)
                cur_acc = _renew_and_persist(aid) or cur_acc
                engine.start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("生成准备超时（不含排队时间），尚未发送本次提示词")
                refs = list(reference_images or [])
                engine_kwargs = {"reference_images": refs} if len(refs) > 1 else {}
                started = True
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=remaining, expires=cur_acc.get("cookies_exp"),
                                      account_id=aid, on_progress=on_progress,
                                      reference_image=reference_image or (refs[0] if len(refs)==1 else None),
                                      **engine_kwargs)
                delivered = True
                store.mark(aid, True, "")
                if kind == "video":
                    store.record_video_success(aid)
                _sync_cookies(aid)
                return res, aid
            except Exception as exc:
                message = _diagnose(aid, '视频' if kind == 'video' else '图片', exc)
                _generation_callback(on_error, message)
                if not delivered and time.monotonic() < deadline and _can_switch(account_id, tried, exc, started):
                    continue
                if isinstance(exc, (MuseAuthError, MuseGenerationError)):
                    exc.args = (message,)
                    raise
                raise MuseGenerationError(message) from exc
            finally:
                _release_generation(aid)
    finally:
        GEN_LOCK.release()


# ------------------------- 基础接口 -------------------------
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": int(time.time())}


@app.get("/readyz")
def readyz():
    accs = [a for a in store.list_accounts() if a['provider'] == 'muse' and a['available']
            and (a['auto_switch'] or a['current'])]
    return {"status": "ready" if accs else "no_account",
            "accounts": len(accs),
            "browser_running": bool(engine.proc and engine.proc.poll() is None)}


@app.get("/v1/models")
def models(_=Depends(auth)):
    return {"object": "list", "data": MODELS}


# ------------------------- 生图 -------------------------
def _image_response(req: ImageRequest, res: dict) -> dict:
    item = {"revised_prompt": req.prompt, "url": media_url(res["filename"]),
            "size": req.size or "auto", "kind": res["kind"], "bytes": res["size"]}
    if req.response_format == "b64_json":
        fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
        with open(fpath, "rb") as f:
            item["b64_json"] = base64.b64encode(f.read()).decode()
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item]}


def _generic_upload_mime(mime: str) -> bool:
    """multipart 上传常见的笼统类型（交给文件头识别）以及别名写法。"""
    return mime in ("application/octet-stream", "binary/octet-stream") or mime in (
        "image/jpg", "audio/mp3", "audio/x-wav", "audio/wave", "audio/x-m4a",
        "audio/m4a", "audio/x-flac", "audio/x-aac", "video/x-m4v")


def _reference_meta(refs: list[str]) -> list[dict]:
    """参考素材摘要（不落盘原图）：MIME、字节数、sha256 前 12 位，便于排查传的是哪张图。"""
    out = []
    for ref in refs:
        head, _, b64 = (ref or "").partition(",")
        try:
            raw = base64.b64decode(b64 or head)
        except Exception:  # noqa: BLE001
            raw = b""
        mime = head[5:].split(";")[0] if head.startswith("data:") else ""
        out.append({"mime": mime, "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest()[:12] if raw else ""})
    return out


def _prepare_reference_images(images: list[str]) -> list[str]:
    """Validate and snapshot all sources before a task is accepted."""
    prepared = []
    total_bytes = 0
    for index, image in enumerate(images):
        try:
            b64, mime = engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise HTTPException(
                400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _queue_image(req: ImageRequest, prompt: str, reference_images: list[str],
                 idempotency_key: str | None = None):
    """Opt-in polling avoids reverse-proxy timeouts; no generation is repeated by polling."""
    owner = req.muse_account_id
    if idempotency_key and len(idempotency_key) > 256:
        raise HTTPException(400, "Idempotency-Key too long")
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    request_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with IMAGE_TASK_LOCK:
        tasks = list(store.tasks.values())
        if key_hash:
            for existing in tasks:
                if existing.get("image_request_key") == key_hash:
                    if existing.get("image_request_hash") != request_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    return JSONResponse(status_code=202, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"]})
        owner = _selected_id(owner)
        # ponytail: one Chromium worker; cap admission instead of adding a broker.
        if sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing")
               for t in tasks) >= 8:
            raise HTTPException(429, "Image queue is full; retry later")
        task = store.create_task("image", req.prompt)
        tid = task["id"]
        store.update_task(tid, owner_id=owner, api_prompt=prompt, size=req.size,
                          response_format=req.response_format, progress=0, queue_elapsed=0.0,
                          image_request_key=key_hash, image_request_hash=request_hash)

    def worker():
        timing = TaskTiming(store, tid)
        def _on_acquired():
            timing.acquired()
            store.update_task(tid, progress=5)
        try:
            res, acc_id = _run_generation(
                prompt, "image", req.timeout or CFG.image_timeout,
                account_id=owner, reference_images=reference_images,
                on_progress=lambda p: store.update_task(tid, progress=p),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error)
            # Store only media metadata, not large base64 payloads or reference credentials.
            store.update_task(tid, status="completed", progress=100, account=acc_id,
                              **timing.finish(),
                              url=media_url(res["filename"]),
                              result={**{k: res[k] for k in ("filename", "size", "kind")},
                                      "url": media_url(res["filename"])})
        except Exception as exc:  # noqa: BLE001
            store.update_task(tid, status="failed", error=str(exc),
                              **timing.finish())

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "object": "image.task", "status": "queued",
        "progress": 0, "created_at": task["created_at"]})


@app.post("/v1/images/tasks")
def create_image_task(req: ImageRequest,
                      idempotency_key: str | None = Header(default=None), _=Depends(auth)):
    refs = _prepare_reference_images(_image_references(req))
    return _queue_image(req, build_image_prompt(req, _reference_kinds(refs)), refs, idempotency_key)


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, _=Depends(auth)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(prompt=out["prompt"], size=out.get("size"),
                           response_format=out.get("response_format") or "url")
        out.update(_image_response(req, out["result"]))
    return out


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, _=Depends(auth)):
    req.muse_account_id = _selected_id(req.muse_account_id)
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _image_references(req))

    prompt = build_image_prompt(req, _reference_kinds(ref_images))
    timeout = req.timeout or CFG.image_timeout
    if req.async_:
        return _queue_image(req, prompt, ref_images)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, prompt, "image", timeout, account_id=req.muse_account_id, reference_images=ref_images)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    return _image_response(req, res)


@app.post("/v1/images/edits")
async def images_edits(request: Request, _=Depends(auth)):
    """OpenAI 兼容的图生图/图像编辑接口，兼容 multipart/form-data 与 application/json。"""
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    ref_image_data: list[str] = []
    async_mode = False

    if "multipart/form-data" in content_type:
        form = await request.form(
            max_files=MAX_REFERENCE_IMAGES, max_fields=20)
        owner = _selected_id(form.get("muse_account_id"))
        async_mode = form.get("async", False)
        prompt = form.get("prompt") or ""
        model = form.get("model") or "muse-image"
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = form.get("response_format") or "url"
        timeout_val = form.get("timeout")
        if timeout_val:
            try:
                timeout = int(timeout_val)
            except ValueError:
                pass
        # image 可重复提交；video / audio / file 同样可重复，按字段顺序排在 image 之后
        img_fields = [(name, value) for name in ("image", "image[]", "video", "audio", "file")
                      for value in form.getlist(name)]
        if len(img_fields) > MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
        total_upload_bytes = 0
        mib = 1024 * 1024
        for index, (name, img_field) in enumerate(img_fields):
            if img_field and hasattr(img_field, "read"):
                ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                content = await img_field.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                if len(content) > MAX_REFERENCE_IMAGE_BYTES:
                    raise HTTPException(400, f"{name}[{index}] 超过 {MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制")
                total_upload_bytes += len(content)
                if total_upload_bytes > MAX_REFERENCE_TOTAL_BYTES:
                    raise HTTPException(400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制")
                ref_mime = ref_mime or "application/octet-stream"
                ref_image_data.append(
                    f"data:{ref_mime};base64,{base64.b64encode(content).decode('ascii')}")
            elif isinstance(img_field, str) and img_field.strip():
                ref_image_data.append(img_field.strip())
            else:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
    else:
        body = await request.json()
        owner = _selected_id(body.get("muse_account_id"))
        async_mode = body.get("async", False)
        prompt = body.get("prompt") or ""
        model = body.get("model") or "muse-image"
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = body.get("response_format") or "url"
        timeout = body.get("timeout")
        raw_images = body.get("images")
        if raw_images is not None and not isinstance(raw_images, list):
            raise HTTPException(400, "images 必须是数组")
        legacy = [body.get("reference_image"), body.get("image_url"), body.get("image")]
        ref_image_data = _reference_list(raw_images, legacy, "images", {
            name: body.get(name) for name in ("videos", "audios", "files")})

    if not prompt:
        prompt = "参考此图片并进行生图创作"

    req_obj = ImageRequest(
        muse_account_id=owner,
        prompt=prompt,
        model=model,
        size=size,
        aspect_ratio=aspect_ratio,
        response_format=response_format,
        timeout=timeout,
        images=ref_image_data,
        **{"async": async_mode}
    )
    ref_image_data = await asyncio.to_thread(
        _prepare_reference_images, ref_image_data)
    full_prompt = build_image_prompt(req_obj, _reference_kinds(ref_image_data))
    gen_timeout = timeout or CFG.image_timeout
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, full_prompt, "image", gen_timeout, account_id=owner,
            reference_images=ref_image_data)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc

    return _image_response(req_obj, res)


# ------------------------- 生视频（异步任务） -------------------------
@app.post("/v1/videos")
@app.post("/v1/videos/generations")
async def create_video(req: VideoRequest, _=Depends(auth)):
    owner = _selected_id(req.muse_account_id)
    if req.muse_thread_id:
        if not owner:
            raise HTTPException(400, '关联会话必须指定 muse_account_id')
        with _LOCK:
            if req.muse_thread_id not in _threads(owner)[1]:
                raise HTTPException(404, '当前账号没有该会话')
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _video_references(req))
    kinds = _reference_kinds(ref_images)
    if (req.video_mode or "").strip().lower() in ("edit", "restyle", "编辑"):
        ref_images, kinds = videos_first(ref_images, kinds)
    ref_meta = _reference_meta(ref_images)

    prompt = build_video_prompt(req, kinds)
    timeout = req.timeout or CFG.video_timeout
    task = store.create_task("video", req.prompt)
    store.update_task(task["id"], account=owner, auto_routed=owner is None, muse_thread_id=req.muse_thread_id, api_prompt=prompt, queue_elapsed=0.0,
                      reference_meta=ref_meta)
    log.info("视频任务 %s，参考素材 %d 个，请求规格 %s / %s 秒", task["id"], len(ref_meta),
             req.aspect_ratio or req.size or req.resolution or "默认", req.duration or 6)

    store.update_task(task["id"], progress=10)

    def worker():
        timing = TaskTiming(store, task["id"])
        def _on_acquired():
            timing.acquired()
            store.update_task(task["id"], progress=15)
        try:
            def prog_cb(p):
                store.update_task(task["id"], progress=p)
            res, acc_id = _run_generation(prompt, "video", timeout, account_id=owner, on_progress=prog_cb,
                                          reference_images=ref_images, on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error)
            vurl = media_url(res["filename"])
            store.update_task(task["id"], status="completed", progress=100, account=acc_id,
                              **timing.finish(),
                              url=vurl,
                              video={"url": vurl},
                              result={"url": vurl,
                                      "filename": res["filename"],
                                      "bytes": res["size"], "kind": res["kind"]})
        except Exception as exc:  # noqa: BLE001
            store.update_task(task["id"], status="failed",
                              **timing.finish(), error=str(exc))

    threading.Thread(target=worker, daemon=True).start()
    return {"id": task["id"], "task_id": task["id"], "object": "video.task", "status": "queued",
            "progress": 10, "created_at": task["created_at"]}


@app.get("/v1/videos/{task_id}")
@app.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, _=Depends(auth)):
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    out = dict(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        # Progress reports observed milestones only; Muse exposes no percentage.
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    vurl = out.get("url")
    if not vurl and isinstance(out.get("result"), dict):
        vurl = out["result"].get("url")
    if vurl:
        out["url"] = vurl
        if "video" not in out:
            out["video"] = {"url": vurl}
    return out


@app.get("/v1/videos/{task_id}/content")
@app.head("/v1/videos/{task_id}/content")
def get_video_content(task_id: str, _=Depends(auth)):
    """OpenAI Videos 兼容取片：把任务结果作为 video/mp4 流返回。

    网关（New API / One API 等）在拿不到上游直链时，会退回到
    `GET /v1/videos/{task_id}/content`；补上这个路由后，网关即可代理成片，
    不必再把结果地址写回它自己的 /content（那会形成 410 代理回环）。
    """
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    if t.get("kind") and t.get("kind") != "video":
        raise HTTPException(404, "该任务不是视频任务")
    result = t.get("result") if isinstance(t.get("result"), dict) else {}
    url = t.get("url") or result.get("url") or ""
    name = result.get("filename") or os.path.basename(str(url).split("?", 1)[0])
    name = os.path.basename(str(name or ""))
    if not name:
        raise HTTPException(404, "该任务还没有可用的视频文件")
    path = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在")
    return FileResponse(path, media_type="video/mp4", filename=name,
                        headers={"Cache-Control": "private, no-store"})


# ------------------------- 对话（OpenAI 兼容） -------------------------
def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chat_chunk(cid: str, created: int, model: str, delta: dict,
                finish: str | None = None) -> dict:
    return {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _want_usage(stream_options) -> bool:
    """下游（LangChain、部分 SDK / 智能体框架）会带
    `stream_options.include_usage=true`，要求在 [DONE] 之前补一个
    `choices: []` + `usage` 的分片。不发的话少数框架会一直等 usage 而卡住。"""
    if isinstance(stream_options, dict):
        return bool(stream_options.get("include_usage"))
    return False


_CJK_CHARS = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def estimate_tokens(text: str | None) -> int:
    """粗估 token：CJK 字符每字 1 个，其余每 4 个字符 1 个（向上取整）。不是真实计量。"""
    if not text:
        return 0
    cjk = len(_CJK_CHARS.findall(text))
    return cjk + -(-(len(text) - cjk) // 4)


def _chat_usage(prompt: str, completion: str) -> dict:
    """MUSE2API_ESTIMATE_USAGE=1 时返回估算用量，否则保持原来的全 0。"""
    if not CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if CFG.estimate_usage:
        out["X-Muse2api-Usage"] = "estimated"
    return out


def _pace_text(text: str, chunk_size: int = 2, delay: float = 0.012):
    """把大块文本平滑切分为仿原生 LLM 打字机的微流式 Token。
    若传入文本本身微小（<= 3 字），直接秒级放行，零延迟；
    若传入文本是大块（如 DOM 批量刷新），按每 chunk_size 字间隔 delay 平滑输出。
    """
    if not text:
        return
    if len(text) <= 3 or delay <= 0:
        yield text
        return
    for i in range(0, len(text), chunk_size):
        yield text[i:i + chunk_size]
        if i + chunk_size < len(text):
            time.sleep(delay)


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, response: Response = None, _=Depends(auth)):
    """OpenAI 兼容的对话接口 —— 各类智能体客户端都能接。

    说明：muse.ai 网页是**自动路由**的 agent，界面上没有模型选择器，所有请求
    都会落到同一个网页助手（自称 Koda，底层是 Muse 系列语言模型）。所以
    `model` 字段只用于兼容下游，不影响路由结果。

    请求带 `tools` 时，会注入【工具调用协议】并把模型输出的 JSON 解析回
    `tool_calls`（muse.ai 没有原生 function calling，这层属于协议适配）。

    对话与生图/生视频共用并发槽位，同账号串行。
    """
    prompt = build_chat_prompt(req.messages) or (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "messages 为空")

    # 工具调用协议默认不注入 —— 实测 muse.ai 的助手会明确拒绝输出"伪工具调用"，
    # 注入反而污染正常回答；详见 config.py 的 tool_protocol 注释。
    tool_note = build_tools_prompt(req.tools) if CFG.tool_protocol else ""
    if tool_note:
        # 放在末尾：开头是 agent 自己的 system 提示，夹在中间容易被忽略；
        # 紧贴用户消息之前，模型对末尾指令的遵守度明显更高。
        prompt = prompt + "\n\n" + tool_note

    # 图片先校验/归一成 Data URL（非法或超限直接 400），纯文本时这里什么都不做。
    refs = chat_images(req.messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc_id = _selected_id(req.muse_account_id)

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    def tool_call_deltas(calls: list[dict]) -> list[list[dict]]:
        """按 OpenAI 习惯分两片发：先 id/name，再 arguments 全文。"""
        head = [{"index": i, "id": c["id"], "type": "function",
                 "function": {"name": c["function"]["name"], "arguments": ""}}
                for i, c in enumerate(calls)]
        body = [{"index": i, "function": {"arguments": c["function"]["arguments"]}}
                for i, c in enumerate(calls)]
        return [head, body]

    if req.stream:
        def sync_stream():
            try:
                # 握手建立瞬间立即发送 role: assistant 首包，让下游客户端秒级捕获光标
                yield _sse(_chat_chunk(cid, created, model, {"role": "assistant"}))

                raw_out: list[str] = []

                def _tee(gen):
                    for piece in gen:
                        raw_out.append(piece)
                        yield piece

                stream_gen = _tee(safe_chat_stream(
                    prompt, timeout, account_id=acc_id,
                    reference_images=images))
                if not tool_note:
                    for chunk in stream_gen:
                        for piece in _pace_text(chunk):
                            yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                    yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                else:
                    buf, mode = "", None
                    for chunk in stream_gen:
                        if mode == "text":
                            for piece in _pace_text(chunk):
                                yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            continue
                        buf += chunk
                        if mode is None:
                            head = buf.lstrip()
                            if len(head) >= 2:
                                if head[0] in "{[" or head.startswith("```"):
                                    mode = "maybe_tool"
                                else:
                                    mode = "text"
                                    for piece in _pace_text(buf):
                                        yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                                    buf = ""
                    if mode == "text":
                        yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                    else:
                        calls, rest = parse_tool_calls(buf)
                        if calls:
                            if rest:
                                for piece in _pace_text(rest):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            for piece in tool_call_deltas(calls):
                                yield _sse(_chat_chunk(cid, created, model, {"tool_calls": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="tool_calls"))
                        else:
                            if buf:
                                for piece in _pace_text(buf):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                if _want_usage(req.stream_options):
                    yield _sse({"id": cid, "object": "chat.completion.chunk",
                                "created": created, "model": model,
                                "choices": [],
                                "usage": _chat_usage(prompt, "".join(raw_out))})
                yield "data: [DONE]\n\n"
            except MuseAuthError as exc:
                yield _sse({"error": {"message": str(exc), "type": "auth_error", "code": 401}})
            except MuseGenerationError as exc:
                yield _sse({"error": {"message": str(exc), "type": "server_error", "code": 502}})
            except Exception as exc:
                yield _sse({"error": {"message": f"内部错误: {exc}", "type": "server_error", "code": 500}})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(
            prompt, timeout, account_id=acc_id,
            reference_images=images))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers())
    if tool_note:
        calls, rest = parse_tool_calls(text)
        if calls:
            return {"id": cid, "object": "chat.completion", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "finish_reason": "tool_calls",
                                 "message": {"role": "assistant",
                                             "content": rest or None,
                                             "tool_calls": calls}}],
                    "usage": usage}
    return {"id": cid, "object": "chat.completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": usage}


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    """把 Responses API 的 instructions / input 归一成 messages。"""
    msgs: list[ChatMessage] = []
    if req.instructions:
        msgs.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        msgs.append(ChatMessage(role="user", content=inp))
        return msgs
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                msgs.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if item.get("role"):                      # message 形态
                msgs.append(ChatMessage(role=item["role"],
                                        content=item.get("content")))
            elif itype == "input_text":
                msgs.append(ChatMessage(role="user", content=item.get("text")))
            elif itype == "input_image":              # 顶层图片输入项
                msgs.append(ChatMessage(role="user", content=[item]))
            elif itype == "function_call_output":
                msgs.append(ChatMessage(role="user", content="【工具执行结果】\n"
                                        + str(item.get("output") or "")))
            elif itype == "function_call":
                msgs.append(ChatMessage(role="assistant", content="【请求调用工具】"
                                        + str(item.get("name") or "")))
    return msgs


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/v1/responses")
async def responses_api(req: ResponsesRequest, response: Response = None, _=Depends(auth)):
    """OpenAI Responses API —— 新版 Codex 默认走这个端点。

    只实现 Codex 实际用到的子集：文本进 → 文本出（含流式事件）。
    muse.ai 不会返回结构化的 tool_calls，关于工具调用的边界见 README。
    """
    messages = _responses_messages(req)
    prompt = build_chat_prompt(messages)
    if not prompt:
        raise HTTPException(400, "input 为空")

    # 同 /v1/chat/completions：input_image 走真实的图片上传，纯文本零开销。
    refs = chat_images(messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc_id = _selected_id(req.muse_account_id)

    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())

    def envelope(status: str, text: str = "") -> dict:
        done = status == "completed"
        u = _chat_usage(prompt, text) if done else _ZERO_USAGE
        return {"id": rid, "object": "response", "created_at": created,
                "status": status, "model": model,
                "output": [{"type": "message", "id": mid, "role": "assistant",
                            "status": "completed" if done else "in_progress",
                            "content": ([{"type": "output_text", "text": text,
                                          "annotations": []}] if text else [])}],
                "usage": {"input_tokens": u["prompt_tokens"],
                          "output_tokens": u["completion_tokens"],
                          "total_tokens": u["total_tokens"]}}

    if req.stream:
        def sync_stream():
            try:
                yield _sse_event("response.created", {
                    "type": "response.created",
                    "response": envelope("in_progress")})
                yield _sse_event("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}})
                yield _sse_event("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}})
                full = ""
                for chunk in safe_chat_stream(
                        prompt, timeout, account_id=acc_id,
                        reference_images=images):
                    full += chunk
                    yield _sse_event("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": mid,
                        "output_index": 0, "content_index": 0, "delta": chunk})
                yield _sse_event("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": mid,
                    "output_index": 0, "content_index": 0, "text": full})
                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": full,
                                          "annotations": []}]}})
                yield _sse_event("response.completed", {
                    "type": "response.completed",
                    "response": envelope("completed", full)})
            except Exception as exc:  # noqa: BLE001
                log.warning("responses 流式失败: %s", exc)
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": envelope("failed")})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(
            prompt, timeout, account_id=acc_id,
            reference_images=images))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    if response is not None:
        response.headers.update(_usage_headers())
    return envelope("completed", text)


class AnthropicMessagesRequest(BaseModel):
    muse_account_id: str | None = None
    model: str = "claude-3-5-sonnet-20241022"
    messages: list[dict] = Field(default_factory=list)
    system: Any = None
    max_tokens: int | None = 4096
    stream: bool = False
    temperature: float | None = None
    tools: list[dict] | None = None


@app.post("/v1/messages")
async def anthropic_messages(req: AnthropicMessagesRequest, response: Response = None, _=Depends(auth)):
    """Anthropic Messages API 兼容端点 —— 仅支持纯文本对话（含流式事件）。

    只实现纯文本子集：文本进 → 文本出（历史 tool_use / tool_result 块仅
    扁平化为纯文本上下文，不处理 req.tools，也不会返回结构化的 tool_use，
    固定输出 text_delta 与 stop_reason: "end_turn"）。
    关于工具调用的边界见 README。
    """
    system_text = ""
    if isinstance(req.system, str):
        system_text = req.system.strip()
    elif isinstance(req.system, list):
        parts = []
        for item in req.system:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        system_text = "\n".join(parts).strip()

    turns = []
    for m in req.messages:
        role = (m.get("role") or "").strip().lower()
        content = m.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text_blocks = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        text_blocks.append(str(block.get("text") or ""))
                    elif block.get("type") == "tool_result":
                        content_sub = block.get("content")
                        if isinstance(content_sub, list):
                            sub_texts = [str(x.get("text") or "") for x in content_sub if isinstance(x, dict)]
                            text_blocks.append("【工具结果】\n" + "\n".join(sub_texts))
                        else:
                            text_blocks.append("【工具结果】\n" + str(content_sub or ""))
                    elif block.get("type") == "tool_use":
                        text_blocks.append(f"【调用工具 {block.get('name')}】: {json.dumps(block.get('input') or {}, ensure_ascii=False)}")
                elif isinstance(block, str):
                    text_blocks.append(block)
            text = "\n".join(text_blocks)
        if text.strip():
            turns.append((role, text.strip()))

    full_parts = []
    if system_text:
        full_parts.append(f"【系统设定】\n{system_text}\n")
    for r, t in turns:
        r_name = "User" if r == "user" else "Assistant"
        full_parts.append(f"{r_name}: {t}")
    prompt = "\n\n".join(full_parts)
    if not turns or not prompt:
        raise HTTPException(400, "messages 为空")

    model = resolve_model(req.model, default="muse-spark")
    acc_id = _selected_id(req.muse_account_id)

    msg_id = "msg_" + uuid.uuid4().hex[:24]
    timeout = int(CFG.chat_timeout)

    if req.stream:
        def sync_stream():
            try:
                start_usage = _chat_usage(prompt, "")
                yield _sse_event("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": start_usage["prompt_tokens"],
                            "output_tokens": 0,
                        },
                    },
                })
                yield _sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                })
                raw_out: list[str] = []
                for chunk in safe_chat_stream(prompt, timeout, account_id=acc_id):
                    raw_out.append(chunk)
                    for piece in _pace_text(chunk):
                        yield _sse_event("content_block_delta", {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": piece},
                        })
                yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})
                final_usage = _chat_usage(prompt, "".join(raw_out))
                yield _sse_event("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": final_usage["completion_tokens"]},
                })
                yield _sse_event("message_stop", {"type": "message_stop"})
            except MuseAuthError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "authentication_error", "message": str(exc)}})
            except MuseGenerationError as exc:
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
            except Exception as exc:  # noqa: BLE001
                log.warning("anthropic messages 流式失败: %s", exc)
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})

        return StreamingResponse(
            sync_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers=_usage_headers(_SSE_HEADERS),
        )

    def run() -> str:
        return "".join(safe_chat_stream(prompt, timeout, account_id=acc_id))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers())
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
        },
    }


@app.get("/v1/media/{name}")
def get_media(name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    return FileResponse(p)


@app.get("/admin/generation-queue")
def get_generation_queue(_=Depends(auth)):
    return QUEUE_POLICY.settings()

@app.put("/admin/generation-queue")
def save_generation_queue(req: QueueSettings, _=Depends(auth)):
    QUEUE_POLICY.save(req)
    return QUEUE_POLICY.settings()

@app.get("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str):
    try:
        path = video_thumbnail(CFG.media_dir, os.path.join(CFG.data_dir, "thumbnails"), name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError:
        raise HTTPException(404, "文件不存在")
    except ThumbnailUnavailable:
        raise HTTPException(503, "视频缩略图暂不可用")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _clear_media_thumbnail(name: str):
    try:
        clear_thumbnail(os.path.join(CFG.data_dir, "thumbnails"), name)
    except OSError:
        log.warning("Could not remove cached thumbnail for %s", name)


# ------------------------- 管理：总览 -------------------------
@app.get("/admin/status")
def admin_status(_=Depends(auth)):
    base = _public_base()
    return {
        "accounts": store.list_accounts(),
        "stats": store.stats(),
        "generation_queue": QUEUE_POLICY.settings(),
        "tasks": store.list_tasks(20),
        "media_count": len(os.listdir(CFG.media_dir))
        if os.path.isdir(CFG.media_dir) else 0,
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "profiles_root": store.profiles_root(),
        "essential_cookies": list(ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": CFG.site_url, "cdp_port": CFG.cdp_port,
                   "image_timeout": CFG.image_timeout,
                   "video_timeout": CFG.video_timeout,
                   "host": CFG.host, "port": CFG.port,
                   "public_base": base},
    }


# ------------------------- 管理：一键登录 -------------------------
class LoginRequest(BaseModel):
    proxy: AccountProxy | None = None
    label: str = ""
    relogin_id: str = ""
    email: str = ""
    password: str = ""
    profile_dir: str = ""
    provider: str = "muse"
    site_url: str = ""


@app.post("/admin/login/start")
def login_start(req: LoginRequest, _=Depends(auth)):
    """弹出可见浏览器登录 muse.ai，成功后自动把 Cookie 加入账号池。"""
    if req.email or req.password:
        raise HTTPException(400, '请在独立登录窗口中手动登录，不接收账号密码')
    label = req.label.strip()
    relogin_id = req.relogin_id.strip()
    proxy = req.proxy.configuration() if req.proxy else None
    if relogin_id:
        existing = store.get_account(relogin_id)
        if not existing:
            raise HTTPException(404, '要重新登录的账号不存在')
        with ACCOUNT_POOL.cond:
            if relogin_id in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, '账号正在执行任务或检测，请稍后再登录')
        label = existing.get('label') or label
        proxy = existing.get('proxy')
        provider = provider_of(existing)
        site_url = site_url_of(existing)
    else:
        provider = provider_of({'provider': req.provider})
        site_url = req.site_url
    try:
        with ACCOUNT_POOL.cond:
            if relogin_id:
                if ADMIN_BROWSERS.status(relogin_id).get('busy'):
                    raise HTTPException(409, '对话中，请稍后重新登录')
                ADMIN_BROWSERS.close(relogin_id)
            return LOGIN.start(label, proxy=proxy, relogin_id=relogin_id,
                               profile_dir='',
                           provider=provider, site_url=site_url)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, '无法启动登录浏览器，请检查本机浏览器路径和端口') from exc


@app.get("/admin/login/status")
def login_status(_=Depends(auth)):
    return LOGIN.status()


@app.post("/admin/login/cancel")
def login_cancel(_=Depends(auth)):
    return LOGIN.cancel()


@app.get("/admin/login/frame")
def login_frame(_=Depends(auth)):
    data = LOGIN.frame()
    if not data:
        raise HTTPException(409, '登录页面尚未就绪，请稍候')
    return Response(content=data, media_type='image/jpeg',
                    headers={'Cache-Control': 'no-store'})


@app.post("/admin/login/input")
def login_input(payload: dict = Body(...), _=Depends(auth)):
    try:
        LOGIN.send_input(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {'ok': True}


@app.post("/admin/login/reload")
def login_reload(_=Depends(auth)):
    try:
        LOGIN.reload()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'ok': True}




# ------------------------- 管理：用量统计 -------------------------
@app.get("/admin/usage")
def admin_usage(days: int = 7, _=Depends(auth)):
    """接口用量（本机估算）与生成任务概览。"""
    data = USAGE.snapshot(days)
    counts = {"total": 0, "image": 0, "video": 0, "succeeded": 0,
              "failed": 0, "processing": 0}
    for task in store.list_tasks(500):
        counts["total"] += 1
        kind = task.get("kind")
        if kind in ("image", "video"):
            counts[kind] += 1
        status = task.get("status")
        if status == "succeeded":
            counts["succeeded"] += 1
        elif status == "failed":
            counts["failed"] += 1
        elif status in ("queued", "processing"):
            counts["processing"] += 1
    data["tasks"] = counts
    return data


# ------------------------- 管理：若道社区 -------------------------
class CommunityLoginRequest(BaseModel):
    email: str = ""
    password: str = ""


class CommunityPostRequest(BaseModel):
    body: str = ""
    parent_id: str = ""


def _community_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except CommunityError as exc:
        # 401 留给本机管理台鉴权；若道侧的登录失效 / 密码错误统一按 400 抛给页面
        raise HTTPException(400 if exc.status == 401 else (exc.status or 502), exc.message) from exc


@app.get("/admin/community")
def community_snapshot(refresh: int = 0, _=Depends(auth)):
    return _community_call(COMMUNITY.snapshot, bool(refresh))


@app.post("/admin/community/login")
def community_login(req: CommunityLoginRequest, _=Depends(auth)):
    return _community_call(COMMUNITY.login, req.email, req.password)


@app.post("/admin/community/logout")
def community_logout(_=Depends(auth)):
    return COMMUNITY.logout()


@app.post("/admin/community/comments")
def community_post(req: CommunityPostRequest, _=Depends(auth)):
    return _community_call(COMMUNITY.post, req.body, req.parent_id)


@app.delete("/admin/community/comments/{cid}")
def community_delete(cid: str, _=Depends(auth)):
    return _community_call(COMMUNITY.delete, cid)

# ------------------------- 管理：账号池 -------------------------
def _magpie(path, body=None):
    import requests
    try:
        with requests.Session() as client:
            client.trust_env = False
            r = client.request('POST' if body else 'GET', 'http://127.0.0.1:3425/v1/' + path,
                               json=body, timeout=(2, 60), allow_redirects=False)
            if r.status_code != 200:
                raise HTTPException(502, f'Magpie 返回 HTTP {r.status_code}')
            return r.json()
    except (requests.RequestException, ValueError) as exc:
        raise HTTPException(502, '未连接 Magpie，请确认本机 3425 端口已启动') from exc


@app.get('/admin/magpie')
def magpie_info(_=Depends(auth)):
    rows = _magpie('models').get('data', [])
    model = next((x['id'] for x in rows if isinstance(x, dict) and x.get('id')
                  and not re.search('image|video|embed|whisper|tts', x['id'], re.I)), None)
    if not model:
        raise HTTPException(503, 'Magpie 没有返回可用文本模型')
    return {'model': model}


@app.post('/admin/accounts/{aid}/diagnose')
def diagnose_local(aid: str, _=Depends(auth)):
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, '账号不存在')
    events = [{k: e.get(k) for k in ('at', 'action', 'status', 'message')}
              for e in (acc.get('diagnostics') or [])[-5:]]
    if not events:
        raise HTTPException(400, '还没有本地诊断记录')
    messages = [{'role': 'system', 'content': '你是服务诊断助手。仅根据以下本地状态摘要，用中文简要说明登录、限流或额度问题。给出遵守平台限制的处理建议。无法确认时说明原因，不建议切号、改 IP 或重试受限请求。'},
                {'role': 'user', 'content': json.dumps(events, ensure_ascii=False)}]
    model = magpie_info()['model']
    result = _magpie('chat/completions', {'model': model, 'messages': messages, 'stream': False})
    try:
        text = result['choices'][0]['message']['content']
        if not isinstance(text, str) or not text.strip():
            raise ValueError()
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise HTTPException(502, 'Magpie 未返回诊断文本') from exc
    return {'model': model, 'text': text}


def _threads(aid):
    if not store.get_account(aid) or not re.fullmatch(r'[a-zA-Z0-9_-]+', aid):
        raise HTTPException(404, '账号不存在')
    path = os.path.join(CFG.data_dir, 'threads', aid+'.json')
    if not os.path.exists(path):
        return path, {}
    with open(path, encoding='utf8') as f:
        return path, json.load(f)


install_groups(app, auth, store, ACCOUNT_POOL, ADMIN_BROWSERS, _diagnose, _bind_account_proxy, _clear_account_proxy)


def _require_muse_account(aid: str):
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, '账号不存在')
    if provider_of(acc) != 'muse':
        raise HTTPException(400, '当前仅 Muse 账号支持官网历史与在线对话，请切换到该账号的浏览器标签页')
    return acc


@app.get('/admin/accounts/{aid}/threads')
def threads(aid: str, _=Depends(auth)):
    _require_muse_account(aid)
    with _LOCK:
        _, records = _threads(aid)
        tasks = [{k:t.get(k) for k in ('id','kind','prompt','created_at','status','progress','error','muse_thread_id','account')}
                 for t in store.list_tasks(limit=None) if (t.get('owner_id') or t.get('account')) == aid]
        return {'threads': records, 'tasks': tasks, 'native': muse_session.HELPER.is_file()}


@app.post('/admin/accounts/{aid}/legacy')
def import_legacy(aid: str, rows: list[ChatMessage], _=Depends(auth)):
    with _LOCK:
        path, records = _threads(aid)
        if 'legacy' not in records and rows:
            if len(rows)>100 or any(m.role not in ('user','assistant') or not isinstance(m.content,str) for m in rows):
                raise HTTPException(400, '旧会话格式不正确')
            records['legacy'] = {'title':'旧版聊天记录','updated':0,
                                 'rows':[{'role':m.role,'content':m.content} for m in rows]}
            _write(path, records)
    return {'ok':True}


@app.post('/admin/accounts/{aid}/history')
def sync_history(aid: str, body: dict, _=Depends(auth)):
    tid = body.get('id', '')
    if not isinstance(tid, str):
        raise HTTPException(400, '会话编号错误')
    _require_muse_account(aid)
    with _LOCK:
        _, records = _threads(aid)
        record = records.get(tid) if tid else None
        remote = (record or {}).get('path') or ''
        if tid and record is None:
            raise HTTPException(404, '会话不存在')
        if tid and not remote:
            raise HTTPException(400, '该会话还没有绑定官网地址，请先在此会话发送一条消息')
    try:
        if remote:
            got = ADMIN_BROWSERS.history(aid, path=remote, limit=60)
            items = got.get('messages') or []
            with _LOCK:
                path, latest = _threads(aid)
                rec = latest.setdefault(tid, {'rows': [], 'title': record.get('title') or '官网会话'})
                rec['snapshot'] = items
                rec['path'] = got.get('path') or remote
                if got.get('title') and (not rec.get('title') or rec.get('title') == '官网会话'):
                    rec['title'] = got['title']
                rec['updated'] = rec.get('updated') or time.time()
                _write(path, latest)
            return {'count': len(items), 'path': got.get('path') or remote,
                    'session_id': got.get('session_id') or ''}
        links = ADMIN_BROWSERS.list_threads(aid)
        if muse_session.HELPER.is_file() and (store.get_account(aid) or {}).get('ok') is False:
            store.mark(aid, True, '')
        items = []
        with _LOCK:
            path, latest = _threads(aid)
            known = {r.get('path') for r in latest.values() if r.get('path')}
            for item in links:
                link = item.get('path')
                if not link:
                    continue
                title = item.get('title') or '官网会话'
                items.append({'path': link, 'title': title})
                if link not in known:
                    latest[uuid.uuid4().hex] = {
                        'title': title, 'path': link, 'rows': [], 'updated': 0,
                    }
                    known.add(link)
                else:
                    for rec in latest.values():
                        if (rec.get('path') == link and not rec.get('rows')
                                and not rec.get('snapshot')
                                and (not rec.get('title') or rec.get('title') == '官网会话')):
                            rec['title'] = title
                            break
            _write(path, latest)
        return {'count': len(items)}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        message = _diagnose(aid, '官网历史', exc, hold_rate_limit=False)
        raise HTTPException(502, f'{message}（{exc}）') from exc


@app.post('/admin/accounts/{aid}/talk')
def talk(aid: str, body: dict, _=Depends(auth)):
    acc = _require_muse_account(aid)
    text = body.get('text')
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 12000:
        raise HTTPException(400, '请输入 1 至 12000 字')
    tid = body.get('id', '') or uuid.uuid4().hex
    if not isinstance(tid, str):
        raise HTTPException(400, '会话编号错误')
    with _LOCK:
        path, records = _threads(aid)
        if body.get('id') and tid not in records:
            raise HTTPException(404, '会话不存在')
        record = records.setdefault(tid, {'title': text[:40], 'rows': []})
        rows = record['rows']
        if rows and rows[-1].get('pending') and time.time() - rows[-1]['at'] < 650:
            raise HTTPException(409, '上一条消息仍在处理')
        studio = {'path': record.get('path')}
        now = time.time()
        rows.append({'role': 'user', 'content': text, 'at': now})
        prompt = text if studio['path'] or muse_session.HELPER.is_file() else build_chat_prompt(
            [ChatMessage(role=m['role'], content=m['content']) for m in rows if not m.get('error')][-21:])
        rows.append({'role': 'assistant', 'content': '', 'at': now, 'pending': True})
        index = len(rows) - 1
        record['updated'] = now
        _write(path, records)

    def stream():
        leased = False
        reply = {'role': 'assistant', 'content': '', 'error': '连接中断，请检查官网会话后再发送'}
        try:
            yield json.dumps({'id': tid}) + '\n'
            native = (studio['path'] or '').startswith(muse_session.PREFIX) or (not studio['path'] and muse_session.HELPER.is_file())
            yield json.dumps({'status': '正在连接 Muse 原生会话…' if native else '正在打开 Muse 网页会话…'}) + '\n'
            ACCOUNT_POOL.acquire(aid, timeout=60)
            leased = True
            browser = ADMIN_BROWSERS.get(aid)
            for piece in browser.chat_stream(prompt, 300, studio=studio):
                if isinstance(piece, dict):
                    if 'content' in piece:
                        reply['content'] = piece['content']
                        if piece.get('media'):
                            reply['media'] = piece['media']
                        yield json.dumps({'content': reply['content']}, ensure_ascii=False) + '\n'
                    else:
                        with _LOCK:
                            _, current = _threads(aid)
                            if tid in current and studio.get('path'):
                                current[tid]['path'] = studio['path']
                                _write(path, current)
                        yield json.dumps(piece) + '\n'
                else:
                    reply['content'] += piece
                    yield json.dumps({'delta': piece}) + '\n'
            if reply['content'] or reply.get('media'):
                if native and acc.get('ok') is False:
                    store.mark(aid, True, '')
                del reply['error']
            else:
                reply['error'] = 'Muse 没有返回文本'
        except Exception as exc:  # noqa: BLE001
            original = str(exc) or type(exc).__name__
            reply['error'] = original[:2000]
            try:
                if leased:
                    _diagnose(aid, '对话', exc)
            except Exception:  # noqa: BLE001
                pass
        finally:
            if leased:
                ACCOUNT_POOL.release(aid)
            try:
                with _LOCK:
                    _, latest = _threads(aid)
                    reply['at'] = time.time()
                    if tid in latest:
                        latest[tid]['rows'][index] = reply
                        latest[tid]['updated'] = reply['at']
                        if studio.get('path'):
                            latest[tid]['path'] = studio['path']
                        _write(path, latest)
            except Exception:  # noqa: BLE001
                reply['error'] = '无法保存对话记录，请检查本地磁盘，不要重复发送'
                log.warning('保存对话记录失败')
        yield json.dumps({'done': True, 'error': reply.get('error')}) + '\n'
    return StreamingResponse(stream(), media_type='application/x-ndjson')


@app.get('/admin/videos')
@app.get('/admin/accounts/{aid}/videos')
def account_videos(aid: str = '', _=Depends(auth)):
    if aid and not store.get_account(aid):
        raise HTTPException(404, '账号不存在')
    rows = []
    for t in store.list_tasks(limit=None, account=aid or None, kind='video'):
        row = {k: t.get(k) for k in ('id', 'status', 'prompt', 'created_at', 'progress', 'error', 'account', 'attempt')}
        if t.get('status') == 'completed':
            name = (t.get('result') or {}).get('filename')
            if name and name == os.path.basename(name) and name.lower().endswith(('.mp4','.webm','.mov')):
                file = os.path.join(CFG.media_dir, name)
                if os.path.isfile(file):
                    row['video_path'] = os.path.abspath(file)
        rows.append(row)
    return {'videos': rows}


@app.get("/admin/accounts")
def list_accounts(_=Depends(auth)):
    with ACCOUNT_POOL.cond:
        accounts = store.list_accounts()
        for a in accounts:
            a["busy"] = a["id"] in ACCOUNT_POOL.busy_accounts
        return {"accounts": accounts, "stats": store.stats()}


@app.post("/admin/pool/enable")
def enable_pool(_=Depends(auth)):
    with ACCOUNT_POOL.cond:
        enabled = store.enable_pool()
        store.select_account(None, auto_switch=True)
        ACCOUNT_POOL.cond.notify_all()
    return {"enabled": enabled}


@app.get("/admin/accounts/export")
def export_accounts(format: str = "json", _=Depends(auth)):
    """导出账号。默认 JSON（含 Cookie、有效期、启用状态与代理），`?format=txt` 兼容旧版纯文本。"""
    if format == "txt":
        lines = []
        for acc in store.accounts:
            cookies = acc.get("cookies") or {}
            if not cookies:
                continue
            label = re.sub(r"[|\r\n]+", " ", str(acc.get("label") or "")).strip()
            header = "; ".join(f"{k}={v}" for k, v in cookies.items())
            lines.append(f"{label or acc.get('id', '')} | {header}")
        body = "\n".join(lines) + ("\n" if lines else "")
        name = "muse-accounts-%s.txt" % time.strftime("%Y%m%d-%H%M%S")
        return Response(body, media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="%s"' % name})
    accounts = []
    for acc in store.accounts:
        cookies = acc.get("cookies") or {}
        if not cookies:
            continue
        item = {"label": acc.get("label") or acc.get("id", ""),
                "cookies": cookies,
                "cookies_exp": acc.get("cookies_exp") or {},
                "enabled": bool(acc.get("enabled", True)),
                "provider": provider_of(acc),
                "site_url": site_url_of(acc)}
        proxy = acc.get("proxy") or {}
        if proxy.get("server"):
            item["proxy"] = {"server": proxy["server"],
                             "username": proxy.get("username", ""),
                             "password": proxy.get("password", "")}
        accounts.append(item)
    payload = {"format": "muse2api-accounts", "version": 1,
               "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "accounts": accounts}
    name = "muse-accounts-%s.json" % time.strftime("%Y%m%d-%H%M%S")
    return Response(json.dumps(payload, ensure_ascii=False, indent=2),
                    media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % name})


@app.get("/admin/accounts/{aid}/cookies")
def export_account_cookies(aid: str, format: str = "json", _=Depends(auth)):
    """导出单个账号的 Cookie（JSON 或 txt），格式与批量导出/导入一致。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, '账号不存在')
    cookies = acc.get("cookies") or {}
    if format == "txt":
        label = re.sub(r"[|\r\n]+", " ", str(acc.get("label") or aid)).strip()
        header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        body = f"{label or aid} | {header}\n"
        name = f"muse-cookie-{aid}.txt"
        return Response(body, media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})
    item = {"label": acc.get("label") or aid,
            "cookies": cookies,
            "cookies_exp": acc.get("cookies_exp") or {},
            "enabled": bool(acc.get("enabled", True)),
            "provider": provider_of(acc),
            "site_url": site_url_of(acc)}
    proxy = acc.get("proxy") or {}
    if proxy.get("server"):
        item["proxy"] = {"server": proxy["server"],
                         "username": proxy.get("username", ""),
                         "password": proxy.get("password", "")}
    payload = {"format": "muse2api-accounts", "version": 1,
               "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "accounts": [item]}
    name = f"muse-account-{aid}.json"
    return Response(json.dumps(payload, ensure_ascii=False, indent=2),
                    media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/admin/settings")
def get_admin_settings(_=Depends(auth)):
    return {"profiles_root": store.profiles_root(), "unified_supported": True,
            "custom_profiles_root": bool(str(store.settings.get('profiles_root') or '').strip()),
            "auto_switch": store.auto_switch(),
            "current_account_id": store.settings.get("current_account_id") or ""}


@app.put("/admin/settings")
def put_admin_settings(payload: dict = Body(...), _=Depends(auth)):
    if "auto_switch" in payload and not isinstance(payload["auto_switch"], bool):
        raise HTTPException(400, 'auto_switch 必须是布尔值')
    if "auto_switch" in payload or "current_account_id" in payload:
        with ACCOUNT_POOL.cond, _LOCK:
            fixed = payload.get("current_account_id", store.settings.get("current_account_id"))
            auto = payload.get("auto_switch", store.auto_switch())
            if not auto and not store.pick_account(expected=fixed or "", record_use=False):
                raise HTTPException(409, '请选择可用的固定账号')
            try:
                store.select_account(fixed if not auto else payload.get("current_account_id"), auto_switch=auto)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from exc
            ACCOUNT_POOL.cond.notify_all()
    if not isinstance(payload.get('profiles_root'), str):
        return get_admin_settings()
    raw = payload['profiles_root'].strip()
    if raw and not os.path.isabs(raw):
        raise HTTPException(400, '环境保存目录必须是绝对路径')
    root = os.path.normpath(raw or os.path.join(store.cfg.profile_root, 'accounts'))
    with ACCOUNT_POOL.cond:
        if ACCOUNT_POOL.busy_accounts or ADMIN_BROWSERS.any_busy() or LOGIN.status().get('running'):
            raise HTTPException(409, '正在登录、对话或执行任务，结束后再更改目录')
        ADMIN_BROWSERS.close_all()
        try:
            moved = store.relocate_profiles(root, custom=bool(raw), unify=payload.get('unify') is True)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, f'目录未切换：{exc}') from exc
    return {**get_admin_settings(), 'moved': moved, 'unified': payload.get('unify') is True}


def _add_session(cookies, label, expires, profile_dir='', provider='muse', site_url='', enabled=True):
    provider = provider_of({'provider': provider})
    if provider == 'muse' and not cookies.get('hatch_sess'):
        raise HTTPException(400, '缺少必要的登录会话 Cookie')
    if provider != 'muse' and not cookies:
        raise HTTPException(400, 'Cookie 不能为空')
    resolved_site = site_url_of(None, provider, site_url)
    if not resolved_site.lower().startswith('https://'):
        raise HTTPException(400, '站点地址需以 https:// 开头')
    raw = str(profile_dir or '').strip()
    if raw and not os.path.isabs(raw):
        raise HTTPException(400, '环境保存目录必须是绝对路径')
    try:
        return store.add_account(cookies, label, cookies_exp=expires,
                                 profile_dir=os.path.normpath(raw) if raw else '',
                                 provider=provider, site_url=resolved_site,
                                 enabled=enabled)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/admin/accounts")
def add_account(req: AccountRequest, _=Depends(auth)):
    proxy = req.proxy.configuration() if req.proxy else None
    added: list[dict] = []
    seen: list[dict] = []          # 本次导入的所有 cookie，用来检查核心项是否齐全

    if req.batch or (req.cookie_header and len(req.cookie_header.strip().splitlines()) > 1):
        raise HTTPException(400, '每次仅允许添加一个账号')
    cookies = dict(req.cookies)
    if req.cookie_header:
        cookies.update(parse_cookie_text(req.cookie_header))
    if cookies:
        acc = _add_session(cookies, req.label, req.expires, req.profile_dir,
                           provider=req.provider, site_url=req.site_url, enabled=req.enabled)
        seen.append(cookies)
        added.append({"id": acc["id"], "label": acc["label"],
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at"),
                      "profile_dir": store.account_profile_dir(acc)})

    if not added:
        raise HTTPException(400, "未解析到任何 cookie，请检查格式")

    if proxy:
        for account in added:
            store.update_account(account["id"], proxy=proxy)

    missing = ([n for n in ESSENTIAL_COOKIES if not any(n in c for c in seen)]
               if provider_of({'provider': req.provider}) == 'muse' else [])
    return {"added": added, "count": len(added),
            "essential_missing": missing,
            "warning": (f"缺少核心 cookie：{', '.join(missing)}，该账号可能无法生成"
                        if missing else "")}


@app.post("/admin/accounts/import")
def import_accounts(req: AccountImportRequest, _=Depends(auth)):
    """导入 `format=muse2api-accounts` JSON，保留标签、Cookie 有效期、启用状态与代理。"""
    if len(req.accounts) != 1:
        raise HTTPException(400, '每次仅允许导入一个账号')
    added: list[dict] = []
    seen: list[dict] = []
    for item in req.accounts:
        cookies = {str(k): str(v) for k, v in item.cookies.items()
                   if v is not None and str(v).strip()}
        if item.cookie_header:
            cookies.update(parse_cookie_text(item.cookie_header))
        if not cookies:
            continue
        acc = _add_session(cookies, item.label, item.cookies_exp, '',
                           provider=item.provider, site_url=item.site_url,
                           enabled=item.enabled)
        if item.proxy:
            store.update_account(acc["id"], proxy=item.proxy.configuration())
        seen.append(cookies)
        added.append({"id": acc["id"], "label": acc["label"],
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at"),
                      "profile_dir": store.account_profile_dir(acc)})
    if not added:
        raise HTTPException(400, "JSON 里没有可导入的账号，请检查 accounts[].cookies")
    missing = ([n for n in ESSENTIAL_COOKIES if not any(n in c for c in seen)]
               if all(provider_of({'provider': i.provider}) == 'muse' for i in req.accounts) else [])
    return {"added": added, "count": len(added),
            "essential_missing": missing,
            "warning": (f"缺少核心 cookie：{', '.join(missing)}，该账号可能无法生成"
                        if missing else "")}


# One short-lived receipt per account; credentials are represented only by a hash.
_PROXY_TEST_RECEIPTS: dict[str, dict] = {}
_PROXY_TEST_RECEIPT_TTL = 300


def _proxy_test_identity(proxy: dict, cookies: dict | None) -> str:
    value = json.dumps({"proxy": proxy, "cookies": cookies or {}},
                       sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(auth)):
    browser_changed = False
    old_profile = ''
    with ACCOUNT_POOL.cond:
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, "账号不存在")
        if (req.enabled is True or 'proxy' in req.model_fields_set) and (
                max(existing.get('hold_until') or 0, existing.get('video_cooldown_until') or 0) > time.time()):
            raise HTTPException(409, '暂停期间不可启用账号或更换网络设置')
        if req.enabled is not None and aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, '账号正在运行任务，暂时不能更改启用状态')
        if req.profile_dir is not None:
            raw_dir = req.profile_dir.strip()
            if raw_dir and not os.path.isabs(raw_dir):
                raise HTTPException(400, '环境保存目录必须是绝对路径')
        changes = {"label": req.label, "enabled": req.enabled}
        if "proxy" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改代理")
            proxy = req.proxy.configuration(existing.get("proxy")) if req.proxy else {}
            if proxy != (existing.get("proxy") or {}):
                changes.update(proxy=proxy, synced_at=0, last_keepalive=0,
                               checked_at=0, proxy_status={},
                               note="代理已修改，请重新测试")
                receipt = _PROXY_TEST_RECEIPTS.get(aid)
                if (proxy and receipt and 0 <= time.monotonic() - receipt["at"] <= _PROXY_TEST_RECEIPT_TTL
                        and receipt["identity"] == _proxy_test_identity(proxy, existing.get("cookies"))):
                    changes["proxy_status"] = dict(receipt["result"])
                    changes["note"] = "代理配置已保存，账号浏览器状态待测试"
                engine._last_http_renew.pop(aid, None)
                browser_changed = True
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        if "provider" in req.model_fields_set or "site_url" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改服务类型")
            old_provider = provider_of(existing)
            new_provider = provider_of({'provider': req.provider}) if req.provider is not None else old_provider
            if req.site_url is not None:
                raw_site = req.site_url.strip()
            elif new_provider != old_provider:
                raw_site = ''
            else:
                raw_site = existing.get('site_url') or ''
            if raw_site and not raw_site.lower().startswith('https://'):
                raise HTTPException(400, '站点地址需以 https:// 开头')
            if new_provider == 'custom' and not raw_site:
                raise HTTPException(400, '自定义站点地址需以 https:// 开头')
            new_site = site_url_of(None, new_provider, raw_site)
            if new_site != site_url_of(existing) or new_provider != old_provider:
                changes.update(provider=new_provider, site_url=new_site, ok=None, synced_at=0,
                               note='服务类型或站点已修改，请重新登录验证')
                browser_changed = True
        if "profile_dir" in req.model_fields_set:
            raw_dir = (req.profile_dir or '').strip()
            new_dir = os.path.normpath(raw_dir) if raw_dir else ''
            if new_dir != str(existing.get("profile_dir") or ''):
                if aid in ACCOUNT_POOL.busy_accounts:
                    raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改环境目录")
                old_profile = store.account_profile_dir(existing)
                changes["profile_dir"] = new_dir
                changes["note"] = "独立环境目录已修改，重新打开账号即可生效"
                browser_changed = True
        if browser_changed:
            st = ADMIN_BROWSERS.status(aid)
            if st.get("busy"):
                raise HTTPException(409, "账号浏览器正在对话，请稍后再修改代理或环境目录")
        acc = store.update_account(aid, **changes)
        if not acc:
            raise HTTPException(404, "账号不存在")
        if browser_changed:
            ADMIN_BROWSERS.close(aid)
        result = store.public_account(acc)
    if old_profile and browser_changed:
        new_profile = result.get("profile_dir") or ''
        if (old_profile and new_profile
                and os.path.normcase(os.path.abspath(old_profile)) != os.path.normcase(os.path.abspath(new_profile))
                and os.path.isdir(old_profile) and not os.path.exists(new_profile)):
            try:
                os.makedirs(os.path.dirname(new_profile), exist_ok=True)
                shutil.move(old_profile, new_profile)
                result["note"] = f"已把原浏览器环境迁移到 {new_profile}"
            except OSError as exc:
                result["note"] = f"环境目录已保存，但原环境迁移失败（{exc}），原目录保留在 {old_profile}"
    return result


@app.get('/admin/proxy/nodes')
def proxy_nodes(_=Depends(auth)):
    return store.proxy_nodes()


@app.post('/admin/proxy/nodes')
def save_proxy_node(req: ProxyTestRequest, aid: str | None = None, _=Depends(auth)):
    account = store.get_account(aid) if aid else {}
    if account is None:
        raise HTTPException(404, '账号不存在')
    return store.proxy_nodes(add=req.proxy.configuration(account.get('proxy')))


@app.delete('/admin/proxy/nodes/{node_id}')
def remove_proxy_node(node_id: str, _=Depends(auth)):
    return store.proxy_nodes(remove=node_id)


def _exit_ip(proxy):
    import ipaddress
    import requests
    with request_proxy_context(proxy) as options, requests.Session() as session:
        session.trust_env = False
        response = session.get('https://api.ipify.org?format=json', timeout=(5, 10),
                               allow_redirects=False, **options)
        if response.status_code != 200:
            raise MuseProxyError('代理出口检测未成功，请检查代理连接或认证')
        return str(ipaddress.ip_address(response.json()['ip']))


@app.post('/admin/proxy/exit')
def check_exit(req: ProxyTestRequest, aid: str | None = None, _=Depends(auth)):
    import requests
    account = store.get_account(aid) if aid else {}
    if account is None:
        raise HTTPException(404, '账号不存在')
    proxy = req.proxy.configuration(account.get('proxy'))
    start = time.monotonic()
    try:
        ip = _exit_ip(proxy)
    except (MuseProxyError, requests.RequestException, ValueError, KeyError, TypeError, OSError) as exc:
        raise HTTPException(502, '出口检测失败，请检查代理地址、认证及网络') from exc
    return {'exit_ip': ip, 'latency_ms': round(1000 * (time.monotonic() - start))}


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(auth)):
    import requests
    with _account_operation(aid, '连接检测') as acc:
        proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else _account_proxy(acc)
        if not proxy:
            raise HTTPException(400, "请输入代理链接或先保存该账号的代理")
        identity = _proxy_test_identity(proxy, acc.get("cookies"))
        result = {"ok": False, "proxy_configured": True, "proxy_reachable": False,
                  "exit_ip": None, "session_ok": None, "workspace_status": None}
        try:
            result["exit_ip"] = _exit_ip(proxy)
            result["proxy_reachable"] = True
            checked = engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
                                                wake_vm=False, proxy=proxy)
            result.update(ok=True, session_ok=True, workspace_status=checked.get("status"),
                          message="代理出口与 Muse 会话检查通过；生成能力请使用账号测试和实际任务验证")
        except MuseAuthError as exc:
            _diagnose(aid, '连接检测', exc)
            result.update(session_ok=False, message="代理可连接，但 Muse 会话认证失败，请重新导入 Cookie")
        except MuseProxyError as exc:
            result['message'] = _diagnose(aid, '连接检测', exc)
        except MuseSessionUnavailable as exc:
            _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=_diagnose(aid, '连接检测', exc))
        except MuseGenerationError as exc:
            result.update(session_ok=False, message=_diagnose(aid, '连接检测', exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result['message'] = '代理出口检测失败，请检查代理地址、认证和网络'
            store.report(aid, '连接检测', result['message'])
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with ACCOUNT_POOL.cond:
            current = store.get_account(aid)
            if current and identity == _proxy_test_identity(proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = proxy == _account_proxy(current)
                if tested_saved:
                    store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, purge_profile: bool = False, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, '账号正在使用中')
        acc = store.get_account(aid)
        if not acc:
            raise HTTPException(404, '账号不存在')
        if ADMIN_BROWSERS.status(aid).get('busy'):
            raise HTTPException(409, '账号浏览器正在对话，请稍后再删除')
        profile = store.account_profile_dir(acc) if acc else ''
        custom = str(acc.get('profile_dir') or '').strip() if acc else ''
        purge_path = ''
        if purge_profile and profile:
            p = os.path.abspath(profile)
            root = os.path.abspath(store.profiles_root())
            if (custom or not re.fullmatch(r'[a-zA-Z0-9_-]+', aid)
                    or os.path.normcase(os.path.realpath(p)) != os.path.normcase(os.path.join(os.path.realpath(root), aid))):
                raise HTTPException(400, '只能清理程序自动创建的账号子目录。请先在设置中统一保存目录')
            purge_path = p
        ADMIN_BROWSERS.close(aid)
        if not store.delete_account(aid):
            raise HTTPException(404, '账号不存在')
        _PROXY_TEST_RECEIPTS.pop(aid, None)
        engine._last_http_renew.pop(aid, None)
        if re.fullmatch(r'[a-zA-Z0-9_-]+', aid):
            try:
                tp = os.path.join(CFG.data_dir, 'threads', aid + '.json')
                if os.path.isfile(tp):
                    os.unlink(tp)
            except OSError:
                pass
        if purge_path:
            shutil.rmtree(purge_path, ignore_errors=True)
    return {"deleted": True, "id": aid, "profile_removed": bool(purge_path) and not os.path.exists(purge_path)}


@app.post("/admin/accounts/{aid}/browser/open")
def account_browser_open(aid: str, payload: dict | None = Body(default=None), _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, '账号不存在')
    payload = payload or {}
    url = payload.get('url') if isinstance(payload, dict) else None
    refresh = bool(payload.get('refresh')) if isinstance(payload, dict) else False
    try:
        with ACCOUNT_POOL.cond:
            return ADMIN_BROWSERS.start(aid, url=url, refresh=refresh)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        _diagnose(aid, '独立浏览器', exc)
        raise HTTPException(502, f'打开账号浏览器失败：{exc}') from exc


@app.get("/admin/accounts/{aid}/browser/status")
def account_browser_status(aid: str, text: bool = False, _=Depends(auth)):
    try:
        return ADMIN_BROWSERS.status(aid, include_text=text)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/admin/accounts/{aid}/browser/frame")
def account_browser_frame(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, '账号不存在')
    data = ADMIN_BROWSERS.frame(aid)
    if not data:
        raise HTTPException(409, '账号浏览器画面尚未就绪，请稍候')
    return Response(content=data, media_type='image/jpeg',
                    headers={'Cache-Control': 'no-store'})


@app.post("/admin/accounts/{aid}/browser/input")
def account_browser_input(aid: str, payload: dict = Body(...), _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, '账号不存在')
    try:
        return ADMIN_BROWSERS.input(aid, payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f'操作账号浏览器失败：{exc}') from exc


@app.post("/admin/accounts/{aid}/browser/close")
def account_browser_close(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, '账号不存在')
    if ADMIN_BROWSERS.status(aid).get('busy'):
        raise HTTPException(409, '账号浏览器正在对话，请稍后关闭')
    return ADMIN_BROWSERS.close(aid)


@app.post("/admin/accounts/{aid}/browser/cookies/sync")
def account_browser_sync_cookies(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, '账号不存在')
    try:
        return ADMIN_BROWSERS.sync(aid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f'同步账号浏览器 Cookie 失败：{exc}') from exc


@app.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(auth)):
    """真实打开 muse.ai 验证该账号 cookie 是否仍可登录。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")
    if provider_of(acc) != 'muse':
        return {'ok': True, 'message': '非 Muse 账号不支持官网额度检测，请在浏览器标签页确认登录状态'}

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            try:
                engine.start()
                engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = _sync_cookies(aid)
                try:  # Session validity and quota readability are independent results.
                    quota = engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    _save_quota(aid, quota)
                except Exception as exc:
                    return {'ok': False, 'message': _diagnose(aid, '额度', exc)}
                if store.get_account(aid).get('hold_until'):
                    return {'ok': False, 'message': '周额度已用完，本周已暂停'}
                store.mark(aid, True, '会话有效')
                return {'ok': True, 'message': '会话有效', 'synced': synced, 'quota': quota}
            except Exception as exc:
                return {'ok': False, 'message': _diagnose(aid, '会话检测', exc)}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@app.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(auth)):
    return await test_account(aid, _)


def _clear_profile_cookies(profile_dir: str) -> None:
    """更新账号 Cookie 后清掉独立环境里的旧 Cookie 数据库，避免旧会话覆盖新 Cookie。"""
    if not profile_dir:
        return
    for rel in ("Default/Cookies", "Default/Cookies-journal",
                "Default/Network/Cookies", "Default/Network/Cookies-journal"):
        target = os.path.join(profile_dir, *rel.split("/"))
        try:
            if os.path.isfile(target):
                os.unlink(target)
        except OSError:
            pass


@app.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """更新某个账号的 cookie（用于会话过期后补新 cookie）。"""
    cookies = dict(payload.get("cookies") or {})
    if payload.get("cookie_header"):
        cookies.update(parse_cookie_text(payload["cookie_header"]))
    if not cookies:
        raise HTTPException(400, "未解析到 cookie")
    exp = {k: int(v) for k, v in (payload.get("expires") or {}).items()
           if _pos(v)}
    # 补入的是「全新会话」的 cookie，有效期估算锚点必须重置到当下，
    # 否则会沿用旧会话的锚点，把剩余天数算少。
    with ACCOUNT_POOL.cond:
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, '账号正在使用中')
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, '账号不存在')
        if ADMIN_BROWSERS.status(aid).get('busy'):
            raise HTTPException(409, '账号浏览器正在对话，请稍后再更新 Cookie')
        if max(existing.get('hold_until') or 0, existing.get('video_cooldown_until') or 0) > time.time():
            raise HTTPException(409, '暂停期间不可更换会话')
        provider = provider_of(existing)
        if provider == 'muse':
            if not cookies.get('hatch_sess'):
                raise HTTPException(400, '缺少必要的登录会话 Cookie')
            if any(a['id'] != aid and provider_of(a) == 'muse'
                   and a['cookies'].get('hatch_sess') == cookies['hatch_sess']
                   for a in store.accounts):
                raise HTTPException(409, '该会话属于其他账号')
        elif any(a['id'] != aid and provider_of(a) == provider
                 and (a.get('cookies') or {}) == cookies for a in store.accounts):
            raise HTTPException(409, '该会话属于其他账号')
        engine._last_http_renew.pop(aid, None)
        profile = store.account_profile_dir(existing)
        acc = store.update_account(aid, cookies=cookies, ok=None,
                                   note="已更新 cookie",
                                   expiry_anchor=int(time.time()),
                                   cookies_exp=exp)
        ADMIN_BROWSERS.close(aid)
        _clear_profile_cookies(profile)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


@app.post("/admin/relogin")
def relogin(_=Depends(auth)):
    acc = store.pick_account()
    if not acc:
        raise HTTPException(400, "没有可用账号")
    try:
        with GEN_LOCK, _account_operation(acc["id"]) as selected:
            engine.start()
            engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- 管理：额度 -------------------------
@app.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(auth)):
    """打开 muse.ai 的 Settings 面板读该账号的额度（实时），并缓存到账号记录。

    返回例：{"plan":"Free plan","weekly_reset":"Sep 30",
             "weekly_used_pct":1,"extra_left":"2B tokens left",
             "extra_used_pct":0,"extra_expires":"never"}
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid, '额度', review=True) as acc:
            engine.start()
            q = engine.quota(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
            _save_quota(aid, q)
            return q

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"额度查询失败: {exc}") from exc


@app.post("/admin/accounts/{aid}/clear-cooldown")
async def clear_account_cooldown(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    raise HTTPException(409, '冷却期不可提前解除，到期后请手动复核额度')


@app.post("/admin/quota")
async def query_any_quota(_=Depends(auth)):
    acc = store.pick_account()
    if not acc:
        raise HTTPException(400, "没有可用账号")
    return await query_quota(acc["id"], _)


# ------------------------- 管理：接入信息 / API Key -------------------------
def _public_base() -> str:
    return (CFG.public_base or "").rstrip("/")


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    """生成新的 API Key，写入 .env 并立即生效（不用重启）。"""
    import secrets
    new_key = "m2a_" + secrets.token_hex(24)
    old = CFG.api_key
    CFG.api_key = new_key
    _persist_env("MUSE2API_KEY", new_key)
    return {"ok": True, "api_key": new_key, "previous": old,
            "message": "已生成新 Key 并立即生效；旧 Key 已失效，请更新下游项目"}


def _persist_env(key: str, value: str):
    """把配置写回 .env（保留其它行，原子替换）。"""
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    found = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith(key + "="):
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).strip() + "\n")
    os.replace(tmp, path)


# ------------------------- 管理：Cookie 获取 -------------------------
@app.get("/admin/cookie-helper")
def cookie_helper(download: int = 0):
    """返回本机取 cookie 的助手脚本（进阶方式，需要装 Python）。"""
    p = os.path.join(CFG.resource_dir, "tools", "get_muse_cookie.py")
    if not os.path.isfile(p):
        raise HTTPException(404, "助手脚本缺失")
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="get_muse_cookie.py"'
    return FileResponse(p, media_type="text/x-python", headers=headers)


@app.get("/admin/extension")
def extension_zip():
    """把浏览器扩展打包成 zip 返回（推荐方式，零命令行）。

    用户下载后解压 → chrome://extensions 开发者模式加载 → 点一下就导入 cookie。
    """
    src = os.path.join(CFG.resource_dir, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, names in os.walk(src):
            dirs.sort()
            for name in sorted(names):
                p = os.path.join(root, name)
                relative_path = os.path.relpath(p, src).replace(os.sep, "/")
                z.write(p, f"muse2api-extension/{relative_path}")
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="muse2api-extension.zip"',
                 "Cache-Control": "no-store"})


@app.get("/admin/extension/files")
def extension_files():
    """列出扩展目录内容（前端展示用）。"""
    src = os.path.join(CFG.resource_dir, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    files = []
    for root, dirs, names in os.walk(src):
        dirs.sort()
        for name in sorted(names):
            p = os.path.join(root, name)
            files.append(os.path.relpath(p, src).replace(os.sep, "/"))
    return {"files": sorted(files)}


# ------------------------- 管理：任务 / 媒体 -------------------------
@app.get("/admin/tasks")
def admin_tasks(limit: int = 50, _=Depends(auth)):
    return {"tasks": store.list_tasks(limit)}


@app.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(auth)):
    if not store.delete_task(tid):
        raise HTTPException(404, "任务不存在")
    return {"deleted": True}


@app.post("/admin/tasks/clear")
def clear_tasks(payload: dict = Body(default={}), _=Depends(auth)):
    return {"removed": store.clear_tasks(int(payload.get("keep") or 0))}


@app.get("/admin/media")
def admin_media(_=Depends(auth)):
    d = CFG.media_dir
    items = []
    if os.path.isdir(d):
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            ext = os.path.splitext(name)[1].lower()
            stat = os.stat(p)
            is_video = ext in VIDEO_FORMATS
            item = {"name": name, "url": media_url(name), "bytes": stat.st_size,
                    "mtime": int(stat.st_mtime), "kind": "video" if is_video else "image"}
            if is_video:
                from urllib.parse import quote
                item["thumbnail_url"] = f"/v1/media/{quote(name, safe='')}/thumbnail?v={source_version(stat)}"
            items.append(item)
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"media": items, "count": len(items), "dir": os.path.abspath(d)}


@app.post("/admin/media/reveal")
def reveal_media(_=Depends(auth)):
    """在系统文件管理器里打开媒体目录（本机部署时用）。"""
    d = os.path.abspath(CFG.media_dir)
    os.makedirs(d, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(d)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", d])
        else:
            subprocess.Popen(["xdg-open", d])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"无法打开文件夹：{exc}") from exc
    return {"ok": True, "dir": d}


@app.post("/admin/media/dir")
def set_media_dir(payload: dict = Body(default={}), _=Depends(auth)):
    """修改媒体存储目录（写入 .env 并立即生效）；账号与任务数据不受影响。"""
    raw = str(payload.get("dir") or "").strip()
    if not raw:
        raise HTTPException(400, "目录不能为空")
    new = os.path.abspath(os.path.expanduser(raw))
    try:
        os.makedirs(new, exist_ok=True)
        probe = os.path.join(new, ".muse2api-write-test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
    except OSError as exc:
        raise HTTPException(400, f"目录不可写：{exc}") from exc
    old = os.path.abspath(CFG.media_dir)
    CFG.media_dir = new
    _persist_env("MUSE2API_MEDIA_DIR", new)
    return {"ok": True, "dir": new, "old_dir": old}


@app.post("/admin/media/delete")
def delete_media(payload: dict = Body(default={}), _=Depends(auth)):
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    d = CFG.media_dir
    removed = 0
    errors = []
    for name in names:
        if not isinstance(name, str) or "/" in name or "\\" in name or ".." in name:
            errors.append(f"非法文件名: {name}")
            continue
        p = os.path.join(d, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
                _clear_media_thumbnail(name)
                removed += 1
            except OSError as e:
                errors.append(f"{name}: {str(e)}")
    return {"removed": removed, "errors": errors}


@app.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(auth)):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        os.remove(p)
        _clear_media_thumbnail(name)
        return {"status": "ok", "deleted": name}
    except OSError as e:
        raise HTTPException(500, f"删除失败: {e}")


# ------------------------- 前端页面 -------------------------
@app.get('/account-view.js', include_in_schema=False)
def account_view():
    return FileResponse(os.path.join(CFG.resource_dir, '..', 'web', 'account-view.js'),
                        media_type='application/javascript', headers={'Cache-Control': 'no-store'})


def _admin_html() -> str:
    p = os.path.join(CFG.resource_dir, "admin.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><body style='background:#0b0f19;"
                "color:#e6e8ee;font-family:system-ui;padding:40px'>"
                "<h2>muse2api</h2><p>管理页面文件 admin.html 缺失。</p>"
                "<p>接口可用：<code>/v1/images/generations</code>、"
                "<code>/v1/videos</code></p></body>")


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})



# ------------------------- 账号自动保活与静默续期 -------------------------
def _cleanup_storage_sync() -> dict:
    """定期回收残留临时下载目录，并按可选 MUSE2API_MEDIA_RETENTION_DAYS 清理超期媒体文件。"""
    now = time.time()
    removed_temp = 0
    removed_media = 0
    dl_ttl = getattr(CFG, "download_temp_ttl", 7200) or 7200
    if os.path.isdir(CFG.download_dir):
        for name in os.listdir(CFG.download_dir):
            p = os.path.join(CFG.download_dir, name)
            try:
                if now - os.stat(p).st_mtime > dl_ttl:
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        os.remove(p)
                    removed_temp += 1
            except OSError:
                pass
    retention_days = getattr(CFG, "media_retention_days", 0) or 0
    if retention_days > 0 and os.path.isdir(CFG.media_dir):
        cutoff = now - retention_days * 86400
        for name in os.listdir(CFG.media_dir):
            p = os.path.join(CFG.media_dir, name)
            try:
                if os.path.isfile(p) and os.stat(p).st_mtime < cutoff:
                    os.remove(p)
                    _clear_media_thumbnail(name)
                    removed_media += 1
            except OSError:
                pass
    if removed_temp or removed_media:
        log.info("【存储回收】已清理临时下载目录 %d 项，超期媒体 %d 项", removed_temp, removed_media)
    return {"removed_temp": removed_temp, "removed_media": removed_media}


async def _storage_loop():
    while True:
        try:
            await asyncio.to_thread(_cleanup_storage_sync)
        except Exception as exc:
            log.warning('本机清理失败: %s', type(exc).__name__)
        await asyncio.sleep(3600)


@app.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(auth)):
    raise HTTPException(409, '单账号模式不执行批量保活')


@app.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(auth)):
    raise HTTPException(409, '保活已关闭，请按需手动验证当前账号')


@app.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(auth)):
    return {'enabled': False, 'running': False, 'next_run': None}


# ------------------------- 仓库实时更新检测、通知与一键在线升级 -------------------------
REPO_SLUG = os.environ.get("MUSE2API_REPOSITORY", "ruodaoai/ruodaomuse2api")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPO_SLUG):
    raise ValueError("Invalid MUSE2API_REPOSITORY")
REPO_REF = os.environ.get("MUSE2API_REPO_REF", "main")
UPSTREAM_SLUG = os.environ.get("MUSE2API_UPSTREAM_REPOSITORY", "czg86389-hub/muse2api")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", UPSTREAM_SLUG):
    raise ValueError("Invalid MUSE2API_UPSTREAM_REPOSITORY")
UPSTREAM_REF = os.environ.get("MUSE2API_UPSTREAM_REF", "main")
AUTO_UPGRADE = os.environ.get("MUSE2API_AUTO_UPGRADE", "0") == "1"
AUTO_UPGRADE_INTERVAL = max(300, int(os.environ.get("MUSE2API_AUTO_UPGRADE_INTERVAL", "21600")))
REPO_URL = f"https://github.com/{REPO_SLUG}"
MANAGED_DEPLOYMENT = os.environ.get("MUSE2API_MANAGED_DEPLOYMENT", "0") == "1"
TRACKED_REPO_PATHS = [
    "app.py", "engine.py", "store.py", "cdp.py", "config.py", "proxy.py",
    "generation_timing.py", "thumbnails.py", "GENERATION_QUEUE.md", "VERSION_REPORTING.md",
    "admin.html", "README.md", "version.json", "requirements.txt",
    "Dockerfile", "docker-compose.yml", ".env.example", ".gitignore",
    "LICENSE", "extension", "deploy", "tools", "web",
]
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                s = ln.strip()
                if s.startswith(key + "="):
                    return s.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def _read_local_version() -> dict:
    p = os.path.join(CFG.resource_dir, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": "1.6.0", "highlights": []}


def _installed_sha_file() -> str:
    return os.path.join(CFG.data_dir, ".installed_sha")


def _git(args: list[str], timeout: int = 30):
    import subprocess
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-c", f"safe.directory={BASE_DIR}", *args],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _ensure_git_repo(token: str = ""):
    """确保 BASE_DIR 已初始化为绑定 ruodaoai/ruodaomuse2api 的 Git 仓库。"""
    git_dir = os.path.join(BASE_DIR, ".git")
    remote_url = f"https://x-access-token:{token}@github.com/{REPO_SLUG}.git" if token else f"{REPO_URL}.git"
    if not os.path.isdir(git_dir):
        _git(["init", "-b", "main"])
        _git(["remote", "add", "origin", remote_url])
    else:
        _git(["remote", "set-url", "origin", remote_url])
    _git(["config", "user.name", "ruodaoai"])
    _git(["config", "user.email", "ruodaoai@users.noreply.github.com"])


def _check_update_sync(force: bool = False, _auto_upgrade: bool = False) -> dict:
    """A check is read-only. Report installed files and remote state separately."""
    if getattr(sys, "frozen", False):
        now = time.time()
        if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["ts"] < 90:
            return _UPDATE_CACHE["data"]
        local = _read_local_version()
        local_version = str(local.get("version") or "unknown")
        remote_version, highlights, highlights_en, error = "", [], [], ""
        try:
            import requests
            headers = {"User-Agent": "muse2api-updater", "Accept": "application/vnd.github+json"}
            remote = None
            last_err = ""
            for url in (
                f"https://raw.githubusercontent.com/{UPSTREAM_SLUG}/{UPSTREAM_REF}/version.json",
                f"https://api.github.com/repos/{UPSTREAM_SLUG}/releases/latest",
            ):
                try:
                    response = requests.get(url, timeout=10, headers=headers)
                    response.raise_for_status()
                    body = response.json()
                    if isinstance(body, dict) and body.get("version"):
                        remote = body
                    elif isinstance(body, dict):
                        remote = {"version": str(body.get("tag_name") or "").lstrip("v")}
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
            if not remote:
                raise RuntimeError(last_err or "no response")
            remote_version = str(remote.get("version") or "")
            highlights = list(remote.get("highlights") or [])
            highlights_en = list(remote.get("highlights_en") or [])
        except Exception as exc:  # noqa: BLE001
            error = f"上游版本检查失败: {str(exc)[:160]}"
            log.warning("上游版本检查失败: %s", exc)
        has_update = bool(remote_version and _version_tuple(remote_version) > _version_tuple(local_version))
        data = {
            "local_version": local_version,
            "local_sha": f"v{local_version}",
            "remote_version": remote_version or None,
            "remote_sha": f"v{remote_version}" if remote_version else "",
            "has_update": has_update,
            "up_to_date": (not has_update) if remote_version else None,
            "managed_deployment": False,
            "portable": True,
            "repo_url": f"https://github.com/{UPSTREAM_SLUG}",
            "repo_ref": UPSTREAM_REF,
            "highlights": highlights or local.get("highlights", []),
            "highlights_en": highlights_en or local.get("highlights_en", []),
            "recent_commits": [],
            "check_error": error,
            "checked_at": int(now),
        }
        _UPDATE_CACHE.update(ts=now, data=data)
        return data
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["ts"] < 90:
        return _UPDATE_CACHE["data"]
    import requests
    from urllib.parse import quote
    local = _read_local_version()
    local_version = str(local.get("version") or "unknown")
    local_sha = os.environ.get("MUSE2API_BUILD_SHA", "").strip()
    has_git = os.path.exists(os.path.join(BASE_DIR, ".git"))
    if not local_sha and has_git:
        result = _git(["rev-parse", "HEAD"])
        if result.returncode == 0:
            local_sha = result.stdout.strip()
    if not local_sha and os.path.isfile(_installed_sha_file()):
        with open(_installed_sha_file()) as f:
            local_sha = f.read().strip()
    local_sha = local_sha[:7]
    local_dirty = False
    if has_git:
        changed = _git(["status", "--porcelain", "--", *TRACKED_REPO_PATHS])
        local_dirty = changed.returncode == 0 and bool(changed.stdout.strip())
    remote_version, remote_sha, remote_commit, remote_msg, remote_time = "", "", "", "", ""
    commits, highlights, highlights_en, errors = [], [], [], []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "muse2api-updater"}
    token = _read_env_key("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.get(
            f"https://api.github.com/repos/{REPO_SLUG}/commits",
            params={"sha": REPO_REF, "per_page": 5}, headers=headers, timeout=6)
        response.raise_for_status()
        raw_commits = response.json()
        remote_commit = raw_commits[0]["sha"] if raw_commits else ""
        for commit in raw_commits:
            info = commit.get("commit") or {}
            commits.append({"sha": commit["sha"][:7], "message": info.get("message", "").split("\n")[0],
                            "date": (info.get("committer") or {}).get("date", ""),
                            "url": commit.get("html_url") or REPO_URL})
        if commits:
            remote_sha, remote_msg, remote_time = (commits[0][k] for k in ("sha", "message", "date"))
    except Exception:
        errors.append("远端提交读取失败")
    # Pin release notes and version to the same commit as the reported remote SHA.
    try:
        response = requests.get(
            f"https://raw.githubusercontent.com/{REPO_SLUG}/{quote(remote_commit or REPO_REF, safe='')}/version.json",
            timeout=6)
        response.raise_for_status()
        remote = response.json()
        remote_version = str(remote.get("version") or "")
        highlights = list(remote.get("highlights") or [])
        highlights_en = list(remote.get("highlights_en") or [])
    except Exception:
        errors.append("远端版本文件读取失败")
    verified = bool(local_sha and remote_sha and remote_version)
    has_update = bool((local_sha and remote_sha and local_sha != remote_sha) or
                      (remote_version and local_version != remote_version))
    data = {"repo_url": REPO_URL, "repo_ref": REPO_REF, "has_git": has_git,
            "local_version": local_version, "local_sha": local_sha,
            "remote_version": remote_version, "remote_sha": remote_sha, "remote_commit": remote_commit,
            "remote_msg": remote_msg, "remote_time": remote_time,
            "has_update": has_update, "up_to_date": (not has_update and not local_dirty) if verified else None,
            "local_dirty": local_dirty,
            "check_error": "; ".join(errors), "managed_deployment": MANAGED_DEPLOYMENT,
            "highlights": highlights, "highlights_en": highlights_en,
            "recent_commits": commits, "checked_at": int(now)}
    _UPDATE_CACHE.update(ts=now, data=data)
    return data


def _version_tuple(value: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(value or ""))[:4])


def _portable_source_dir() -> str:
    """打包版升级用的源码目录：优先 MUSE2API_SOURCE_DIR，其次 exe 上两级。"""
    env = os.environ.get("MUSE2API_SOURCE_DIR", "").strip()
    if env and os.path.isfile(os.path.join(env, "Muse2API.spec")):
        return env
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    for cand in (os.path.dirname(os.path.dirname(exe_dir)), os.path.dirname(exe_dir)):
        if os.path.isfile(os.path.join(cand, "Muse2API.spec")) and os.path.isdir(os.path.join(cand, ".git")):
            return cand
    return ""


def _portable_upgrade_sync() -> dict:
    """打包版自动升级：拉上游 → 合并 → PyInstaller 重建 → 退出后替换并重启。"""
    if GEN_LOCK.locked() or any(t.get("status") in ("queued", "processing") for t in store.tasks.values()):
        raise HTTPException(409, "仍有任务排队或运行，请等待任务完成后更新")
    src = _portable_source_dir()
    if not src:
        raise HTTPException(409, "找不到源码目录（设置 MUSE2API_SOURCE_DIR），请手动下载新版本覆盖")
    python = os.path.join(src, ".venv", "Scripts", "python.exe")
    if not os.path.isfile(python):
        raise HTTPException(409, "源码目录缺少 .venv Python，无法自动打包")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", PYTHONHOME="")
    git_base = ["git", "-c", f"safe.directory={src}"]
    fetch = subprocess.run(git_base + ["fetch", f"https://github.com/{UPSTREAM_SLUG}.git", UPSTREAM_REF],
                           cwd=src, capture_output=True, text=True, timeout=120, env=env)
    if fetch.returncode != 0:
        raise HTTPException(502, f"拉取上游更新失败: {(fetch.stderr or fetch.stdout).strip()[-200:]}")
    merge = subprocess.run(git_base + ["merge", "--no-edit", "FETCH_HEAD"],
                           cwd=src, capture_output=True, text=True, timeout=120, env=env)
    if merge.returncode != 0:
        subprocess.run(git_base + ["merge", "--abort"], cwd=src, capture_output=True)
        raise HTTPException(409, "上游更新与本地补丁有冲突，需要人工合并；未执行升级")
    stage = os.path.join(src, "dist", "stage-auto")
    build = subprocess.run(
        [python, "-X", "utf8", "-m", "PyInstaller", "--clean", "--noconfirm", "--distpath", stage, "Muse2API.spec"],
        cwd=src, capture_output=True, text=True, timeout=600, env=env)
    new_dir = os.path.join(stage, "Muse2API")
    if build.returncode != 0 or not os.path.isfile(os.path.join(new_dir, "Muse2API.exe")):
        raise HTTPException(500, f"重新打包失败: {(build.stderr or build.stdout).strip()[-300:]}")
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    bat = os.path.join(CFG.data_dir, "portable-upgrade.bat")
    with open(bat, "w", encoding="utf-8") as f:
        f.write("@echo off\r\n")
        f.write("ping 127.0.0.1 -n 5 >nul\r\n")
        f.write(f'robocopy "{new_dir}" "{exe_dir}" /E /NFL /NDL /NJH /NJS /NC /NS >nul\r\n')
        f.write(f'cd /d "{exe_dir}"\r\n')
        f.write(f'start "" "{os.path.join(exe_dir, "Muse2API.exe")}"\r\n')
    subprocess.Popen(["cmd", "/c", bat], close_fds=True,
                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS)
    _UPDATE_CACHE["ts"] = 0.0
    return {"ok": True, "via": "rebuild", "message": "已合并上游并重新打包，服务将在重启后切换到新版本"}


def _upgrade_from_github_sync() -> dict:
    """Explicit upgrades pin one verified remote commit and preserve deployment data."""
    if getattr(sys, "frozen", False):
        return _portable_upgrade_sync()
    if MANAGED_DEPLOYMENT:
        raise HTTPException(409, "此实例通过镜像部署，请从配置的仓库分支构建并更新容器")
    if GEN_LOCK.locked() or any(t.get("status") in ("queued", "processing") for t in store.tasks.values()):
        raise HTTPException(409, "仍有任务排队或运行，请等待任务完成后更新")
    import requests
    import tarfile
    target = _check_update_sync(force=True, _auto_upgrade=False).get("remote_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", target):
        raise HTTPException(502, "无法确认远端目标提交，未执行更新")
    upgraded_via = ""
    try:
        _ensure_git_repo(_read_env_key("GITHUB_TOKEN"))
        for command in (["fetch", "origin", REPO_REF],
                        ["checkout", "-f", target, "--", "."],
                        ["reset", "--mixed", target]):
            result = _git(command, timeout=45)
            result.check_returncode()
        upgraded_via = "git"
    except Exception as exc:
        log.warning("Git 更新未完成，尝试固定提交归档 (%s)", type(exc).__name__)
    if not upgraded_via:
        response = requests.get(f"https://codeload.github.com/{REPO_SLUG}/tar.gz/{target}", timeout=60)
        if response.status_code != 200:
            raise HTTPException(502, f"下载更新包失败 (HTTP {response.status_code})")
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            for member in archive.getmembers():
                parts = member.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                rel = parts[1].replace("\\", "/")
                if rel.startswith("/") or ".." in rel.split("/") or rel == ".env" or rel.startswith("data/") or rel.startswith(".git/"):
                    continue
                path = os.path.join(BASE_DIR, rel)
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                elif member.isfile():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with archive.extractfile(member) as source, open(path, "wb") as out:
                        out.write(source.read())
        upgraded_via = "tarball"
    # Record what was installed, never a newer remote HEAD observed after the download.
    with open(_installed_sha_file(), "w") as f:
        f.write(target)
    _UPDATE_CACHE["ts"] = 0.0
    status = _check_update_sync(force=True, _auto_upgrade=False)
    status["local_sha"] = target[:7]
    status["has_update"] = bool(status.get("remote_sha") and status["remote_sha"] != target[:7])
    status["up_to_date"] = not status["has_update"] if status.get("remote_sha") else None
    return {"ok": True, "via": upgraded_via, "installed_sha": target,
            "message": f"已安装版本 {_read_local_version().get('version')} ({target[:7]})", "status": status}


@app.get("/admin/update/check")
@app.get("/admin/repo/status")
async def admin_check_update(force: bool = False):
    """插件由宿主更新，打开控制台不访问外部仓库。"""
    return {'has_update': False, 'local_version': _read_local_version().get('version'),
            'repo_url': REPO_URL, 'repo_ref': REPO_REF, 'plugin_managed': True,
            'message': '更新由若道插件管理'}


@app.post("/admin/update/upgrade")
@app.post("/admin/repo/pull")
async def admin_upgrade_now(payload: dict = Body(default={}), _=Depends(auth)):
    raise HTTPException(409, '请通过若道插件更新，以保留本机账号保护规则')


@app.post("/admin/repo/push")
async def admin_repo_push(payload: dict = Body(default={}), _=Depends(auth)):
    """维护者专用：将当前节点核心代码推送到 GitHub 仓库（自动过滤 .env 与 data 目录）。"""
    msg = (payload.get("message") or "").strip() or f"chore: sync update ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    new_token = (payload.get("github_token") or "").strip()
    if new_token:
        _persist_env("GITHUB_TOKEN", new_token)
        os.environ["GITHUB_TOKEN"] = new_token
    token = new_token or _read_env_key("GITHUB_TOKEN")

    def _do_push():
        _ensure_git_repo(token)
        existing_paths = [p for p in TRACKED_REPO_PATHS if os.path.exists(os.path.join(BASE_DIR, p))]
        _git(["add", "--", *existing_paths])
        st = _git(["status", "--porcelain", "--", *existing_paths])
        committed = False
        if st.stdout.strip():
            c_res = _git(["commit", "-m", msg])
            if c_res.returncode != 0:
                err_c = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@",
                               (c_res.stderr or c_res.stdout or "").strip())
                raise HTTPException(500, f"Git commit 失败: {err_c[:300]}")
            committed = True
        p_res = _git(["push", "origin", "HEAD:main"], timeout=60)
        if p_res.returncode != 0:
            err = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@",
                         (p_res.stderr or p_res.stdout or "").strip())
            raise HTTPException(500, f"Git push 失败: {err[:300]}")
        _UPDATE_CACHE["ts"] = 0.0
        status = _check_update_sync(force=True)
        return {
            "ok": True,
            "committed": committed,
            "message": "已成功提交并推送到 GitHub 仓库",
            "status": status,
        }

    return await asyncio.to_thread(_do_push)


@app.on_event("startup")
async def _startup():
    for task in list(store.tasks.values()):
        if task.get("kind") in ("image", "video") and task.get("status") in ("queued", "processing"):
            store.update_task(task["id"], status="failed", error="服务重启中断了任务，请重新提交")
    if not CFG.api_key:
        import secrets
        new_key = "m2a_" + secrets.token_hex(24)
        CFG.api_key = new_key
        _persist_env("MUSE2API_KEY", new_key)
        log.info('已生成本地初始密钥')
    asyncio.create_task(_storage_loop())


@app.on_event("shutdown")
def _shutdown():
    try:
        LOGIN.cancel()
        ADMIN_BROWSERS.close_all()
    finally:
        engine.stop()
