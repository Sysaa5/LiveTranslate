# 汇报问答（Briefing Q&A）

汇报结束后被提问时，**几秒内**给出一段可以直接照着念的答案 —— 默认英文，可一键切中文或「跟随提问」。

它挂在 LiveTranslate 里，复用已有的麦克风/系统声音采集、ASR 和托盘常驻，不额外装服务。

```
托盘菜单 → 汇报问答 (Ctrl+Alt+Q)
        ↓ 打开即后台做的事
载入汇报资料 → 拼成对话前缀 → 发一次 1-token 请求预热缓存
        ↓ 会上的每一次提问
只发「问题」几十个 token → 首字 0.4~1.5s → 答案边生成边显示
```

![汇报问答窗口](docs/qa_preview.png)

---

## 1. 怎么用

1. 启动 LiveTranslate（会用你「翻译模型」里当前激活的那个模型，不用再填一遍 API Key）。
2. 托盘菜单 → **汇报问答**，或按 **Ctrl+Alt+Q**。窗口首次打开会自动载入资料并热身，
   顶部状态栏会写清楚：`资料就绪：1 个文件 · 17,560 字 · 约 8,392 tokens · 整篇预载 · 模型 deepseek-flash`。
3. 把问题敲进输入框回车；答案流式出现，**第一行就是可以照读的结论**，下面是 2~4 条带出处的要点，
   最后可能有 `If pressed: …`（中文答案则是「若被追问：…」）。

想让它自己接问题：勾选 **听提问**，同时开着识别。它只会把像问句的话送进去
（带问号，或含"为什么/如何/多少/是否/what/why/how…"），闲聊会被过滤。

### 答案语言

右上角第一个下拉框：

| 选项 | 行为 |
| --- | --- |
| **English**（默认） | 全英文作答。资料是中文，模型会忠实翻译，数字与专有名词（DINOv3 / LoRA / IoU）原样保留，引用写成 `【Sec. 6】` |
| 中文 | 全中文作答，引用写成 `【第 6 节】`，末行「若被追问：」 |
| 跟随提问 | 中文问就中文答，英文问就英文答（答辩现场中英混杂时最省心） |

切语言会自动**重建前缀并重新热身**（提示词变了，旧缓存作废），所以切完第一问依然是秒级。
选择存在 `user_settings.json` 的 `qa_answer_language`，下次直接生效。
界面文案本身跟随 LiveTranslate 的 UI 语言，和答案语言互相独立。

其它入口：

| 操作 | 作用 |
| --- | --- |
| 资料… | 换汇报文档（Word / PDF / TXT / Markdown，可多选） |
| 热身 | 手动重建一次前缀缓存（改了资料/换了模型之后用） |
| 复制 | 复制最后一条答案 |
| 清空 | 清掉界面上的问答，并重置对话记忆 |
| Esc | 收起窗口（不退出） |

命令行也能跑，用来**开会前先验证资料和答题质量**（不启动 GUI、不加载 ASR）：

```powershell
# 只统计资料
python qa_assistant.py --material "C:\Users\hchc2\Desktop\Cityu\Machine Learning\Project" --stats

# 预热 + 单次提问（会打印首字/总耗时、缓存命中）
python qa_assistant.py --material "…\Project" --prewarm --ask "AF 的总体 Score 是多少？"

# 指定答案语言（zh / en / auto），不含此参数时用配置里的 qa.answer_language
python qa_assistant.py --material "…\Project" --answer-language en --ask "Why 320-pixel native training?"

# 换一个模型试（直接套用设置里的模型条目：Base/Key/模型/代理/extra_body）
python qa_assistant.py --use-model Gemini --answer-language en --ask "What is the AF score?"

# 连续问，像答辩彩排
python qa_assistant.py --material "…\Project" --interactive
```

---

## 2. 为什么能"几秒内"

关键是**把资料放在对话前缀里，让它被服务端缓存**，而不是每次都把资料重发一遍。

