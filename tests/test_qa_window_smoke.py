"""QA 窗口的离屏冒烟测试：真实建窗口 → 载入资料 → 提问 → 流式渲染。

用本地 mock 服务端，不联网、不花钱。没有 PyQt6 的环境会自动跳过。
"""

import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("PyQt6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from mock_llm_server import Handler  # noqa: E402


MATERIAL = (
    "===== PAGE 1 / 2 =====\n"
    "1 任务标注和评分\n"
    "训练图 4,001 张，开发图 999 张。\n"
    "Score = 0.7 × IoU + 0.3 × Recall。\n\n"
    "===== PAGE 2 / 2 =====\n"
    "6 原尺寸取证网络和图块采样\n"
    "全图缩到 512 时几像素宽的编辑边会被插值稀释，所以改用 320 × 320 窗。\n"
)


def _pump(app, predicate, timeout=8.0, step=0.02):
    """跑 Qt 事件循环直到条件成立（超时返回 False）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(step)
    app.processEvents()
    return predicate()


@pytest.fixture()
def app():
    inst = QApplication.instance() or QApplication([])
    yield inst


@pytest.fixture()
def mock_server():
    Handler.strict = False
    Handler.piece_delay = 0.002
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_window_ask_roundtrip(app, mock_server, tmp_path):
    from qa_window import QAWindow

    material = tmp_path / "deck.txt"
    material.write_text(MATERIAL, encoding="utf-8")

    config = {
        "qa": {"enabled": True, "hotkey": "", "material_paths": [str(material)]},
        "translation": {
            "api_base": f"http://127.0.0.1:{mock_server}/v1",
            "api_key": "test",
            "model": "mock-qa",
        },
    }
    win = QAWindow(config, panel=None, saved={})
    try:
        win.reload_material([str(material)])
        assert _pump(app, lambda: win._session is not None), "资料应载入成功"
        assert win._session.mode == "full"
        assert win._session.prefix_tokens > 0

        win.ask("为什么用 320 像素？")
        assert _pump(
            app,
            lambda: bool(win._entries)
            and not win._busy
            and bool(win._entries[-1].get("a")),
            timeout=10,
        ), "应收到流式答案"

        entry = win._entries[-1]
        assert "原尺寸" in entry["a"]
        assert entry["ttft_ms"] > 0
        assert entry["total_ms"] >= entry["ttft_ms"] - 5
        assert "原尺寸" in win._view.toPlainText()
        # 第一行结论要出现在渲染出的 HTML 里
        assert "font-weight:600" in win._view.toHtml()
    finally:
        win.shutdown()
        win.close()


def test_window_handles_missing_material(app, tmp_path):
    from qa_window import QAWindow

    config = {
        "qa": {"enabled": True, "hotkey": "", "material_paths": [str(tmp_path / "nope.txt")]},
        "translation": {"api_base": "http://127.0.0.1:1/v1", "api_key": "x", "model": "m"},
    }
    win = QAWindow(config, panel=None, saved={})
    try:
        win.reload_material([str(tmp_path / "nope.txt")])
        # 载入失败不能崩窗口，状态栏要给出可读提示
        assert _pump(app, lambda: "失败" in win._status.text() or "没有" in win._status.text(), timeout=5)
        assert win._session is None
        # 没有资料时提问应该只给提示，不抛异常
        win.ask("没有资料还能问吗")
        app.processEvents()
        assert win._session is None
    finally:
        win.shutdown()
        win.close()


def test_asr_question_is_marshalled_to_gui_thread(app, mock_server, tmp_path):
    """「听提问」：ASR 线程调 on_asr_text，必须经信号回到 GUI 线程再提问。"""
    from qa_window import QAWindow

    material = tmp_path / "deck.txt"
    material.write_text(MATERIAL, encoding="utf-8")
    config = {
        "qa": {"enabled": True, "hotkey": ""},
        "translation": {
            "api_base": f"http://127.0.0.1:{mock_server}/v1",
            "api_key": "test",
            "model": "mock-qa",
        },
    }
    win = QAWindow(config, panel=None, saved={})
    try:
        win.reload_material([str(material)])
        assert _pump(app, lambda: win._session is not None)
        win._on_listen_toggled(True)

        # 非问句不该触发
        win.on_asr_text("好，我们先休息一下", "zh")
        app.processEvents()
        assert not win._entries

        # 从 worker 线程喂进来一个问句
        worker = threading.Thread(
            target=lambda: win.on_asr_text("为什么用 320 像素？", "zh")
        )
        worker.start()
        worker.join()

        assert _pump(
            app,
            lambda: bool(win._entries) and not win._busy and bool(win._entries[-1].get("a")),
            timeout=10,
        ), "应把识别到的问句变成一个问答"
        assert "320" in win._entries[-1]["q"]
        assert "原尺寸" in win._entries[-1]["a"]
    finally:
        win.shutdown()
        win.close()


def test_window_answer_language_switch(app, mock_server, tmp_path):
    """切到英文答案：前缀重建、缓存标记失效、自动重新热身。"""
    from qa_window import QAWindow

    material = tmp_path / "deck.txt"
    material.write_text(MATERIAL, encoding="utf-8")
    config = {
        "qa": {"enabled": True, "hotkey": "", "answer_language": "zh"},
        "translation": {
            "api_base": f"http://127.0.0.1:{mock_server}/v1",
            "api_key": "test",
            "model": "mock-qa",
        },
    }
    win = QAWindow(config, panel=None, saved={})
    try:
        win.reload_material([str(material)])
        assert _pump(app, lambda: win._session is not None)
        assert win._session.cfg.answer_language == "zh"
        assert win._lang_combo.currentData() == "zh"
        zh_prefix = win._session._prefix

        idx = win._lang_combo.findData("en")
        assert idx >= 0
        win._lang_combo.setCurrentIndex(idx)
        app.processEvents()

        assert win._session.cfg.answer_language == "en"
        assert win._session._prefix != zh_prefix
        assert "Write the entire answer in English" in win._session._prefix
        assert win._saved.get("qa_answer_language") == "en"
        # 换语言后应自动把新前缀重新预热
        assert _pump(app, lambda: win._session.warm_state["ok"], timeout=10)
    finally:
        win.shutdown()
        win.close()


def test_window_inherits_model_thinking_and_extra_body(app, mock_server, tmp_path):
    """问答要继承模型条目里的服务端怪癖（如 Gemini 的 reasoning_effort）。"""
    from qa_window import QAWindow

    material = tmp_path / "deck.txt"
    material.write_text(MATERIAL, encoding="utf-8")
    saved = {
        "models": [
            {
                "name": "Gemini",
                "api_base": f"http://127.0.0.1:{mock_server}/v1",
                "api_key": "test",
                "model": "mock-qa",
                "thinking_style": "off",
                "extra_body": {"reasoning_effort": "minimal"},
            }
        ],
        "active_model": 0,
    }
    config = {"qa": {"enabled": True, "hotkey": ""}, "translation": {}}
    win = QAWindow(config, panel=None, saved=saved)
    try:
        win.reload_material([str(material)])
        assert _pump(app, lambda: win._session is not None)
        cfg = win._session.cfg
        assert cfg.thinking_style == "off"
        assert cfg.extra_body == {"reasoning_effort": "minimal"}
        # 真实请求体里也要带上，而不是被"关思考"参数顶掉
        kwargs = win._session._request_kwargs(
            win._session._build_messages("q"), 100, True
        )
        body = kwargs.get("extra_body") or {}
        assert body.get("reasoning_effort") == "minimal"
        assert "enable_thinking" not in body
        assert body.get("stream_options") == {"include_usage": True}
    finally:
        win.shutdown()
        win.close()


def test_window_can_pin_qa_model_independently(app, mock_server, tmp_path):
    """问答可以固定用某个模型，而不影响「翻译模型」里的激活项。"""
    from qa_window import QAWindow

    material = tmp_path / "deck.txt"
    material.write_text(MATERIAL, encoding="utf-8")
    base = f"http://127.0.0.1:{mock_server}/v1"
    saved = {
        "models": [
            {"name": "翻译用的", "api_base": base, "api_key": "k", "model": "mock-translate"},
            {"name": "问答用的", "api_base": base, "api_key": "k", "model": "mock-qa-pin"},
        ],
        "active_model": 0,
        "qa_model": "mock-qa-pin",
        "qa_material_paths": [str(material)],
    }
    config = {"qa": {"enabled": True, "hotkey": ""}, "translation": {}}
    win = QAWindow(config, panel=None, saved=saved)
    try:
        # 跟随项 + 两个模型
        assert win._model_combo.count() == 3
        assert win._model_combo.currentData() == "mock-qa-pin"
        win.reload_material([str(material)])
        assert _pump(app, lambda: win._session is not None)
        assert win._session.cfg.model == "mock-qa-pin"

        # 切回「跟随翻译」→ 用 active_model
        win._model_combo.setCurrentIndex(0)
        app.processEvents()
        assert _pump(app, lambda: win._session is not None and not win._busy and win._session.cfg.model == "mock-translate", timeout=10)
        assert win._saved.get("qa_model") == ""
    finally:
        win.shutdown()
        win.close()


def test_window_render_helpers():
    from qa_window import _render_answer

    html = _render_answer("结论。\n- 甲\n- 乙")
    assert "<li" in html and html.count("<li") == 2
