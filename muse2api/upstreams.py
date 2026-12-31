"""Forward only explicit OpenAI-compatible routes to locally configured services."""
import asyncio
import os
import re
from urllib.parse import urlsplit

import requests
from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask


def configured():
    rows = {}
    for name, value in os.environ.items():
        match = re.fullmatch(r'MUSE_UPSTREAM_([A-Z][A-Z0-9_]{0,39})_URL', name)
        if not match or not value:
            continue
        alias = match[1]
        key = os.getenv('MUSE_UPSTREAM_' + alias + '_KEY', '')
        try:
            url = urlsplit(value)
            local = url.hostname in ('127.0.0.1', '::1', 'localhost')
            if (not url.hostname or url.username is not None or url.password is not None
                    or url.query or url.fragment or url.port == 0 or '\\' in value
                    or (url.scheme != 'https' and not (local and url.scheme == 'http'))):
                continue
        except ValueError:
            continue
        rows[alias.lower()] = (value.rstrip('/'), key)
    return rows


def register_upstreams(app, cfg, auth):
    def require_key(_=Depends(auth)):
        if not cfg.api_key:
            raise HTTPException(403, '请先设置本机 API Key')

    @app.get('/admin/upstreams', dependencies=[Depends(require_key)])
    def list_upstreams():
        return sorted(configured())

    @app.api_route('/upstreams/{alias}/v1/{path:path}', methods=['GET', 'POST'],
                   dependencies=[Depends(require_key)])
    async def forward(alias: str, path: str, request: Request):
        target = configured().get(alias)
        if not target:
            raise HTTPException(404, '未配置该上游服务')
        if request.method == 'GET':
            allowed = re.fullmatch(r'models|videos/[a-zA-Z0-9_-]{1,160}(/content)?', path)
        else:
            allowed = path in ('chat/completions', 'responses', 'images/generations', 'videos')
        if not allowed:
            raise HTTPException(404, '该接口不在转发范围内')
        base, token = target
        headers = {'Accept': 'application/json, text/event-stream'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        payload = None
        if request.method == 'POST':
            if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
                raise HTTPException(415, '仅支持 JSON 请求')
            headers['Content-Type'] = 'application/json'
            payload = bytearray()
            async for chunk in request.stream():
                if len(payload) + len(chunk) > 32 * 1024 * 1024:
                    raise HTTPException(413, '请求超过 32 MiB')
                payload.extend(chunk)
        session = requests.Session()
        session.trust_env = False
        try:
            upstream = await asyncio.to_thread(session.request, request.method, base + '/' + path,
                data=payload, headers=headers, timeout=(8, 180), stream=True, allow_redirects=False)
        except requests.RequestException as exc:
            session.close()
            raise HTTPException(502, '连接上游服务失败') from exc

        def close():
            upstream.close()
            session.close()

        if 300 <= upstream.status_code < 400:
            close()
            raise HTTPException(502, '上游返回重定向，已停止转发')
        mime = upstream.headers.get('Content-Type', '').split(';')[0].strip().lower()
        if mime not in ('application/json', 'text/event-stream', 'video/mp4', 'video/webm'):
            mime = 'application/octet-stream'
        def chunks():
            try:
                if mime == 'text/event-stream':
                    line = bytearray()
                    for byte in upstream.iter_content(1):
                        line.extend(byte)
                        if byte == b'\n' or len(line) >= 65536:
                            yield bytes(line)
                            line.clear()
                    if line:
                        yield bytes(line)
                else:
                    yield from upstream.iter_content(65536)
            finally:
                close()

        return StreamingResponse(chunks(),
            status_code=upstream.status_code, media_type=mime, background=BackgroundTask(close),
            headers={'Cache-Control':'no-store', 'X-Content-Type-Options':'nosniff'})
