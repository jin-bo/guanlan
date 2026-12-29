"""#300 MCP 服务的探活与失败日志（`guanlan/mcp/oplog.py`）。模型调用一律打桩。"""

import asyncio
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from guanlan.runtime import AgentRunResult

pytest.importorskip("mcp.server.mcpserver")

import httpx2  # noqa: E402
from mcp import Client  # noqa: E402

from guanlan.mcp import oplog, crossask  # noqa: E402
from guanlan.mcp import server as mcp_server  # noqa: E402
from guanlan.mcp import tools as mcp_tools  # noqa: E402
from guanlan.mcp.server import build_mcp  # noqa: E402

SECRET = "机密问题正文"
LEAK = "模型端回显 sk-泄漏"
AUTH = {"Authorization": "Bearer s3cr3t"}


def _kb(root: Path) -> Path:
    page = root / "wiki/sources/管理办法.md"
    page.parent.mkdir(parents=True)
    page.write_text("---\ntitle: 管理办法\ntype: source\n---\n\n采购须比价。\n", encoding="utf-8")
    return root


@pytest.fixture
def kbs(tmp_path) -> dict[str, Path]:
    return {"甲": _kb(tmp_path / "a"), "乙": _kb(tmp_path / "b")}


def _call(mcp, tool, args=None):
    async def main():
        async with Client(mcp, mode="legacy") as c:
            return await c.call_tool(tool, args or {})

    return asyncio.run(main())


@pytest.fixture
def logged(caplog):
    caplog.set_level(logging.INFO, logger="guanlan.mcp")
    return lambda: [(r.levelname, r.getMessage().rsplit(" ms=", 1)[0]) for r in caplog.records if r.name == oplog.__name__]


# ───────────────── 失败日志 ─────────────────


def test_single_kb_failure_logged_once(kbs, logged):
    mcp = build_mcp(kbs["甲"])
    shutil.rmtree(kbs["甲"] / "wiki")
    for tool, args in (("search", {"query": SECRET}), ("health", {})):
        assert _call(mcp, tool, args).is_error
    assert logged() == [
        ("WARNING", "工具失败 tool=search kb=a kind=kb_unavailable"),
        ("WARNING", "工具失败 tool=health kb=a kind=kb_unavailable"),
    ]


def test_wiki_swapped_for_link_while_running(kbs, logged):
    """服务运行中 `wiki/` 被换成链接：各工具报库读不到，不跟着链接检索、读页，也不调模型。"""
    asked = []
    mcp = build_mcp(kbs["甲"], runner=lambda *a, **k: asked.append(a))
    wiki = kbs["甲"] / "wiki"
    wiki.rename(kbs["甲"] / "旧wiki")
    wiki.symlink_to(kbs["乙"] / "wiki", target_is_directory=True)
    calls = {
        "search": {"query": "采购"}, "ask": {"question": "采购"}, "read_page": {"name": "x"},
        "list_pages": {}, "graph": {}, "health": {}, "lint": {},
    }
    for tool, args in calls.items():
        assert _call(mcp, tool, args).is_error, tool
    assert not asked
    assert logged() == [("WARNING", f"工具失败 tool={t} kb=a kind=kb_unavailable") for t in calls]


def test_success_is_silent(kbs, logged):
    assert not _call(build_mcp(kbs), "search", {"query": "采购"}).is_error
    assert logged() == []


def test_partial_failure_logged_though_call_succeeds(kbs, logged):
    mcp = build_mcp(kbs)
    shutil.rmtree(kbs["乙"] / "wiki")
    res = _call(mcp, "search", {"query": SECRET})
    assert not res.is_error and [f["kb_id"] for f in res.structured_content["failed"]] == ["乙"]
    assert logged() == [("WARNING", "单库失败 tool=search kb=乙 kind=kb_unavailable")]


def test_all_kbs_failed(kbs, logged):
    mcp = build_mcp(kbs)
    for root in kbs.values():
        shutil.rmtree(root / "wiki")
    assert _call(mcp, "search", {"query": SECRET}).is_error
    assert sorted(logged()) == sorted(
        [
            ("WARNING", "单库失败 tool=search kb=甲 kind=kb_unavailable"),
            ("WARNING", "单库失败 tool=search kb=乙 kind=kb_unavailable"),
            ("WARNING", "工具失败 tool=search kb=甲,乙 kind=all_failed"),
        ]
    )


