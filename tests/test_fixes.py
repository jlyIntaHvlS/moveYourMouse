# -*- coding: utf-8 -*-
"""t_d3ec64f5 修复回归测试（本机无显示/无 pyautogui 环境可直接跑）。

策略：桩掉 pyautogui/pynput/pyperclip（GUI/输入依赖），用 importlib 加载
moveYourMouse 模块本体，对每个已修复缺陷做行为断言 + AST 结构断言。

运行：python3 tests/test_fixes.py -v
"""
import ast
import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest

BASE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(BASE)
SRC = os.path.join(SRC_DIR, "moveYourMouse.py")

_tmp_home = tempfile.mkdtemp(prefix="wym_home_")
os.environ["APPDATA"] = os.path.join(_tmp_home, "Roaming")  # 数据目录指进临时区

STUB_CALLS = []


def _install_stubs():
    # CI/无桌面环境下 tkinter 或 PIL 可能缺失：仅补占位桩，测试不触真 GUI
    try:
        import tkinter  # noqa: F401
    except Exception:
        tk_stub = types.ModuleType("tkinter")
        tk_stub.StringVar = tk_stub.Tk = tk_stub.Frame = object
        for sub in ("ttk", "messagebox"):
            m = types.ModuleType("tkinter." + sub)
            setattr(tk_stub, sub, m)
            sys.modules["tkinter." + sub] = m
        sys.modules["tkinter"] = tk_stub
    try:
        import PIL  # noqa: F401
    except Exception:
        pil = types.ModuleType("PIL")
        img = types.ModuleType("PIL.Image")
        img.open = lambda *a, **k: None
        img.thumbnail = lambda *a, **k: None
        class _Tk:
            def __init__(self, *a, **k):
                pass
        it = types.ModuleType("PIL.ImageTk")
        it.PhotoImage = _Tk
        idr = types.ModuleType("PIL.ImageDraw")
        idr.Draw = lambda *a, **k: None
        pil.Image = pil.ImageDraw = pil.ImageTk = None
        sys.modules.update({"PIL": pil, "PIL.Image": img,
                            "PIL.ImageTk": it, "PIL.ImageDraw": idr})

    pg = types.ModuleType("pyautogui")
    pg.FAILSAFE = True
    pg.PAUSE = 0.05
    pg.KEYBOARD_KEYS = ["enter", "ctrl", "a", "f5"]

    def _mk(name, ret=None):
        def f(*a, **k):
            STUB_CALLS.append((name,) + a)
            return ret
        return f

    pg.size = _mk("size", (1920, 1080))
    pg.position = _mk("position", (10, 10))
    pg.screenshot = _mk("screenshot")
    pg.click = _mk("click")
    pg.rightClick = _mk("rightClick")
    pg.doubleClick = _mk("doubleClick")
    pg.moveTo = _mk("moveTo")
    pg.press = _mk("press")
    pg.hotkey = _mk("hotkey")
    pg.typewrite = _mk("typewrite")
    pg.FAILSAFE = True
    pg.FailSafeException = type("FailSafeException", (exception := Exception,), {})
    sys.modules["pyautogui"] = pg

    pn = types.ModuleType("pynput")
    for sub, cls in (("keyboard", "Listener"), ("mouse", "Listener")):
        m = types.ModuleType("pynput." + sub)
        class _L:  # noqa: N801 - 桩
            def __init__(self, **kw):
                self.kw = kw

            def start(self):
                pass

            def stop(self):
                pass

            daemon = True

        m.Listener = _L

        class _Key:
            esc = "esc"
            f5 = "f5"
            f9 = "f9"
            f10 = "f10"

        m.Key = _Key
        setattr(pn, sub, m)
        sys.modules["pynput." + sub] = m
    sys.modules["pynput"] = pn

    pc = types.ModuleType("pyperclip")
    pc.copy = _mk("clipcopy")
    pc.paste = _mk("clippaste")
    sys.modules["pyperclip"] = pc


_install_stubs()
_spec = importlib.util.spec_from_file_location("wym", SRC)
wym = importlib.util.module_from_spec(_spec)
sys.modules["wym"] = wym
_spec.loader.exec_module(wym)


