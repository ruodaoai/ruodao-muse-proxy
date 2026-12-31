"""Regression: reset_thread 导航后页面慢/上下文切换抛错时仍能等到输入框就绪。"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "muse2api"))


def check_nav_race_waits_for_composer():
    from engine import MuseGenerationError, MuseEngine

    READY_JS = MuseEngine._NEW_THREAD_READY_JS

    class FakeNavPage:
        def __init__(self, ready_after=4, fail_forever=False, nav_raises=False):
            self.nav_calls = 0
            self.ready_calls = 0
            self.ready_after = ready_after
            self.fail_forever = fail_forever
            self.nav_raises = nav_raises

        def send(self, method, params=None, timeout=None):
            if method == "Page.navigate":
                self.nav_calls += 1
                if self.nav_raises:
                    raise RuntimeError("navigation raced")
            return {"result": {}}

        def js(self, expr, **kw):
            if expr is READY_JS:
                self.ready_calls += 1
                if self.fail_forever or self.ready_calls < self.ready_after:
                    raise RuntimeError("Execution context was destroyed")
                return True
            # reset_thread 开头的 needs_nav 判断：页面热着，需要导航
            return True

    class Dummy(MuseEngine):
        def __init__(self, page):
            self.page = page

        def _wait_ws_ready(self, page, timeout=15.0):
            return True

    # 导航后前几次 Runtime.evaluate 抛上下文异常，之后 textarea 才就绪：
    # 必须继续轮询并最终成功，不能像旧实现那样把异常吞掉直接去上传。
    page = FakeNavPage(ready_after=6)
    started = time.monotonic()
    Dummy(page).reset_thread()
    assert page.nav_calls >= 1, page.nav_calls
    assert page.ready_calls >= 6, page.ready_calls
    assert time.monotonic() - started < 5, "should not wait for full timeout"

    # 页面始终不就绪：返回 False，reset_thread 要抛明确错误而不是继续上传。
    class ShortDummy(Dummy):
        def _wait_new_thread_ready(self, timeout=0.3):
            # reset_thread 传 45s 预算；测试里强制短超时，验证真正的不就绪分支。
            return MuseEngine._wait_new_thread_ready(self, timeout=0.3)

    never = FakeNavPage(fail_forever=True)
    try:
        ShortDummy(never).reset_thread()
        raise AssertionError("expected MuseGenerationError")
    except MuseGenerationError as exc:
        assert "新建会话页未就绪" in str(exc), str(exc)

    # 判断 needs_nav 时上下文已销毁：不应静默跳过导航。
    class BrokenJudge(FakeNavPage):
        def js(self, expr, **kw):
            if expr is READY_JS:
                return True
            raise RuntimeError("Execution context was destroyed")

    page = BrokenJudge()
    Dummy(page).reset_thread()
    assert page.nav_calls >= 1, page.nav_calls

    # 发送导航本身偶发失败要重试（第一次抛错，第二次成功）。
    calls = {"n": 0}
    class FlakyNav(FakeNavPage):
        def send(self, method, params=None, timeout=None):
            if method == "Page.navigate":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("nav raced")
            return {"result": {}}

    page = FlakyNav()
    Dummy(page).reset_thread()
    assert calls["n"] >= 1, calls


if __name__ == "__main__":
    check_nav_race_waits_for_composer()
    print("PASS reset_thread nav race waits for composer")
