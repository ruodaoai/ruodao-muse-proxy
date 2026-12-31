"""muse2api 配置。"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field

import sys


def _default_base_dir() -> str:
    """源码运行用脚本目录；打包版用固定的用户数据目录。

    数据（账号池、任务、配置 .env）不能放在 exe 目录：重新打包/覆盖安装会清空
    整个程序目录，账号会随程序一起被删。打包版统一落到 %LOCALAPPDATA%\\Muse2API，
    可用 MUSE2API_HOME 覆盖。
    """
    if getattr(sys, "frozen", False):
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(root, "Muse2API")
    return os.path.dirname(os.path.abspath(__file__))


_DEFAULT_BASE_DIR = _default_base_dir()


def _load_env_file(env_path: str) -> None:
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def _load_dotenv():
    """自动加载 .env（不覆盖已存在的系统环境变量）。

    先读默认数据目录的引导 .env；若其中用 MUSE2API_HOME 把数据目录指到别的盘，
    再读那份 .env，让自定义数据目录（如 D:\\Muse2API）的配置同样生效。
    """
    base = os.environ.get("MUSE2API_HOME") or _DEFAULT_BASE_DIR
    _load_env_file(os.path.join(base, ".env"))
    home = os.environ.get("MUSE2API_HOME")
    if home and os.path.abspath(home) != os.path.abspath(base):
        _load_env_file(os.path.join(home, ".env"))


_load_dotenv()


def _env(key: str, default: str) -> str:
    return os.environ.get(key, default)


def _media_dir_default() -> str:
    raw = _env("MUSE2API_MEDIA_DIR", "").strip()
    if raw:
        return os.path.abspath(os.path.expanduser(raw))
    return os.path.join(_env("MUSE2API_HOME", _DEFAULT_BASE_DIR), "data", "media")


def _detect_chromium() -> str:
    """优先使用 MUSE2API_CHROMIUM；若未设置或路径不存在，则自动探测系统已安装的 Chromium/Chrome。"""
    configured = os.environ.get("MUSE2API_CHROMIUM", "").strip()
    if configured and (os.path.isfile(configured) or shutil.which(configured)):
        return configured
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    win_paths = []
    if os.name == "nt" and local:
        win_paths = [
            os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local, "Chromium", "Application", "chrome.exe"),
            os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
    candidates = [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf, "Chromium", "Application", "chrome.exe"),
        os.path.join(pf86, "Chromium", "Application", "chrome.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        *win_paths,
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "chromium",
        "chromium-browser",
        "google-chrome",
        "chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for c in candidates:
        if os.path.isfile(c) or shutil.which(c):
            return c
    return configured or "chromium"


@dataclass
class Config:
    base_dir: str = field(default_factory=lambda: _env("MUSE2API_HOME", _DEFAULT_BASE_DIR))
    host: str = field(default_factory=lambda: _env("MUSE2API_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("MUSE2API_PORT", "18610")))

    # 浏览器
    chromium: str = field(default_factory=_detect_chromium)
    cdp_port: int = field(default_factory=lambda: int(_env("MUSE2API_CDP_PORT", "19210")))
    home_dir: str = field(default_factory=lambda: _env("MUSE2API_HOME_DIR", os.path.expanduser("~")))
    extra_path: str = field(default_factory=lambda: _env("MUSE2API_EXTRA_PATH", "" if os.name == "nt" else "/snap/bin"))
    site_url: str = field(default_factory=lambda: _env("MUSE2API_SITE", "https://muse.ai/"))
    login_wait: int = field(default_factory=lambda: int(_env("MUSE2API_LOGIN_WAIT", "120")))

    # 浏览器 profile 根目录。
    # 踩过的坑：snap 版 chromium 受 AppArmor 约束，只能读写 $HOME 下的路径。
    # 传 --user-data-dir=/opt/... 或 /tmp/... 不会报错，但会被静默忽略，
    # 浏览器回落到 ~/snap/chromium/common/chromium。
    # 所以必须落在 $HOME 下（不要用点开头的隐藏目录，snap 的 home 接口排除隐藏文件）。
    profile_root: str = field(
        default_factory=lambda: _env("MUSE2API_PROFILE_ROOT",
                                     os.path.join(os.path.expanduser("~"),
                                                  "muse2api-profiles")))

    # 鉴权
    api_key: str = field(default_factory=lambda: _env("MUSE2API_KEY", ""))

    # 对外地址（管理页面显示「接入地址」用；留空则页面用当前域名兜底）
    public_base: str = field(
        default_factory=lambda: _env("MUSE2API_PUBLIC_BASE", ""))

    # 允许跨域调用导入接口的来源（Cookie 助手脚本从 muse.ai 页面提交时用）
    cors_origins: str = field(
        default_factory=lambda: _env("MUSE2API_CORS_ORIGINS",
                                     "https://muse.ai,https://www.muse.ai"))

    # 生成
    image_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_IMAGE_TIMEOUT", "240")))
    video_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_VIDEO_TIMEOUT", "600")))
    chat_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_CHAT_TIMEOUT", "300")))
    max_concurrency: int = field(default_factory=lambda: max(1, int(_env("MUSE2API_CONCURRENCY", "8"))))

    # 参考图输入默认只允许调用方直接提供数据和公网 URL。
    # 仅可信单用户部署可显式设为 1 恢复服务器本地文件或私网抓取。
    ref_image_local_files: bool = field(
        default_factory=lambda: _env("MUSE2API_REF_IMAGE_LOCAL_FILES", "0").strip() == "1")
    ref_image_private_fetch: bool = field(
        default_factory=lambda: _env("MUSE2API_REF_IMAGE_PRIVATE_FETCH", "0").strip() == "1")

    # 工具调用（function calling）协议适配开关，**默认关闭**。
    # 实测 muse.ai 的助手会明确拒绝输出"伪工具调用"（原话：「我不会按这种 JSON
    # 格式输出'伪工具调用'」），强行注入协议反而会污染正常回答。
    # 所以默认只做「参数兼容」（客户端传 tools 不会 422），不注入、不解析。
    # 若目标模型行为有变，可设 MUSE2API_TOOL_PROTOCOL=1 打开这层适配再试。
    tool_protocol: bool = field(
        default_factory=lambda: _env("MUSE2API_TOOL_PROTOCOL", "0").strip() != "0")

    # 用量估算（默认关闭）。muse.ai 网页不返回 token 数，所以 usage 默认全是 0。
    # 设 MUSE2API_ESTIMATE_USAGE=1 后，对话类接口（/v1/chat/completions、/v1/responses）
    # 按字符粗估 token：CJK 字符每字算 1，其余每 4 个字符算 1；响应头带
    # X-Muse2api-Usage: estimated，提醒下游这是估算值，不是上游计量。
    estimate_usage: bool = field(
        default_factory=lambda: _env("MUSE2API_ESTIMATE_USAGE", "0").strip() == "1")

    # 保活设置：是否对已禁用的账号执行自动保活，**默认关闭**。
    # 开启后，被管理员在后台手动禁用的账号仍会由后台守护进程执行自动保活与 VM 唤醒，
    # 保持会话活性不失效，但依然不会参与正常业务生图、生视频与对话轮转调度。
    keepalive_disabled_accounts: bool = field(
        default_factory=lambda: _env("MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS", "0").strip() != "0")

    # 存储清理：临时下载目录默认保留 2 小时；历史媒体默认 0（永久保留，可按天数开启自动清理）
    download_temp_ttl: int = field(
        default_factory=lambda: max(600, int(_env("MUSE2API_DOWNLOAD_TEMP_TTL", "7200"))))
    media_retention_days: int = field(
        default_factory=lambda: max(0, int(_env("MUSE2API_MEDIA_RETENTION_DAYS", "0"))))

    @property
    def resource_dir(self) -> str:
        """只读资源目录：PyInstaller 解包目录，或源码所在目录。"""
        return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))

    @property
    def data_dir(self) -> str:
        return os.path.join(self.base_dir, "data")

    # 媒体文件落盘目录；MUSE2API_MEDIA_DIR 可改到其它盘，管理页「媒体库」里也能改。
    media_dir: str = field(default_factory=lambda: _media_dir_default())

    @property
    def download_dir(self) -> str:
        return os.path.join(self.data_dir, "downloads")

    @property
    def profile_dir(self) -> str:
        """生成用浏览器 profile。"""
        return os.path.join(self.profile_root, "generate")

    @property
    def accounts_file(self) -> str:
        return os.path.join(self.data_dir, "accounts.json")

    @property
    def tasks_file(self) -> str:
        return os.path.join(self.data_dir, "tasks.json")

    def ensure_dirs(self):
        for d in (self.base_dir, self.data_dir, self.media_dir, self.download_dir,
                  self.profile_dir):
            os.makedirs(d, exist_ok=True)


def _parse_proxy_server(server: str) -> str:
    """解析 WinINET ProxyServer：支持 "host:port" 与 "http=...;https=..." 两种格式。"""
    entries = {}
    for part in (server or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
        else:
            k, v = "http", part
        entries[k.strip().lower()] = v.strip()
    url = entries.get("https") or entries.get("http") or next(iter(entries.values()), "")
    if url and "://" not in url:
        url = "http://" + url
    return url


def apply_system_proxy() -> str:
    """Windows 系统代理开启但环境变量没设时，把 WinINET 代理补到 HTTP(S)_PROXY。

    某些环境只带 NO_PROXY，requests 会因此判断“无代理”而直连 muse.ai；
    直连常被重置/超时，而浏览器走系统代理是通的。返回实际生效的代理地址。
    """
    if os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY"):
        return os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""
    if sys.platform != "win32":
        return ""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            if not winreg.QueryValueEx(key, "ProxyEnable")[0]:
                return ""
            server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
    except OSError:
        return ""
    url = _parse_proxy_server(server)
    if not url:
        return ""
    os.environ["HTTP_PROXY"] = url
    os.environ["HTTPS_PROXY"] = url
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if "127.0.0.1" not in no_proxy:
        os.environ["NO_PROXY"] = (no_proxy + "," if no_proxy else "") + "127.0.0.1,localhost,::1"
    return url


CFG = Config()