def test_caller_mistakes_are_info_and_not_echoed(kbs, logged, caplog):
    mcp = build_mcp(kbs)
    _call(mcp, "read_page", {"name": SECRET, "kb_id": "甲"})
    _call(mcp, "health", {"kb_id": SECRET})
    _call(mcp, "lint", {})
    assert logged() == [
        ("INFO", "工具失败 tool=read_page kb=甲 kind=bad_request"),
        ("INFO", "工具失败 tool=health kb=- kind=bad_request"),
        ("INFO", "工具失败 tool=lint kb=- kind=bad_request"),
    ]
    assert SECRET not in caplog.text


def test_repeated_kb_ids_logged_once(kbs, logged):
    assert _call(build_mcp(kbs), "search", {"query": "q", "kb_ids": ["甲"] * 50 + ["没有"]}).is_error
    assert logged() == [("INFO", "工具失败 tool=search kb=甲 kind=bad_request")]


def test_unexpected_error_logs_class_not_text(kbs, logged, caplog, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError(LEAK)

    monkeypatch.setattr(mcp_tools, "run_lint", boom)
    result = _call(build_mcp(kbs), "lint", {"kb_id": "甲"})
    assert result.is_error
    # 返回给调用方的消息同样不带原文：里面可能有服务器绝对路径（#337）
    text = result.content[0].text
    assert LEAK not in text and "lint 失败：内部错误（RuntimeError）" in text
    assert logged() == [("WARNING", "工具失败 tool=lint kb=甲 kind=internal detail=RuntimeError")]
    assert LEAK not in caplog.text


@pytest.mark.parametrize("error_type, detail", [("provider_error", "provider_error"), (f"坏 {LEAK}\n", "other")])
def test_ask_failure_keeps_error_type_only(kbs, logged, caplog, error_type, detail):
    def runner(prompt, **kw):
        return AgentRunResult(ok=False, final_text=LEAK, error_type=error_type)

    res = _call(build_mcp(kbs["甲"], runner=runner), "ask", {"question": SECRET})
    assert res.is_error and LEAK in res.content[0].text  # 调用方照旧拿到原文
    assert logged() == [("WARNING", f"工具失败 tool=ask kb=a kind=agent_failed detail={detail}")]
    assert LEAK not in caplog.text and SECRET not in caplog.text


def test_ask_without_agentao_on_path(kbs, logged, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("guanlan.skill.ensure_skill_available", lambda *_a, **_k: None)
    assert _call(build_mcp(kbs["甲"]), "ask", {"question": "q"}).is_error
    assert logged() == [("WARNING", "工具失败 tool=ask kb=a kind=agent_failed detail=agentao_not_found")]


@pytest.mark.parametrize(
    "merged, detail",
    [
        (AgentRunResult(ok=True, final_text="编的 [[甲:没有]]"), "bad_citations"),
        (AgentRunResult(ok=True, final_text=" "), "empty_answer"),
        (AgentRunResult(ok=False, final_text=LEAK, error_type="max_iterations"), "max_iterations"),
        (RuntimeError(LEAK), "RuntimeError"),
    ],
)
def test_merge_fallback_logged(kbs, logged, caplog, merged, detail):
    def runner(prompt, **kw):
        if kw["skills"] == ():
            if isinstance(merged, Exception):
                raise merged
            return merged
        return AgentRunResult(ok=True, final_text="见 [[管理办法]]。")

    res = _call(build_mcp(kbs, runner=runner), "ask", {"question": SECRET, "kb_ids": ["甲", "乙"]})
    assert not res.is_error and "未能汇总" in res.structured_content["answer"]
    assert logged() == [("WARNING", f"汇总失败，已按库分列 tool=ask kb=甲,乙 kind=merge_failed detail={detail}")]
    assert LEAK not in caplog.text and SECRET not in caplog.text


def test_cross_ask_timeout_kind(kbs, logged, monkeypatch):
    monkeypatch.setattr(crossask, "ASK_TIMEOUT_S", 0.1)

    def runner(prompt, **kw):
        if kw["working_directory"] == kbs["甲"].resolve():
            time.sleep(0.5)
            return AgentRunResult(ok=False, final_text="停了")
        return AgentRunResult(ok=True, final_text="见 [[管理办法]]。")

    _call(build_mcp(kbs, runner=runner), "ask", {"question": "q", "kb_ids": ["甲", "乙"]})
    assert logged() == [("WARNING", "单库失败 tool=ask kb=甲 kind=timeout")]


def test_control_chars_in_dir_name_cannot_forge_lines(logged):
    oplog.log_failure("工具失败", "lint", ["a\n2026 假的"], "internal", None, time.monotonic())
    assert logged() == [("WARNING", "工具失败 tool=lint kb=a?2026 假的 kind=internal")]


def test_stderr_log_restores_logger(capsys):
    tree = logging.getLogger("guanlan.mcp")
    before = tree.level, tree.propagate, list(tree.handlers)
    with oplog.stderr_log():
        oplog.log_failure("工具失败", "lint", ["长" * 200], "internal", None, time.monotonic())
    assert (tree.level, tree.propagate, list(tree.handlers)) == before
    out = capsys.readouterr()
    assert out.out == "" and out.err.count("\n") == 1  # 不折行、不重复


# ───────────────── 探活 ─────────────────


def _requests(app, *specs):
    """不起 uvicorn，直接走完整 ASGI app；`specs` 是 (方法, 路径, 头) 或中途要跑的函数。"""

    async def main():
        out = []
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as c:
            for spec in specs:
                if callable(spec):
                    spec()
                    continue
                method, path, headers = spec
                r = await c.request(method, path, headers=headers)
                out.append((r.status_code, r.text))
        return out

    return asyncio.run(main())


def _app(kbs, token="s3cr3t", **kw):
    args = {"host": "127.0.0.1", "allowed_hosts": None, **kw}
    return mcp_server._build_http_app(build_mcp(kbs), token=token, kbs=kbs, **args)


def test_healthz_needs_no_token_but_everything_else_does(kbs):
    got = _requests(
        _app(kbs),
        ("GET", "/healthz", {}),
        ("GET", "/healthz?x=1", {}),
        ("HEAD", "/healthz", {}),
        ("POST", "/healthz", {}),
        ("GET", "/healthz/", {}),
        ("GET", "/healthz/../mcp", {}),
        ("GET", "/%68ealthz/x", {}),
        ("GET", "/mcp", {}),
        ("POST", "/mcp", {}),
        ("GET", "/", {}),
        ("POST", "/healthz", AUTH),
    )
    assert got[:2] == [(200, "ok")] * 2
    assert [s for s, _ in got[2:10]] == [401] * 8
    assert got[10][0] == 405


@pytest.mark.parametrize("token", [None, "s3cr3t"])
@pytest.mark.parametrize("extra", [{}, {"host": "192.168.1.5", "allowed_hosts": ["kb.example.internal"]}])
def test_healthz_keeps_host_and_origin_checks(kbs, token, extra):
    got = _requests(
        _app(kbs, token=token, **extra),
        ("GET", "/healthz", {"host": "evil.example.com"}),
        ("GET", "/healthz", {"origin": "http://evil.example.com"}),
        ("GET", "/healthz", {"origin": "http://localhost:1"}),
    )
    assert [s for s, _ in got] == [421, 403, 200]


@pytest.mark.parametrize("header", ["host", "origin"])
def test_rejected_header_cannot_flood_or_forge_log(kbs, capsys, header):
    """免 token 也能走到 Host / Origin 校验，SDK 会把头原样写进日志：须截短、去控制字符、只占一行。"""
    sdk = logging.getLogger("mcp.server.transport_security")
    before = sdk.propagate, list(sdk.handlers), list(sdk.filters)
    with oplog.stderr_log():
        got = _requests(_app(kbs), ("GET", "/healthz", {header: "evil\x1b[31m" + "A" * 50000}))
    assert got[0][0] in (421, 403)
    err = capsys.readouterr().err
    assert "evil?[31m" in err and err.count("\n") == 1 and len(err) < 300 and "\x1b" not in err
    assert (sdk.propagate, list(sdk.handlers), list(sdk.filters)) == before


@pytest.mark.parametrize("n", [1, 2])
def test_healthz_follows_kb_and_logs_changes_only(kbs, logged, n):
    kbs = dict(list(kbs.items())[-n:])
    wiki = kbs["乙"] / "wiki"
    away = wiki.with_name("away")
    ping = ("GET", "/healthz", {})
    got = _requests(
        _app(kbs), ping, lambda: wiki.rename(away), ping, ping, lambda: away.rename(wiki), ping, ping
    )
    assert got == [(200, "ok"), (503, "unavailable"), (503, "unavailable"), (200, "ok"), (200, "ok")]
    assert logged() == [("WARNING", "探活不可用 kb=乙"), ("INFO", "探活恢复正常")]


def test_healthz_stuck_probe_uses_one_thread_and_recovers(kbs, logged, monkeypatch):
    """网络盘卡住：到时限答 503，反复探活不多开线程；恢复后照常。"""
    release, calls = threading.Event(), []

    def stuck(_kbs, checking):
        calls.append(1)
        checking("甲")
        checking("乙")
        release.wait(30)
        return []

    monkeypatch.setattr(mcp_server, "unreadable_kbs", stuck)
    monkeypatch.setattr(oplog, "PROBE_TIMEOUT_S", 0.1)
    ping = ("GET", "/healthz", {})

    def let_go():
        assert len(calls) == 1
        release.set()
        monkeypatch.setattr(oplog, "PROBE_TIMEOUT_S", 10)

    got = _requests(_app(kbs), ping, ping, ping, let_go, ping, ping)
    assert [s for s, _ in got] == [503, 503, 503, 200, 200]
    assert logged() == [("WARNING", "探活不可用 kb=乙（超时）"), ("INFO", "探活恢复正常")]  # 写明卡在哪个库


# ───────────────── 真进程：启动日志 ─────────────────


def _serve(kb: Path, port: int) -> subprocess.Popen:
    env = {**os.environ, "TKN": "s3cr3t", "PYTHONIOENCODING": "utf-8"}
    cmd = [sys.executable, "-m", "guanlan.cli", "-C", str(kb), "mcp", "--transport", "http"]
    cmd += ["--port", str(port), "--auth-token-env", "TKN"]
    return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")


def test_port_in_use_does_not_claim_started(kbs):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        proc = _serve(kbs["甲"], busy.getsockname()[1])
        out, err = proc.communicate(timeout=60)
    assert proc.returncode != 0 and out == ""
    assert "已启动" not in err and "address" in err.lower()


@pytest.mark.skipif(os.name != "posix", reason="用 SIGTERM 停服")
def test_real_server_logs_start_and_failures(kbs):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = _serve(kbs["甲"], port)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(300):
            try:
                assert httpx2.get(f"{base}/healthz").text == "ok"
                break
            except httpx2.TransportError:
                assert proc.poll() is None
                time.sleep(0.1)
        call = {"name": "read_page", "arguments": {"name": SECRET}}
        r = httpx2.post(
            f"{base}/mcp",
            headers={**AUTH, "accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        )
        assert r.status_code == 200
    finally:
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
    lines = err.splitlines()
    assert out == "" and len(lines) == 2, err
    assert f"INFO MCP 服务已启动 {base}/mcp 知识库 1 个" in lines[0]
    assert "INFO 工具失败 tool=read_page kb=a kind=bad_request ms=" in lines[1]
    assert "s3cr3t" not in err and SECRET not in err


def test_healthz_recovers_when_a_probe_never_returns(kbs, monkeypatch):
    """第一次探测永远不返回：过了等待期另起一个，不必重启；一直卡住时线程数封顶。"""
    release, calls, hung = threading.Event(), [], [True]

    def probe(_kbs, _checking):
        calls.append(1)
        if hung[0]:
            release.wait(30)
        return []

    monkeypatch.setattr(mcp_server, "unreadable_kbs", probe)
    monkeypatch.setattr(oplog, "PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(oplog, "PROBE_MAX_STUCK", 2)
    ping = ("GET", "/healthz", {})

    def impatient():
        assert len(calls) == 1  # 等待期内不另起
        monkeypatch.setattr(oplog, "PROBE_RETRY_S", 0.0)

    def remounted():
        assert len(calls) == 3  # 1 个在跑 + 2 个卡住，封顶
        hung[0] = False
        monkeypatch.setattr(oplog, "PROBE_MAX_STUCK", 3)
        monkeypatch.setattr(oplog, "PROBE_TIMEOUT_S", 10)

    try:
        got = _requests(_app(kbs), ping, ping, impatient, ping, ping, ping, ping, remounted, ping)
    finally:
        release.set()
    assert [s for s, _ in got] == [503] * 6 + [200]
