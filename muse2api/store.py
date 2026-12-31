"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import re
import tempfile
import threading
import time
import uuid

from proxy import public_proxy
from quota_usage import parse_quota

_LOCK = threading.RLock()

# 登录会话存在性检查；可用性仍须经上游认证（与 engine 一致）
# hatch_vml 是可选工作区令牌，缺失不能据此拒绝会话导入
ESSENTIAL_COOKIES = ("hatch_sess",)

# 1.6.0 多服务商：Muse 之外还支持常见 AI 站点与自定义 URL。
# 账号字段 provider 缺省按 muse 处理，site_url 为空时回退到默认站点。
PROVIDER_DEFAULT_SITES = {
    "muse": "https://muse.ai/",
    "chatgpt": "https://chatgpt.com/",
    "claude": "https://claude.ai/",
    "gemini": "https://gemini.google.com/",
    "deepseek": "https://chat.deepseek.com/",
    "kimi": "https://www.kimi.com/",
    "grok": "https://grok.com/",
    "custom": "",
}


def _weekly_reset_end(text: str | None, now: datetime) -> int:
    """Parse the official weekly-reset date into a local timestamp; 0 if unusable."""
    s = str(text or "").strip()
    if not s:
        return 0
    month = day = 0
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?", s)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
    else:
        months = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                  "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
        m = re.search(r"\b([A-Za-z]{3,})\.?\s+(\d{1,2})\b", s)
        if m and m.group(1)[:3].lower() in months:
            month, day = months[m.group(1)[:3].lower()], int(m.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return 0
    try:
        target = now.replace(year=now.year, month=month, day=day, hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        return 0
    if target <= now:
        if target.date() == now.date():   # official date says today: safe to retry tomorrow
            nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return int(nxt.timestamp())
        try:
            target = target.replace(year=now.year + 1)
        except ValueError:
            return 0
    if (target - now).days > 8:       # weekly quota: more than a week ahead is stale text
        return 0
    return int((target + timedelta(days=1)).timestamp())


def provider_of(account: dict | None) -> str:
    p = str((account or {}).get("provider") or "muse").strip().lower()
    return p or "muse"


def site_url_of(account: dict | None, provider: str | None = None,
                site_url: str | None = None) -> str:
    p = (provider or provider_of(account)).strip().lower() or "muse"
    raw = site_url if site_url is not None else (account or {}).get("site_url") or ""
    u = str(raw).strip()
    if u:
        return u if u.endswith("/") else u + "/"
    return PROVIDER_DEFAULT_SITES.get(p, "")
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
DEVICE_COOKIE = "hatch_native_auth_device"

# 登录态瞬时握手 cookie（仅在 /api/auth/native/* 10 分钟窗口内使用，落盘保存会残留负有效期垃圾）
EPHEMERAL_AUTH_COOKIES = frozenset({
    "hatch_native_auth_csrf",
    "hatch_native_auth_state",
    "hatch_native_auth_temp",
    "hatch_native_auth_save_login",
    "hatch_native_auth_provider_sso",
    "hatch_native_auth_provider_disclosure",
    "hatch_native_auth_provider_completion",
    "oauth_csrf_token",
    "hatch_post_login_oauth_url",
})

# One-Tap 静默免密续签提前量：
#   - hatch_sess 寿命 30 天（/api/session 仅续签 48h hatch_vml，不延长 hatch_sess），剩 <15 天提前续签
#   - hatch_native_auth_device 寿命 30 天，剩 <15 天提前续签
#   - __Host-hatch_one_tap 寿命 90 天，剩 <30 天提前续签
SESS_RENEW_THRESHOLD = 15 * 86400
DEVICE_RENEW_THRESHOLD = 15 * 86400
ONETAP_RENEW_THRESHOLD = 30 * 86400


def _is_pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def clean_auth_cookies(cookies: dict | None,
                       cookies_exp: dict | None = None) -> tuple[dict, dict]:
    """清理瞬时认证握手 cookie 与无效过期时间戳，保留有效业务及免密续签凭据。"""
    ck = {k: v for k, v in (cookies or {}).items()
          if v and k not in EPHEMERAL_AUTH_COOKIES}
    ce = {k: int(v) for k, v in (cookies_exp or {}).items()
          if _is_pos(v) and k not in EPHEMERAL_AUTH_COOKIES}
    return ck, ce


def needs_one_tap_renewal(cookies: dict | None,
                          cookies_exp: dict | None = None,
                          now: float | None = None) -> bool:
    """判断账号是否具备 __Host-hatch_one_tap 且已进入静默免密续签窗口。"""
    ck = cookies or {}
    if not ck.get(ONE_TAP_COOKIE):
        return False
    ce = cookies_exp or {}
    now_ts = int(time.time() if now is None else now)
    ot_exp = ce.get(ONE_TAP_COOKIE)
    if _is_pos(ot_exp) and int(ot_exp) <= now_ts:
        return False
    if not ck.get("hatch_sess"):
        return True
    sess_exp = ce.get("hatch_sess")
    if _is_pos(sess_exp) and (int(sess_exp) - now_ts) < SESS_RENEW_THRESHOLD:
        return True
    dev_exp = ce.get(DEVICE_COOKIE)
    if ck.get(DEVICE_COOKIE) and _is_pos(dev_exp) and (int(dev_exp) - now_ts) < DEVICE_RENEW_THRESHOLD:
        return True
    if _is_pos(ot_exp) and (int(ot_exp) - now_ts) < ONETAP_RENEW_THRESHOLD:
        return True
    return False


# hatch_vml 固定约 2 天（由 /api/session 续签），hatch_sess 固定 30 天（由 One-Tap 免密续签）。
# 账号实际可用截止时间取决于两者中较早到期的一条，避免 hatch_sess 临期时仍虚报「剩 48 小时」。
VML_TTL = 2 * 86400


def min_expiry(cookies_exp: dict | None) -> int | None:
    """核心 cookie 里最早过期的那个（通用兜底，不区分哪条决定寿命）。"""
    if not cookies_exp:
        return None
    vals = []
    for name in ESSENTIAL_COOKIES:
        v = cookies_exp.get(name)
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    if not vals:
        for v in cookies_exp.values():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                vals.append(v)
    return min(vals) if vals else None


def account_expiry(cookies_exp: dict | None,
                   base_ts: int | None = None) -> int | None:
    """账号实际失效时间。

    优先级：
      1) hatch_vml 的真实 expires（最准）；
      2) 拿不到就用 base_ts(导入/同步时刻) + VML_TTL 估算 —— 因为寿命就是 2 天；
      3) 都没有再退回核心 cookie 最早过期。
    """
    ce = cookies_exp or {}
    vml = ce.get("hatch_vml")
    sess = ce.get("hatch_sess")
    if _is_pos(vml):
        exp = int(vml)
    elif base_ts:
        exp = int(base_ts) + VML_TTL
    else:
        exp = min_expiry(ce)
    if _is_pos(sess):
        sess_ts = int(sess)
        exp = min(exp, sess_ts) if exp is not None else sess_ts
    return exp


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _write(path: str, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self._last_task_disk_write = 0.0
        self.accounts: list[dict] = _read(cfg.accounts_file, [])
        migrated = False
        for a in self.accounts:
            snapshot = a.get("quota") or {}
            if isinstance(snapshot.get("raw"), str) and snapshot["raw"]:
                # Older builds saved the panel but sometimes missed the reset and bonus lines.
                recovered = parse_quota(snapshot["raw"])
                for field in ("weekly_reset", "weekly_used_pct", "plan", "extra_used_pct", "extra_left", "extra_expires"):
                    if field in recovered and snapshot.get(field) in (None, ""):
                        snapshot[field] = recovered[field]
            ck, ce = clean_auth_cookies(a.get("cookies"), a.get("cookies_exp"))
            a["cookies"] = ck
            a["cookies_exp"] = ce
            if not a.get("provider"):
                a["provider"] = "muse"
                migrated = True
            if provider_of(a) == "muse" and (
                    _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess"))):
                a["expires_at"] = account_expiry(
                    ce, a.get("expiry_anchor") or a.get("created_at"))
        if migrated:
            _write(self.cfg.accounts_file, self.accounts)
        self.settings_file = os.path.join(cfg.data_dir, 'settings.json')
        self.settings = _read(self.settings_file, {})
        if not isinstance(self.settings, dict):
            self.settings = {}
        self.nodes_file = os.path.join(cfg.data_dir, 'proxy-nodes.json')
        self.nodes = _read(self.nodes_file, {})
        self.tasks: dict[str, dict] = _read(cfg.tasks_file, {})
        self.seed_video_history_from_tasks()
        for a in self.accounts:
            quota = a.get('quota') or {}
            if not a.get('hold_until') and quota.get('weekly_used_pct') == 100:
                self.report(a['id'], '额度', '上次记录显示周额度已用完，请手动复核', hold=True,
                            observed_at=quota.get('checked_at'))
        # 多账号池允许同时启用。自动调度会按最近使用时间选择空闲账号，
        # settings.current_account_id 仅作为关闭自动切换时的固定账号。

    # ---------- 账号 ----------
    def proxy_nodes(self, *, add=None, remove=None):
        with _LOCK:
            nodes = dict(self.nodes)
            if add and add not in nodes.values():
                nodes[uuid.uuid4().hex] = add
            if remove:
                nodes.pop(remove, None)
            if nodes != self.nodes:
                _write(self.nodes_file, nodes)
                self.nodes = nodes
            return [dict(id=key, **public_proxy(node)) for key, node in nodes.items()]

    def profiles_root(self) -> str:
        """默认账号浏览器环境根目录；留空时用 Config.profile_root/accounts。"""
        value = str(self.settings.get('profiles_root') or '').strip()
        return os.path.normpath(value) if value else os.path.normpath(
            os.path.join(self.cfg.profile_root, 'accounts'))

    def update_settings(self, **kw) -> dict:
        with _LOCK:
            merged = dict(self.settings)
            if 'profiles_root' in kw:
                raw = str(kw.get('profiles_root') or '').strip()
                if raw and not os.path.isabs(raw):
                    raise ValueError('环境保存目录必须是绝对路径')
                merged['profiles_root'] = os.path.normpath(raw) if raw else ''
            if merged != self.settings:
                _write(self.settings_file, merged)
                self.settings = merged
            return merged

    def relocate_profiles(self, root, *, custom, unify):
        """先准备新环境，最后提交路径。旧版自定义目录可能混有用户文件，绝不整目录搬走。"""
        def key(path):
            return os.path.normcase(os.path.realpath(path))

        with _LOCK:
            os.makedirs(root, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=root):
                pass
            old_root = self.profiles_root()
            default = os.path.join(self.cfg.profile_root, 'accounts')
            plan, completed, overrides = [], [], []
            for a in self.accounts:
                aid = a['id']
                if not re.fullmatch(r'[a-zA-Z0-9_-]+', aid):
                    raise ValueError('无效的账号编号')
                override = bool(a.get('profile_dir'))
                if override and not unify:
                    continue
                if override:
                    overrides.append((a, a['profile_dir']))
                src, dst = self.account_profile_dir(a), os.path.join(root, aid)
                if key(dst) != os.path.join(key(root), os.path.normcase(aid)):
                    raise ValueError(f'目标子目录指向其他位置：{dst}')
                if key(src) == key(dst):
                    continue
                # 1.6 可能把全局目录同时保存成账号目录，原 Chrome 资料仍在默认位置。
                if override and not os.path.isdir(os.path.join(src, 'Default')):
                    candidates = [os.path.join(d, aid) for d in (old_root, default)]
                    src = next((d for d in candidates if os.path.isdir(d)), '')
                if not src or key(src) == key(dst) or not os.path.isdir(src):
                    continue
                if os.path.lexists(dst):
                    raise ValueError(f'已有同名环境，未覆盖：{dst}')
                if not override and key(root).startswith(key(src) + os.sep):
                    raise ValueError('不能把根目录放在账号的浏览器目录内')
                plan.append((src, dst, override))
            try:
                for src, dst, override in plan:
                    # 同盘的自动目录可原子改名。跨盘和旧自定义环境保留源文件供恢复。
                    if not override and os.stat(src).st_dev == os.stat(root).st_dev:
                        os.rename(src, dst)
                        completed.append((dst, src))
                    else:
                        with tempfile.TemporaryDirectory(dir=root, prefix='.profile-') as stage:
                            tmp = os.path.join(stage, 'copy')
                            if override:
                                os.mkdir(tmp)
                                for name in ('Default', 'Local State', 'First Run', 'Last Version', 'Variations'):
                                    item = os.path.join(src, name)
                                    if os.path.isdir(item):
                                        shutil.copytree(item, os.path.join(tmp, name), symlinks=True)
                                    elif os.path.isfile(item):
                                        shutil.copy2(item, tmp)
                            else:
                                shutil.copytree(src, tmp, symlinks=True)
                            os.rename(tmp, dst)
                            completed.append((dst, None))
                if overrides:
                    for a, _ in overrides:
                        a['profile_dir'] = ''
                    _write(self.cfg.accounts_file, self.accounts)
                self.update_settings(profiles_root=root if custom else '')
            except Exception:
                for dst, src in reversed(completed):
                    if src:
                        os.rename(dst, src)
                    else:
                        # 仅回收本次新建、尚未启用的副本。
                        if os.path.dirname(key(dst)) == key(root):
                            shutil.rmtree(dst)
                if overrides:
                    for a, old in overrides:
                        a['profile_dir'] = old
                    _write(self.cfg.accounts_file, self.accounts)
                raise
            return len(completed)

    def account_profile_dir(self, account: dict) -> str:
        custom = str(account.get('profile_dir') or '').strip()
        base = custom or os.path.join(self.profiles_root(), str(account.get('id') or ''))
        return os.path.normpath(base)

    def add_account(self, cookies: dict, label: str = "",
                    cookies_exp: dict | None = None, *, login_address='', proxy=None,
                    profile_dir: str = '', provider: str = 'muse',
                    site_url: str = '', enabled: bool = True) -> dict:
        with _LOCK:
            provider = str(provider or 'muse').strip().lower() or 'muse'
            if provider == 'custom':
                raw_site = str(site_url or '').strip()
                if not raw_site.lower().startswith('https://'):
                    raise ValueError('自定义站点地址需以 https:// 开头')
            resolved_site = site_url_of(None, provider, site_url)
            aid = uuid.uuid4().hex[:12]
            ck, exp = clean_auth_cookies(cookies, cookies_exp)
            now = int(time.time())
            if provider == 'muse':
                if not ck.get('hatch_sess'):
                    raise ValueError('缺少 hatch_sess 登录 Cookie')
                if any(a['cookies'].get('hatch_sess') == ck['hatch_sess']
                       for a in self.accounts):
                    raise ValueError('该会话已存在，请在原账号查看状态')
            else:
                if not ck:
                    raise ValueError('Cookie 不能为空')
                if any(provider_of(a) == provider and (a.get('cookies') or {}) == ck
                       for a in self.accounts):
                    raise ValueError('该账号 Cookie 已存在，请在原账号查看状态')
            expires = (account_expiry(exp, now) if provider == 'muse'
                       else (min_expiry(exp) if exp else None))
            acc = {"id": aid, "label": label or aid, "cookies": ck,
                   "cookies_exp": exp, "expires_at": expires,
                   "provider": provider, "site_url": resolved_site,
                   "expiry_anchor": None,
                   "enabled": bool(enabled), "created_at": now,
                   "last_used": None, "last_keepalive": None, "use_count": 0,
                   "ok": None, "note": "", "synced_at": None}
            if proxy:
                acc['proxy'] = proxy
            if login_address:
                acc['login_address'] = login_address
            if profile_dir:
                acc['profile_dir'] = os.path.normpath(str(profile_dir))
            _write(self.cfg.accounts_file, [*self.accounts, acc])
            self.accounts.append(acc)
            return acc

    def public_account(self, account: dict) -> dict:
        item = {k: v for k, v in account.items() if k not in ("cookies", "proxy")}
        item['provider'] = provider_of(account)
        item['site_url'] = site_url_of(account)
        item['available'] = Store.available(account)
        item['review_due'] = bool(account.get('hold_until') and time.time() >= account['hold_until'])
        item["proxy"] = public_proxy(account.get("proxy"))
        item["cookie_count"] = len(account.get("cookies", {}))
        item["profile_dir"] = self.account_profile_dir(account)
        item["profile_custom"] = bool(str(account.get("profile_dir") or "").strip())
        return item

    def list_accounts(self) -> list[dict]:
        with _LOCK:
            now = int(time.time())
            out = []
            weekly = {}
            for task in self.tasks.values():
                if (task.get("kind") == "video" and task.get("status") == "completed"
                        and (task.get("updated_at") or task.get("created_at") or 0) > now - 7 * 86400):
                    key = task.get("account")
                    weekly[key] = weekly.get(key, 0) + 1
            for a in self.accounts:
                item = self.public_account(a)
                ck = a.get("cookies") or {}
                ce = a.get("cookies_exp") or {}
                if provider_of(a) == "muse" and (
                        _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess"))):
                    item["expires_at"] = account_expiry(
                        ce, a.get("expiry_anchor") or a.get("created_at"))
                item["vml_expires_at"] = int(ce["hatch_vml"]) if _is_pos(ce.get("hatch_vml")) else None
                item["sess_expires_at"] = int(ce["hatch_sess"]) if _is_pos(ce.get("hatch_sess")) else None
                item["onetap_expires_at"] = int(ce[ONE_TAP_COOKIE]) if _is_pos(ce.get(ONE_TAP_COOKIE)) else None
                item["device_expires_at"] = int(ce[DEVICE_COOKIE]) if _is_pos(ce.get(DEVICE_COOKIE)) else None
                item["one_tap_ready"] = bool(ck.get(ONE_TAP_COOKIE)) and (
                    not _is_pos(ce.get(ONE_TAP_COOKIE)) or int(ce[ONE_TAP_COOKIE]) > now
                )
                item["one_tap_due"] = needs_one_tap_renewal(ck, ce, now)
                item["cookie_count"] = len(ck)
                item["current"] = a.get("id") == self.settings.get("current_account_id")
                item["auto_switch"] = self.auto_switch()
                item["essential_ok"] = (
                    all(ck.get(n) for n in ESSENTIAL_COOKIES)
                    if provider_of(a) == "muse" else bool(ck))
                # 有效期是 hatch_vml 的实测 expires，还是按「2 天寿命」推算的
                item["expires_estimated"] = not _is_pos(ce.get("hatch_vml"))
                vts = self._prune_video_ts(a, now)
                v_until = int(a.get("video_cooldown_until") or 0)
                item["video_24h_count"] = len(vts)
                item["video_7d_count"] = max(len(vts), weekly.get(a["id"], 0))
                item["video_next_slot_at"] = (min(vts) + 86400) if vts else None
                item["video_cooldown_until"] = v_until if v_until > now else None
                item["video_cooldown_left"] = max(0, v_until - now)
                item["video_cooldown_reason"] = (a.get("video_cooldown_reason") or "") if v_until > now else ""
                out.append(item)
            return out

    def delete_account(self, aid: str) -> bool:
        with _LOCK:
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            _write(self.cfg.accounts_file, self.accounts)
            return len(self.accounts) != n

    VIDEO_WINDOW_SEC = 86400

    @classmethod
    def _prune_video_ts(cls, acc: dict, now: float | None = None) -> list[int]:
        cur = int(now if now is not None else time.time())
        cutoff = cur - cls.VIDEO_WINDOW_SEC
        raw = acc.get("video_timestamps") or []
        cleaned = sorted(int(x) for x in raw if isinstance(x, (int, float)) and int(x) > cutoff)
        return cleaned

    def record_video_success(self, aid: str):
        with _LOCK:
            now = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    vts = self._prune_video_ts(a, now)
                    vts.append(now)
                    a["video_timestamps"] = vts
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    break
            _write(self.cfg.accounts_file, self.accounts)

    def seed_video_history_from_tasks(self):
        """只回填出片记录，重启不能根据旧任务文本重设冷却时间。"""
        with _LOCK:
            now = int(time.time())
            cutoff = now - self.VIDEO_WINDOW_SEC
            by_acc_ok: dict[str, list[tuple[int, int]]] = {}
            tasks_iter = self.tasks.values() if isinstance(self.tasks, dict) else (self.tasks or [])
            for t in tasks_iter:
                if not isinstance(t, dict) or t.get("kind") != "video":
                    continue
                aid = t.get("account")
                if not aid:
                    continue
                ts = int(t.get("created_at") or 0)
                st = t.get("status")
                finished = int(t.get("updated_at") or ts)
                if st == "completed" and finished > cutoff:
                    by_acc_ok.setdefault(aid, []).append((ts, finished))

            changed = False
            for a in self.accounts:
                aid = a["id"]
                existing = self._prune_video_ts(a, now)
                # Previous builds seeded created_at even when the completion was
                # already recorded. Match each success once, preserving other local history.
                times = by_acc_ok.get(aid, [])
                recorded = {end for _, end in times}
                obsolete = {start for start, end in times if end - start > 5 and start not in recorded}
                unmatched = [ts for ts in existing if ts not in obsolete]
                merged = []
                for _, finished in sorted(times, key=lambda pair: pair[1]):
                    match = min(unmatched, key=lambda ts: abs(ts - finished), default=None)
                    if match is not None and abs(match - finished) <= 5:
                        unmatched.remove(match)
                        merged.append(match)
                    else:
                        merged.append(finished)
                merged.extend(unmatched)
                merged.sort()
                if merged != (a.get("video_timestamps") or []):
                    a["video_timestamps"] = merged
                    changed = True

            if changed:
                _write(self.cfg.accounts_file, self.accounts)

    @staticmethod
    def available(a: dict, *, review=False) -> bool:
        ck = a.get('cookies') or {}
        if not a.get('enabled', True) or a.get('ok') is False:
            return False
        if provider_of(a) == 'muse':
            if not ck.get('hatch_sess'):
                return False
        elif not ck:
            return False
        if (a.get('video_cooldown_until') or 0) > time.time():
            return False
        until = a.get('hold_until') or 0
        return not until or (review and time.time() >= until)

    def auto_switch(self) -> bool:
        """是否在未指定账号时自动从可用 Muse 账号池切换。默认开启。"""
        return self.settings.get("auto_switch", True) is not False

    def select_account(self, aid: str | None, *, auto_switch: bool) -> dict | None:
        """设置固定账号。传空值只清除固定账号，不会禁用账号池。"""
        with _LOCK:
            value = str(aid or "").strip()
            if value and not any(a.get("id") == value and provider_of(a) == "muse" for a in self.accounts):
                raise ValueError("账号不存在")
            merged = dict(self.settings, auto_switch=auto_switch)
            if value:
                merged["current_account_id"] = value
            else:
                merged.pop("current_account_id", None)
            if merged != self.settings:
                _write(self.settings_file, merged)
                self.settings = merged
            return self.get_account(value) if value else None

    def enable_pool(self):
        """Explicit bulk action for accounts disabled by older single-account clients."""
        with _LOCK:
            ids = [a["id"] for a in self.accounts if provider_of(a) == "muse"
                   and not a.get("enabled", True) and self.available({**a, "enabled": True})]
            if ids:
                updated = [{**a, "enabled": True} if a["id"] in ids else a for a in self.accounts]
                _write(self.cfg.accounts_file, updated)
                for a in self.accounts:
                    if a["id"] in ids:
                        a["enabled"] = True
            return ids

    def pick_account(self, *, record_use=True, expected=None, exclude=()) -> dict | None:
        with _LOCK:
            candidates = [a for a in self.accounts
                          if provider_of(a) == 'muse' and a['id'] not in exclude and self.available(a)]
            if expected is not None:
                acc = next((a for a in candidates if a.get('id') == expected), None)
            elif not self.auto_switch():
                fixed = self.settings.get("current_account_id")
                acc = next((a for a in candidates if a.get('id') == fixed), None)
            else:
                # 最久未使用优先，使用次数作为稳定的第二排序键，避免每次重启都落在第一个账号。
                acc = min(candidates, key=lambda a: (a.get('last_used') or 0,
                                                     a.get('use_count') or 0,
                                                     a.get('created_at') or 0),
                          default=None)
            if acc and record_use:
                acc['last_used'] = time.time()
                acc['use_count'] = acc.get('use_count', 0) + 1
                _write(self.cfg.accounts_file, self.accounts)
            return acc

    def report(self, aid, action, message, *, status=None, hold=False, invalid=False, quota=None, observed_at=None):
        """只保存本地定义的诊断说明和状态码，不保存返回正文、凭据或页面内容。"""
        with _LOCK:
            a = self.get_account(aid)
            if not a:
                return
            now = int(observed_at or time.time())
            event = dict(at=now, action=action, message=message, status=status)
            changes = dict(note=message, diagnostics=[*a.get('diagnostics', [])[-29:], event])
            if invalid:
                changes['ok'] = False
            if quota is not None:
                changes['quota'] = quota
                used = quota.get('weekly_used_pct')
                if type(used) in (float, int) and 0 <= used < 100 and now >= (a.get('hold_until') or 0):
                    changes.update(hold_until=0, ok=True)
            if hold:
                local = datetime.fromtimestamp(now, timezone(timedelta(hours=8)))
                monday = (local + timedelta(days=7-local.weekday())).replace(hour=0, minute=0, second=0)
                reset_end = _weekly_reset_end((quota or a.get('quota') or {}).get('weekly_reset'), local)
                changes['hold_until'] = max(int(monday.timestamp()), reset_end, a.get('hold_until') or 0)
            self.update_account(aid, **changes)

    def touch_keepalive(self, aid: str, ok: bool | None = True, note: str = ""):
        """ok=None 仅记录未确认的检测；保留上次账号状态、成功保活时间和有效期。"""
        with _LOCK:
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if ok is not None:
                        a["ok"] = ok
                    if ok is True:
                        a["last_keepalive"] = now_ts
                        # ponytail: 只信实际 Cookie 到期时间或原导入锚点，不凭检测成功虚推 48h。
                        a["expires_at"] = account_expiry(
                            a.get("cookies_exp"), a.get("expiry_anchor") or a.get("created_at"))
                    if note:
                        a["note"] = note[:300]
                    a["checked_at"] = now_ts
            _write(self.cfg.accounts_file, self.accounts)

    def mark(self, aid: str, ok: bool, note: str = ""):
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    a["ok"] = ok
                    a["note"] = note[:300]
                    a["checked_at"] = int(time.time())
            _write(self.cfg.accounts_file, self.accounts)

    def get_account(self, aid: str) -> dict | None:
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    return a
            return None

    def update_account(self, aid: str, **kw) -> dict | None:
        """更新标签 / 启用状态 / cookies / 有效期等；值为 None 的字段跳过。

        传了 cookies_exp 会自动重算 expires_at，不用调用方自己算。
        估算锚点 expiry_anchor 的维护规则（避免有效期被反复虚推）：
          - 读到了 hatch_vml 的真实 expires  -> 清空锚点，直接用真值；
          - 读不到且锚点为空                -> 把锚点钉在当下（只钉一次）；
          - 补入全新会话 cookie（重登）      -> 调用方显式传 expiry_anchor=now 重置。
        """
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    if "cookies" in kw and kw["cookies"] is not None:
                        kw["cookies"], _ = clean_auth_cookies(kw["cookies"], None)
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        _, kw["cookies_exp"] = clean_auth_cookies(None, kw["cookies_exp"])
                    for k, v in kw.items():
                        if v is not None or k == "ok":
                            a[k] = v
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        ce = a["cookies_exp"]
                        if provider_of(a) == "muse":
                            if _is_pos(ce.get("hatch_vml")):
                                a["expiry_anchor"] = None
                            elif not a.get("expiry_anchor"):
                                a["expiry_anchor"] = int(time.time())
                            a["expires_at"] = account_expiry(
                                ce, a.get("expiry_anchor") or a.get("created_at"))
                        else:
                            a["expires_at"] = min_expiry(ce)
                    _write(self.cfg.accounts_file, self.accounts)
                    return a
        return None

    def stats(self) -> dict:
        with _LOCK:
            now = int(time.time())
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.get("enabled", True))
            bad = sum(1 for a in self.accounts
                      if a.get("enabled", True) and a.get("ok") is False)
            healthy = sum(1 for a in self.accounts
                          if self.available(a) and a.get('ok') is True)
            expiring = sum(1 for a in self.accounts
                           if a.get("enabled", True)
                           and a.get("expires_at")
                           and a["expires_at"] - now < 3 * 86400)
            expired = sum(1 for a in self.accounts
                          if a.get("enabled", True)
                          and a.get("expires_at") and a["expires_at"] <= now)
            return {"total": total, "enabled": enabled, "disabled": total - enabled,
                    "healthy": healthy, "error": bad,
                    "expiring": expiring, "expired": expired}

    # ---------- 任务 ----------
    def create_task(self, kind: str, prompt: str) -> dict:
        with _LOCK:
            tid = "task_" + uuid.uuid4().hex[:20]
            t = {"id": tid, "object": "task", "kind": kind, "prompt": prompt,
                 "status": "queued", "created_at": int(time.time()),
                 "updated_at": int(time.time()), "result": None, "error": None}
            self.tasks[tid] = t
            _write(self.cfg.tasks_file, self.tasks)
            self._last_task_disk_write = time.monotonic()
            return t

    def update_task(self, tid: str, **kw):
        with _LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            old_progress = t.get("progress") or 0
            t.update(kw)
            t["updated_at"] = int(time.time())
            progress_only = bool(kw) and set(kw.keys()) <= {"progress", "queue_elapsed"}
            now_mono = time.monotonic()
            new_progress = t.get("progress") or 0
            should_flush = (
                not progress_only
                or abs(float(new_progress) - float(old_progress)) >= 10
                or (now_mono - self._last_task_disk_write) >= 3.0
            )
            if should_flush:
                _write(self.cfg.tasks_file, self.tasks)
                self._last_task_disk_write = now_mono
            return t

    def get_task(self, tid: str) -> dict | None:
        with _LOCK:
            return self.tasks.get(tid)

    def list_tasks(self, limit: int = 50, *, account=None, kind=None) -> list[dict]:
        with _LOCK:
            rows = (t for t in self.tasks.values() if (account is None or t.get('account') == account)
                    and (kind is None or t.get('kind') == kind))
            items = sorted(rows,
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            return items[:limit]

    def delete_task(self, tid: str) -> bool:
        with _LOCK:
            if tid in self.tasks:
                del self.tasks[tid]
                _write(self.cfg.tasks_file, self.tasks)
                return True
            return False

    def clear_tasks(self, keep: int = 0) -> int:
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            keep_ids = {t["id"] for t in items[:keep]}
            removed = len(self.tasks) - len(keep_ids)
            self.tasks = {k: v for k, v in self.tasks.items() if k in keep_ids}
            _write(self.cfg.tasks_file, self.tasks)
            return max(0, removed)
