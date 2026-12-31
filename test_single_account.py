"""Run with the plugin Python environment and httpx. No real login, credentials or network."""
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


def check_upstreams(api):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    calls = []

    class FakeProvider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            calls.append((self.path, self.headers.get('Authorization'), self.headers.get('Cookie'),
                          self.headers.get('x-api-key'), self.rfile.read(int(self.headers['Content-Length']))))
            if self.path == '/v1/videos':
                self.send_response(302)
                self.send_header('Location', '/other')
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('Content-Type','text/event-stream')
            self.end_headers()
            self.wfile.write(b'data: test\n\ndata: [DONE]\n\n')

    with ThreadingHTTPServer(('127.0.0.1', 0), FakeProvider) as target, patch.dict(os.environ,
            MUSE_UPSTREAM_DEMO_URL=f'http://127.0.0.1:{target.server_port}/v1',
            MUSE_UPSTREAM_DEMO_KEY='fake-upstream', MUSE_UPSTREAM_INSECURE_URL='http://example.org'):
        Thread(target=target.serve_forever,daemon=True).start()
        try:
            root = '/upstreams/demo/v1/'
            names = api.get('/admin/upstreams').json()
            assert 'demo' in names and 'insecure' not in names
            assert api.get(root+'models',headers={'Authorization':''}).status_code == 401
            assert api.post(root+'unexpected',json={}).status_code == 404
            result = api.post(root+'chat/completions',json={'stream':True}, headers={'Cookie':'test=local'})
            assert result.content == b'data: test\n\ndata: [DONE]\n\n',result.content
            assert calls[0][:4] == ('/v1/chat/completions','Bearer fake-upstream',None,None)
            assert json.loads(calls[0][-1]) == {'stream':True}
            assert api.post(root+'videos',json={}).status_code==502 and len(calls)==2
        finally:
            target.shutdown()


