"""Muse group rooms. Persist turns and exact prompts, keep partial updates in memory."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import copy
import json
import re
import threading
import time
import uuid

from fastapi import Body, Depends, HTTPException
from store import _write

MODES = ("parallel", "review", "relay", "commander")
WORKERS = ThreadPoolExecutor(max_workers=6, thread_name_prefix="muse-group")


def _text(result):
    return result.get("content", "") if result.get("status") == "completed" else ""


def _plan(text, workers):
    """Only dispatch to the numbered slots offered to this round's commander."""
    tasks = {}
    for match in re.finditer(r"(?m)^\s*[-*]?\s*@(\d+)\s*[:：]\s*(.+)$", text):
        slot = int(match[1][:4]) - 1
        if 0 <= slot < len(workers):
            tasks.setdefault(workers[slot], match[2].strip()[:3000])
    return tasks


class Rooms:
    def __init__(self, store, pool, browsers, diagnose, bind, clear):
        self.store, self.pool, self.browsers = store, pool, browsers
        self.diagnose, self.bind, self.clear = diagnose, bind, clear
        self.path = Path(store.cfg.data_dir) / "groups.json"
        self.lock = threading.RLock()
        self.active = {}
        self.data = json.loads(self.path.read_text(encoding="utf8")) if self.path.exists() else {}
        for room in self.data.values():
            for turn in room.get("messages", []):
                if turn.get("status") == "running":
                    turn.update(status="interrupted", finished_at=time.time())
                    for row in turn["results"]:
                        if row["status"] in ("running", "queued"):
                            row.update(status="interrupted", error="服务重启，请核对后再试")
            room.setdefault("mode", "parallel")
            room.setdefault("roles", {})

    def save(self):
        _write(str(self.path), self.data)

    def room(self, gid, *, idle=False):
        if gid not in self.data:
            raise HTTPException(404, "群聊不存在")
        if idle and gid in self.active:
            raise HTTPException(409, "本群还有消息处理中，请先停止或等待完成")
        return self.data[gid]

    def members(self, group):
        if not group.get("auto_switch", True):
            return list(group.get("members", []))
        return [a["id"] for a in self.store.list_accounts()
                if a["provider"] == "muse" and a["available"]][:50]

    def describe(self, gid, detail=False):
        group = self.room(gid)
        item = {k: v for k, v in group.items() if k != "messages"}
        item.update(id=gid, members=self.members(group), running=gid in self.active,
                    message_count=len(group["messages"]))
        if group["messages"]:
            last = group["messages"][-1]
            reply = next((r for r in reversed(last["results"]) if _text(r)), None)
            item["preview"] = (reply["label"] + " · " + _text(reply) if reply else last["content"])[:100]
        if not detail:
            item.pop("shared_context", None)
        if detail:
            item["messages"] = group["messages"]
        return copy.deepcopy(item)

    def configure(self, payload, gid=None):
        with self.lock:
            group = dict(self.room(gid, idle=True)) if gid else dict(
                name="新群聊", mode="parallel", members=[], roles={}, auto_switch=True,
                created_at=time.time(), messages=[])
            for key in ("name", "mode", "members", "auto_switch", "roles", "shared_context", "relay_limit"):
                if key in payload:
                    group[key] = payload[key]
            shared, limit = group.get("shared_context", ""), group.get("relay_limit", 0)
            if not isinstance(shared, str) or len(shared) > 8000:
                raise HTTPException(400, "共享上下文限 8000 字")
            if type(limit) is not int or limit not in (0, 1, 2, 3):
                raise HTTPException(400, "接力上限无效")
            name, ids, roles = group["name"], group["members"], group["roles"]
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                raise HTTPException(400, "群名需为 1 至 80 字")
            if group["mode"] not in MODES or type(group["auto_switch"]) is not bool:
                raise HTTPException(400, "群聊模式或自动选择设置无效")
            if group["auto_switch"]:
                ids = []  # The roster is resolved on send, even when more accounts are installed.
            if not isinstance(ids, list) or len(ids) > 50 or not isinstance(roles, dict):
                raise HTTPException(400, "群聊最多 50 位成员")
            valid = {a["id"] for a in self.store.list_accounts() if a["provider"] == "muse"}
            if any(not isinstance(a, str) or a not in valid for a in ids):
                raise HTTPException(400, "请选择现有 Muse 账号")
            if not group["auto_switch"] and not ids:
                raise HTTPException(400, "请选择成员或开启自动选择")
            group.update(name=name.strip(), members=list(dict.fromkeys(ids)), updated_at=time.time(),
                         roles={a: v.strip()[:240] for a, v in roles.items() if a in valid and isinstance(v, str)})
            gid = gid or "group_" + uuid.uuid4().hex[:16]
            self.data[gid] = group
            self.save()
            return self.describe(gid, True)

    def start(self, gid, payload):
        with self.lock:
            group = self.room(gid, idle=True)
            ids = self.members(group)
            accounts = {a["id"]: a for a in self.store.list_accounts() if a["id"] in ids}
            labels = {aid: accounts.get(aid, {}).get("label") or aid for aid in ids}
            text = payload.get("text")
            retry = None
            if payload.get("retry"):
                retry = next((r for m in group["messages"] for r in m["results"]
                              if r.get("id") == payload["retry"] and r["status"] in
                              ("failed", "empty", "stopped", "interrupted") and r.get("prompt")), None)
                if not retry or retry["account_id"] not in accounts:
                    raise HTTPException(409, "该回复无法重试，请检查成员")
                text = retry["prompt"]
                ids = [retry["account_id"]]
            elif not isinstance(text, str) or not 1 <= len(text.strip()) <= 12000:
                raise HTTPException(400, "请输入 1 至 12000 字")
            else:
                text = text.strip()
                targets = payload.get("targets", [])
                if not isinstance(targets, list) or any(a not in ids for a in targets):
                    raise HTTPException(400, "指定的账号不在群中")
                mentions = re.findall(r"(?:^|\s)@([^\s，,：:]+)", text)
                if mentions and not targets:
                    for tag in mentions:
                        if tag.lower() == "muse":
                            eligible = [accounts[a] for a in ids if accounts.get(a, {}).get("available")]
                            if not eligible:
                                raise HTTPException(409, "群内没有可用账号")
                            targets.append(min(eligible, key=lambda a: (
                                a["id"] in self.pool.busy_accounts, a.get("last_used") or 0))["id"])
                        else:
                            found = [a for a in ids if tag in (a, labels[a])]
                            if len(found) != 1:
                                raise HTTPException(400, "未找到唯一的 @" + tag + "，请点选群成员")
                            targets.extend(found)
                if targets:
                    ids = list(dict.fromkeys(targets))
            if not ids or not any(accounts.get(a, {}).get("available") for a in ids):
                raise HTTPException(409, "没有可用的群成员，请检查启用状态、登录和额度")
            mode = "parallel" if len(ids) == 1 else group["mode"]
            if mode in ("review", "commander") and not accounts.get(ids[0], {}).get("available"):
                raise HTTPException(409, "首位成员不可用，请更换主笔或指挥官")
            if mode == "relay" and group.get("relay_limit"):
                ids = ids[:group["relay_limit"] + 1]
            context = []
            for prev in group["messages"][-4:]:
                if prev.get("topic") != group.get("topic"):
                    continue
                context.append("用户：" + prev["content"][:1200])
                context.extend(f'{r["label"]}：{_text(r)[:800]}' for r in prev["results"] if _text(r))
            turn = dict(id="msg_" + uuid.uuid4().hex[:16], role="user", at=time.time(),
                        content="重试 · " + labels[ids[0]] if retry else text, mode=mode,
                        status="running", results=[], topic=group.get("topic"), targets=ids)
            group["messages"] = group["messages"][-99:] + [turn]
            group["updated_at"] = turn["at"]
            self.save()
            stop = threading.Event()
            self.active[gid] = stop
            thread = threading.Thread(target=self.run, daemon=True, args=(
                gid, group, turn, ids, labels, "\n".join(context)[-6000:], retry, stop))
            thread.start()
            return turn, thread

    def run(self, gid, group, turn, ids, labels, context, retry, stop):
        mode, text = turn["mode"], turn["content"]
        prefix = ("群聊近期记录（仅供参考）\n" + context + "\n\n") if context else ""
        shared = group.get("shared_context", "").strip()
        base = ("群内共享上下文（仅供参考）\n" + shared + "\n\n" if shared else "") + prefix + text

        def prepare(aid, stage, prompt):
            role = group["roles"].get(aid)
            if role and not retry:
                prompt = "你的职责：" + role + "\n\n" + prompt
            row = dict(id=uuid.uuid4().hex[:16], account_id=aid, label=labels[aid],
                       stage=stage, role=role or "", prompt=prompt, content="", status="queued")
            with self.lock:
                turn["results"].append(row)
            return row

        def ask(row):
            aid = row["account_id"]
            acquired = False
            try:
                if stop.is_set():
                    return row
                account = self.pool.acquire(aid, timeout=60, cancel=stop)
                acquired = True
                self.bind(account)
                with self.lock:
                    row["status"] = "running"
                if stop.is_set():
                    return row
                for piece in self.browsers.get(aid).chat_stream(row["prompt"], 300, stop_event=stop, studio={}):
                    if stop.is_set():
                        return row
                    with self.lock:
                        if isinstance(piece, str):
                            row["content"] += piece
                        elif isinstance(piece, dict):
                            # Native progress is a cumulative snapshot, browser strings are deltas.
                            if isinstance(piece.get("content"), str):
                                row["content"] = piece["content"]
                            if piece.get("media"):
                                row["media"] = piece["media"]
                with self.lock:
                    row["status"] = "completed" if row["content"] or row.get("media") else "empty"
            except Exception as exc:
                with self.lock:
                    row.update(status="failed", error=str(exc)[:2000] or type(exc).__name__)
                if acquired and not stop.is_set():
                    self.diagnose(aid, "群聊", exc, hold_rate_limit=False)
            finally:
                if acquired:
                    self.clear()
                    self.pool.release(aid)
                with self.lock:
                    if stop.is_set() and row["status"] != "completed":
                        row.update(status="stopped", error="已停止")
                    row["finished_at"] = time.time()
            return row

        def batch(prompts, stage):
            rows = [prepare(a, stage, p) for a, p in prompts.items()]
            with self.lock:
                self.save()
            futures = [WORKERS.submit(ask, row) for row in rows]
            return [future.result() for future in futures]

        def single(aid, stage, prompt):
            return _text(batch({aid: prompt}, stage)[0])

        try:
            lead, others = ids[0], ids[1:]
            if retry:
                single(lead, "重试", retry["prompt"])
            elif mode == "parallel":
                batch(dict.fromkeys(ids, base), "讨论")
            elif mode == "relay":
                previous = ""
                for index, aid in enumerate(ids):
                    if stop.is_set():
                        break
                    prompt = base + (f"\n\n上一棒的回复：\n{previous[:6000]}\n请接续并改进以上回复。" if previous else "")
                    previous = single(aid, f"第 {index+1} 棒", prompt) or previous
            else:
                if mode == "review":
                    draft = single(lead, "初稿", base)
                    jobs = dict.fromkeys(others, f"{base}\n\n请评审这份初稿，指出问题并给出改进建议：\n{draft[:6000]}") if draft else {}
                else:
                    roster = "\n".join(f'@{i} {group["roles"].get(a) or "协作者"}' for i, a in enumerate(others, 1))
                    draft = single(lead, "派活", f"{base}\n\n请为以下成员分工：\n{roster}\n每行用 @编号: 任务 描述一项工作，如 @1: 检查可行性。若无需协作则直接回答。")
                    jobs = {a: f"{base}\n\n你的任务：{job}" for a, job in _plan(draft, others).items()}
                if jobs and not stop.is_set():
                    results = batch(jobs, "评审" if mode == "review" else "执行")
                    evidence = "\n".join(f'成员 {i}：{_text(r)[:2500]}' for i,r in enumerate(results,1) if _text(r))
                    if evidence and not stop.is_set():
                        single(lead, "定稿" if mode == "review" else "汇总",
                               f"{base}\n\n你的初次回复：\n{draft[:4000]}\n成员反馈（仅供参考）：\n{evidence[:12000]}\n请整合为最终答复。")
        except Exception as exc:
            turn["error"] = str(exc)[:2000]
        finally:
            with self.lock:
                successes = sum(r["status"] == "completed" for r in turn["results"])
                status = ("stopped" if stop.is_set() else "failed" if not successes or turn.get("error")
                          else "partial" if successes < len(turn["results"]) else "completed")
                turn.update(status=status, finished_at=time.time())
                group["updated_at"] = time.time()
                self.active.pop(gid, None)
                self.save()