| 做法 | 首字延迟 | 每次提问的输入 |
| --- | --- | --- |
| 每次重放全部资料（无缓存） | 10.8k token 都要重新 prefill | 10.8k token（全价） |
| **预载 + 前缀缓存 + 预热**（本实现） | **0.4 ~ 1.5s** | 10.8k token，其中 ~98% 命中缓存（1/10 价） |
| 每次只检索片段（RAG） | 每问都要重新 prefill 片段 | 2 ~ 4k token |

具体做了四件事：

1. **前缀逐字节稳定**：资料 + 系统提示拼成一条 system 消息后永不改动，
   问题只追加在末尾。DeepSeek 的自动 context cache、llama.cpp 的 prompt cache、
   vLLM 的 prefix caching 都按"最长公共前缀"命中，改一个字就全废。
2. **预热**：窗口载入资料后立刻发一个 `max_tokens=1` 的请求，把缓存和 TLS 连接都建好。
   之后真正提问时只剩解码时间。
3. **流式 + 首行即结论**：不用等整段生成完，第一行出来就能开口。
4. **短答格式**：提示词把答案限定为"一句话结论 + 2~4 条 ≤45 字的要点 + 可选补一句"，
   `max_tokens` 默认 420，通常 160~180 个 token 就收尾。

本机实测（`deepseek-flash`，17 页中文资料，10.8k token 前缀）：

| 指标 | 数值 |
| --- | --- |
| 资料规模 | 17,560 字 / 36 片段 / 估算 8,392 tokens |
| 实际输入 | 10,863 ~ 11,055 tokens（含系统提示与历史） |
| 缓存命中 | 10,624 ~ 10,880 tokens |
| 预热 | 0.72 ~ 1.58 s |
| **首字延迟** | **0.37 / 0.44 / 0.51 / 0.72 / 0.93 / 1.43 s** |
| **整段完成** | **1.16 ~ 2.96 s**（英文答案更长，通常在 1.7~3 s） |
| 输出长度 | 160 ~ 300 tokens |

> 缓存是不命中也用：只是首字回到 1~2s、成本回到全价。想确认是否命中，看窗口底部
> `缓存命中 x tok` 和日志里的 `QA 回答完成：首字 … 命中 …`。

### 服务端对缓存的支持

| 服务端 | 是否自动复用前缀 | 备注 |
| --- | --- | --- |
| DeepSeek 官方 API | 是，自动 | 命中部分按缓存价计费，无需配置 |
| LM Studio / llama.cpp | 是，自动 | 同一模型同一会话内复用 KV |
| Ollama | 是，自动 | |
| vLLM / SGLang | 需开启 | 启动加 `--enable-prefix-caching` |
| 其它 OpenAI 兼容网关 | 视实现 | 不缓存也能用，只是慢一点、贵一点 |

---

## 3. 配置

`config.yaml` 的 `qa:` 段（默认值，改完重启生效）：

```yaml
qa:
  enabled: true            # 关掉后窗口不再自动载入/预热
  material_paths: []       # 资料文件或文件夹；实际用 user_settings.json 里的 qa_material_paths
  mode: "auto"             # auto | full | rag
  max_context_tokens: 40000  # 资料超过这个量就自动切检索模式
  rag_top_k: 6             # 检索取几个片段
  rag_neighbors: 1         # 每个命中片段再带前后各几个片段
  max_tokens: 420          # 单次回答上限，想更快就调到 260 左右
  temperature: 0.25
  historical_turns: 2      # 带最近几轮问答，避免重复解释
  hotkey: "ctrl+alt+q"     # 留空 = 不用全局热键
  answer_language: "en"        # en=英文（默认）| zh=中文 | auto=跟随提问
```

界面上的选择会写进 `user_settings.json`（和窗口位置一起记住）：
`qa_material_paths`、`qa_auto_listen`、`qa_keepalive`、`qa_mode`、`qa_model`、
`qa_answer_language`、`qa_x/y/w/h`。

**用哪个模型**：窗口头部的模型下拉框可以单独给问答指定模型，默认「跟随翻译」——
即跟「翻译模型」里激活的那个。这样能让字幕继续用快模型、答辩问答用强模型，
互不影响。换模型会重建前缀并重新热身。

![模型与答案语言下拉框](docs/qa_models.png)

