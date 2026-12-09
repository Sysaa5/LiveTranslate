"""qa_assistant / qa_window 的单元测试（不联网、不起 Qt）。"""

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import qa_assistant as qa  # noqa: E402


# ────────────────────────── 资料载入 ──────────────────────────

def _make_docx(path: Path, paragraphs: list[str]) -> Path:
    """手工拼一个只含 word/document.xml 的 docx，够 _docx_to_text 用。"""
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return path


def test_docx_paragraphs_and_tables(tmp_path):
    docx = _make_docx(
        tmp_path / "a.docx",
        ["标题", "第一段正文。", "AF 总体开发 Score", "0.9873228167"],
    )
    text = qa._docx_to_text(docx)
    assert "AF 总体开发 Score" in text
    assert "0.9873228167" in text
    # 空段落不产生空行
    assert "\n\n" not in text


def test_estimate_tokens_monotonic():
    assert qa.estimate_tokens("") == 0
    short = qa.estimate_tokens("你好")
    long = qa.estimate_tokens("你好" * 100)
    assert 0 < short < long
    # 中文粗估应落在 0.6~0.9 token/字
    zh = "这是一段用于估算的中文文本，长度大约三十个汉字左右。"
    ratio = qa.estimate_tokens(zh) / len(zh)
    assert 0.5 < ratio < 1.0


def test_page_markers_assign_pages():
    idx = qa.MaterialIndex()
    idx.add_text(
        "deck.txt",
        "===== PAGE 1 / 2 =====\n第一页内容，讲任务定义。\n\n"
        "===== PAGE 2 / 2 =====\n第二页内容，讲评分公式。",
    )
    idx.build()
    assert idx.stats()["pages"] == 2
    pages = {b.page for b in idx.blocks}
    assert pages == {1, 2}


def test_heading_not_confused_by_decimal_numbers():
    idx = qa.MaterialIndex()
    idx.add_text("x.txt", "3 结果\n0.94445\n0.98732\n正文说明这一段。")
    idx.build()
    headings = {b.heading for b in idx.blocks}
    assert "0.94445" not in headings
    assert any("3 结果" == h for h in headings)


def test_resolve_dedupes_same_source(tmp_path):
    (tmp_path / "doc.docx").write_bytes(b"x")
    (tmp_path / "doc.pdf").write_bytes(b"x")
    (tmp_path / "_extracted.txt").write_text("中间文件", encoding="utf-8")
    (tmp_path / "other.txt").write_text("另一份资料", encoding="utf-8")
    files, warnings = qa._resolve_material_files([str(tmp_path)])
    names = sorted(f.name for f in files)
    # docx 优先，pdf 被去重，下划线开头的中间文件被跳过
    assert names == ["doc.docx", "other.txt"]
    assert warnings == []


def test_missing_path_warns(tmp_path):
    files, warnings = qa._resolve_material_files([str(tmp_path / "nope")])
    assert files == []
    assert warnings and "不存在" in warnings[0]


# ────────────────────────── 检索 ──────────────────────────

def _sample_index() -> qa.MaterialIndex:
    idx = qa.MaterialIndex()
    idx.add_text(
        "deck.txt",
        "===== PAGE 1 / 3 =====\n"
        "1 任务标注和评分\n"
        "训练图 4,001 张，开发图 999 张，按图像组固定划分。\n"
        "Score = 0.7 × IoU + 0.3 × Recall。\n\n"
        "===== PAGE 2 / 3 =====\n"
        "2 原尺寸取证网络和图块采样\n"
        "每图每轮取一个 320 × 320 窗，覆盖均匀位置与真实边界。\n"
        "全图缩到 512 会让几像素宽的编辑边被插值稀释。\n\n"
        "===== PAGE 3 / 3 =====\n"
        "3 JPEG 颜色线索\n"
        "对原 RGB 做定点重编码，比较 4:4:4 与 4:2:0 的色度差异。",
    )
    idx.build()
    return idx


def test_search_returns_relevant_page():
    idx = _sample_index()
    hits = idx.search("为什么用 320 像素原尺寸", k=2, neighbors=0)
    assert hits, "检索应有结果"
    assert any("320" in b.text for b in hits[:2])
    assert any(b.page == 2 for b in hits)


def test_search_phrase_bonus():
    idx = _sample_index()
    hits = idx.search("4,001 张训练图", k=1, neighbors=0)
    assert hits and "4,001" in hits[0].text


def test_search_empty_query():
    idx = _sample_index()
    assert idx.search("", k=3) == []
    assert idx.search("   ", k=3) == []