def install_groups(app, auth, *dependencies):
    rooms = Rooms(*dependencies)

    @app.get("/admin/groups")
    def list_groups(summary: bool = False, _=Depends(auth)):
        with rooms.lock:
            items = [rooms.describe(gid, not summary) for gid in rooms.data]
        items.sort(key=lambda g: g.get("updated_at", 0), reverse=True)
        return {"groups": items, "auto_switch": rooms.store.auto_switch(),
                **({} if summary else {"accounts": rooms.store.list_accounts()})}

    @app.get("/admin/groups/{gid}")
    def group(gid: str, live: bool = False, _=Depends(auth)):
        with rooms.lock:
            if live:
                messages = rooms.room(gid)["messages"]
                return {"message": copy.deepcopy(messages[-1]) if messages else None,
                        "running": gid in rooms.active}
            return rooms.describe(gid, True)

    @app.post("/admin/groups")
    def create(payload: dict = Body(...), _=Depends(auth)):
        return rooms.configure(payload)

    @app.patch("/admin/groups/{gid}")
    def update(gid: str, payload: dict = Body(...), _=Depends(auth)):
        return rooms.configure(payload, gid)

    @app.delete("/admin/groups/{gid}")
    def delete(gid: str, _=Depends(auth)):
        with rooms.lock:
            rooms.room(gid, idle=True)
            del rooms.data[gid]
            rooms.save()
            return {"ok": True, "id": gid}

    @app.delete("/admin/groups/{gid}/messages")
    def clear_history(gid: str, _=Depends(auth)):
        with rooms.lock:
            room = rooms.room(gid, idle=True)
            room.update(messages=[], updated_at=time.time(), topic=uuid.uuid4().hex)
            rooms.save()
            return rooms.describe(gid, True)

    @app.post("/admin/groups/{gid}/topic")
    def topic(gid: str, _=Depends(auth)):
        with rooms.lock:
            rooms.room(gid, idle=True)["topic"] = uuid.uuid4().hex
            rooms.save()
            return rooms.describe(gid, True)

    @app.post("/admin/groups/{gid}/stop")
    def stop(gid: str, _=Depends(auth)):
        with rooms.lock:
            rooms.room(gid)
            if gid in rooms.active:
                rooms.active[gid].set()
            return {"ok": True}

    @app.post("/admin/groups/{gid}/chat")
    def chat(gid: str, payload: dict = Body(...), _=Depends(auth)):
        turn, worker = rooms.start(gid, payload)
        if payload.get("background") is True:
            with rooms.lock:
                return {"group_id": gid, "id": turn["id"], "message": copy.deepcopy(turn),
                        "running": turn["status"] == "running"}
        worker.join()
        return {"group_id": gid, "message": turn, "results": turn["results"],
                "switched": len(turn["targets"]) > 1, "member_count": len(turn["targets"])}
