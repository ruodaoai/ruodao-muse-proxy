"""Regression: Muse 周视频额度上限文案要暂停该号，并自动切到有额度的账号。"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "muse2api"))

WEEKLY_LIMIT_TEXTS = [
    "你已达到每周视频生成数量上限。立即升级即可创建更多视频。",
    "本周视频生成数量已达上限",
    "You have reached your weekly video generation limit. Upgrade to create more videos.",
]
NOT_QUOTA_TEXTS = [
    "周限额重置时间:12月31日",
    "Weekly limit resets on Jan 6",
    "已按照你的要求生成了视频，共 8 秒。",
]


def check():
    from engine import MuseEngine
    from unittest.mock import Mock
    direct = Mock()
    direct.page.js.return_value = "设置\n通用\n使用情况"
    MuseEngine._quota_click(direct, 'menu', 'missing', timeout=0, allow_dialog=True)
    direct._click_point.assert_not_called()
    direct.page.js.side_effect = ['', '{"x":30,"y":42}']
    MuseEngine._quota_click(direct, 'menu', 'missing', timeout=0, allow_dialog=True)
    direct._click_point.assert_called_once_with(30,42)
    for text in WEEKLY_LIMIT_TEXTS:
        assert MuseEngine._media_quota_exhausted(text), text
    for text in NOT_QUOTA_TEXTS:
        assert not MuseEngine._media_quota_exhausted(text), text

    parsed = MuseEngine._parse_quota("使用情况\n免费版\n周限额重置时间:1月6日\n已使用 100%")
    assert parsed["found"] and parsed["weekly_used_pct"] == 100
    assert parsed.get("weekly_reset") == "1月6日", parsed

    panel = "使用情况\n免费版\n周限额重置时间:1月6日\n已使用 14%\n额外的使用额度\n已使用 0%(剩余 10 亿个词元)"
    q = MuseEngine._parse_quota(panel)
    assert (q["plan"], q["weekly_used_pct"], q["weekly_reset"], q["extra_used_pct"], q["extra_left"]) == ("免费版",14,"1月6日",0,"剩余 10 亿个词元")
    assert not MuseEngine._parse_quota("额外的使用额度\n已使用 99%")["found"]
    en = MuseEngine._parse_quota("Usage\nFree plan\nWeekly limit resets on Jan 6\n0% used\nExtra tokens\n13% used (2B tokens left)\nNever expires")
    assert (en["weekly_used_pct"], en["weekly_reset"], en["extra_used_pct"], en["extra_expires"]) == (0,"Jan 6",13,"never")
    tr = MuseEngine._parse_quota("使用情況\n每週限額將於1月6日重設\n已使用 45.5％\n額外用量\n已使用 15%")
    assert (tr["weekly_used_pct"],tr["weekly_reset"],tr["extra_used_pct"]) == (45.5,"1月6日",15)
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home + "/profiles",
                          MUSE2API_KEY="offline-test")
        import app as m
        a = m.store.add_account({"hatch_sess": "test-a"}, "a")["id"]
        b = m.store.add_account({"hatch_sess": "test-b"}, "b")["id"]
        m.store.update_account(a, quota={"raw":panel})
        import time
        end=int(time.time())-60
        task=m.store.create_task("video","test")
        m.store.update_task(task["id"],status="completed",account=a)
        m.store.update_account(a,video_timestamps=[end-260,end])
        test_store=m.Store(m.CFG)
        test_store.tasks[task["id"]].update(created_at=end-260,updated_at=end)
        test_store.get_account(a)["video_timestamps"]=[end-260,end]
        test_store.seed_video_history_from_tasks()
        test_store.seed_video_history_from_tasks()
        row=test_store.list_accounts()[0]
        assert row["quota"]["weekly_reset"]=="1月6日" and row["quota"]["weekly_used_pct"]==14
        assert row["video_24h_count"]==row["video_7d_count"]==1, row
        tz = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 31, 8, 0, tzinfo=tz)
        m.store.report(a, "视频", "账号视频/媒体额度已耗尽: 你已达到每周视频生成数量上限。",
                       hold=True,
                       quota={"found": True, "weekly_used_pct": 100, "weekly_reset": "1月6日"},
                       observed_at=int(now.timestamp()))
        acc_a = m.store.get_account(a)
        assert not m.store.available(acc_a)
        assert m.store.pick_account(record_use=False)["id"] == b
        assert acc_a["hold_until"] >= int(datetime(2027, 1, 7, 0, 0, tzinfo=tz).timestamp())
        # 最后一个可用号也被判额度满 -> 不进上游，直接标记暂停
        m._diagnose(b, "视频", m.MuseQuotaExhaustedError("账号视频/媒体额度已耗尽: 你已达到每周视频生成数量上限。"))
        assert m.store.pick_account(record_use=False) is None
        print("PASS weekly video limit detection, hold until reset, auto fail-over")


if __name__ == "__main__":
    check()