def test_full_text_keeps_page_markers():
    idx = _sample_index()
    assert "===== PAGE 2 / 3 =====" in idx.text
    assert idx.stats()["pages"] == 3


# ────────────────────────── 会话（假客户端） ──────────────────────────

class _Usage:
    prompt_tokens = 8123
    completion_tokens = 42
    prompt_cache_hit_tokens = 8000
    prompt_cache_miss_tokens = 123


class _Delta:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.delta = _Delta(content)


class _Event:
    def __init__(self, content=None, usage=None):
        self.choices = [_Choice(content)] if content is not None else []
        self.usage = usage


class _Completions:
    def __init__(self, recorder, pieces=("结论。", "\n- 要点一", "\n- 要点二")):
        self._recorder = recorder
        self._pieces = pieces

    def create(self, **kwargs):
        self._recorder.append(kwargs)
        if kwargs.get("stream"):
            events = [_Event(p) for p in self._pieces]
            events.append(_Event(None, usage=_Usage()))
            return iter(events)

        class _Resp:
            usage = _Usage()

        return _Resp()


class _FakeClient:
    def __init__(self, recorder, **kw):
        self.chat = type("Chat", (), {"completions": _Completions(recorder)})


@pytest.fixture()
def fake_session(monkeypatch, tmp_path):
    recorder: list[dict] = []
    monkeypatch.setattr(
        qa, "make_openai_client", lambda *a, **kw: _FakeClient(recorder)
    )
    idx = _sample_index()
    cfg = qa.QAConfig(
        api_base="http://fake/v1", model="fake-model", max_tokens=200, answer_language="zh"
    )
    session = qa.QASession(cfg, idx)
    return session, recorder


def test_prefix_is_byte_stable(fake_session):
    session, recorder = fake_session
    session.ask("第一个问题")
    session.ask("第二个问题")
    first_prefix = recorder[0]["messages"][0]["content"]
    second_prefix = recorder[1]["messages"][0]["content"]
    assert first_prefix == second_prefix
    assert session.mode == "full"
    assert "Briefing document" in first_prefix
    assert "Simplified Chinese" in first_prefix


def test_ask_streams_and_collects(fake_session):
    session, recorder = fake_session
    deltas: list[str] = []
    answer = session.ask("为什么用 320", on_delta=deltas.append)
    assert answer.text == "结论。\n- 要点一\n- 要点二"
    assert "".join(deltas) == answer.text
    assert answer.error == ""
    assert answer.cache_hit_tokens == 8000
    assert answer.prompt_tokens == 8123
    assert answer.ttft_ms > 0


def test_history_is_carried(fake_session):
    session, recorder = fake_session
    session.ask("第一问")
    session.ask("第二问")
    messages = recorder[-1]["messages"]
    roles = [m["role"] for m in messages]
    # system + (user, assistant) + 当前问题
    assert roles[0] == "system"
    assert roles.count("user") == 2
    assert messages[-1]["content"] == "第二问"
    assert messages[-2]["role"] == "assistant"


def test_reset_conversation(fake_session):
    session, recorder = fake_session
    session.ask("第一问")
    session.reset_conversation()
    session.ask("第二问")
    assert len(recorder[-1]["messages"]) == 2  # 只剩 system + 当前问题


def test_prewarm_sets_state(fake_session):
    session, recorder = fake_session
    result = session.prewarm()
    assert result["ok"] is True
    assert recorder[-1]["max_tokens"] == 1
    assert session.warm_state["ok"] is True
    assert session.warm_state["prefix_tokens"] > 0


def test_rag_mode_when_material_too_big(monkeypatch, tmp_path):
    recorder: list[dict] = []
    monkeypatch.setattr(qa, "make_openai_client", lambda *a, **kw: _FakeClient(recorder))
    idx = _sample_index()
    cfg = qa.QAConfig(api_base="http://fake/v1", model="m", max_context_tokens=10)
    session = qa.QASession(cfg, idx)
    assert session.mode == "rag"
    answer = session.ask("320 像素窗口")
    assert answer.mode == "rag"
    assert answer.sources, "检索模式应带出来源标记"
    user_msg = recorder[-1]["messages"][-1]["content"]
    assert "Excerpts" in user_msg and "Question:" in user_msg
    assert "【P" in user_msg  # 片段要带出处标记


def test_empty_question_is_rejected(fake_session):
    session, _ = fake_session
    answer = session.ask("   ")
    assert answer.error


