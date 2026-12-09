"""
qa_assistant.py — 汇报问答引擎（LiveTranslate「汇报问答」模式的后端）

目标：汇报结束后被提问时，几秒内给出一段可以照读的中文答案。

三个关键设计
------------
1. **资料预载 + 前缀缓存（prefix cache）**
   汇报全文（Word/PDF/TXT/Markdown）在启动时一次性拼进 system 消息，之后每次
   提问只在末尾追加一小段 user 消息。因为前缀逐字节不变，服务端可以复用 KV：

   * DeepSeek 官方 API          —— 自动 context cache（命中价 1/10，首字显著更快）
   * LM Studio / llama.cpp      —— prompt cache 自动复用相同前缀
   * vLLM / SGLang              —— 需要 --enable-prefix-caching
   * Ollama                     —— 自动复用

   `prewarm()` 会先发一个 max_tokens=1 的请求把缓存建好，同时把 TLS 连接热身，
   这样真正提问时只剩解码时间（首字通常 0.3~1.5s）。

2. **检索兜底（RAG）**
   资料超过上下文预算时（默认 40k tokens）自动切成 BM25 检索 top-k 片段，
   只把相关几段送进模型，避免爆上下文或首字变慢。

3. **短答格式**
   提示词强制「首行一句话结论 → 2~4 条要点（带页码）→ 可选『若被追问』」，
   屏幕上一出现第一行就能开口，不用等整段生成完。

本模块不依赖 Qt，可以命令行单独跑（方便预先验证资料与答题质量）：

    python qa_assistant.py --material "C:\\path\\to\\Project" --stats
    python qa_assistant.py --material "..." --prewarm
    python qa_assistant.py --material "..." --ask "为什么用 320 像素原尺寸训练？"
    python qa_assistant.py --material "..." --interactive
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger("LiveTranslate.QA")

# 直接复用翻译通道已经调好的 OpenAI 兼容客户端与"关思考"逻辑，
# 避免出现第二个 API 适配层。
from translator import make_openai_client, resolve_thinking_style, thinking_disable_body


# ────────────────────────────── 资料载入 ──────────────────────────────

_TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".rst", ".csv", ".log"}
_SUPPORTED_SUFFIXES = _TEXT_SUFFIXES | {".docx", ".pptx", ".pdf"}

_PAGE_RE = re.compile(r"^[=\s]*PAGE\s+(\d+)\s*/\s*(\d+)[=\s]*$", re.M | re.I)
# 章节标题形如「6 原尺寸取证网络」：编号后必须跟空白（不能用点），否则
# 表格里的「0.94445」这类数字会被误判成标题，把上下文切碎。
_HEADING_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2})*)[\s　]+(\S.{0,50})$")
_PROSE_TAIL = ("。", "，", "？", "！", "；", "：", "、", ".", ",", ";", "?")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-/]*")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数（中文约 0.7 token/字，英文约 0.26 token/字符）。

    不追求精确：只用于决定「整篇塞进上下文」还是「切片段检索」。
    实际用量每次请求后都会用服务端返回的 usage 校正。
    """
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return int(cjk * 0.72 + other * 0.28) + 1


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _docx_to_text(path: Path) -> str:
    """从 .docx 抽正文（不依赖 python-docx：直接解 zip 读 XML）。

    按文档顺序输出段落与表格单元格，表格每行单独成行并保留 ` | ` 分隔，
    这样"结果表"里的数字还能被检索到。
    """
    with zipfile.ZipFile(path) as zf:
        try:
            xml = zf.read("word/document.xml").decode("utf-8", errors="replace")
        except KeyError:
            return ""

    out: list[str] = []
    # 段落结束、表格行结束、单元格结束都当作分隔符，保留阅读顺序
    for chunk in re.split(r"</w:p>|</w:tr>", xml):
        cells: list[str] = []
        for cell in re.split(r"</w:tc>", chunk):
            texts = re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", cell, re.S)
            if texts:
                text = _unescape_xml("".join(texts)).strip()
                if text:
                    cells.append(text)
        if cells:
            out.append(" | ".join(cells) if len(cells) > 1 else cells[0])
    return "\n".join(out)


def _unescape_xml(s: str) -> str:
    return (
        s.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .replace("&amp;", "&")
    )


def _pptx_to_text(path: Path) -> str:
    """从 .pptx 抽每页文字（同样不依赖 python-pptx）。

    按 slideN.xml 的**数字**顺序排（slide10 不能排在 slide2 前面），
    每个幻灯片输出一个 `===== PAGE n / m =====` 标记，这样答案能引用【P7】。
    纯图片的幻灯片没有文字，标记会跳过，但页码保持和 PowerPoint 一致。
    """
    with zipfile.ZipFile(path) as zf:
        names = [
            n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)
        ]
        if not names:
            return ""
        nums = {n: int(re.search(r"slide(\d+)\.xml", n).group(1)) for n in names}
        names.sort(key=lambda n: nums[n])
        # 页码用真实幻灯片号（删过页也不会错位），分母取最大页号
        total = max(nums.values())
        blocks: list[str] = []
        for name in names:
            number = nums[name]
            xml = zf.read(name).decode("utf-8", errors="replace")
            lines: list[str] = []
            # <a:p> 是段落，<a:t> 是文字片段；表格单元格也是 <a:t>，顺序即阅读顺序
            for para in re.split(r"</a:p>", xml):
                texts = re.findall(r"<a:t(?:\s[^>]*)?>(.*?)</a:t>", para, re.S)
                if not texts:
                    continue
                text = _unescape_xml("".join(texts)).strip()
                if text:
                    lines.append(text)
            if lines:
                blocks.append(f"===== PAGE {number} / {total} =====\n" + "\n".join(lines))
        return "\n\n".join(blocks)


