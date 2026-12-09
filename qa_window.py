"""
qa_window.py — LiveTranslate「汇报问答」悬浮窗

用法：托盘菜单 → 汇报问答（或 Ctrl+Alt+Q 全局热键）
输问题 → 回车 → 答案以流式文字出现，首行就是可以直接念的结论。

窗口本身只负责显示与交互，LLM 与资料逻辑都在 qa_assistant.py：
* 打开窗口即后台载入汇报资料 → 自动预热（把前缀缓存建好）
* 提问只发「问题」这一小段，首字通常是零点几秒
"""

from __future__ import annotations

import ctypes
import functools
import html
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PyQt6.QtCore import (
    QAbstractNativeEventFilter,
    QEvent,
    QTimer,
    Qt,
    pyqtSignal,
)
from PyQt6.QtGui import QFont, QGuiApplication, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from qa_assistant import (
    Answer,
    QAConfig,
    QASession,
    load_material_index,
    normalize_answer_language,
)
from i18n import t

log = logging.getLogger("LiveTranslate.QA")


def _slot(func):
    """拦住槽函数里逃逸的异常。

    PyQt6 对槽函数里未捕获的异常会调用 qFatal()，直接结束整个进程；
    问答窗口大量逻辑跑在 QTimer / 跨线程信号里，必须自己兜住。
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except Exception:
            log.warning("QA 槽函数异常：%s", func.__name__, exc_info=True)
            return None

    return wrapper


def _t(key: str, **kw) -> str:
    """i18n 文案 + 命名占位符（缺 key 时退化为 key 本身，不抛异常）。"""
    text = t(key)
    if not kw:
        return text
    try:
        return str(text).format(**kw)
    except (KeyError, IndexError, ValueError):
        return str(text)


# 视觉配色（与字幕悬浮窗的深色风格一致）
_C_BG = "#14141c"
_C_CARD = "#1c1c27"
_C_ACCENT = "#6fd3ff"
_C_TEXT = "#f2f2f6"
_C_DIM = "#9aa0b4"
_C_OK = "#7ee787"
_C_WARN = "#ffb86b"

_QSS = f"""
QWidget#qaRoot {{ background: {_C_BG}; }}
QLabel {{ color: {_C_TEXT}; }}
QLabel#qaStatus {{ color: {_C_DIM}; font-size: 11px; }}
QLabel#qaMeta {{ color: {_C_DIM}; font-size: 11px; }}
QTextBrowser {{
    background: {_C_CARD}; color: {_C_TEXT};
    border: 1px solid #2b2b3a; border-radius: 8px;
    padding: 10px; selection-background-color: #2f6f8f;
}}
QLineEdit {{
    background: {_C_CARD}; color: {_C_TEXT};
    border: 1px solid #2b2b3a; border-radius: 8px;
    padding: 8px 10px; font-size: 14px;
}}
QLineEdit:focus {{ border: 1px solid {_C_ACCENT}; }}
QPushButton {{
    background: #262636; color: {_C_TEXT};
    border: 1px solid #2f2f42; border-radius: 7px;
    padding: 6px 12px; font-size: 12px;
}}
QPushButton:hover {{ background: #30304a; }}
QPushButton:disabled {{ color: #5a5a6e; }}
QPushButton#qaAsk {{
    background: #1f6f8f; border: 1px solid {_C_ACCENT}; font-weight: bold;
}}
QPushButton#qaAsk:hover {{ background: #2a86aa; }}
QCheckBox {{ color: {_C_DIM}; font-size: 11px; }}
QComboBox {{
    background: #262636; color: {_C_TEXT};
    border: 1px solid #2f2f42; border-radius: 7px;
    padding: 4px 8px; font-size: 12px;
}}
QComboBox::drop-down {{ border: none; width: 14px; }}
QComboBox QAbstractItemView {{
    background: {_C_CARD}; color: {_C_TEXT};
    border: 1px solid #2b2b3a; selection-background-color: #2f6f8f;
}}
"""

_HOTKEY_SPEC = "ctrl+alt+q"
_WM_HOTKEY = 0x0312
_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_MOD_NOREPEAT = 0x4000


# ────────────────────────── 全局热键（Windows） ──────────────────────────

class _GlobalHotkey(QAbstractNativeEventFilter):
    """用 RegisterHotKey 注册全局热键。

    注册在窗口 HWND 上（Qt 一定会泵这条消息），失败再退到线程级热键；
    两者都失败就只保留托盘菜单入口，不影响其它功能。
    """

    def __init__(self, app, callback, spec: str = _HOTKEY_SPEC):
        super().__init__()
        self._app = app
        self._callback = callback
        self._id = 0xB0A7
        self._spec = spec
        self._registered = False
        self._installed = False
        self._mods, self._vk = _parse_hotkey(spec)

    @property
    def registered(self) -> bool:
        return self._registered

    def register(self, hwnd: int | None = None) -> bool:
        if self._registered:
            return True
        if not self._spec:
            # 配置里留空 = 不用全局热键（也避免误占单键）
            return False
        try:
            user32 = ctypes.windll.user32
            mods = self._mods | _MOD_NOREPEAT
            for target in (hwnd or 0, 0):
                if user32.RegisterHotKey(target, self._id, mods, self._vk):
                    self._registered = True
                    if not self._installed:
                        self._app.installNativeEventFilter(self)
                        self._installed = True
                    log.info("QA 热键已注册：%s（hwnd=%s）", self._spec, target)
                    return True
            log.info("QA 热键注册失败（可能被占用）：%s", self._spec)
        except Exception:
            log.warning("QA 热键注册异常", exc_info=True)
        return False

    def unregister(self):
        if not self._registered:
            return
        try:
            ctypes.windll.user32.UnregisterHotKey(0, self._id)
        except Exception:
            pass
        self._registered = False

    def nativeEventFilter(self, event_type, message):  # noqa: N802 (Qt 命名)
        if event_type in ("windows_generic_MSG", "windows_dispatcher_MSG"):
            try:
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
            except Exception:
                return False, 0
            if msg.message == _WM_HOTKEY and int(msg.wParam) == self._id:
                try:
                    self._callback()
                except Exception:
                    log.warning("QA 热键回调异常", exc_info=True)
                return True, 0
        return False, 0


def _parse_hotkey(spec: str) -> tuple[int, int]:
    mods = 0
    vk = ord("Q")
    for part in re.split(r"[\s+\-]+", (spec or "").lower()):
        if not part:
            continue
        if part in ("ctrl", "control"):
            mods |= _MOD_CONTROL
        elif part == "alt":
            mods |= _MOD_ALT
        elif part == "shift":
            mods |= _MOD_SHIFT
        elif part in ("win", "meta", "super"):
            mods |= _MOD_WIN
        elif len(part) == 1:
            vk = ord(part.upper())
        elif part.startswith("f") and part[1:].isdigit():
            vk = 0x70 + int(part[1:]) - 1  # F1 = 0x70
    return mods, vk


# ────────────────────────── 答案排版 ──────────────────────────

# 「若被追问」那一行的开头，中英文都认（英文答案用 "If pressed:"）
_FOLLOWUP_PREFIXES = (
    "若被追问",
    "追问：",
    "if pressed",
    "if asked",
    "follow-up:",
    "follow up:",
    "if they push",
)


def _is_followup_line(line: str) -> bool:
    low = line.strip().lower()
    return any(low.startswith(p) for p in _FOLLOWUP_PREFIXES)


def _render_answer(text: str) -> str:
    """把「结论 + 要点 + 若被追问」的纯文本渲染成适合快速扫读的 HTML。"""
    safe = html.escape(text or "").replace("\n", "<br/>")
    lines = [ln for ln in (text or "").split("\n")]
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return safe

    conclusion = html.escape(non_empty[0].strip())
    rest = non_empty[1:]
    parts = [
        f'<div style="font-size:15px;font-weight:600;color:{_C_ACCENT};'
        f'line-height:1.5;margin-bottom:6px">{conclusion}</div>'
    ]
    bullets: list[str] = []
    followup = ""
    for line in rest:
        s = line.strip()
        if not s:
            continue
        if _is_followup_line(s):
            followup = html.escape(s)
            continue
        if s.startswith(("- ", "• ", "* ", "· ")):
            bullets.append(s[2:].strip())
        else:
            bullets.append(s)
    if bullets:
        items = "".join(
            f'<li style="margin:2px 0;line-height:1.5">{html.escape(b)}</li>'
            for b in bullets
        )
        parts.append(
            f'<ul style="margin:2px 0 2px 14px;padding:0;color:{_C_TEXT}">{items}</ul>'
        )
    if followup:
        parts.append(
            f'<div style="color:{_C_DIM};font-size:12px;margin-top:6px">'
            f"{followup}</div>"
        )
    return "".join(parts)


def _looks_like_question(text: str) -> bool:
    """判断一段识别文本是不是提问（用于「听提问」模式过滤闲聊）。"""
    s = (text or "").strip()
    if len(s) < 6:
        return False
    if s.endswith(("?", "？")) or "?" in s[-3:] or "？" in s[-3:]:
        return True
    cues = (
        "为什么", "为何", "怎么", "怎样", "如何", "是否", "能否", "多少",
        "什么", "哪", "为什么", "请问", "解释", "说明一下", "区别", "对比",
        "why", "how", "what", "which", "when", "where", "explain", "difference",
        "could you", "can you", "did you", "does ", "is it",
    )
    low = s.lower()
    return any(c in low for c in cues)


# ────────────────────────── 主窗口 ──────────────────────────

class QAWindow(QWidget):
    """汇报问答窗口。数据流：问题 → QASession（线程池）→ 流式信号 → 渲染。"""

    _stream = pyqtSignal(str)
    _finished = pyqtSignal(object)
    _loaded = pyqtSignal(object, object)  # (QASession | None, 状态信息 dict)
    _warmed = pyqtSignal(object)  # 预热结果 dict
    # ASR 线程 → GUI 线程的唯一入口（Qt 会排队到主线程执行）
    _asr_question = pyqtSignal(str)

    def __init__(self, config: dict, panel=None, saved: dict | None = None, parent=None):
        super().__init__(parent)
        self._config = config or {}
        self._panel = panel
        self._saved = dict(saved or {})

        self.setObjectName("qaRoot")
        self.setWindowTitle(_t("qa_title"))
        self.setStyleSheet(_QSS)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.resize(680, 680)
        self.setMinimumSize(420, 380)

        self._session: QASession | None = None
        self._session_cfg: QAConfig | None = None
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="qa")
        self._busy = False
        self._cancel: threading.Event | None = None
        self._pending: list[str] = []
        self._last_push = 0.0
        self._entries: list[dict] = []
        self._current: dict | None = None
        self._load_gen = 0
        self._last_auto_ask = 0.0
        # 普通 bool 而不是直接读 QCheckBox：ASR 线程会读它
        self._listen_enabled = bool(self._saved.get("qa_auto_listen", False))
        self._hotkey: _GlobalHotkey | None = None
        self._keepalive_timer: QTimer | None = None
        self._closed = False

        self._build_ui()
        self._restore_geometry()
        self._connect_signals()
        self._setup_hotkey()

        # 打开后延迟自检：资料未载入就自动载入，载入完自动预热
        QTimer.singleShot(50, self._auto_bootstrap)

    # ---------- UI ----------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel(_t("qa_title"))
        title.setFont(QFont("Microsoft YaHei", 11, QFont.Weight.DemiBold))
        header.addWidget(title)
        header.addStretch(1)

        self._btn_material = QPushButton(_t("qa_btn_material"))
        self._btn_material.setToolTip(_t("qa_btn_material_tip"))
        self._btn_warm = QPushButton(_t("qa_btn_warm"))
        self._btn_warm.setToolTip(_t("qa_btn_warm_tip"))
        self._chk_listen = QCheckBox(_t("qa_chk_listen"))
        self._chk_listen.setToolTip(_t("qa_chk_listen_tip"))

        # 问答用哪个模型：默认跟随「翻译模型」里激活的那个
        self._model_combo = QComboBox()
        self._model_combo.setToolTip(_t("qa_model_tip"))
        self._model_combo.setMinimumWidth(104)
        self._populate_model_combo()

        # 答案语言：中文 / English / 跟随提问
        self._lang_combo = QComboBox()
        self._lang_combo.setToolTip(_t("qa_answer_lang_tip"))
        for code, key in (
            ("zh", "qa_lang_zh"),
            ("en", "qa_lang_en"),
            ("auto", "qa_lang_auto"),
        ):
            self._lang_combo.addItem(_t(key), code)
        self._lang_combo.setMinimumWidth(88)
        self._select_answer_language(self._initial_answer_language())

        header.addWidget(self._model_combo)
        header.addWidget(self._lang_combo)
        header.addWidget(self._chk_listen)
        header.addWidget(self._btn_warm)
        header.addWidget(self._btn_material)
        root.addLayout(header)

        self._status = QLabel(_t("qa_status_none"))
        self._status.setObjectName("qaStatus")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        self._view = QTextBrowser()
        self._view.setOpenExternalLinks(False)
        self._view.setFont(QFont("Microsoft YaHei", 10))
        root.addWidget(self._view, 1)

        ask_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText(_t("qa_placeholder"))
        self._btn_ask = QPushButton(_t("qa_ask"))
        self._btn_ask.setObjectName("qaAsk")
        ask_row.addWidget(self._input, 1)
        ask_row.addWidget(self._btn_ask)
        root.addLayout(ask_row)

        foot = QHBoxLayout()
        self._meta = QLabel("")
        self._meta.setObjectName("qaMeta")
        foot.addWidget(self._meta, 1)
        self._btn_copy = QPushButton(_t("qa_copy"))
        self._btn_clear = QPushButton(_t("qa_clear"))
        foot.addWidget(self._btn_copy)
        foot.addWidget(self._btn_clear)
        root.addLayout(foot)

        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet("color:#2b2b3a")
        root.addWidget(line)

    def _connect_signals(self):
        self._btn_ask.clicked.connect(lambda: self.ask(self._input.text()))
        self._input.returnPressed.connect(lambda: self.ask(self._input.text()))
        self._btn_material.clicked.connect(self._choose_material)
        self._btn_warm.clicked.connect(self.prewarm)
        self._btn_copy.clicked.connect(self._copy_last)
        self._btn_clear.clicked.connect(self._clear_all)
        self._chk_listen.toggled.connect(self._on_listen_toggled)
        self._lang_combo.currentIndexChanged.connect(self._on_answer_language_changed)
        self._model_combo.currentIndexChanged.connect(self._on_qa_model_changed)

        self._stream.connect(self._on_stream)
        self._finished.connect(self._on_finished)
        self._loaded.connect(self._on_loaded)
        self._warmed.connect(self._on_warmed)
        self._asr_question.connect(self._on_asr_question)

        QShortcut(QKeySequence("Esc"), self, activated=self.hide)

    def _restore_geometry(self):
        x = self._saved.get("qa_x")
        y = self._saved.get("qa_y")
        w = self._saved.get("qa_w")
        h = self._saved.get("qa_h")
        if all(isinstance(v, int) for v in (x, y)) and self._is_on_screen(x, y):
            self.move(x, y)
        else:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                self.move(geo.right() - self.width() - 40, geo.top() + 80)
        if isinstance(w, int) and isinstance(h, int) and w > 320 and h > 320:
            self.resize(w, h)

    @staticmethod
    def _is_on_screen(x: int, y: int) -> bool:
        for screen in QGuiApplication.screens():
            if screen.availableGeometry().contains(x + 40, y + 20):
                return True
        return False

    def _setup_hotkey(self):
        spec = (self._config.get("qa") or {}).get("hotkey") or _HOTKEY_SPEC
        try:
            app = QGuiApplication.instance()
            self._hotkey = _GlobalHotkey(app, self.toggle, spec)
            # 窗口句柄要等 show() 才有意义，先登记，首次显示时再补注册
            QTimer.singleShot(0, lambda: self._hotkey and self._hotkey.register(int(self.winId())))
        except Exception:
            log.warning("QA 热键初始化失败", exc_info=True)
            self._hotkey = None

    # ---------- 配置 ----------
    def _qa_cfg_dict(self) -> dict:
        cfg = dict(self._config.get("qa") or {})
        for key, target in (
            ("qa_material_paths", "material_paths"),
            ("qa_mode", "mode"),
            ("qa_max_tokens", "max_tokens"),
            ("qa_max_context_tokens", "max_context_tokens"),
            ("qa_answer_language", "answer_language"),
        ):
            if key in self._saved and self._saved[key] not in (None, ""):
                cfg[target] = self._saved[key]
        return cfg

    def _active_model(self) -> dict:
        """问答用哪个模型：先看窗口里的选择，否则跟随「翻译模型」里激活的那个。"""
        override = self._qa_model_override()
        if override:
            return override
        model = None
        if self._panel is not None:
            try:
                model = self._panel.get_active_model()
            except Exception:
                model = None
        if not model:
            # 没有面板（命令行/测试）时，用 user_settings.json 里保存的激活模型
            models = self._saved.get("models") or []
            idx = self._saved.get("active_model", 0)
            if isinstance(idx, int) and 0 <= idx < len(models):
                model = dict(models[idx])
        if not model:
            model = dict(self._config.get("translation") or {})
        return dict(model)

    # ---------- 问答模型 ----------
    def _qa_model_override(self) -> dict | None:
        """user_settings 里 qa_model 指定的模型条目（按模型 ID 匹配）。"""
        want = str(self._saved.get("qa_model") or "").strip()
        if not want:
            return None
        for m in self._saved.get("models") or []:
            if str(m.get("model") or "") == want:
                return dict(m)
        return None

    def _populate_model_combo(self):
        """列出「跟随翻译」+ 设置里配置过的所有模型。"""
        current = str(self._saved.get("qa_model") or "")
        combo = getattr(self, "_model_combo", None)
        if combo is None:
            return
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(_t("qa_model_follow"), "")
        seen: set[str] = set()
        for m in self._saved.get("models") or []:
            key = str(m.get("model") or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            combo.addItem(str(m.get("name") or key), key)
        idx = combo.findData(current)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)

    @_slot
    def _on_qa_model_changed(self, _index: int):
        key = str(self._model_combo.currentData() or "")
        self._persist(qa_model=key)
        if self._session is not None:
            # 换模型要重建会话（顺带重建前缀、重新热身）
            self.reload_material()
        else:
            self._update_meta(hint="")

    def _material_paths(self) -> list[str]:
        paths = self._qa_cfg_dict().get("material_paths") or []
        if isinstance(paths, str):
            paths = [paths]
        return [str(p) for p in paths if p]

    # ---------- 答案语言 ----------
    def _initial_answer_language(self) -> str:
        """优先级：用户上次在界面上的选择 > config.yaml 的 qa.answer_language > zh。"""
        saved = self._saved.get("qa_answer_language")
        if saved:
            return normalize_answer_language(saved)
        return normalize_answer_language(
            (self._config.get("qa") or {}).get("answer_language") or "zh"
        )

    def _current_answer_language(self) -> str:
        if hasattr(self, "_lang_combo"):
            return normalize_answer_language(self._lang_combo.currentData())
        return self._initial_answer_language()

    def _select_answer_language(self, language: str):
        """把下拉框切到指定语言（不触发信号）。"""
        lang = normalize_answer_language(language)
        idx = self._lang_combo.findData(lang)
        if idx < 0:
            idx = self._lang_combo.findData("zh")
        self._lang_combo.blockSignals(True)
        if idx >= 0:
            self._lang_combo.setCurrentIndex(idx)
        self._lang_combo.blockSignals(False)

    @_slot
    def _on_answer_language_changed(self, _index: int):
        lang = self._current_answer_language()
        self._persist(qa_answer_language=lang)
        if self._session is not None and self._session.set_answer_language(lang):
            # 前缀变了，旧缓存作废 —— 立刻重建，否则第一问会全量 prefill
            self._update_meta(hint=_t("qa_lang_changed"))
            self.prewarm()
        else:
            self._update_meta(hint="")

    def _persist(self, **kv):
        self._saved.update(kv)
        if self._panel is None:
            return
        try:
            from control_panel import _save_settings

            settings = self._panel.get_settings()
            settings.update(kv)
            self._panel._current_settings.update(kv)
            _save_settings(settings)
        except Exception:
            log.debug("QA 设置保存失败", exc_info=True)

    def _save_geometry(self):
        """记住窗口位置；没变就不写文件（隐藏/显示很频繁）。"""
        pos, size = self.pos(), self.size()
        key = (pos.x(), pos.y(), size.width(), size.height())
        if key == getattr(self, "_last_geom", None):
            return
        self._last_geom = key
        self._persist(qa_x=pos.x(), qa_y=pos.y(), qa_w=size.width(), qa_h=size.height())

    # ---------- 载入资料 ----------
    def _submit(self, fn, *args) -> bool:
        """往线程池投任务，窗口已关闭/线程池已停时安静地放弃。

        必须自己吞异常：这个函数会在 QTimer / 信号的槽里被调用，而 PyQt
        对槽函数里逃逸的异常会直接 qFatal 掉整个进程。
        """
        if self._closed:
            return False
        try:
            self._executor.submit(fn, *args)
            return True
        except RuntimeError:
            return False
        except Exception:
            log.warning("QA 任务投递失败", exc_info=True)
            return False

    def _auto_bootstrap(self):
        try:
            if self._closed:
                return
            if not (self._config.get("qa") or {}).get("enabled", True):
                self._set_status(_t("qa_status_none"))
                return
            if self._session is None and self._material_paths():
                self.reload_material()
            elif self._session is None:
                self._set_status(_t("qa_status_none"))
        except Exception:
            log.warning("QA 自动载入异常", exc_info=True)

    def _choose_material(self):
        start = self._material_paths()[0] if self._material_paths() else ""
        start_dir = str(Path(start).parent if start and Path(start).is_file() else start or "")
        files, _ = QFileDialog.getOpenFileNames(
            self,
            _t("qa_dialog_title"),
            start_dir,
            _t("qa_dialog_filter"),
        )
        if not files:
            return
        self._persist(qa_material_paths=files)
        self.reload_material(files)

    def reload_material(self, paths: list[str] | None = None):
        paths = paths or self._material_paths()
        if not paths:
            self._set_status(_t("qa_status_no_path"), warn=True)
            return
        self._load_gen += 1
        gen = self._load_gen
        cfg = self._qa_cfg_dict()
        self._set_status(_t("qa_status_loading", count=len(paths)))
        self._submit(self._load_worker, gen, paths, cfg)

    def _load_worker(self, gen: int, paths: list[str], cfg: dict):
        try:
            index, warnings = load_material_index(paths)
            if not index.blocks:
                self._loaded.emit(
                    None,
                    {"gen": gen, "error": _t("qa_err_no_text"), "warnings": warnings},
                )
                return
            model = self._active_model()
            merged = {
                "api_base": model.get("api_base") or "http://127.0.0.1:1234/v1",
                "api_key": model.get("api_key") or "not-needed",
                "model": model.get("model") or "local-model",
                "proxy": model.get("proxy", "none"),
                **{k: v for k, v in cfg.items() if k != "material_paths"},
            }
            # 模型条目里的服务端怪癖要一并继承：关思考的方式（Gemini 之类不能关
            # 思考的端点需要 off）和附加参数（如 reasoning_effort）。
            # 问答目录里显式配过的值优先。
            if model.get("thinking_style") and "thinking_style" not in cfg:
                merged["thinking_style"] = model["thinking_style"]
            if model.get("extra_body"):
                extra = dict(merged.get("extra_body") or {})
                extra.update(dict(model["extra_body"]))
                merged["extra_body"] = extra
            qa_cfg = QAConfig.from_dict(merged)
            session = QASession(qa_cfg, index)
            self._loaded.emit(
                session,
                {
                    "gen": gen,
                    "warnings": warnings,
                    "model": qa_cfg.model,
                    "stats": index.stats(),
                    "mode": session.mode,
                    "prefix_tokens": session.prefix_tokens,
                },
            )
        except Exception as e:
            log.error("QA 资料载入失败", exc_info=True)
            self._loaded.emit(None, {"gen": gen, "error": str(e), "warnings": []})

    @_slot
    def _on_loaded(self, session, info: dict):
        if info.get("gen") != self._load_gen:
            return  # 已有更新的一次载入
        for w in info.get("warnings") or []:
            log.warning("QA 资料：%s", w)
        if session is None or info.get("error"):
            self._set_status(
                _t("qa_status_load_fail", err=info.get("error")), warn=True
            )
            return
        self._session = session
        stats = info["stats"]
        mode_label = _t("qa_mode_full") if info["mode"] == "full" else _t("qa_mode_rag")
        self._set_status(
            _t(
                "qa_status_ready",
                files=len(stats["documents"]),
                chars=f"{stats['chars']:,}",
                tokens=f"{stats['tokens']:,}",
                mode=mode_label,
                model=info["model"],
            )
        )
        self._select_answer_language(self._session.cfg.answer_language)
        self._update_meta(hint=_t("qa_warming"))
        self._render()
        self._start_keepalive()
        self.prewarm()

    def prewarm(self):
        if self._session is None:
            if self._material_paths():
                self.reload_material()
            else:
                self._set_status(_t("qa_need_material"), warn=True)
            return
        session = self._session
        self._update_meta(hint=_t("qa_warm_in_progress"))

        def worker():
            self._warmed.emit(session.prewarm())

        self._submit(worker)

    @_slot
    def _on_warmed(self, result: dict):
        if not isinstance(result, dict):
            return
        if result.get("ok"):
            hit = result.get("cache_hit_tokens") or 0
            # 底部「已热身 x s」已由 _update_meta 统一显示，这里只补缓存命中
            self._update_meta(
                hint=_t("qa_cache_hit", tok=f"{hit:,}") if hit else ""
            )
        else:
            self._set_status(
                _t("qa_warm_fail", err=result.get("error", "")), warn=True
            )
            self._update_meta(hint="")

    def _start_keepalive(self):
        """定期发一次 1-token 请求，让服务端前缀缓存和连接保持热态。"""
        if self._keepalive_timer is not None:
            return
        if not (self._saved.get("qa_keepalive", True)):
            return
        self._keepalive_timer = QTimer(self)
        self._keepalive_timer.setInterval(4 * 60 * 1000)
        self._keepalive_timer.timeout.connect(self._keepalive_tick)
        self._keepalive_timer.start()

    @_slot
    def _keepalive_tick(self):
        # 只在窗口可见或刚问过时热身，避免无谓计费
        if self._busy:
            return
        if not self.isVisible() and time.time() - self._last_auto_ask > 600:
            return
        if self._session is not None:
            self.prewarm()

    # ---------- 提问 ----------
    def ask(self, question: str):
        question = (question or "").strip()
        if not question:
            return
        if self._closed:
            return
        if self._session is None:
            self._set_status(_t("qa_not_ready"), warn=True)
            return
        if self._busy:
            log.debug("QA：上一题还在生成，忽略：%s", question[:40])
            self._update_meta(hint=_t("qa_still_generating"))
            return
        self._input.clear()
        self._busy = True
        self._btn_ask.setEnabled(False)
        self._cancel = threading.Event()
        self._pending = []
        self._last_push = 0.0
        self._current = {
            "q": question,
            "a": "",
            "ttft_ms": 0,
            "total_ms": 0,
            "cache_hit": 0,
            "sources": [],
        }
        self._entries.append(self._current)
        self._render()
        self._update_meta(hint=_t("qa_generating"))

        session = self._session
        cancel = self._cancel

        def worker():
            answer = session.ask(question, on_delta=self._on_delta, cancel=cancel)
            self._finished.emit(answer)

        self._submit(worker)

    def _on_delta(self, piece: str):
        """在 worker 线程里被调用：攒一会儿再推给 UI，避免刷爆事件循环。"""
        self._pending.append(piece)
        now = time.perf_counter()
        if now - self._last_push >= 0.055:
            self._last_push = now
            self._stream.emit("".join(self._pending))

    @_slot
    def _on_stream(self, text: str):
        if self._current is None:
            return
        self._current["a"] = text
        self._render()
        self._view.verticalScrollBar().setValue(
            self._view.verticalScrollBar().maximum()
        )

    @_slot
    def _on_finished(self, answer: Answer):
        self._busy = False
        self._btn_ask.setEnabled(True)
        if self._current is not None and isinstance(answer, Answer):
            if answer.text:
                self._current["a"] = answer.text
            self._current["ttft_ms"] = answer.ttft_ms
            self._current["total_ms"] = answer.total_ms
            self._current["cache_hit"] = answer.cache_hit_tokens
            self._current["sources"] = answer.sources
            self._current["error"] = answer.error
        self._render()
        self._last_auto_ask = time.time()
        if isinstance(answer, Answer):
            if answer.error:
                self._update_meta(
                    hint=_t("qa_fail_short", err=answer.error), warn=True
                )
                self._set_status(_t("qa_fail", err=answer.error), warn=True)
            else:
                # 底部状态行空间有限：只留首字/总耗时，缓存命中已在答案下方显示
                self._update_meta(
                    hint=" · ".join(
                        [
                            _t("qa_meta_ttft", sec=f"{answer.ttft_ms / 1000:.2f}"),
                            _t("qa_meta_total", sec=f"{answer.total_ms / 1000:.2f}"),
                        ]
                    )
                )
        self._current = None
        self._pending = []
        self._view.verticalScrollBar().setValue(
            self._view.verticalScrollBar().maximum()
        )

    def on_asr_text(self, text: str, language: str | None = None):
        """「听提问」模式下，由主程序的识别回调喂进来的一句话。

        ⚠️ 这个方法是从 ASR 线程调用的，不能碰任何 Qt 控件，只能发信号。
        """
        if not self._listen_enabled or self._busy:
            return
        if not _looks_like_question(text):
            return
        log.info("QA 从识别结果捕获提问[%s]：%s", language or "?", text[:80])
        self._asr_question.emit((text or "").strip())

    @_slot
    def _on_asr_question(self, text: str):
        """（GUI 线程）把捕获到的问句真正发出去。"""
        if self._busy or not text:
            return
        if not self._listen_enabled:
            return
        self.ask(text)

    # ---------- 渲染 ----------
    def _render(self):
        parts = []
        for entry in self._entries:
            q = html.escape(entry.get("q", ""))
            head = [
                f'<div style="color:{_C_DIM};font-size:12px;margin-top:4px">Q：{q}</div>'
            ]
            if entry.get("a"):
                head.append(_render_answer(entry["a"]))
            elif entry.get("error"):
                head.append(
                    f'<div style="color:{_C_WARN}">✗ {html.escape(str(entry["error"]))}</div>'
                )
            else:
                head.append(f'<div style="color:{_C_DIM}">…</div>')
            meta_bits = []
            if entry.get("ttft_ms"):
                meta_bits.append(
                    _t("qa_meta_ttft", sec=f"{entry['ttft_ms'] / 1000:.2f}")
                )
            if entry.get("total_ms"):
                meta_bits.append(
                    _t("qa_meta_total", sec=f"{entry['total_ms'] / 1000:.2f}")
                )
            if entry.get("cache_hit"):
                meta_bits.append(
                    _t("qa_meta_cache", tok=f"{entry['cache_hit']:,}")
                )
            if entry.get("sources"):
                meta_bits.append(
                    _t("qa_meta_sources", list="、".join(entry["sources"][:4]))
                )
            if meta_bits:
                head.append(
                    f'<div style="color:{_C_DIM};font-size:11px;margin:2px 0 10px">'
                    f"{' · '.join(meta_bits)}</div>"
                )
            else:
                head.append('<div style="height:10px"></div>')
            parts.append("".join(head))
        if not parts:
            parts.append(
                f'<div style="color:{_C_DIM};font-size:12px;line-height:1.8">'
                f"{html.escape(_t('qa_empty_hint')).replace(chr(10), '<br/>')}</div>"
            )
        self._view.setHtml(
            f'<div style="color:{_C_TEXT};font-family:Microsoft YaHei;font-size:13px">'
            + "".join(parts)
            + "</div>"
        )

    def _set_status(self, text: str, warn: bool = False):
        self._status.setText(text)
        self._status.setStyleSheet(
            f"color:{_C_WARN if warn else _C_DIM};font-size:11px"
        )

    def _update_meta(self, hint: str = "", warn: bool = False):
        bits = []
        if self._session is not None:
            warm = self._session.warm_state
            if warm["ok"]:
                bits.append(_t("qa_warm_state_ok", sec=f"{warm['seconds']:.2f}"))
            else:
                bits.append(_t("qa_warm_state_none"))
            bits.append(_t("qa_prefix", tok=f"{warm['prefix_tokens']:,}"))
            bits.append(
                _t("qa_mode_short_full")
                if warm["mode"] == "full"
                else _t("qa_mode_short_rag")
            )
        if hint:
            bits.append(hint)
        self._meta.setText(" · ".join(bits))
        self._meta.setStyleSheet(
            f"color:{_C_WARN if warn else _C_DIM};font-size:11px"
        )

    # ---------- 其它 ----------
    @_slot
    def _copy_last(self):
        if not self._entries:
            return
        text = self._entries[-1].get("a") or ""
        if text:
            QGuiApplication.clipboard().setText(text)
            self._update_meta(hint=_t("qa_copied"))

    @_slot
    def _clear_all(self):
        self._entries = []
        self._current = None
        self._render()
        if self._session is not None:
            self._session.reset_conversation()
        self._update_meta(hint=_t("qa_cleared"))

    @_slot
    def _on_listen_toggled(self, checked: bool):
        self._listen_enabled = bool(checked)
        self._persist(qa_auto_listen=bool(checked))
        self._update_meta(
            hint=_t("qa_listen_on") if checked else _t("qa_listen_off")
        )

    def _sync_listen_state(self):
        """把持久化的开关状态同步到 checkbox 与线程安全的那份 bool。"""
        enabled = bool(self._saved.get("qa_auto_listen", False))
        self._listen_enabled = enabled
        self._chk_listen.blockSignals(True)
        self._chk_listen.setChecked(enabled)
        self._chk_listen.blockSignals(False)

    def toggle(self):
        if self.isVisible() and self.isActiveWindow():
            self.hide()
        else:
            self.show()
            self.raise_()
            self.activateWindow()
            self._input.setFocus()
            if self._session is None and self._material_paths():
                self.reload_material()

    def showEvent(self, event):  # noqa: N802 (Qt 命名)
        super().showEvent(event)
        if self._hotkey is not None and not self._hotkey.registered:
            self._hotkey.register(int(self.winId()))
        self._populate_model_combo()
        self._sync_listen_state()
        self._input.setFocus()

    def closeEvent(self, event):  # noqa: N802 (Qt 命名)
        self._save_geometry()
        super().closeEvent(event)

    def hideEvent(self, event):  # noqa: N802 (Qt 命名)
        self._save_geometry()
        super().hideEvent(event)

    def changeEvent(self, event):  # noqa: N802 (Qt 命名)
        if event.type() == QEvent.Type.ActivationChange:
            self._sync_listen_state()
        super().changeEvent(event)

    def shutdown(self):
        self._closed = True
        try:
            if self._session is not None:
                self._session.reset_conversation()
            if self._hotkey is not None:
                self._hotkey.unregister()
            if self._keepalive_timer is not None:
                self._keepalive_timer.stop()
            self._save_geometry()
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
