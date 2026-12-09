"""最小 OpenAI 兼容 mock 服务，用于离线验证 QA 链路（不花钱、不联网）。

    python tests/mock_llm_server.py --port 8799            # 宽松：接受任意附加参数
    python tests/mock_llm_server.py --port 8799 --strict   # 严格：附加参数一律 400

支持：
  GET  /v1/models
  POST /v1/chat/completions   （stream=true 时返回 SSE，附带 usage / 缓存命中字段）

实现细节故意贴近真实服务端：
  * 流式返回是分片 + 间隔，能测出首字延迟（ttft）
  * 末尾发一个 choices 为空、只带 usage 的 chunk（OpenAI include_usage 的行为）
"""

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ANSWER = (
    "原尺寸训练是为了保住几像素宽的编辑边界不被插值吃掉。\n"
    "- 全图缩到 512 时几像素宽的编辑边会被插值稀释【P6】\n"
    "- 每图每轮取一个 320 × 320 窗，覆盖真实边界与旧模型判错处【P6】\n"
    "若被追问：窗口采样只发生在训练图，推理路径不变。"
)

_STRICT_FIELDS = (
    "thinking",
    "enable_thinking",
    "chat_template_kwargs",
    "reasoning_effort",
    "stream_options",
)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    strict = False
    piece_delay = 0.01

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    # ---------- 工具 ----------
    def _json(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {}

    # ---------- 路由 ----------
    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._json(200, {"object": "list", "data": [{"id": "mock-qa", "object": "model"}]})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        body = self._read_body()
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json(404, {"error": {"message": "not found"}})
            return
        if self.strict and any(k in body for k in _STRICT_FIELDS):
            self._json(
                400,
                {"error": {"message": "Unrecognized request argument supplied"}},
            )
            return

        messages = body.get("messages") or []
        max_tokens = int(body.get("max_tokens") or 256)
        stream = bool(body.get("stream"))
        prompt_tokens = max(1, sum(len(str(m.get("content", ""))) for m in messages) // 2)

        if max_tokens <= 1:  # 预热请求
            text = ""
        else:
            text = ANSWER

        if not stream:
            self._json(
                200,
                {
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": body.get("model", "mock-qa"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": max(1, len(text) // 2),
                        "total_tokens": prompt_tokens + max(1, len(text) // 2),
                        "prompt_cache_hit_tokens": max(0, prompt_tokens - 64),
                        "prompt_cache_miss_tokens": 64,
                    },
                },
            )
            return

        # ---- SSE 流式 ----
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def send(obj: dict):
            self.wfile.write(f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()

        base = {
            "id": "chatcmpl-mock",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": body.get("model", "mock-qa"),
        }
        send({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
        # 按 3 个字符一片发送，模拟真实解码节奏
        step = 3
        for i in range(0, len(text), step):
            send(
                {
                    **base,
                    "choices": [
                        {"index": 0, "delta": {"content": text[i : i + step]}, "finish_reason": None}
                    ],
                }
            )
            time.sleep(self.piece_delay)
        send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        send(
            {
                **base,
                "choices": [],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": max(1, len(text) // 2),
                    "total_tokens": prompt_tokens + max(1, len(text) // 2),
                    "prompt_cache_hit_tokens": max(0, prompt_tokens - 64),
                    "prompt_cache_miss_tokens": 64,
                },
            }
        )
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--strict", action="store_true", help="拒绝未知请求参数（测降级路径）")
    ap.add_argument("--delay", type=float, default=0.01, help="每个流式分片的间隔秒数")
    args = ap.parse_args(argv)

    Handler.strict = args.strict
    Handler.piece_delay = args.delay
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock LLM on http://127.0.0.1:{args.port}/v1  strict={args.strict}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