def _pdf_to_text(path: Path) -> str:
    """PDF 抽文本。优先 pypdf / PyPDF2（若已安装），否则抛出可读的错误。"""
    for module_name in ("pypdf", "PyPDF2"):
        try:
            module = __import__(module_name)
        except ImportError:
            continue
        reader = module.PdfReader(str(path))
        pages = []
        for i, page in enumerate(reader.pages, 1):
            try:
                text = page.extract_text() or ""
            except Exception:  # 单页损坏不该让整篇失效
                text = ""
            pages.append(f"===== PAGE {i} / {len(reader.pages)} =====\n{text.strip()}")
        return "\n\n".join(pages)
    raise RuntimeError(
        "读取 PDF 需要 pypdf（pip install pypdf），"
        "或先用 Word/文本版本，或把 PDF 另存为 .txt"
    )


def load_document(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return _docx_to_text(path)
    if suffix == ".pptx":
        return _pptx_to_text(path)
    if suffix == ".pdf":
        return _pdf_to_text(path)
    if suffix in _TEXT_SUFFIXES:
        return _read_text(path)
    return ""


def _resolve_material_files(paths: Iterable[str | Path]) -> tuple[list[Path], list[str]]:
    """把配置里的文件/文件夹展开成文件列表，并做同源去重。

    去重规则（针对"同一份资料有 docx + pdf + 抽好的 _extracted.txt"的情况，
    否则同样的内容会被塞两遍，前缀翻倍、首字变慢）：
      * 同目录下同名（忽略 `_` 前缀）的多个文件只保留一份，
        优先级 docx > pptx > pdf > txt（pptx 抽出来的断行比 pdf 干净）；
      * 以下划线开头的中间文件（_extracted.txt 等）默认跳过。
    """
    files: list[Path] = []
    warnings: list[str] = []
    for raw in paths:
        if not raw:
            continue
        p = Path(str(raw)).expanduser()
        if not p.exists():
            warnings.append(f"资料路径不存在：{p}")
            continue
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in _SUPPORTED_SUFFIXES:
                    if child.name.startswith("_") or child.name.startswith("~$"):
                        continue
                    files.append(child)
        elif p.suffix.lower() in _SUPPORTED_SUFFIXES:
            files.append(p)
        else:
            warnings.append(f"不支持的资料格式：{p.name}")

    priority = {".docx": 0, ".pptx": 1, ".pdf": 2, ".txt": 3, ".md": 3, ".markdown": 3}
    chosen: dict[tuple[str, str], Path] = {}
    for f in files:
        stem = f.stem.lstrip("_").lower()
        key = (str(f.parent).lower(), stem)
        prev = chosen.get(key)
        if prev is None or priority.get(f.suffix.lower(), 9) < priority.get(
            prev.suffix.lower(), 9
        ):
            chosen[key] = f
    return list(chosen.values()), warnings


@dataclass
class MaterialBlock:
    """一段可检索的资料。page > 0 时表示有明确页码，便于答案里标 [P7]。"""

    text: str
    page: int = 0
    heading: str = ""
    tokens: int = 0
    index: int = 0

    @property
    def label(self) -> str:
        if self.page:
            return f"P{self.page}"
        return self.heading or f"§{self.index + 1}"


class _BM25:
    """极简 BM25。语料是单篇长文档切出来的块，k1/b 用通用值即可。"""

    def __init__(self, docs: list[list[str]], k1: float = 1.2, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.docs = docs
        self.doc_len = [len(d) for d in docs]
        self.avg_len = (sum(self.doc_len) / len(docs)) if docs else 0.0
        self.df: dict[str, int] = {}
        for d in docs:
            for t in set(d):
                self.df[t] = self.df.get(t, 0) + 1
        self.n = len(docs)
        # 预建词频，避免每次查询重复统计
        self.tf: list[dict[str, int]] = []
        for d in docs:
            counts: dict[str, int] = {}
            for t in d:
                counts[t] = counts.get(t, 0) + 1
            self.tf.append(counts)

    def scores(self, query_tokens: list[str]) -> list[float]:
        import math

        if not self.docs:
            return []
        idf = {}
        for t in set(query_tokens):
            df = self.df.get(t, 0)
            idf[t] = math.log(1 + (self.n - df + 0.5) / (df + 0.5))
        out = [0.0] * self.n
        for i in range(self.n):
            dl = self.doc_len[i] or 1
            norm = self.k1 * (1 - self.b + self.b * dl / (self.avg_len or 1))
            s = 0.0
            for t in query_tokens:
                f = self.tf[i].get(t)
                if f:
                    s += idf[t] * (f * (self.k1 + 1)) / (f + norm)
            out[i] = s
        return out


def _tokenize(text: str) -> list[str]:
    """中英混合分词：英文/数字按词，中文按 2-gram（够用且无需分词库）。"""
    tokens: list[str] = []
    for m in _WORD_RE.finditer(text):
        w = m.group(0).lower()
        if len(w) >= 2:
            tokens.append(w)
    for m in _CJK_RUN_RE.finditer(text):
        run = m.group(0)
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _looks_like_heading(line: str) -> bool:
    """判断一行是不是章节小标题（用于给片段标 label，也用于避免把表格数字当标题）。"""
    if len(line) > 42:
        return False
    if line.startswith("#"):
        return True
    m = _HEADING_RE.match(line)
    if not m:
        return False
    title = m.group(2).strip()
    if len(title) < 2:
        return False
    # 句子式长标题（带句读且超过 20 字）多半是正文
    if len(title) > 20 and line.endswith(_PROSE_TAIL):
        return False
    return True


class MaterialIndex:
    """汇报资料的全文 + 可检索分块。"""

    def __init__(self, chunk_chars: int = 900):
        self.chunk_chars = chunk_chars
        self.blocks: list[MaterialBlock] = []
        self.documents: list[str] = []
        self._bm25: _BM25 | None = None
        self.text: str = ""

    # ---- 构建 ----
    def add_text(self, name: str, text: str):
        text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            return
        self.documents.append(name)
        if self.text:
            self.text += "\n\n"
        if _PAGE_RE.search(text):
            self.text += text  # 已经带页码标记
        else:
            # 没页码：把文件名当作章节名，答案里用 [§文件名] 引用
            self.text += f"===== 资料：{name} =====\n{text}"
        self._chunk(text)

    def _chunk(self, text: str):
        marks = list(_PAGE_RE.finditer(text))
        if marks:
            for i, m in enumerate(marks):
                start = m.end()
                end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
                body = text[start:end].strip()
                if body:
                    self._chunk_body(body, page=int(m.group(1)))
        else:
            self._chunk_body(text, page=0)

    def _chunk_body(self, body: str, page: int):
        heading = ""
        buf: list[str] = []
        size = 0

        def flush():
            nonlocal buf, size
            if buf:
                chunk = "\n".join(buf).strip()
                if chunk:
                    self.blocks.append(
                        MaterialBlock(
                            text=chunk,
                            page=page,
                            heading=heading,
                            tokens=estimate_tokens(chunk),
                            index=len(self.blocks),
                        )
                    )
            buf = []
            size = 0

        for raw_line in body.split("\n"):
            line = raw_line.rstrip()
            stripped = line.strip()
            if not stripped:
                continue
            if _looks_like_heading(stripped):
                flush()
                heading = stripped.lstrip("#").strip()
            if size + len(stripped) > self.chunk_chars:
                flush()
            buf.append(stripped)
            size += len(stripped) + 1
        flush()

    def build(self):
        # 标题也进索引：问「训练与推理的区别」时，章节名能把它抬上来
        self._bm25 = _BM25(
            [_tokenize(f"{b.heading}\n{b.text}") for b in self.blocks]
        )
        log.info(
            "QA 资料就绪：%d 个文件，%d 个片段，%d 字，约 %d tokens",
            len(self.documents),
            len(self.blocks),
            len(self.text),
            self.total_tokens,
        )
        return self

    # ---- 查询 ----
    @property
    def total_tokens(self) -> int:
        return estimate_tokens(self.text)

    def stats(self) -> dict:
        pages = {b.page for b in self.blocks if b.page}
        return {
            "documents": list(self.documents),
            "chars": len(self.text),
            "tokens": self.total_tokens,
            "blocks": len(self.blocks),
            "pages": max(pages) if pages else 0,
        }

    def search(self, query: str, k: int = 6, neighbors: int = 1) -> list[MaterialBlock]:
        """返回与问题最相关的若干片段（含相邻片段，保证上下文完整）。"""
        if self._bm25 is None or not self.blocks:
            return []
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []
        scores = self._bm25.scores(q_tokens)
        # 问题里的原样短语命中额外加分（"320 像素"这类关键词往往决定性）
        compact = re.sub(r"\s+", "", query)
        q_set = set(q_tokens)
        for i, b in enumerate(self.blocks):
            body = re.sub(r"\s+", "", b.text)
            if len(compact) >= 4 and compact in body:
                scores[i] += 3.0
            elif len(compact) >= 4:
                for word in _WORD_RE.findall(compact):
                    if len(word) >= 2 and word in body:
                        scores[i] += 0.8
            if b.heading:
                overlap = len(set(_tokenize(b.heading)) & q_set)
                scores[i] += 0.25 * min(overlap, 8)
            # 片段对问题的「覆盖度」：只命中一两个高频二字切片的片段不算相关
            if scores[i] > 0 and q_set:
                cover = len(q_set & set(_tokenize(b.text))) / len(q_set)
                scores[i] *= 0.4 + 0.6 * cover
            # 过短的片段（表格数值的碎片）缺少上下文，降权
            if len(b.text) < 120:
                scores[i] *= 0.7
        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        picked: list[int] = []
        for i in order[:k]:
            if scores[i] <= 0:
                break
            picked.append(i)
        if not picked:
            return []
        keep: set[int] = set()
        for i in picked:
            for j in range(i - neighbors, i + neighbors + 1):
                if 0 <= j < len(self.blocks):
                    keep.add(j)
        return [self.blocks[j] for j in sorted(keep)]


def load_material_index(
    paths: Iterable[str | Path], chunk_chars: int = 700
) -> tuple[MaterialIndex, list[str]]:
    files, warnings = _resolve_material_files(paths)
    index = MaterialIndex(chunk_chars=chunk_chars)
    for f in files:
        try:
            text = load_document(f)
        except Exception as e:  # 单个文件失败不影响其它资料
            warnings.append(f"读取失败 {f.name}：{e}")
            continue
        if not text.strip():
            warnings.append(f"没有取到文本：{f.name}")
            continue
        index.add_text(f.name, text)
    index.build()
    return index, warnings


# ────────────────────────────── 提示词 ──────────────────────────────
#
# 回答语言通过「语言规则」注入同一条模板，这样前缀结构固定（缓存友好），
# 切语言只需要重建前缀并重新预热一次。

_ANSWER_STYLES = {
    "zh": {
        "language_rule": "Write the entire answer in Simplified Chinese.",
        "length_rule": (
            "The conclusion must fit one line of at most 40 Chinese characters; "
            "each bullet at most 45 characters."
        ),
        "not_covered": '"资料未直接说明" (verbatim, in Chinese)',
        "followup_rule": 'start it with "若被追问：" followed by one sentence.',
    },
    "en": {
        "language_rule": (
            "Write the entire answer in English. The briefing document is in Chinese: "
            "translate and paraphrase it faithfully — do not leave Chinese sentences in "
            "the answer except for a short quoted term when it matters."
        ),
        "length_rule": (
            "At most 20 words for the conclusion and 30 words per bullet, so it can be "
            "said out loud in one breath."
        ),
        "not_covered": '"Not covered by the briefing."',
        "followup_rule": 'start it with "If pressed:" followed by one sentence.',
    },
    "auto": {
        "language_rule": (
            "Answer in the same language the question is asked in — Chinese question, "
            "Chinese answer; English question, English answer. The briefing document is "
            "in Chinese, so translate faithfully when answering in English."
        ),
        "length_rule": (
            "Keep it sayable in one breath: at most 40 Chinese characters or 20 words for "
            "the conclusion, and 45 characters or 30 words per bullet."
        ),
        "not_covered": (
            '"资料未直接说明" for a Chinese question, '
            '"Not covered by the briefing." for an English one'
        ),
        "followup_rule": (
            'start it with "若被追问：" for a Chinese answer or "If pressed:" for an '
            "English one, followed by one sentence."
        ),
    },
}

_FULL_TEMPLATE = """You are the Q&A assistant for the CS4487 project defence. \
The briefing document below is your only source of truth.

{language_rule}

Citation rules:
- If the document uses page markers like 【P7】, cite as 【P7】.
- Otherwise cite by section, e.g. 【Sec. 6】 or the section title in its original wording.

Answer rules (mandatory):
1. First line: a one-sentence conclusion ready to be read aloud. {length_rule} \
Never start with "According to the briefing" and never restate the question.
2. Then 2-4 bullet lines starting with "- ", one per line, each carrying its source.
3. Reproduce every number exactly as written. Never round, estimate, or invent a number. \
Keep proper nouns and technical terms unchanged (DINOv3, LoRA, IoU, BCE, ...).
4. If the document truly does not cover the question, the first line must be exactly \
{not_covered}, and the next line gives the closest related fact in one sentence.
5. Optional final line: {followup_rule}

Do not use Markdown headings or tables.

Briefing document
────────────────────
"""

_RAG_TEMPLATE = """You are the Q&A assistant for the CS4487 project defence. \
Answer only from the document excerpts given in each message; the bracketed markers \
(e.g. 【P7】 or a section title) are the citation targets. Never invent numbers.

{language_rule}

Answer rules (mandatory):
1. First line: a one-sentence conclusion ready to be read aloud. {length_rule} \
Never start with "According to the briefing" and never restate the question.
2. Then 2-4 bullet lines starting with "- ", one per line, each carrying its source marker.
3. Reproduce every number exactly as written.
4. If the excerpts do not cover the question, the first line must be exactly {not_covered}, \
and the next line gives the closest related fact.
5. Optional final line: {followup_rule}

Do not use Markdown headings or tables.
"""


def normalize_answer_language(value: str | None) -> str:
    """把配置/界面的各种写法收敛成 zh / en / auto。"""
    text = str(value or "").strip().lower().replace("_", "-")
    if text in ("zh", "zh-cn", "zh-hans", "cn", "chinese", "中文"):
        return "zh"
    if text in ("en", "en-us", "en-gb", "english", "英文"):
        return "en"
    return "auto"


def build_system_prompt(language: str = "zh", rag: bool = False) -> str:
    """按答案语言 + 取词模式生成 system 提示词（同一语言下逐字节稳定）。"""
    style = _ANSWER_STYLES[normalize_answer_language(language)]
    template = _RAG_TEMPLATE if rag else _FULL_TEMPLATE
    return template.format(**style)


# 兼容旧调用方（以及早期版本写进日志/文档的名字）
SYSTEM_PROMPT = build_system_prompt("zh", rag=False)
SYSTEM_PROMPT_RAG = build_system_prompt("zh", rag=True)


@dataclass
class QAConfig:
    """问答引擎配置。字段与 config.yaml 的 `qa:` 段一一对应。"""

    api_base: str = "http://127.0.0.1:1234/v1"
    api_key: str = "not-needed"
    model: str = "local-model"
    proxy: str = "none"
    timeout: float = 30.0
    max_tokens: int = 420
    temperature: float = 0.25
    historical_turns: int = 2  # 带上最近几轮问答，防止重复解释
    max_context_tokens: int = 40000  # 超过就切检索模式
    rag_top_k: int = 6
    rag_neighbors: int = 1
    mode: str = "auto"  # auto | full | rag
    answer_language: str = "zh"  # zh | en | auto（跟随提问语言）
    thinking_style: str = "auto"
    extra_body: dict = field(default_factory=dict)

    def __post_init__(self):
        self.mode = str(self.mode or "auto").lower()
        self.answer_language = normalize_answer_language(self.answer_language)

    @classmethod
    def from_dict(cls, data: dict | None) -> "QAConfig":
        data = dict(data or {})
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {k: v for k, v in data.items() if k in known and v is not None}
        return cls(**clean)


# ────────────────────────────── 会话 ──────────────────────────────

@dataclass
class Answer:
    text: str = ""
    mode: str = "full"
    ttft_ms: float = 0.0
    total_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    sources: list[str] = field(default_factory=list)
    error: str = ""

    def summary(self) -> str:
        if self.error:
            return f"失败：{self.error}"
        parts = [f"首字 {self.ttft_ms / 1000:.2f}s", f"完成 {self.total_ms / 1000:.2f}s"]
        if self.prompt_tokens:
            parts.append(f"输入 {self.prompt_tokens}tok")
        if self.cache_hit_tokens:
            parts.append(f"缓存命中 {self.cache_hit_tokens}tok")
        return " · ".join(parts)


class QASession:
    """一次「载入资料 → 预热 → 连续提问」的会话。线程安全（串行提问）。"""

    def __init__(self, cfg: QAConfig, material: MaterialIndex | None = None):
        self.cfg = cfg
        self.material = material or MaterialIndex()
        self._client = make_openai_client(
            cfg.api_base, cfg.api_key, cfg.proxy, timeout=cfg.timeout
        )
        # 问答要的是"要么立刻答、要么立刻报错"，不能让 SDK 的重试把失败拖成十几秒
        try:
            self._client = self._client.with_options(
                max_retries=0, timeout=cfg.timeout
            )
        except Exception:
            log.debug("QA：客户端不支持 with_options，沿用默认重试策略")
        self._thinking_style = resolve_thinking_style(
            cfg.thinking_style, cfg.api_base, cfg.model
        )
        self._history: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._prefix = ""
        self._mode = "full"
        self._warm_at = 0.0
        self._warm_seconds = 0.0
        self._warm_ok = False
        self.rebuild_prefix()

    # ---- 前缀 ----
    @property
    def mode(self) -> str:
        return self._mode

    @property
    def prefix_tokens(self) -> int:
        return estimate_tokens(self._prefix)

    @property
    def warm_state(self) -> dict:
        return {
            "ok": self._warm_ok,
            "seconds": self._warm_seconds,
            "at": self._warm_at,
            "prefix_tokens": self.prefix_tokens,
            "mode": self._mode,
        }

    def rebuild_prefix(self):
        """按资料体量决定「整篇塞进去」还是「检索片段」，并冻结 system 前缀。

        前缀必须逐字节稳定，否则每次提问都要重新 prefill（25k tokens 的 prefill
        在 API 上要十几秒，缓存命中后只要几百毫秒）。
        """
        want = (self.cfg.mode or "auto").lower()
        tokens = self.material.total_tokens
        if want == "full":
            self._mode = "full" if tokens else "rag"
        elif want == "rag":
            self._mode = "rag"
        else:
            self._mode = "full" if 0 < tokens <= self.cfg.max_context_tokens else "rag"

        prompt = build_system_prompt(self.cfg.answer_language, rag=self._mode == "rag")
        if self._mode == "full" and tokens:
            self._prefix = (
                prompt + self.material.text + "\n────────────────────\n(End of briefing document)\n"
            )
        else:
            self._prefix = prompt
        self._warm_ok = False

    def set_answer_language(self, language: str):
        """切换答案语言：重建前缀（内容变了，缓存必须重新预热）。"""
        language = normalize_answer_language(language)
        if language == self.cfg.answer_language:
            return False
        self.cfg.answer_language = language
        self.rebuild_prefix()
        log.info("QA 答案语言切换为 %s，前缀已重建（需重新预热）", language)
        return True

    # ---- 消息组装 ----
    def _build_messages(
        self, question: str, context_blocks: list[MaterialBlock] | None = None
    ) -> list[dict]:
        messages = [{"role": "system", "content": self._prefix}]
        if self.cfg.historical_turns > 0:
            for prev_q, prev_a in self._history[-self.cfg.historical_turns :]:
                messages.append({"role": "user", "content": prev_q})
                messages.append({"role": "assistant", "content": prev_a})
        if context_blocks:
            ctx = "\n\n".join(f"【{b.label}】{b.text}" for b in context_blocks)
            messages.append(
                {
                    "role": "user",
                    "content": f"Excerpts:\n{ctx}\n\nQuestion: {question.strip()}",
                }
            )
        else:
            messages.append({"role": "user", "content": question.strip()})
        return messages

    def _request_kwargs(self, messages: list[dict], max_tokens: int, stream: bool):
        kwargs = dict(
            model=self.cfg.model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=self.cfg.temperature,
            stream=stream,
        )
        extra = dict(self.cfg.extra_body or {})
        disable = thinking_disable_body(self._thinking_style)
        if disable:
            extra.update(disable)
        if stream:
            extra.setdefault("stream_options", {"include_usage": True})
        if extra:
            kwargs["extra_body"] = extra
        return kwargs

    def _create(self, messages: list[dict], max_tokens: int, stream: bool):
        """带降级的请求：某些服务端会拒绝未知参数（extra_body），失败后去掉重试一次。"""
        kwargs = self._request_kwargs(messages, max_tokens, stream)
        try:
            return self._client.chat.completions.create(**kwargs)
        except Exception as e:
            status = getattr(e, "status_code", None)
            if "extra_body" in kwargs and status in (400, 404, 422):
                log.warning("QA：服务端拒绝了附加参数(%s)，去掉 extra_body 重试", e)
                kwargs.pop("extra_body")
                return self._client.chat.completions.create(**kwargs)
            raise

    # ---- 预热 ----
    def prewarm(self, timeout: float | None = None) -> dict:
        """发一个极短请求，把服务端前缀缓存和连接都建好。"""
        if not self._prefix:
            return {"ok": False, "error": "没有载入资料", "seconds": 0.0}
        t0 = time.perf_counter()
        try:
            resp = self._create(
                self._build_messages("预热", None), max_tokens=1, stream=False
            )
            elapsed = time.perf_counter() - t0
            usage = getattr(resp, "usage", None)
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            hit = _cache_hit_tokens(usage)
            with self._lock:
                self._warm_ok = True
                self._warm_seconds = elapsed
                self._warm_at = time.time()
            log.info(
                "QA 预热完成：%.2fs，输入 %d tokens，缓存命中 %d",
                elapsed,
                prompt_tokens,
                hit,
            )
            return {
                "ok": True,
                "seconds": elapsed,
                "prompt_tokens": prompt_tokens,
                "cache_hit_tokens": hit,
            }
        except Exception as e:
            elapsed = time.perf_counter() - t0
            with self._lock:
                self._warm_ok = False
            log.warning("QA 预热失败（%.2fs）：%s", elapsed, e)
            return {"ok": False, "error": str(e), "seconds": elapsed}

    # ---- 提问 ----
    def ask(
        self,
        question: str,
        on_delta: Callable[[str], None] | None = None,
        cancel: threading.Event | None = None,
        short: bool = False,
    ) -> Answer:
        """问一个问题。`on_delta` 会在每个流式片段到达时被调用（在工作线程里）。"""
        question = (question or "").strip()
        ans = Answer(mode=self._mode)
        if not question:
            ans.error = "问题为空"
            return ans

        blocks: list[MaterialBlock] = []
        if self._mode == "rag":
            blocks = self.material.search(
                question, k=self.cfg.rag_top_k, neighbors=self.cfg.rag_neighbors
            )
            ans.sources = [b.label for b in blocks]
        messages = self._build_messages(question, blocks)
        max_tokens = 160 if short else self.cfg.max_tokens

        t0 = time.perf_counter()
        first_at = None
        pieces: list[str] = []
        try:
            stream = self._create(messages, max_tokens=max_tokens, stream=True)
            usage = None
            for event in stream:
                if cancel is not None and cancel.is_set():
                    log.info("QA 已取消：%s", question[:40])
                    break
                if getattr(event, "usage", None):
                    usage = event.usage
                choices = getattr(event, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                piece = getattr(delta, "content", None) if delta else None
                if not piece:
                    continue
                if first_at is None:
                    first_at = time.perf_counter()
                pieces.append(piece)
                if on_delta is not None:
                    try:
                        on_delta(piece)
                    except Exception:  # UI 回调异常不应打断生成
                        log.debug("QA on_delta 回调异常", exc_info=True)
            _close_stream(stream)
        except Exception as e:
            log.error("QA 请求失败：%s", e, exc_info=True)
            ans.error = _friendly_error(e)
            ans.total_ms = (time.perf_counter() - t0) * 1000
            return ans

        ans.text = "".join(pieces).strip()
        ans.total_ms = (time.perf_counter() - t0) * 1000
        ans.ttft_ms = ((first_at - t0) * 1000) if first_at else ans.total_ms
        if usage is not None:
            ans.prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            ans.completion_tokens = getattr(usage, "completion_tokens", 0) or 0
            ans.cache_hit_tokens = _cache_hit_tokens(usage)
            ans.cache_miss_tokens = getattr(usage, "prompt_cache_miss_tokens", 0) or 0
        if ans.text and not ans.error:
            with self._lock:
                self._history.append((question, ans.text))
                if len(self._history) > 8:
                    self._history = self._history[-8:]
        log.info(
            "QA 回答完成：首字 %.0fms，总计 %.0fms，输入 %d，命中 %d",
            ans.ttft_ms,
            ans.total_ms,
            ans.prompt_tokens,
            ans.cache_hit_tokens,
        )
        return ans

    def reset_conversation(self):
        with self._lock:
            self._history.clear()


def _cache_hit_tokens(usage) -> int:
    """DeepSeek 用 prompt_cache_hit_tokens，部分服务端用 cached_tokens。"""
    if usage is None:
        return 0
    for attr in ("prompt_cache_hit_tokens", "cache_read_input_tokens"):
        value = getattr(usage, attr, None)
        if isinstance(value, int) and value > 0:
            return value
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        for attr in ("cached_tokens", "cache_read"):
            value = getattr(details, attr, None)
            if isinstance(value, int) and value > 0:
                return value
    return 0


def _close_stream(stream):
    close = getattr(stream, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _friendly_error(e: Exception) -> str:
    name = type(e).__name__
    text = str(e)
    low = text.lower()
    if "Connection" in name or "APIConnection" in name or "Connect" in text:
        return f"连不上模型服务（检查 api_base 与网络）：{text[:120]}"
    if "Timeout" in name:
        return "模型服务超时（资料前缀较长时，首次请先预热）"
    # 各家措辞不同："Please pass a valid API key"（Gemini）/"Incorrect API key"（OpenAI）
    if any(k in low for k in ("invalid api key", "incorrect api key", "valid api key",
                              "missing credentials", "unauthorized", "api key not valid")):
        return "API Key 无效或未配置：到 设置 → 翻译模型 里编辑该模型，填入自己的 Key"
    if "401" in text or "403" in text or "Authentication" in name:
        return "API Key 无效或未配置：到 设置 → 翻译模型 里编辑该模型，填入自己的 Key"
    if "400" in text and "context" in low:
        return "资料超出模型上下文，请把 qa.max_context_tokens 调小以启用检索模式"
    if "429" in text or "RateLimit" in name:
        return "触发限流（429），等几秒再问"
    return f"{name}: {text[:200]}"


# ────────────────────────────── 独立运行 ──────────────────────────────

def _load_runtime_config(config_path: Path, settings_path: Path) -> dict:
    """按 qa 段 → 当前激活的模型 → translation 段 的顺序取模型参数。"""
    qa_cfg: dict = {}
    translation: dict = {}
    try:
        import yaml

        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        qa_cfg = dict(data.get("qa") or {})
        translation = dict(data.get("translation") or {})
    except Exception as e:
        log.warning("读取 config.yaml 失败：%s", e)

    active: dict = {}
    try:
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
        models = saved.get("models") or []
        idx = saved.get("active_model", 0)
        if 0 <= idx < len(models):
            active = dict(models[idx])
        # 界面存的键名带 qa_ 前缀，这里映射回引擎字段名
        for key, target in (
            ("qa_material_paths", "material_paths"),
            ("qa_max_tokens", "max_tokens"),
            ("qa_max_context_tokens", "max_context_tokens"),
            ("qa_mode", "mode"),
            ("qa_answer_language", "answer_language"),
        ):
            if key in saved and saved[key] not in (None, ""):
                qa_cfg[target] = saved[key]
    except Exception as e:
        log.debug("读取 user_settings.json 失败：%s", e)

    merged = dict(translation)
    merged.update({k: v for k, v in active.items() if v})
    merged.update({k: v for k, v in qa_cfg.items() if v not in (None, "")})
    return merged


def _find_saved_model(settings_path: Path, needle: str) -> dict | None:
    """按名称或模型 ID 在 user_settings.json 的 models 里找一条（先精确后模糊）。"""
    try:
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("读取 user_settings.json 失败：%s", e)
        return None
    models = [m for m in (saved.get("models") or []) if isinstance(m, dict)]
    key = str(needle or "").strip().lower()
    if not key:
        return None
    for m in models:  # 精确命中优先
        if key in (str(m.get("name", "")).lower(), str(m.get("model", "")).lower()):
            return dict(m)
    for m in models:  # 再退回子串匹配
        hay = f"{m.get('name', '')} {m.get('model', '')}".lower()
        if key in hay:
            return dict(m)
    return None


def _material_paths_from(cfg: dict) -> list[str]:
    value = cfg.get("material_paths") or cfg.get("qa_material_paths") or []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="LiveTranslate 汇报问答引擎（命令行模式，用于预检资料与答题质量）"
    )
    ap.add_argument("--material", "-m", action="append", default=None,
                    help="资料文件或文件夹，可重复；不传则用 config.yaml 里的 qa.material_paths")
    ap.add_argument("--config", default=str(Path(__file__).parent / "config.yaml"))
    ap.add_argument("--settings", default=str(Path(__file__).parent / "user_settings.json"))
    ap.add_argument(
        "--use-model",
        metavar="NAME",
        help="直接套用 user_settings.json 里某个模型条目的 Base/Key/模型/代理（按名称或模型 ID 匹配）",
    )
    ap.add_argument("--api-base")
    ap.add_argument("--api-key")
    ap.add_argument("--model")
    ap.add_argument("--mode", choices=["auto", "full", "rag"])
    ap.add_argument(
        "--answer-language",
        metavar="{zh,en,auto}",
        help="答案语言：zh=中文，en=英文，auto=跟随提问（默认取配置）",
    )
    ap.add_argument("--max-context-tokens", type=int)
    ap.add_argument("--ask", help="单次提问")
    ap.add_argument("--interactive", action="store_true", help="交互式连续提问")
    ap.add_argument("--prewarm", action="store_true", help="只做预热并打印耗时")
    ap.add_argument("--stats", action="store_true", help="只打印资料统计")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    base = _load_runtime_config(Path(args.config), Path(args.settings))
    if args.use_model:
        chosen = _find_saved_model(Path(args.settings), args.use_model)
        if not chosen:
            print(f"没在 user_settings.json 里找到模型：{args.use_model}")
            return 2
        for key in ("api_base", "api_key", "model", "proxy", "extra_body", "thinking_style"):
            if chosen.get(key) not in (None, ""):
                base[key] = chosen[key]
        print(f"[模型] 使用 {chosen.get('name')} ({chosen.get('model')}) @ {chosen.get('api_base')}")
    cfg = QAConfig.from_dict(
        {
            **base,
            **({"mode": args.mode} if args.mode else {}),
            **({"max_context_tokens": args.max_context_tokens}
               if args.max_context_tokens else {}),
            **({"api_base": args.api_base} if args.api_base else {}),
            **({"api_key": args.api_key} if args.api_key else {}),
            **({"model": args.model} if args.model else {}),
            **({"answer_language": args.answer_language}
               if args.answer_language else {}),
        }
    )

    paths = args.material or _material_paths_from(base)
    if not paths:
        print("没有指定资料：用 --material 或以 qa.material_paths 配置")
        return 2

    index, warnings = load_material_index(paths)
    for w in warnings:
        print(f"[警告] {w}")
    if not index.blocks:
        print("资料为空，无法问答")
        return 2

    session = QASession(cfg, index)
    stats = index.stats()
    stats["mode"] = session.mode
    stats["prefix_tokens"] = session.prefix_tokens
    stats["model"] = cfg.model
    stats["answer_language"] = cfg.answer_language

    if args.stats and not (args.prewarm or args.ask or args.interactive):
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0

    result: dict = {"stats": stats}
    if args.prewarm or args.ask or args.interactive:
        warm = session.prewarm()
        result["prewarm"] = warm
        print(
            f"[预热] {'成功' if warm.get('ok') else '失败'} "
            f"{warm.get('seconds', 0):.2f}s {warm.get('error', '')}".strip()
        )
        if args.prewarm and not (args.ask or args.interactive):
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if warm.get("ok") else 1

    def _print_answer(q: str):
        answer = session.ask(q, on_delta=lambda s: print(s, end="", flush=True))
        print()
        print(f"[{answer.summary()}]")
        result.setdefault("answers", []).append(
            {
                "question": q,
                "text": answer.text,
                "ttft_ms": round(answer.ttft_ms),
                "total_ms": round(answer.total_ms),
                "prompt_tokens": answer.prompt_tokens,
                "cache_hit_tokens": answer.cache_hit_tokens,
                "sources": answer.sources,
                "error": answer.error,
            }
        )
        return not answer.error

    if args.ask:
        ok = _print_answer(args.ask)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    if args.interactive:
        print("输入问题回车提问，直接回车退出。")
        while True:
            try:
                q = input("Q> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not q:
                break
            _print_answer(q)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
