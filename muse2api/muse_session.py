"""One native Muse connection per operation. See native/NOTICE for the upstream modules."""
import json
import os
from pathlib import Path
import re
import subprocess
import threading

from engine import MuseAuthError, MuseGenerationError
from proxy import HTTPProxyRelay, split_proxy_url

HELPER = Path(__file__).resolve().parents[1] / 'bin' / ('muse-session.exe' if os.name == 'nt' else 'muse-session')
PREFIX = 'muse://session/'


def session_path(sid):
    if not isinstance(sid, str) or not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,200}', sid):
        raise MuseGenerationError('Muse 返回的会话编号无效')
    return PREFIX + sid


def events(account, action, *, path='', text='', timeout=90, stop_event=None):
    if path and not path.startswith(PREFIX):
        raise MuseGenerationError('此记录没有绑定原生会话，请在网页中打开')
    sid = path[len(PREFIX):]
    if path:
        session_path(sid)
    cookies = account.get('cookies') or {}
    if not cookies.get('hatch_sess'):
        raise MuseAuthError('缺少 Muse 登录信息，请重新登录')
    header = '; '.join(f'{k}={v}' for k, v in cookies.items() if v)
    proxy = account.get('proxy') or {}
    default = os.environ.get('HTTPS_PROXY') or os.environ.get('HTTP_PROXY')
    if not proxy and not default and os.name == 'nt':
        # NO_PROXY alone can cause getproxies() to ignore the WinINET settings.
        from urllib.request import getproxies_registry
        system = getproxies_registry()
        default = system.get('https') or system.get('http')
    if not proxy and default:
        proxy = split_proxy_url({'server': default})
    relay = HTTPProxyRelay(proxy) if proxy else None
    try:
        request = dict(action=action, cookie=header, proxy=relay.url if relay else None,
                       session=sid, text=text)
        with subprocess.Popen([str(HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
            finished = threading.Event()
            def watch_cancel():
                while not finished.wait(.15):
                    if stop_event.is_set():
                        if proc.poll() is None:
                            proc.kill()
                        return

            if stop_event is not None:
                threading.Thread(target=watch_cancel, daemon=True).start()
            timer = threading.Timer(timeout, proc.kill)
            timer.daemon = True
            timer.start()
            try:
                with proc.stdin:
                    proc.stdin.write(json.dumps(request, ensure_ascii=False).encode())
                complete = False
                for line in proc.stdout:
                    msg = json.loads(line)
                    if msg.get('error'):
                        err = str(msg['error'])
                        for value in cookies.values():
                            if value:
                                err = err.replace(str(value), '[已隐藏]')
                        err = re.sub(r'(?i)(https?|wss)://[^\s?]+\?\S+', '[链接参数已隐藏]', err)[:1000]
                        raise (MuseAuthError if msg.get('auth') else MuseGenerationError)(err)
                    if any(k in msg for k in ('sessions', 'history', 'text')):
                        complete = True
                    yield msg
                if not complete or proc.wait() != 0:
                    raise MuseGenerationError('原生连接中断或超时，请刷新会话核对结果，未自动重发')
            finally:
                finished.set()
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
    finally:
        if relay:
            relay.close()