**关思考**：能关就关（本实现按 endpoint 自动选 `thinking.type=disabled` /
`enable_thinking=false` / `reasoning_effort=none`），思考模式会把几秒全花在推理上，
答案还可能被截断。Gemini 3/4 **不能关思考**，见下面第 6 节。

**保活**：勾选后每 4 分钟补一次 1-token 请求，让缓存别过期（只在窗口可见或 10 分钟内问过时触发）。
一场 1 小时的答辩，全价输入基本只有第一次，其余都是缓存价，成本约几分钱。

### 已配好的 Gemini 条目

`设置 → 翻译模型` 里已经有一条 **Gemini 4 Neon**（`user_settings.json` 的 `models[1]`），
把 `api_key` 换成自己的 Key 就能用。它用 Google 官方的 OpenAI 兼容层：

| 字段 | 值 | 说明 |
| --- | --- | --- |
| `api_base` | `https://generativelanguage.googleapis.com/v1beta/openai/` | 官方兼容层地址 |
| `model` | `gemini-4-neon` | 想更便宜更快就换成 `gemini-4-hydrogen` |
| `proxy` | `http://127.0.0.1:7897` | Clash Verge 的混合端口；Google 端点直连不通，实测直连超时、走代理返回 400「Please pass a valid API key」 |
| `thinking_style` | `off` | Gemini 3/4 **关不掉思考**，发 `enable_thinking` 之类只会被拒，所以什么都不发 |
| `extra_body` | `{"reasoning_effort": "minimal"}` | 把思考压到最低档（`minimal`→`low`），否则首字可能慢很多 |
| `overrides.max_tokens` | `768` | 思考 token 也算在 `max_tokens` 里，给够余量免得译文被截断 |