def test_api_error_is_friendly(monkeypatch):
    class _Boom:
        def create(self, **kwargs):
            raise RuntimeError("Connection error.")

    client = type(
        "C", (), {"chat": type("Chat", (), {"completions": _Boom()})()}
    )()
    monkeypatch.setattr(qa, "make_openai_client", lambda *a, **kw: client)
    session = qa.QASession(qa.QAConfig(api_base="http://fake/v1", model="m"), _sample_index())
    answer = session.ask("会不会炸")
    assert answer.error
    assert "连不上" in answer.error


# ────────────────────────── 答案语言 ──────────────────────────

@pytest.mark.parametrize(
    "value,expected",
    [
        ("zh", "zh"),
        ("zh-CN", "zh"),
        ("cn", "zh"),
        ("中文", "zh"),
        ("en", "en"),
        ("EN-us", "en"),
        ("English", "en"),
        ("auto", "auto"),
        ("", "auto"),
        (None, "auto"),
        ("whatever", "auto"),
    ],
)
def test_normalize_answer_language(value, expected):
    assert qa.normalize_answer_language(value) == expected


def test_system_prompt_is_language_specific():
    en = qa.build_system_prompt("en")
    zh = qa.build_system_prompt("zh")
    auto = qa.build_system_prompt("auto")

    assert "Write the entire answer in English" in en
    assert '"Not covered by the briefing."' in en
    assert '"If pressed:"' in en
    assert "Simplified Chinese" in zh
    assert "资料未直接说明" in zh
    assert "same language" in auto
    # 三种语言的提示词必须互不相同，否则缓存会被错误复用
    assert len({en, zh, auto}) == 3


def test_rag_prompt_differs_but_keeps_language_rule():
    full = qa.build_system_prompt("en", rag=False)
    rag = qa.build_system_prompt("en", rag=True)
    assert full != rag
    assert "Write the entire answer in English" in rag
    assert "excerpts" in rag.lower()


def test_session_switches_answer_language(monkeypatch):
    recorder: list[dict] = []
    monkeypatch.setattr(qa, "make_openai_client", lambda *a, **kw: _FakeClient(recorder))
    session = qa.QASession(
        qa.QAConfig(api_base="http://fake/v1", model="m", answer_language="zh"),
        _sample_index(),
    )
    session.prewarm()
    assert session.warm_state["ok"] is True
    zh_prefix = session._prefix

    assert session.set_answer_language("en") is True
    assert session.cfg.answer_language == "en"
    assert session._prefix != zh_prefix
    assert "Write the entire answer in English" in session._prefix
    # 前缀变了，旧缓存作废
    assert session.warm_state["ok"] is False

    # 同语言重复设置是空操作
    assert session.set_answer_language("EN") is False


def test_config_normalizes_language_from_dict():
    cfg = qa.QAConfig.from_dict({"answer_language": "English", "mode": "FULL"})
    assert cfg.answer_language == "en"
    assert cfg.mode == "full"


# ────────────────────────── 界面辅助函数 ──────────────────────────

def test_render_answer_marks_conclusion_and_bullets():
    from qa_window import _render_answer

    html_out = _render_answer("结论一句话。\n- 要点甲\n- 要点乙\n若被追问：还有一句")
    assert "结论一句话。" in html_out
    assert "<li" in html_out
    assert "若被追问" in html_out
    assert html_out.count("<li") == 2


def test_render_answer_english_followup():
    from qa_window import _render_answer

    html_out = _render_answer(
        "AF scores 0.9873, up 0.0036 over AD.\n- AF total 0.987323 【Sec. 14】\n"
        "- AD total 0.983710 【Sec. 14】\nIf pressed: the gain is mainly in small "
        "and medium regions."
    )
    assert html_out.count("<li") == 2
    # 「If pressed」不应被当成要点
    assert "If pressed" in html_out
    assert "<li style=\"margin:2px 0;line-height:1.5\">If pressed" not in html_out


def test_render_answer_mixed_language_followup():
    from qa_window import _render_answer

    assert _render_answer("结论。\n- 甲\nFollow-up: 一句话") .count("<li") == 1


def test_render_answer_escapes_html():
    from qa_window import _render_answer

    out = _render_answer("<script>x</script>\n- a<b")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


@pytest.mark.parametrize(
    "text,expected",
    [
        ("为什么改用 320 像素？", True),
        ("Why did you use 320 px?", True),
        ("好，我们休息一下", False),
        ("what about the loss function", True),
        ("", False),
        ("嗯", False),
    ],
)
def test_looks_like_question(text, expected):
    from qa_window import _looks_like_question

    assert _looks_like_question(text) is expected


# ────────────────────────── 设置里的模型条目 ──────────────────────────

