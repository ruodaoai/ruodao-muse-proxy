"""Regression: Muse 上传控件晚挂载/在 composer 外时也能定位，失败信息带诊断。"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "muse2api"))


class FakePage:
    def __init__(self, results, fail_upload=False):
        self.results = list(results)
        self.fail_upload = fail_upload
        self.calls = []
        self.js_exprs = []

    def send(self, method, params=None, timeout=None):
        self.calls.append((method, params))
        if method == "Runtime.evaluate":
            if params["expression"] == _engine()._FILE_INPUT_JS:
                oid = self.results.pop(0) if self.results else None
                return {"result": {"result": ({"objectId": oid} if oid else {})}}
            return {"result": {"result": {}}}
        if method == "DOM.setFileInputFiles" and self.fail_upload:
            raise RuntimeError("boom")
        return {"result": {}}

    def js(self, expr, **kwargs):
        self.js_exprs.append(expr)
        if expr == _engine()._UPLOAD_DIAGNOSTIC_JS:
            return json.dumps({"textarea": True, "files": [], "buttons": ["上传"]})
        return None


def _engine():
    from engine import MuseEngine
    return MuseEngine


def check_wait_and_fallback():
    from engine import MuseGenerationError, MuseEngine

    # 前两次还没挂载（None），第三次才出现 objectId：要轮询等待并成功交付文件。
    class Dummy(MuseEngine):
        def __init__(self, page, wait):
            self.page = page
            self._UPLOAD_CONTROL_WAIT_SECONDS = wait

    page = FakePage([None, None, "obj-1"])
    obj = Dummy(page, 0.6)
    started = time.monotonic()
    obj._set_input_files(["/tmp/a.png"])
    elapsed = time.monotonic() - started
    assert elapsed >= 0.4, elapsed
    upload = [c for c in page.calls if c[0] == "DOM.setFileInputFiles"]
    assert upload and upload[0][1] == {"files": ["/tmp/a.png"], "objectId": "obj-1"}, upload

    # 始终找不到：抛错带诊断，不能只给一句干巴巴的报错。
    page = FakePage([])
    obj = Dummy(page, 0.05)
    try:
        obj._set_input_files(["/tmp/a.png"])
        raise AssertionError("expected MuseGenerationError")
    except MuseGenerationError as exc:
        msg = str(exc)
        assert "找不到上传控件" in msg and "诊断" in msg, msg
        assert '"textarea":true' in msg.replace(" ", ""), msg

    # 控件在但接收文件失败：给出可读原因，不吞原始异常类型。
    page = FakePage(["obj-2"], fail_upload=True)
    obj = Dummy(page, 0.05)
    try:
        obj._set_input_files(["/tmp/a.png"])
        raise AssertionError("expected MuseGenerationError")
    except MuseGenerationError as exc:
        msg = str(exc)
        assert "上传控件无法接收文件" in msg and "RuntimeError" in msg, msg


def check_js_pick_logic():
    from engine import MuseEngine

    js = r"""
class El {
  constructor(tag, attrs) {
    this.tagName = tag.toUpperCase();
    this.attrs = attrs || {};
    this.parentElement = null;
    this.children = [];
    this.textContent = this.attrs.text || '';
  }
  add(child) { child.parentElement = this; this.children.push(child); return child; }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null; }
  get class() { return this.attrs.class || ''; }
  contains(node) {
    let cur = node;
    while (cur) { if (cur === this) return true; cur = cur.parentElement; }
    return false;
  }
  closest(sel) {
    if (sel !== 'form') return null;
    let cur = this;
    while (cur) { if (cur.tagName === 'FORM') return cur; cur = cur.parentElement; }
    return null;
  }
}
function install(doc) {
  globalThis.document = doc;
  globalThis.location = { pathname: '/thread/new' };
}
const PICK = __PICK__;
const DIAG = __DIAG__;

// A: composer 内已有 input 时优先用它，即使全局有 accept 更匹配的 input。
{
  const ta = new El('textarea');
  const form = new El('form');
  const inner = new El('input', { type: 'file' });
  const outside = new El('input', { type: 'file', accept: 'image/*,video/*' });
  form.add(ta); form.add(inner);
  const doc = {
    body: new El('body'),
    querySelector(sel) {
      if (sel === 'textarea') return ta;
      if (sel === '[data-testid="hatch-composer-placeholder-overlay"]') return null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'input[type="file"]') return [outside, inner];
      return [];
    },
  };
  install(doc);
  const hit = eval(PICK);
  if (hit !== inner) throw new Error('A: expected composer inner input');
}