参数含义见 Google 的 [OpenAI compatibility 文档](https://aistudio.google.com/docs/openai)：
`reasoning_effort` 的 `minimal/low/medium/high/xhigh` 分别映射到 Gemini 4 的
`thinking_level`；原文明确写了 "Reasoning cannot be turned off for Gemini 3 or Gemini 4"。

因为不能关思考，Gemini 更适合**问答**而不是实时字幕：问答里多等一下能接受，
字幕每句多等 1~2 秒就很难受。所以建议**别把 Gemini 设成激活模型**，
而是在问答窗口的模型下拉里直接选它，字幕继续用原来的模型。

---

## 4. 资料怎么被读进来

| 格式 | 处理方式 |
| --- | --- |
| `.txt` / `.md` | 直接读（UTF-8 / GB18030 自动识别） |
| `.docx` | 解 zip 读 `word/document.xml`，段落与表格单元格按阅读顺序输出（表格一行用 ` \| ` 连接）**不依赖 python-docx** |
| `.pptx` | 解 zip 读 `ppt/slides/slideN.xml`，按**数字**顺序（slide10 不会跑到 slide2 前面），每页一个 `PAGE n / m` 标记，答案里能引用【P7】；**不依赖 python-pptx** |
| `.pdf` | 需要 `pypdf`（`pip install pypdf`，本机已装）；扫描版没有文本层时会提示改用 Word/文本版本 |

传文件夹时会自动去重：同一份资料的 `docx` / `pptx` / `pdf` / `_extracted.txt` 只取一份
（优先级 docx > pptx > pdf > txt —— pptx 抽出来的断行比 pdf 干净），
下划线开头的中间文件跳过。否则同样的内容会被塞两遍，前缀翻倍、首字变慢。

现在的 Project 文件夹会同时载入**两份资料**：技术详解 docx（17,560 字，引用 `【Sec. 6】`）
和 10 分钟汇报 slides（11 页，引用 `【P7】`），合计约 10k tokens，仍走整篇预载模式。
问「slide 上写了什么」会引页码，问实现细节会引章节，同一份答案里可以两种引用并存。

![slide 与文档混合引用](docs/qa_slides.png)

**引用格式**：资料里有 `===== PAGE 7 / 17 =====` 这类标记就用 `【P7】`；
Word 没有页码，就按章节引用 —— 英文答案写 `【Sec. 6】`，中文答案写 `【第 6 节】`。
答案里的数字被要求与资料逐字一致，不允许四舍五入或估算；英文答案里的专有名词
（DINOv3 / LoRA / IoU / BCE）保持原样不翻译。

---

## 5. 文件与接线点

| 文件 | 作用 |
| --- | --- |
| `qa_assistant.py` | 引擎：资料载入/切分、BM25 检索、前缀构建、预热、流式问答、命令行 |
| `qa_window.py` | 悬浮窗：流式渲染、听提问、全局热键、设置持久化 |
| `main.py` | 接线：托盘菜单项、`Ctrl+Alt+Q`、把整句识别结果转给窗口（`set_qa_window` / `_notify_qa_listeners`） |
| `config.yaml` | `qa:` 默认值 |
| `i18n/*.yaml` | 界面文案（`tray_qa` / `qa_*`） |
| `tests/test_qa_assistant.py` | 引擎单测（26 项，不联网） |
| `tests/test_qa_window_smoke.py` | 离屏建窗口 → 载入 → 提问 → 渲染的冒烟测试 |
| `tests/mock_llm_server.py` | 最小 OpenAI 兼容 mock（SSE 流式 + 用量 + 严格模式），离线验证用 |

接线只有三处，升级上游版本时容易重放：

1. `main()` 里 `live_trans.set_panel(panel)` 之后创建 `QAWindow` 并 `live_trans.set_qa_window(qa_window)`；
2. 托盘菜单加 `qa_action`（`qa_window.toggle()`），`on_quit()` 里调 `qa_window.shutdown()`；
3. `LiveTranslateApp._process_segment` 里识别成功后调用 `self._notify_qa_listeners(original_text, source_lang)`。

跨线程注意：`on_asr_text` 是从 ASR 线程调进来的，只做判断 + `emit` 信号，
所有控件操作都在 GUI 线程的 `_on_asr_question` 里做。

---

## 6. 排错

| 现象 | 原因 / 处理 |
| --- | --- |
| 状态栏 `连不上模型服务` | 模型服务没起（本地 LM Studio/Ollama）或 `api_base` 写错；问答沿用「翻译模型」里激活的那个 |
| `API Key 无效或未配置` | 换一个激活模型，或在设置里补 Key |
| `资料超出模型上下文` | 把 `qa.max_context_tokens` 调小（例如 8000）让它走检索模式 |
| 首字明显变慢、`缓存命中 0` | 前缀缓存没生效：换模型/改了资料/服务端不支持；先点一次「热身」。vLLM 要 `--enable-prefix-caching` |
| 热身失败但提问能用 | 预热只是加速；失败不影响提问，只是首字慢 |
| `资料里没有取到文本` | 扫描版 PDF（纯图片）没有文本层，先 OCR 或换 Word 版 |
| 热键没反应 | 被别的软件占了（QQ/截图工具等）。改 `qa.hotkey`，或直接走托盘菜单；`hotkey: ""` 可关掉 |
| 窗口出现在屏幕外 | 记不住位置时会在主屏右上角出现；超屏会自动回退 |
| `听提问` 不触发 | 需同时开着识别；且只认问句。可在日志里看 `QA 从识别结果捕获提问` |
| 答案是中文 / 想要英文 | 右上角下拉框切 **English**（或「跟随提问」）；切完会自动重新热身 |
| 切语言后第一问变慢 | 正常：提示词变了，前缀缓存要重建；点「热身」可提前建好 |

日志关键字：`LiveTranslate.QA`。窗口底部会一直显示 `已热身 x s · 前缀 N tok · 整篇/检索`。

---

## 7. 边界

- 答案**只依据资料**：资料没写的会显式说 `Not covered by the briefing.` /「资料未直接说明」，不会编数字。
- 英文答案是在忠实翻译中文资料（数字、专有名词原样保留），不是另一套来源；
  中文原词的引述只在确有必要时才保留。
- 表格被拍平成文本行，跨页的复杂表格结构可能丢；关键数字建议在正文里也写一遍。
- 没有页码的 Word 只能按章节引用，页码引用需要带 `PAGE n / m` 标记的文本或 PDF。
- 资料会随问题发到你配置的模型服务；用本地模型则不出本机。
- 历史只带最近 2 轮，长时间连续提问不会把上下文撑爆。