def _settings_with_models(tmp_path):
    path = tmp_path / "user_settings.json"
    path.write_text(
        json.dumps(
            {
                "models": [
                    {"name": "大肥鱼", "model": "deepseek-flash", "api_base": "https://a.example/v1"},
                    {"name": "Gemini 4 Neon", "model": "gemini-4-neon",
                     "api_base": "https://g.example/v1beta/openai/"},
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


def test_find_saved_model_by_id_and_name(tmp_path):
    path = _settings_with_models(tmp_path)
    assert qa._find_saved_model(path, "gemini-4-neon")["api_base"].startswith("https://g.")
    assert qa._find_saved_model(path, "Gemini")["name"] == "Gemini 4 Neon"
    assert qa._find_saved_model(path, "NO-SUCH") is None
    assert qa._find_saved_model(path, "") is None


def test_cli_use_model_applies_entry(tmp_path, capsys):
    material = tmp_path / "deck.txt"
    material.write_text("===== PAGE 1 / 1 =====\n1 概述\nAF 开发 Score 0.987。", encoding="utf-8")
    settings = _settings_with_models(tmp_path)
    config = Path(__file__).resolve().parents[1] / "config.yaml"

    code = qa.main([
        "--material", str(material),
        "--use-model", "gemini-4-neon",
        "--config", str(config),
        "--settings", str(settings),
        "--stats",
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "gemini-4-neon" in out
    assert "https://g.example" in out


def test_cli_use_model_unknown_returns_2(tmp_path, capsys):
    material = tmp_path / "deck.txt"
    material.write_text("x", encoding="utf-8")
    settings = _settings_with_models(tmp_path)
    config = Path(__file__).resolve().parents[1] / "config.yaml"
    code = qa.main([
        "--material", str(material),
        "--use-model", "不存在的模型",
        "--config", str(config),
        "--settings", str(settings),
        "--stats",
    ])
    assert code == 2
    assert "没在 user_settings.json 里找到模型" in capsys.readouterr().out


# ────────────────────────── pptx（幻灯片当资料） ──────────────────────────

def _make_pptx(path, slides: dict) -> "Path":
    """手工拼一个只含 ppt/slides/slideN.xml 的 pptx，够 _pptx_to_text 用。"""
    with zipfile.ZipFile(path, "w") as zf:
        for number, lines in slides.items():
            paras = "".join(
                f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines
            )
            zf.writestr(
                f"ppt/slides/slide{number}.xml",
                f'<p:sld><p:cSld><p:spTree><p:sp><p:txBody>{paras}'
                f"</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
            )
    return path


def test_pptx_extracts_slides_with_page_markers(tmp_path):
    deck = _make_pptx(
        tmp_path / "deck.pptx",
        {1: ["CS4487 / GROUP 2", "AI-Edited Image Localization"],
         2: ["SCRATCH MODELS", "0.40724"]},
    )
    text = qa._pptx_to_text(deck)
    assert "===== PAGE 1 / 2 =====" in text
    assert "===== PAGE 2 / 2 =====" in text
    assert "AI-Edited Image Localization" in text
    assert "0.40724" in text


def test_pptx_slides_sorted_numerically(tmp_path):
    """slide10 不能排在 slide2 前面，页码用真实幻灯片号。"""
    deck = _make_pptx(
        tmp_path / "deck.pptx",
        {1: ["one"], 2: ["two"], 10: ["ten"]},
    )
    text = qa._pptx_to_text(deck)
    assert text.index("two") < text.index("ten")
    assert "===== PAGE 10 / 10 =====" in text


def test_pptx_feeds_material_index_with_pages(tmp_path):
    deck = _make_pptx(
        tmp_path / "deck.pptx",
        {1: ["标题页", "任务是在原分辨率上预测被 AI 编辑的像素"],
         2: ["结果", "AF 0.987323"]},
    )
    index, warnings = qa.load_material_index([str(deck)])
    assert warnings == []
    assert index.stats()["pages"] == 2
    hits = index.search("AF 的分数", k=2, neighbors=0)
    assert hits and any(b.page == 2 for b in hits)


def test_pptx_wins_over_pdf_for_same_deck(tmp_path):
    """同一份稿子的 pptx / pdf 只取一份，pptx 优先（断行更干净）。"""
    _make_pptx(tmp_path / "deck.pptx", {1: ["slide text"]})
    (tmp_path / "deck.pdf").write_bytes(b"%PDF-1.4 fake")
    files, _ = qa._resolve_material_files([str(tmp_path)])
    assert [f.name for f in files] == ["deck.pptx"]
