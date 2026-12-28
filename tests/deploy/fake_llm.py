"""部署演练用的假模型接口（OpenAI 兼容，只用标准库）。`drill.sh` 用它代替真模型。

真的 `agentao run` 连上来：入库时让它调一次 `write_file` 写出 source 页，其余一律回一句带引用的话。
- 每次入库请求往 `<目录>/ingest.log` 记一行资料名，供演练核对有没有重复入库。
- `<目录>/hold` 存在时，资料名含其内容的那篇写完页面后卡住不回，模拟入库中途被强杀。
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = """---
title: '{slug}'
type: source
tags: []
sources: ['{slug}']
last_updated: 2026-01-01
---

演练资料 {slug} 的摘要。
"""


def _text(message: dict) -> str:
    content = message.get("content") or ""
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def answer(messages: list[dict], state: Path) -> dict:
    asked = "\n".join(_text(m) for m in messages if m.get("role") == "user")
    found = re.search(r"本篇在各页 `sources` 里写作 `([^`]+)`", asked)
    if not found:
        return {"content": "采购须比价，见 [[演练-01-采购]]。"}
    slug = found.group(1)
    if any(m.get("role") == "tool" for m in messages):
        hold = state / "hold"
        while hold.exists() and hold.read_text(encoding="utf-8").strip() in slug:
            time.sleep(0.2)
        return {"content": "已写入 source 页。"}
    with (state / "ingest.log").open("a", encoding="utf-8") as f:
        f.write(slug + "\n")
    args = {"file_path": f"wiki/sources/{slug}.md", "content": PAGE.format(slug=slug)}
    call = {"name": "write_file", "arguments": json.dumps(args, ensure_ascii=False)}
    return {"content": None, "tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": call}]}


def reply(body: dict, state: Path) -> tuple[str, str]:
    """返回 (Content-Type, 响应体)；流式与非流式都支持。"""
    msg = {"role": "assistant", **answer(body["messages"], state)}
    finish = "tool_calls" if msg.get("tool_calls") else "stop"
    base = {"id": "x", "created": 0, "model": body.get("model", "fake")}
    if not body.get("stream"):
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        choice = {"index": 0, "message": msg, "finish_reason": finish}
        done = {**base, "object": "chat.completion", "choices": [choice], "usage": usage}
        return "application/json", json.dumps(done, ensure_ascii=False)
    chunks = [
        {**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": d, "finish_reason": f}]}
        for d, f in ((msg, None), ({}, finish))
    ]
    lines = [json.dumps(c, ensure_ascii=False) for c in chunks] + ["[DONE]"]
    return "text/event-stream", "".join(f"data: {line}\n\n" for line in lines)


class Handler(BaseHTTPRequestHandler):
    state: Path

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ctype, text = reply(body, self.state)
        data = text.encode()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # 对方已被演练强杀
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


if __name__ == "__main__":
    Handler.state = Path(sys.argv[2])
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