// B: input 不在 composer roots 内（挂在 body 其他分支）时全局兜底，优先媒体 accept。
{
  const ta = new El('textarea');
  const wrap = new El('div');
  wrap.add(ta);
  const body = new El('body');
  body.add(wrap);
  const side = new El('div');
  body.add(side);
  const plain = new El('input', { type: 'file' });
  const media = new El('input', { type: 'file', accept: 'image/*,video/*' });
  const far = new El('div');
  far.add(plain);
  side.add(far); side.add(media);
  const doc = {
    body,
    querySelector(sel) {
      if (sel === 'textarea') return ta;
      if (sel === '[data-testid="hatch-composer-placeholder-overlay"]') return null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'input[type="file"]') return [plain, media];
      return [];
    },
  };
  install(doc);
  const hit = eval(PICK);
  if (hit !== media) throw new Error('B: expected global media input fallback');
}

// C1: 不在 composer roots 内时，媒体 accept 的 input 优先于普通 input。
{
  const ta = new El('textarea');
  const wrap = new El('div');
  wrap.add(ta);
  const body = new El('body');
  body.add(wrap);
  const near = new El('div');
  const nearInput = new El('input', { type: 'file' });
  near.add(nearInput);
  const farWrap = new El('div');
  const farInner = new El('div');
  const farInput = new El('input', { type: 'file' });
  farInner.add(farInput); farWrap.add(farInner);
  const media = new El('input', { type: 'file', accept: 'image/*' });
  body.add(near); body.add(farWrap); body.add(media);
  const doc = {
    body,
    querySelector(sel) {
      if (sel === 'textarea') return ta;
      if (sel === '[data-testid="hatch-composer-placeholder-overlay"]') return null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'input[type="file"]') return [nearInput, farInput, media];
      return [];
    },
  };
  install(doc);
  const hit = eval(PICK);
  if (hit !== media) throw new Error('C1: expected media accept input to win');
}

// C2: 没有媒体 accept 时，选离 textarea DOM 距离最近的 input。
{
  const ta = new El('textarea');
  const wrap = new El('div');
  wrap.add(ta);
  const body = new El('body');
  body.add(wrap);
  const near = new El('div');
  const nearInput = new El('input', { type: 'file' });
  near.add(nearInput);
  const farWrap = new El('div');
  const farInner = new El('div');
  const farInput = new El('input', { type: 'file' });
  farInner.add(farInput); farWrap.add(farInner);
  body.add(near); body.add(farWrap);
  const doc = {
    body,
    querySelector(sel) {
      if (sel === 'textarea') return ta;
      if (sel === '[data-testid="hatch-composer-placeholder-overlay"]') return null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'input[type="file"]') return [farInput, nearInput];
      return [];
    },
  };
  install(doc);
  const hit = eval(PICK);
  if (hit !== nearInput) throw new Error('C2: expected nearest input to win');
}

// D: 页面还没有 textarea / overlay / input 时返回 null，不崩。
{
  const body = new El('body');
  const doc = {
    body,
    querySelector(sel) { return null; },
    querySelectorAll(sel) { return []; },
  };
  install(doc);
  if (eval(PICK) !== null) throw new Error('D: expected null');
}

// E: 诊断 JSON 可解析，含 textarea / files 字段。
{
  const ta = new El('textarea');
  const body = new El('body');
  body.add(ta);
  const doc = {
    body,
    readyState: 'complete',
    querySelector(sel) {
      if (sel === 'textarea') return ta;
      if (sel === '[data-testid="hatch-composer-placeholder-overlay"]') return null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'input[type="file"]') return [new El('input', { type: 'file', accept: 'image/*' })];
      if (sel === 'button,[role=button],label') return [];
      return [];
    },
  };
  install(doc);
  const data = JSON.parse(eval(DIAG));
  if (!data.textarea || data.files.length !== 1 || data.files[0].accept !== 'image/*') {
    throw new Error('E: bad diagnostics ' + JSON.stringify(data));
  }
}
console.log('JS_PICK_OK');
"""
    js = js.replace("__PICK__", json.dumps(MuseEngine._FILE_INPUT_JS))
    js = js.replace("__DIAG__", json.dumps(MuseEngine._UPLOAD_DIAGNOSTIC_JS))
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as f:
        f.write(js)
        path = f.name
    try:
        out = subprocess.run(["node", path], capture_output=True, text=True, timeout=20)
        assert out.returncode == 0, out.stderr or out.stdout
        assert "JS_PICK_OK" in out.stdout, out.stdout
    finally:
        os.unlink(path)


if __name__ == "__main__":
    check_wait_and_fallback()
    check_js_pick_logic()
    print("PASS upload control wait, global fallback and diagnostics")
