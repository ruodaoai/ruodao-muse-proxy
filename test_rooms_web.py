"""Real plugin page + ASGI service with a stub host and deterministic Muse replies."""
import re
import socket
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
import uvicorn
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import sync_playwright, expect
from test_pool_groups import offline, seed, ROOT


def check():
    shots=ROOT.parents[1]/".e2e-artifacts"/"muse-rooms"
    shots.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory() as home, socket.socket() as sock:
        m=offline(home)
        a,b,c=seed(m)
        m.store.report(a,'quota','ok',quota={'weekly_used_pct':2,'weekly_reset':'Jan 5','plan':'Free plan','extra_used_pct':15,'extra_left':'85 词元','checked_at':time.time()})
        m.store.report(b,'quota','ok',quota={'weekly_used_pct':88,'weekly_reset':'12月31日','checked_at':time.time()})
        from account_browser import AccountBrowser
        def stream(browser, prompt, timeout, stop_event, **kwargs):
            yield {"content":"正在整理"}
            stop_event.wait(.8 if "停止" not in prompt else 12)
            yield {"content":{a:"建议先确认选题与受众，再列出两种方向，让读者一眼看出区别。",
                              b:"可以先问读者最想解决什么问题，并在开头给出一个具体例子。",
                              c:"我会补充相关资料，标注每一条数据的来源和时间。"}[browser.aid]}
        m.app.mount("/workbench",StaticFiles(directory=str(ROOT/"web")))
        sock.bind(("127.0.0.1",0))
        base="http://127.0.0.1:"+str(sock.getsockname()[1])
        server=uvicorn.Server(uvicorn.Config(m.app,log_level="error"))
        worker=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        worker.start()
        try:
            with (patch.object(AccountBrowser,"chat_stream",stream),
                  patch.object(m.ADMIN_BROWSERS,"list_threads",return_value=[]),
                  patch.object(m,"engine") as engine, sync_playwright() as pw):
                engine.quota.return_value={"weekly_used_pct":23,"weekly_reset":"1月6日","found":True}
                chrome=Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
                browser=pw.chromium.launch(executable_path=str(chrome) if chrome.exists() else None,headless=True)
                page=browser.new_page(viewport={"width":1240,"height":820})
                page.set_default_timeout(7000)
                errors=[]
                page.on("pageerror",lambda e: errors.append(str(e)))
                page.add_init_script("""window.ruodao={
                    ready:Promise.resolve(),command:{run:async()=>({stdout:JSON.stringify({server:{
                    port:location.port,baseUrl:location.origin,apiKey:'offline-test',managed:true,running:true}})})},
                    on:()=>()=>{},storage:{get:async k=>JSON.parse(localStorage.getItem(k)||'{}'),set:async(k,v)=>localStorage.setItem(k,JSON.stringify(v))},clipboard:{writeText:async()=>{}},
                    isolatedWeb:{supported:()=>true,open:async()=>{},show:async()=>{},hide:async()=>{},close:async()=>{},
                      setBounds:async()=>{},cookies:{get:async()=>[],set:async()=>{}}}
                };""")
                def shot(name):
                    page.screenshot(path=str(shots/(name+".png")))
                    assert not errors,errors
                    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth+1")
                try:
                    page.goto(base+"/workbench/studio.html")
                    loc=page.locator
                    expect(loc("#poolState")).to_contain_text("2/3")
                    expect(loc("#usedBadge")).to_have_text("已用 2% · 1月5日重置")
                    expect(loc(".person").nth(2)).to_contain_text("用量未查")
                    for width in (1240,940,390):
                        page.set_viewport_size({"width":width,"height":830})
                        shot("desk-"+str(width))
                        assert page.evaluate("""[...document.querySelectorAll('main header,#usageBadges,.desk-top,#accounts')].every(e=>e.scrollWidth<=e.clientWidth+1)"""),width
                    page.set_viewport_size({"width":1240,"height":830})
                    page.click("#usedBadge")
                    expect(loc("#usageCards")).to_contain_text("85 词元")
                    page.click("#quotaDlg [data-dismiss]")
                    page.click("#overview")
                    shot("usage")
                    page.click("#quotaDlg [data-dismiss]")
                    page.click("#refreshAll")
                    expect(loc("#usageNote")).to_contain_text("已更新 2/2")
                    assert engine.quota.call_count==2
                    page.click("#quotaDlg [data-dismiss]")
                    expect(loc("#usedBadge")).to_contain_text("23%")
                    engine.quota.side_effect=m.MuseGenerationError("未读取到官网周用量")
                    page.wait_for_timeout(1050)
                    page.click("#usedBadge")
                    page.click("#probeUsage")
                    expect(loc("#usageNote")).to_contain_text("未读取到官网周用量")
                    expect(loc("#usageCards")).to_contain_text("最近查额失败")
                    page.click("#quotaDlg [data-dismiss]")
                    expect(loc("#usedBadge")).to_contain_text("上次已用 23%")
                    engine.quota.side_effect=None
                    page.click("#filter")
                    page.click("[data-filter=off]")
                    expect(loc(".person")).to_have_count(1)
                    page.click("#filter")
                    page.click("#resetFilter")
                    loc(".person").nth(1).hover()
                    page.click("[data-pin-account='"+b+"']")
                    expect(loc(".person").first).to_contain_text("编辑")
                    page.click("#list")
                    expect(loc("aside")).to_be_hidden()
                    page.click("#list")
                    page.click("#themes [data-theme=dark]")
                    page.keyboard.press("Control+k")
                    page.fill("#findAction","反代调度")
                    page.press("#findAction","Enter")
                    expect(loc("#poolDlg")).to_be_visible()
                    shot("dark")
                    page.click("#closePool")
                    page.click("#themes [data-theme=light]")
                    page.click("#routing")
                    page.click("#poolFixed")
                    page.click("[data-pin='"+b+"']")
                    page.click("#savePool")
                    expect(loc("#poolState")).to_contain_text("固定")
                    page.click("#routing")
                    page.click("#enableAll")
                    expect(loc("#poolState")).to_contain_text("3/3")
                    page.click("#routing")
                    shot("pool")
                    page.click("#closePool")
                    page.click("#modes [data-tab=chat]")
                    expect(loc("#threadBar")).to_be_visible()
                    page.fill("#text","会话草稿")
                    page.click("#modes [data-tab=browser]")
                    page.click("#modes [data-tab=chat]")
                    expect(loc("#text")).to_have_value("会话草稿")
                    shot("chat")
                    page.click("nav [data-tab=group]")
                    page.click("#newGroup")
                    page.fill("#roomName","选题讨论组")
                    page.uncheck("#groupAuto")
                    page.fill("#roomRoster [type=text] >> nth=0","主笔")
                    page.click("#roomModes [data-mode=review]")
                    shot("editor")
                    page.click("#saveRoom")
                    expect(loc("#title")).to_have_text("选题讨论组")
                    page.click("#modeBar [data-mode=relay]")
                    page.click("[data-hops='1']")
                    expect(loc("[data-hops='1']")).to_have_attribute("aria-pressed","true")
                    page.click("#modeBar [data-mode=parallel]")
                    expect(loc("#modeBar [data-mode=parallel]")).to_have_attribute("aria-pressed","true")
                    page.fill("#text","下期专栏的开场，大家有什么建议？")
                    page.press("#text","Enter")
                    expect(loc(".room-reply[data-state=completed]")).to_have_count(3)
                    expect(loc(".room-reply")).to_have_count(3)
                    expect(loc(".room-ask")).to_have_count(1)
                    for width in (1240,940,390):
                        page.set_viewport_size({"width":width,"height":830})
                        page.wait_for_timeout(120)
                        shot("room-"+str(width))
                        assert page.evaluate("""[...document.querySelectorAll('#composer,#groupBar,#actions,main header,#view,.room-tools')].every(e=>e.scrollWidth<=e.clientWidth+1)"""),width
                    page.click("#saveConclusion")
                    expect(loc("#contextText")).to_have_value(re.compile(".*建议.*",re.S))
                    page.click("#contextForm .accent")
                    expect(loc("#sharedContext")).to_contain_text("已启用")
                    page.click("#editGroup")
                    shot("editor-390")
                    page.click("#closeRoom")
                    page.click("[data-target='"+a+"']")
                    page.click("[data-target='']")
                    page.fill("#text","@策")
                    page.press("#text","Enter")
                    expect(loc("#text")).to_have_value("")
                    expect(loc("[data-target='"+a+"']")).to_have_attribute("aria-pressed","true")
                    page.fill("#text","请总结")
                    page.click("nav [data-tab=pulse]")
                    page.click("nav [data-tab=group]")
                    expect(loc("#text")).to_have_value("请总结")
                    expect(loc("[data-target='"+a+"']")).to_have_attribute("aria-pressed","true")
                    page.evaluate("window.firstTurn=document.querySelector('.room-turn')")
                    page.click("#send")
                    expect(loc(".room-reply[data-state=completed]")).to_have_count(4)
                    assert page.evaluate("window.firstTurn===document.querySelector('.room-turn')")
                    expect(loc(".room-reply")).to_have_count(4)
                    page.fill("#text","保留草稿")
                    page.click("nav [data-tab=pulse]")
                    page.click("nav [data-tab=group]")
                    expect(loc("#text")).to_have_value("保留草稿")
                    page.fill("#text","停止")
                    page.click("#send")
                    expect(loc(".room-reply[data-state=running]")).to_have_count(3)
                    page.click("#stopGroup")
                    expect(loc(".room-reply[data-state=stopped]")).to_have_count(3)
                    page.click("#newTopic")
                    expect(loc("#view")).to_contain_text("从这里开始")
                    page.reload()
                    page.click("nav [data-tab=group]")
                    expect(loc("#title")).to_have_text("选题讨论组")
                    expect(loc(".room-turn")).to_have_count(3)
                    page.click("#clearRoom")
                    page.click("#eraseNow")
                    expect(loc(".room-turn")).to_have_count(0)
                    expect(loc("#sharedContext")).to_contain_text("已启用")
                    page.set_viewport_size({"width":1240,"height":830})
                    page.click("nav [data-tab=browser]")
                    expect(loc(".person").first).to_contain_text("编辑")
                    assert not errors,errors
                    print("PASS plugin web/ASGI routing, group CRUD, streaming, mention, drafts, stop, topic, reload, 1240/940/390")
                except Exception:
                    print([(a['label'],a.get('note'),a['available'],a.get('hold_until'),a.get('diagnostics',[])[-2:]) for a in m.store.list_accounts()])
                    print(errors,page.locator("body").inner_text()[:700])
                    page.screenshot(path=str(shots/"failure.png"))
                    raise
                finally:
                    browser.close()
        finally:
            server.should_exit=True
            worker.join(6)


if __name__=="__main__":
    check()
