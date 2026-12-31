"""Offline regression: exercise real ASGI routes, replace only Muse network calls."""
import json
import os
import sys
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "muse2api"))


def offline(home):
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home+"/profiles", MUSE2API_KEY="offline-test")
    import app as m
    return m


def seed(m):
    def add(label, enabled=True):
        return m.store.add_account({"hatch_sess": "test-" + label}, label, enabled=enabled)["id"]
    return add("策划"), add("编辑"), add("研究员", False)


def check():
    from fastapi.testclient import TestClient
    with tempfile.TemporaryDirectory() as home:
        m = offline(home)
        a, b, c = seed(m)
        assert m.store.get_account(a)["enabled"] and m.store.get_account(b)["enabled"]
        headers = {"Authorization": "Bearer offline-test"}
        with TestClient(m.app, headers=headers) as api, patch.object(
                m, "engine", proc=None, _last_http_renew={}) as engine:
            def post(url, data, status=200, **kwargs):
                result = api.post(url, json=data, **kwargs)
                assert result.status_code == status, (url, result.text)
                return result.json()

            engine.renew_session_http.return_value = {}
            engine.read_cookies.return_value = {}
            used = []

            def chat(*args, account_id, **kw):
                used.append(account_id)
                yield "hello"

            engine.chat_stream.side_effect = chat
            messages = [{"role": "user", "content": "offline"}]
            url = "/v1/chat/completions"
            post(url, {"messages": messages})
            post("/v1/responses", {"input": "hi"})
            post("/v1/messages", {"messages": messages})
            assert used == [a, b, a], used
            with m._account_operation(b):
                post(url, {"messages": messages})
                assert used[-1] == a
            post(url, {"messages": messages, "muse_account_id": c}, 409)
            assert api.put("/admin/settings", json={"auto_switch": False, "current_account_id": b}).is_success
            assert not m.Store(m.CFG).auto_switch()
            post(url, {"messages": messages})
            post(url, {"messages": messages, "muse_account_id": a})
            assert used[-2:] == [b, a]
            assert api.put("/admin/settings", json={"auto_switch": True}).json()["auto_switch"]
            assert m.Store(m.CFG).auto_switch()
            failing = m.store.pick_account(record_use=False)["id"]

            def expire(*args, account_id, **kw):
                used.append(account_id)
                if account_id == failing:
                    raise m.MuseAuthError("HTTP 401")
                yield "response"

            engine.chat_stream.side_effect = expire
            assert post(url, {"messages": messages})["choices"][0]["message"]["content"] == "response"
            assert used[-2] == failing and used[-1] != failing
            assert not m.store.get_account(failing)["ok"]
            m.store.update_account(failing, ok=True)
            before = len(used)

            def partial(*args, account_id, **kw):
                used.append(account_id)
                yield "piece"
                raise m.MuseAuthError("HTTP 401")

            engine.chat_stream.side_effect = partial
            result = api.post(url, json={"messages": messages, "stream": True})
            assert "auth_error" in result.text and len(used) == before+1, result.text
            m.store.update_account(used[-1], ok=True)
            calls = []

            def generate(*args, account_id, expect, **kw):
                calls.append(account_id)
                if len(calls) == 1:
                    raise m.MuseQuotaExhaustedError("out")
                return {"filename": "test.mp4" if expect == "video" else "test.png", "size": 9, "kind": expect}

            def wait_task(path):
                for _ in range(200):
                    task = api.get(path).json()
                    if task.get("status") in ("completed", "failed"):
                        return task
                    time.sleep(.02)
                raise AssertionError(path)

            engine.generate.side_effect = generate
            task = post("/v1/videos", {"prompt": "offline"})
            result = wait_task("/v1/videos/"+task["id"])
            assert result["status"] == "completed" and result["attempt"] == 2, result
            assert len(set(calls)) == 2 and result["account"] == calls[-1]
            assert api.get("/admin/videos").json()["videos"][0]["account"] == calls[-1]
            m.store.update_account(calls[0], hold_until=0)
            post("/v1/images/generations", {"prompt": "offline", "muse_account_id": calls[-1]})
            assert calls[-1] == calls[-2]
            image = "/v1/images/tasks"
            idem = {"Idempotency-Key": "i-123"}
            data = {"prompt": "offline"}
            one = post(image, data, 202, headers=idem)
            assert wait_task(image+"/"+one["id"])["status"] == "completed"
            assert post(image, data, 202, headers=idem)["id"] == one["id"]
            post(image, {"prompt":"different"}, 409, headers=idem)
            for error, pinned in [(m.MuseVideoDeliveryError("HTTP 429 delivery"), None),
                                  (m.MuseAuthError("HTTP 401"), b)]:
                engine.generate.reset_mock()
                engine.generate.side_effect = error
                task = post("/v1/videos", {"prompt": "offline", "muse_account_id":pinned})
                assert wait_task("/v1/videos/"+task["id"])["status"] == "failed"
                assert engine.generate.call_count == 1
                for aid in (a,b):
                    m.store.update_account(aid, ok=True, hold_until=0)
            assert post("/admin/pool/enable", {})["enabled"] == [c]
            assert not m.ACCOUNT_POOL.busy_accounts
            print("PASS rotation, busy exclusion, explicit/fixed, failover, SSE, no duplicate delivery, idempotency")
            from account_browser import AccountBrowser
            barrier = threading.Barrier(2, timeout=4)
            gate = threading.Event()
            failures = {b}

            def stream(browser, prompt, timeout, stop_event, **kw):
                if "并行测试" in prompt and "测试并发" in prompt:
                    barrier.wait()
                if "测试停止" in prompt:
                    gate.set()
                    stop_event.wait(5)
                    return
                if "单项故障" in prompt and browser.aid in failures:
                    failures.remove(browser.aid)
                    raise RuntimeError("offline failure")
                yield {"content": "部分"}
                yield {"content": "@1: 确认数据" if "分配任务：" in prompt or "分工：" in prompt else "最终回复"}
                yield "。"

            with patch.object(AccountBrowser, "chat_stream", stream):
                group = post("/admin/groups", {"name":"工作群","members":[b,a],"auto_switch":False})
                path = "/admin/groups/"+group["id"]
                def ask(text):
                    return post(path+"/chat", {"text":text})["results"]
                results = ask("并行测试 测试并发")
                assert [r["content"] for r in results] == ["最终回复。"]*2,results
                post(path+"/topic",{})
                assert ask("@编辑 只问一位")[0]["account_id"] == b
                assert len(ask("@Muse 自动选择")) == 1
                post(path+"/chat",{"text":"hi","targets":[c]},400)
                def mode(value):
                    assert api.patch(path,json={"mode":value}).is_success
                    post(path+"/topic",{})
                mode("relay")
                results = ask("接力测试")
                assert "最终回复" in results[1]["prompt"]
                mode("review")
                assert [r["stage"] for r in ask("评审测试")] == ["初稿","评审","定稿"]
                mode("commander")
                assert [r["stage"] for r in ask("指挥官测试")] == ["派活","执行","汇总"]
                mode("parallel")
                rows = ask("单项故障")
                assert rows[0]["status"]=="failed" and rows[1]["status"]=="completed",rows
                retry = post(path+"/chat",{"retry":rows[0]["id"]})["results"]
                assert len(retry)==1 and retry[0]["status"]=="completed"
                post(path+"/chat",{"text":"测试停止","background":True})
                assert gate.wait(3)
                post(path+"/chat",{"text":"不可重入"},409)
                assert api.delete(path).status_code == 409
                post(path+"/stop",{})
                for _ in range(100):
                    live=api.get(path+"?live=true").json()
                    if not live["running"]:break
                    time.sleep(.02)
                assert live["message"]["status"]=="stopped" and not m.ACCOUNT_POOL.busy_accounts
                assert "test-编辑" not in (Path(m.CFG.data_dir)/"groups.json").read_text(encoding="utf8")
                assert api.patch(path,json={"shared_context":"x"*8001}).status_code==400
                assert api.patch(path,json={"relay_limit":4}).status_code==400
                mode("relay")
                assert api.patch(path,json={"shared_context":"统一写作标准","relay_limit":1,"members":[a,b,c]}).is_success
                rows=ask("每人一句")
                assert len(rows)==2 and all("统一写作标准" in r["prompt"] for r in rows)
                summary=api.get("/admin/groups?summary=true").json()["groups"][0]
                assert summary["preview"] and not {"messages","shared_context"} & set(summary)
                clean=api.delete(path+"/messages").json()
                assert clean["messages"]==[] and clean["shared_context"]=="统一写作标准" and clean["members"]==[a,b,c]
                assert api.delete(path).is_success
                print("PASS parallel snapshots, mention, relay, review, commander, retry, cancel, persisted group history")


if __name__ == "__main__":
    check()