class TestD01ButtonRoundTrip(unittest.TestCase):
    """S1 D-01: 下拉显示名 → 内部键 → 显示名 必须闭环。"""

    def test_roundtrip(self):
        for k in ("left", "double", "right"):
            label = wym.BUTTON_LABELS[k]
            self.assertEqual(wym.LABEL2BUTTON[label], k)

    def test_unknown_falls_back_left(self):
        self.assertEqual(wym.LABEL2BUTTON.get("Gibberish", "left"), "left")


class TestD02UnicodeImageIO(unittest.TestCase):
    """S1 D-02: 非 ASCII 路径的模板读写封装（Linux 上先证行为，Windows 需回归）。"""

    def test_imread_imwrite_roundtrip(self):
        import cv2
        import numpy as np
        d = tempfile.mkdtemp(prefix="wym_中文模板_")
        p = os.path.join(d, "模板图片 名称.png")
        img = (np.arange(256, dtype=np.uint16) * 7 % 256).astype(np.uint8).reshape(16, 16)
        self.assertTrue(wym._imwrite_u(p, img))
        back = wym._imread_u(p)
        self.assertIsNotNone(back)
        self.assertEqual(back.shape, img.shape)
        self.assertTrue((back == img).all())

    def test_missing_file_returns_none(self):
        self.assertIsNone(wym._imread_u(os.path.join(_tmp_home, "不存在.png")))


