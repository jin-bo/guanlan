"""MCP `ask` 的读取范围：真 `agentao run` 子进程 + 本机假模型，不连外网。"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("mcp.server.mcpserver")

from guanlan.init import run_init  # noqa: E402
from guanlan.mcp.tools import ask_answer  # noqa: E402
from guanlan.readscope import readable_paths  # noqa: E402
from guanlan.runtime import run_agent_task  # noqa: E402

MARK = "口令甲乙丙"


@pytest.fixture
def model(monkeypatch):
    """假模型：先发出 `calls` 里的全部工具调用，再把各次工具结果拼成 JSON 当答案。"""
    calls: list[tuple[str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            results = [str(m["content"]) for m in body["messages"] if m["role"] == "tool"]
            if results:
                delta, finish = {"content": json.dumps(results, ensure_ascii=False)}, "stop"
            else:
                finish = "tool_calls"
                delta = {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": f"c{i}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for i, (name, args) in enumerate(calls)
                    ]
                }
            message = {"role": "assistant", "content": None, **delta}
            base = {"id": "x", "created": 1, "model": "fake"}
            if body.get("stream"):
                kind = "text/event-stream"
                chunks = [
                    {"index": 0, "delta": message, "finish_reason": None},
                    {"index": 0, "delta": {}, "finish_reason": finish},
                ]
                lines = [json.dumps({**base, "object": "chat.completion.chunk", "choices": [c]}) for c in chunks]
                data = "".join(f"data: {line}\n\n" for line in [*lines, "[DONE]"]).encode()
            else:
                kind = "application/json"
                choice = {"index": 0, "message": message, "finish_reason": finish}
                data = json.dumps({**base, "object": "chat.completion", "choices": [choice]}).encode()
            self.send_response(200)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # 用同一虚拟环境里的 agentao，不受外部 PATH 影响
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")]))
    monkeypatch.setenv("LLM_PROVIDER", "OPENAI")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("OPENAI_MODEL", "fake")
    monkeypatch.setenv("OPENAI_API_FORMAT", "openai-completions")  # 假模型只会这种协议，不吃开发机的设置
    monkeypatch.setenv("NO_PROXY", "*")
    yield calls
    server.shutdown()
    server.server_close()


@pytest.fixture
def kb(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / "kb"
    run_init(root)
    for rel in ("../outside/o.md", "wiki/entities/甲.md", "raw/源.md", ".env.bak", ".agentao/tool-outputs/别人.txt"):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"{MARK}\n", encoding="utf-8")
    return root


def _read(path) -> tuple[str, dict]:
    return "read_file", {"file_path": str(path)}


def test_ask_reads_only_kb_material(kb: Path, model) -> None:
    """资料照常读到；范围外的读不到、搜不到，但不中止，仍给出答案。"""
    outside = kb.parent / "outside"
    (kb / "raw/漏.md").symlink_to(outside / "o.md")
    (kb / "SCHEMA.md").unlink()
    (kb / "SCHEMA.md").symlink_to(outside, target_is_directory=True)
    allowed = ["wiki/entities/甲.md", kb / "raw/源.md", "~/.agentao/skills/guanlan-wiki/SKILL.md"]
    blocked = [outside / "o.md", "../outside/o.md", ".env.bak", ".agentao/tool-outputs/别人.txt", "raw/漏.md", "SCHEMA.md/o.md"]
    model += [_read(p) for p in [*allowed, *blocked]]
    model.append(("search_file_content", {"pattern": "口令甲"}))

    *reads, search = json.loads(ask_answer("问", None, root=kb, startup_model=None, runner=None))
    assert MARK in reads[0] and MARK in reads[1] and "guanlan-wiki" in reads[2]
    for path, got in zip(blocked, reads[len(allowed) :], strict=True):
        assert MARK not in got and "read_paths" in got, path
    assert "甲.md" in search and "源.md" in search
    assert not any(name in search for name in (".env.bak", "别人", "漏", "o.md"))


def test_empty_scope_reads_nothing(kb: Path, model) -> None:
    """跨库汇总用的空范围：库内资料也读不到。"""
    model.append(_read("wiki/entities/甲.md"))
    res = run_agent_task("汇总", working_directory=kb, permission_mode="read-only", skills=(), read_paths=())
    assert res.ok and MARK not in res.final_text and "read_paths" in res.final_text


def test_linked_wiki_or_config_is_not_listed(kb: Path) -> None:
    """agentao 放行条目所指的目标，故 `wiki/`、配置在服务运行中被换成链接后不能列入。"""
    assert {"wiki", "AGENTAO.md", "SCHEMA.md"} <= {p.name for p in readable_paths(kb)}
    (kb / "SCHEMA.md").unlink()
    (kb / "SCHEMA.md").symlink_to(kb.parent / "outside/o.md")
    (kb / "wiki").rename(kb / "旧wiki")
    (kb / "wiki").symlink_to(kb.parent / "outside", target_is_directory=True)
    paths = readable_paths(kb)
    assert not any("outside" in str(p) or p.name in ("wiki", "SCHEMA.md") for p in paths)