def check():
    sys.path.insert(0, str(Path(__file__).resolve().parent / 'muse2api'))
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home+'/profiles', MUSE2API_KEY='offline-test'):
        import app as m
        from login_manager import LoginSession
        from fastapi.testclient import TestClient
        assert LoginSession(m.CFG, m.store)._profile != LoginSession(m.CFG, m.store)._profile
        fake_session = LoginSession(m.CFG, m.store)
        class FakePage:
            def __init__(self): self.calls = []
            def send(self, method, params=None, timeout=None):
                self.calls.append((method, params))
                if method == 'Page.captureScreenshot': return {'result': {'data': 'eA=='}}
                return {'result': {}}
            def js(self, expr, await_promise=False, timeout=None):
                return '{"status":200,"ok":true}'
        fake_session._page = FakePage(); fake_session.state = 'waiting'
        assert fake_session.send_input({'type': 'click', 'x': 10, 'y': 20})
        assert fake_session.send_input({'type': 'text', 'text': '测试'})
        assert fake_session.send_input({'type': 'key', 'key': 'Enter'})
        assert fake_session.send_input({'type': 'wheel', 'x': 1, 'y': 2, 'deltaY': 120})
        assert any(c[0] == 'Input.insertText' for c in fake_session._page.calls)
        for bad in ({'type': 'click', 'x': 99999, 'y': 1}, {'type': 'key', 'key': 'F12'},
                    {'type': 'text', 'text': ''}, {'type': 'mouse'}):
            try:
                fake_session.send_input(bad)
                raise AssertionError(bad)
            except ValueError:
                pass
        assert fake_session.frame() == b'x'
        assert fake_session._verify_auth() is True
        fake_session._page.js = lambda *a, **k: '{"status":403,"html":true}'
        assert isinstance(fake_session._verify_auth(), str)
        fake_session._page.js = lambda *a, **k: '{"status":401}'
        assert fake_session._verify_auth() is False
        class FakeBrowsers:
            def __init__(self):
                self.chunks = []
                self.error = None
                self.threads = []
                self.messages = []
                self.list_error = None
            def any_busy(self): return False
            def close_all(self): return None
            def status(self, aid, include_text=False):
                return {'running': False, 'account_id': aid, 'state': 'stopped', 'busy': False,
                        'profile_dir': '', 'viewport': {'width': 1120, 'height': 760}}
            def close(self, aid): return {'closed': True}
            def get(self, aid): return self
            def chat_stream(self, prompt, timeout, studio=None):
                if self.error: raise self.error
                yield from list(self.chunks)
            def list_threads(self, aid, **kw):
                if self.list_error: raise self.list_error
                return list(self.threads)
            def history(self, aid, **kw):
                return {'messages': list(self.messages), 'path': kw.get('path') or '',
                        'title': 'official', 'session_id': 's'}
        fake_browsers = FakeBrowsers()
        headers = {'Authorization': 'Bearer offline-test'}
        with patch.object(m, 'engine', proc=None, _last_http_renew={}) as engine, \
                patch.object(m, 'ADMIN_BROWSERS', fake_browsers), TestClient(m.app, headers=headers) as api:
            engine.renew_session_http.return_value = {}
            engine.read_cookies.return_value = {}
            assert api.get('/admin').status_code == api.get('/account-view.js').status_code == 200
            assert api.post('/admin/login/start', json={'email':'sample', 'password':'unused'}).status_code == 400
            assert api.post('/admin/accounts', json={'batch':'a\nb'}).status_code == 400
            assert api.post('/admin/accounts/import', json={'accounts':[{},{}]}).status_code == 400
            # Reproduce 1.6 saving the same folder as account override AND global root.
            shared = Path(home, 'shared')
            shared.mkdir()
            (shared / 'unrelated').write_text('keep')
            old = Path(m.store.profiles_root())
            m.store.update_settings(profiles_root=str(shared))
            legacy = m.store.add_account({'hatch_sess':'legacy-test'}, 'legacy', profile_dir=str(shared))
            aid = legacy['id']
            (old / aid / 'Default').mkdir(parents=True)
            (old / aid / 'Default' / 'test').write_text('profile')
            m.store.update_account(aid, ok=False, note='login expired')
            assert api.delete('/admin/accounts/'+aid+'?purge_profile=true').status_code == 400
            saved = api.put('/admin/settings', json={'profiles_root': str(shared), 'unify': True})
            assert saved.status_code == 200 and saved.json()['moved'] == 1, saved.text
            assert (shared / aid / 'Default' / 'test').read_text() == 'profile'
            assert not m.store.get_account(aid).get('profile_dir')
            assert Path(LoginSession(m.CFG, m.store)._profile).parent == shared
            clash = Path(home, 'target', aid)
            clash.mkdir(parents=True)
            assert api.put('/admin/settings', json={'profiles_root': str(clash.parent), 'unify':True}).status_code == 400
            assert Path(m.store.profiles_root()) == shared
            from account_browser import AccountBrowserManager
            def direct(account, action, **kw):
                assert account['id'] == aid
                if action == 'list':
                    yield {'sessions': [{'id': 'session-123', 'title': '示例话题'}]}
                elif action == 'history':
                    assert kw['path'] == 'muse://session/session-123'
                    yield {'history': {'messages':[{'role':'user','text':'上一条'}]}}
                else:
                    assert kw['path'] == 'muse://session/session-123' and kw['text'] == '请接着说'
                    yield {'session': 'session-123'}
                    yield {'progress':'部分'}
                    yield {'progress':'部分回复'}
                    yield {'text':'完整回复'}
            route = '/admin/accounts/'+aid
            with patch.object(m, 'ADMIN_BROWSERS', AccountBrowserManager(m.CFG,m.store,engine)), \
                    patch.object(m.muse_session, 'events', direct), patch.object(m.muse_session,'HELPER',Path(__file__)):
                assert api.post(route+'/history',json={}).json()['count']==1
                tid = next(iter(api.get(route+'/threads').json()['threads']))
                assert api.post(route+'/history',json={'id':tid}).json()['count']==1
                events = [json.loads(x) for x in api.post(route+'/talk',json={'id':tid,'text':'请接着说'}).text.splitlines()]
                assert events[-1].get('done') and not events[-1].get('error'), events[-1]
                assert [e['content'] for e in events if 'content' in e] == ['部分','部分回复','完整回复']
                saved = api.get(route+'/threads').json()['threads'][tid]
                assert saved['rows'][-1]['content']=='完整回复' and saved['snapshot'][0]['content']=='上一条'
            assert api.delete('/admin/accounts/'+aid+'?purge_profile=true').json()['profile_removed']
            assert (shared / 'unrelated').read_text() == 'keep'
            m.store.update_settings(profiles_root='')
            check_upstreams(api)
            roster = '/admin/login/roster'
            assert api.get(roster).status_code == 404
            login = { 'proxy':{'server':'https://proxy.invalid',
                                                       'username':'demo','password':'hidden-test'}}
            with patch.object(LoginSession,'start'):
                assert api.post('/admin/login/start',json=login).is_success
                assert api.post('/admin/login/start',json=login).status_code == 409
                api.post('/admin/login/cancel')
                assert api.post('/admin/login/start',json=login).is_success
            session = m.LOGIN._session
            with patch.object(session, '_connect'), patch.object(session, '_proc') as proc, \
                    patch.object(session, '_read_cookies',return_value={'hatch_sess':{'value':'offline'}}), \
                    patch.object(session, '_page') as page, \
                    patch.object(session,'_cleanup_profile'):
                proc.poll.return_value = 0
                page.js.return_value = json.dumps({'status':200,'ok':True,'email':'signed-in@example.org'})
                session._run()
            assert session.state == 'success'
            item = api.get('/admin/accounts').json()['accounts'][0]
            assert item['label'] == item['login_address'] == 'signed-in@example.org'
            assert item['proxy']['server']=='https://proxy.invalid:443' and 'hidden-test' not in str(item)
            assert api.get('/admin/login/frame').status_code == 409
            assert api.post('/admin/login/input', json={'type':'click','x':1,'y':1}).status_code == 400
            item_id = item['id']
            m.store.report(item_id, '对话', '会话认证失败，需手动更新登录状态', invalid=True)
            assert m.store.get_account(item_id)['ok'] is False
            with patch.object(LoginSession, 'start'):
                r = api.post('/admin/login/start', json={'relogin_id': item_id})
                assert r.is_success and r.json()['relogin'] is True
                relogin = m.LOGIN._session
            with patch.object(relogin, '_connect'), patch.object(relogin, '_proc') as proc, \
                    patch.object(relogin, '_read_cookies', return_value={'hatch_sess':{'value':'offline-2'}}), \
                    patch.object(relogin, '_verify_auth', return_value=True), \
                    patch.object(relogin, '_cleanup_profile'):
                proc.poll.return_value = 0
                relogin._run()
            assert relogin.state == 'success'
            restored = m.store.get_account(item_id)
            assert restored['ok'] is True and len(m.store.accounts) == 1
            assert m.store.available(restored)
            assert api.get('/admin/login/frame').status_code == 409
            assert api.post('/admin/login/input', json={'type':'click','x':1,'y':1}).status_code == 400
            with patch.object(m,'_exit_ip',return_value='203.0.113.1') as probe:
                r=api.post('/admin/proxy/exit?aid='+item['id'],json={'proxy':item['proxy']})
                assert r.json()['exit_ip']=='203.0.113.1' and 'hidden-test' not in r.text
                assert probe.call_args.args[0]['password']=='hidden-test'
                assert not engine.renew_session_http.called
            nodes = '/admin/proxy/nodes'
            saved = api.post(nodes,json={'proxy':login['proxy']}).json()
            assert len(saved)==1 and 'hidden-test' not in str(saved)
            node = {**saved[0], 'node_id':saved[0]['id']}
            assert api.post(nodes,json={'proxy':node}).json() == saved
            assert m.Store(m.CFG).proxy_nodes() == saved
            with patch.object(m,'_exit_ip',return_value='203.0.113.2') as probe:
                assert api.post('/admin/proxy/exit',json={'proxy':node}).is_success
                assert probe.call_args.args[0]['password']=='hidden-test'
                assert api.post('/admin/proxy/exit',json={'proxy':{**node,'server':'http://changed.invalid'}}).status_code==409
            assert api.delete(nodes+'/'+node['id']).json()==[]
            assert api.post('/admin/proxy/exit',json={'proxy':node}).status_code==409
            assert api.delete('/admin/accounts/'+item['id']).is_success
            def add(label, enabled=True):
                r = api.post('/admin/accounts', json={'cookies':{'hatch_sess':'private-'+label},'label':label,'enabled':enabled})
                return r.json()['added'][0]['id']
            a, b = add('A'), add('B', enabled=False)
            assert api.post('/admin/accounts',json={'cookies':{'hatch_sess':'private-A'}}).status_code == 409
            path = '/admin/accounts/' + a
            assert m.store.pick_account(record_use=False)['id'] == a
            assert api.post('/admin/accounts/'+b+'/test').status_code == 409
            legacy = [{'role':'user','content':str(i)} for i in range(100)]
            assert api.post(path+'/legacy',json=legacy).is_success
            fake_browsers.chunks=['one','two']
            turn=api.post(path+'/talk',json={'id':'legacy','text':'next'})
            assert json.loads(turn.text.splitlines()[-1])['done']
            assert api.post(path+'/legacy',json=legacy).is_success
            rows=api.get(path+'/threads').json()['threads']['legacy']['rows']
            assert len(rows)==102 and rows[-1]['content']=='onetwo'
            assert not api.get('/admin/accounts/'+b+'/threads').json()['threads']
            fake_browsers.error=RuntimeError('offline')
            api.post(path+'/talk',json={'text':'keep'})
            threads=api.get(path+'/threads').json()['threads']
            assert len(threads)==2 and list(threads.values())[-1]['rows'][-1]['error']=='offline'
            fake_browsers.error=None
            fake_browsers.threads=[{'path':'/thread/'+'a'*16,'title':'official'}]
            for _ in range(2):
                assert api.post(path+'/history',json={}).is_success
            records=api.get(path+'/threads').json()['threads']
            assert len(records)==3
            tid=list(records)[-1]
            fake_browsers.messages=legacy[:2]
            assert api.post(path+'/history',json={'id':tid}).is_success
            assert api.get(path+'/threads').json()['threads'][tid]['snapshot']==legacy[:2]
            assert api.post('/admin/accounts/'+b+'/history',json={'id':tid}).status_code==404
            fake_browsers.list_error = m.MuseGenerationError('官网历史接口返回 HTTP 429')
            assert api.post(path+'/history',json={}).status_code==502
            assert not (m.store.get_account(a).get('hold_until') or 0)
            assert m.store.pick_account(record_use=False)['id'] == a
            assert m.store.get_account(a).get('diagnostics')[-1]['action'] == '官网历史'
            fake_browsers.list_error = None
            engine.reset_mock()
            for endpoint in ('/v1/chat/completions','/v1/videos','/v1/images/generations',
                             '/v1/images/tasks','/v1/images/edits','/v1/messages','/v1/responses'):
                assert api.post(endpoint, json={'prompt':'private','input':'private','muse_account_id':b,
                        'messages':[{'role':'user','content':'private'}]}).status_code == 409, endpoint
            assert api.post('/v1/images/edits',data={'muse_account_id':b,'prompt':'offline'},
                            files={'image':('sample.png',b'demo','image/png')}).status_code==409
            assert not engine.start.called
            engine.generate.side_effect = m.MuseGenerationError('HTTP 429 secret=hatch_sess=private-A')
            r = api.post('/v1/videos', json={'prompt':'offline','duration':6})
            tid = r.json()['id']
            for _ in range(200):
                task = api.get('/v1/videos/'+tid).json()
                if task['status'] == 'failed': break
                time.sleep(.01)
            assert task['status'] == 'failed' and 'private-A' not in json.dumps(task)
            assert api.get(path+'/videos').json()['videos'][0]['id'] == tid
            assert not api.get('/admin/accounts/'+b+'/videos').json()['videos']
            with patch.object(m, '_magpie', side_effect=[{'data':[{'id':'text'}]},
                    {'choices':[{'message':{'content':'offline'}}]}]) as model:
                assert api.post(path+'/diagnose').json()['text'] == 'offline'
                assert 'private-A' not in str(model.call_args) and 'hatch_sess' not in str(model.call_args)
            assert engine.generate.call_count == 1 and engine.generate.call_args.kwargs['account_id'] == a
            accounts = api.get('/admin/accounts').json()['accounts']
            assert 'private-' not in json.dumps(accounts)
            assert accounts[0]['diagnostics'][-1]['status'] == 429 and not accounts[1].get('diagnostics')
            wake = accounts[0]['hold_until']
            monday = datetime.fromtimestamp(wake, timezone(timedelta(hours=8)))
            assert monday.weekday() == 0 and monday.hour == monday.minute == monday.second == 0
            assert m.Store(m.CFG).pick_account() is None and api.get('/readyz').json()['accounts'] == 0
            engine.reset_mock()
            for action in ('quota','keepalive','test','relogin','proxy/test','clear-cooldown'):
                assert api.post(path+'/'+action).status_code == 409, action
            assert api.post('/admin/accounts/keepalive').status_code == 409
            assert api.post('/v1/videos',json={'prompt':'offline'}).status_code == 409
            assert api.patch(path,json={'enabled':True}).status_code == 409
            assert not engine.mock_calls, engine.mock_calls
            m.store.update_account(a,hold_until=int(time.time())-1)
            assert m.store.pick_account() is None
            engine.quota.return_value = {'found':False}
            assert api.post(path+'/quota').status_code == 502 and m.store.pick_account() is None
            engine.quota.return_value = {'found':True,'weekly_used_pct':100}
            assert api.post(path+'/quota').is_success and m.store.pick_account() is None
            m.store.update_account(a,hold_until=int(time.time())-1)
            engine.quota.return_value = {'found':True,'weekly_used_pct':32}
            assert api.post(path+'/quota').is_success and m.store.pick_account()['id'] == a
            engine.generate.side_effect = None
            engine.generate.return_value = {'filename':'demo.mp4','size':42,'kind':'video'}
            assert m._run_generation('offline','video',10)[1] == a
            with m._account_operation(a):
                assert api.patch(path,json={'enabled':False}).status_code == 409
                assert api.patch('/admin/accounts/'+b,json={'enabled':True}).is_success
                assert m.store.get_account(a)['enabled']
            assert api.patch(path,json={'enabled':False}).is_success
            assert api.patch('/admin/accounts/'+b,json={'enabled':True}).is_success
            try:
                m._run_generation('queued','video',10,account_id=a)
            except m.MuseAuthError:
                pass
            else:
                raise AssertionError('queued request moved to a different account')
            assert engine.generate.call_count == 1
            engine.renew_session_http.side_effect = m.MuseGenerationError('/api/session HTTP 403')
            try:
                list(m.safe_chat_stream('offline',10,b))
            except m.MuseGenerationError:
                pass
            assert not engine.chat_stream.called and m.store.get_account(b)['hold_until']
            assert not m.ACCOUNT_POOL.busy_accounts
            m.store.update_account(a, quota={'weekly_used_pct':100, 'checked_at':int(time.time())-8*86400})
            migrated=m.Store(m.CFG)
            assert migrated.get_account(a)['hold_until'] <= time.time()
            m.store.update_account(b, hold_until=0)
            m._diagnose(b, '视频', m.MuseServiceBusyError('HTTP 503'))
            assert m.store.pick_account()['id'] == b
            m._diagnose(b, '会话检测', m.MuseAuthError('HTTP 401'))
            assert m.store.pick_account() is None
            c = m.store.add_account({'hatch_sess':'private-C'}, 'C')
            assert c['enabled'] is True and not m.store.get_account(a)['enabled']
            assert m.store.pick_account(record_use=False)['id'] == c['id']
            print('PASS upstream SSE/auth, browser login identity, fixed proxy nodes, single-account API, queue binding, isolation, weekly hold, manual review and redaction')


if __name__ == '__main__':
    check()