class TestD09TemplateResolve(unittest.TestCase):
    """S2 D-09(兼容层): 旧绝对路径丢失时按文件名回退模板目录。"""

    def test_fallback_by_basename(self):
        os.makedirs(wym.TEMPLATE_DIR, exist_ok=True)
        fn = "deadbeef01.png"
        real = os.path.join(wym.TEMPLATE_DIR, fn)
        with open(real, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        try:
            got = wym._resolve_template("C:\\Users\\wangjm\\Desktop\\图片\\%s" % fn)
            self.assertEqual(got, real)
            # 原路径存在则原样返回
            self.assertEqual(wym._resolve_template(real), real)
            # 找不到则原样返回（让上层报 tpl_read_failed，不静默吞）
            miss = wym._resolve_template("C:\\no\\where\\zz.png")
            self.assertEqual(miss, "C:\\no\\where\\zz.png")
        finally:
            os.remove(real)


class TestD11KeyValidation(unittest.TestCase):
    """S2 D-11: 未知按键不再静默假成功，必须抛错。"""

    def _fake_self(self):
        return types.SimpleNamespace(_log=lambda m: None, _run_stop=None, running=True)

    def test_unknown_key_raises(self):
        with self.assertRaises(RuntimeError) as cm:
            wym.App._exec_step(self._fake_self(), {"type": "key", "key": "notakey+alsonot"})
        self.assertIn("notakey", str(cm.exception))

    def test_known_key_presses(self):
        n = len(STUB_CALLS)
        wym.App._exec_step(self._fake_self(), {"type": "key", "key": "enter"})
        self.assertIn(("press", "enter"), STUB_CALLS[n:])

    def test_hotkey_combo(self):
        n = len(STUB_CALLS)
        wym.App._exec_step(self._fake_self(), {"type": "key", "key": "ctrl+a"})
        self.assertIn(("hotkey", "ctrl", "a"), STUB_CALLS[n:])


class TestD14SettingsGuard(unittest.TestCase):
    """S2 D-14: settings.json 是合法 JSON 但非对象时不得崩溃。"""

    def test_non_dict_settings(self):
        os.makedirs(wym.DATA_DIR, exist_ok=True)
        with open(wym.SETTINGS_PATH, "w", encoding="utf-8") as f:
            f.write("[1, 2, 3]")
        self.assertEqual(wym._load_settings(), {})
        with open(wym.SETTINGS_PATH, "w", encoding="utf-8") as f:
            f.write('"just a string"')
        self.assertEqual(wym._load_settings(), {})
        os.remove(wym.SETTINGS_PATH)


class TestD13Writable(unittest.TestCase):
    def test_is_writable(self):
        d = tempfile.mkdtemp()
        self.assertTrue(wym._is_writable_dir(d))
        self.assertFalse(wym._is_writable_dir("/proc/self/fake"))


class TestD25Wheel(unittest.TestCase):
    """S3 D-25: 滚轮归一，触控板小 delta 也能滚。"""

    def test_step(self):
        ws = wym.App._wheel_step
        self.assertEqual(ws(120), 8)
        self.assertEqual(ws(-120), 8)
        self.assertEqual(ws(240), 16)
        self.assertEqual(ws(1), 1)
        self.assertEqual(ws(0), 0)


class _FakeRunner:
    """最小替身：借用 App._is_stop 真实现，其余属性即建即用。"""
    _is_stop = wym.App._is_stop

    def __init__(self, ev=None, running=True):
        self._run_stop = ev
        self.running = running


class TestD03StopEvent(unittest.TestCase):
    def _fake(self, ev, running=True):
        return _FakeRunner(ev, running)

    def test_is_stop(self):
        ev = threading.Event()
        self.assertFalse(wym.App._is_stop(self._fake(ev), ev))
        ev.set()
        self.assertTrue(wym.App._is_stop(self._fake(ev), ev))
        # 无事件回退旧布尔
        self.assertTrue(wym.App._is_stop(_FakeRunner(None, False), None))

    def test_sleep_interruptible(self):
        ev = threading.Event()
        ev.set()
        t0 = time.monotonic()
        wym.App._sleep_stoppable(self._fake(ev, running=True), 30.0, ev)
        self.assertLess(time.monotonic() - t0, 1.0)


class TestStructure(unittest.TestCase):
    """AST 层：线程契约 / D-05 顺序 / i18n 完整性。"""

    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(io.open(SRC, encoding="utf-8").read(), filename=SRC)

    def _method(self, name):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return node
        raise AssertionError("method not found: " + name)

    def _bad_thread_calls(self, fn):
        hits = []
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute):
                a = node.attr
                if a.startswith("winfo_") or a == "after":
                    hits.append(a)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                base = node.func
                if isinstance(base.value, ast.Attribute) and base.value.attr == "messagebox":
                    hits.append("messagebox")
                if base.attr == "showerror" or base.attr == "askyesno":
                    hits.append("messagebox")
        return hits

    def test_listener_callbacks_thread_safe(self):
        for name in ("_on_hotkey", "_rec_on_click", "_rec_on_key"):
            self.assertFalse(self._bad_thread_calls(self._method(name)),
                             f"{name} 仍直调 tkinter")

    def test_change_lang_saves_after_confirm(self):
        fn = self._method("_change_lang")
        seq = []
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name) and f.id == "_save_setting":
                    seq.append(("save", node.lineno))
                if isinstance(f, ast.Attribute) and f.attr == "askyesno":
                    seq.append(("ask", node.lineno))
                if isinstance(f, ast.Attribute) and f.attr == "Popen":
                    seq.append(("spawn", node.lineno))
        asks = [ln for t, ln in seq if t == "ask"]
        saves = sorted(ln for t, ln in seq if t == "save")
        spawns = [ln for t, ln in seq if t == "spawn"]
        self.assertTrue(asks and saves and spawns)
        # D-05: 确认框在首个落盘之前；Popen 在确认落盘之后、回滚落盘之前
        self.assertLess(asks[0], saves[0])
        self.assertLess(saves[0], spawns[0])
        self.assertLess(spawns[-1], saves[-1])  # except 分支里的回滚 save

    def test_i18n_parity_and_orphans(self):
        en, zh, fr = (set(wym.STRINGS[k]) for k in ("en", "zh", "fr"))
        self.assertEqual(en, zh)
        self.assertEqual(en, fr)
        used = set()
        for node in ast.walk(self.tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "S" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                used.add(node.args[0].value)
        orphans = used - en
        self.assertFalse(orphans, f"S() 引用了未定义键: {orphans}")

    def test_new_methods_exist(self):
        for name in ("_is_stop", "_own_window_rect", "_wheel_step",
                     "_acquire_single_instance", "_release_single_instance",
                     "_pid_alive", "_resolve_template", "_imread_u", "_imwrite_u"):
            found = any(isinstance(n, (ast.FunctionDef,)) and n.name == name
                        for n in ast.walk(self.tree))
            self.assertTrue(found, name)


import io  # noqa: E402  (TestStructure uses it)
import time  # noqa: E402

if __name__ == "__main__":
    unittest.main(verbosity=2)
