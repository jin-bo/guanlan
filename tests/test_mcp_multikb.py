"""P4.38 一个 MCP 服务挂多个知识库（见 docs/P4.38-MCP多库.md）。模型调用一律打桩。"""

import asyncio
import errno
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from guanlan.errors import EXIT_OK, EXIT_USAGE, GuanlanError
from guanlan.runtime import AgentRunResult

pytest.importorskip("mcp.server.mcpserver")

from mcp import Client  # noqa: E402

from guanlan import stopscope  # noqa: E402
from guanlan.mcp import crossask  # noqa: E402
from guanlan.mcp import server as mcp_server  # noqa: E402
from guanlan.mcp import tools as mcp_tools  # noqa: E402
from guanlan.mcp.server import build_mcp, parse_kbs, serve_mcp  # noqa: E402

PAGE = "wiki/sources/管理办法.md"


def _kb(root: Path, text: str) -> Path:
    page = root / PAGE
    page.parent.mkdir(parents=True)
    page.write_text(f"---\ntitle: 管理办法\ntype: source\n---\n\n{text}\n", encoding="utf-8")
    return root


@pytest.fixture
def kbs(tmp_path) -> dict[str, Path]:
    """两个库都有同名同路径的《管理办法》，正文不同。"""
    return {
        "制度": _kb(tmp_path / "a", "采购管理办法：采购须三家比价。"),
        "标准": _kb(tmp_path / "b", "设备管理办法：设备每年检修。"),
    }


def _call(mcp, tool, args=None):
    async def main():
        async with Client(mcp, mode="legacy") as c:
            return await c.call_tool(tool, args or {})

    return asyncio.run(main())


def _list_tools(mcp):
    async def main():
        async with Client(mcp, mode="legacy") as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    return asyncio.run(main())


def _error(res) -> str:
    assert res.is_error is True
    return res.content[0].text


def test_list_kbs(kbs):
    r = _call(build_mcp(kbs), "list_kbs")
    assert r.structured_content == {"kbs": [{"kb_id": "制度", "name": "a"}, {"kb_id": "标准", "name": "b"}]}


def test_non_utf8_dir_name_is_serializable():
    """Linux 上目录名可以不是 UTF-8：`kb_id` 与名称换成可序列化的写法，不让工具返回失败。"""
    r = _call(build_mcp(Path("/不存在/kb\udcff")), "list_kbs")
    assert r.structured_content == {"kbs": [{"kb_id": "kb?", "name": "kb?"}]}


def test_search_all_groups_by_kb_and_feeds_read_page(kbs):
    """不给 kb_ids 即查全部，按库分组；拿结果里的 kb_id + page 读到的是对应库的那篇。"""
    mcp = build_mcp(kbs)
    out = _call(mcp, "search", {"query": "管理办法"}).structured_content
    assert [(h["kb_id"], h["page"]) for h in out["results"]] == [("制度", PAGE), ("标准", PAGE)]
    assert (out["pages_searched"], out["matched"], out["failed"]) == (2, 2, [])
    texts = [
        _call(mcp, "read_page", {"kb_id": h["kb_id"], "path": h["page"]}).structured_content["content"]
        for h in out["results"]
    ]
    assert "三家比价" in texts[0] and "每年检修" in texts[1]
    by_name = _call(mcp, "read_page", {"kb_id": "标准", "name": "管理办法"}).structured_content
    assert "每年检修" in by_name["content"]


def test_search_selected_kbs_keeps_order_and_limit_is_per_kb(kbs):
    (kbs["制度"] / "wiki/sources/管理办法二.md").write_text(
        "---\ntitle: 管理办法二\ntype: source\n---\n\n管理办法\n", encoding="utf-8"
    )
    mcp = build_mcp(kbs)
    one = _call(mcp, "search", {"query": "管理办法", "kb_ids": ["标准"]}).structured_content
    assert {h["kb_id"] for h in one["results"]} == {"标准"} and one["pages_searched"] == 1
    both = _call(
        mcp, "search", {"query": "管理办法", "limit": 1, "kb_ids": ["标准", "制度", "标准"]}
    ).structured_content
    assert [h["kb_id"] for h in both["results"]] == ["标准", "制度"]  # 按给的顺序、去重、每库 1 条


def test_search_partial_failure_is_reported(kbs):
    """一个库的目录没了：其余库照常返回，并写明是哪个库；全都没了才报错。"""
    mcp = build_mcp(kbs)
    shutil.rmtree(kbs["制度"])
    out = _call(mcp, "search", {"query": "管理办法"}).structured_content
    assert {h["kb_id"] for h in out["results"]} == {"标准"}
    assert [f["kb_id"] for f in out["failed"]] == ["制度"] and "读不到" in out["failed"][0]["error"]
    shutil.rmtree(kbs["标准"])
    msg = _error(_call(mcp, "search", {"query": "管理办法"}))
    assert "制度" in msg and "标准" in msg


def test_search_unreadable_kb_is_failed_not_empty(kbs, monkeypatch):
    """目录还在、但打不开（没权限、挂载失效）：只进 failed，不拖垮别的库，也不当成没有命中。"""
    bad = kbs["制度"].resolve() / "wiki"
    real = os.scandir

    def scandir(path="."):
        if not isinstance(path, int) and Path(os.fsdecode(path)) == bad:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    mcp = build_mcp(kbs)
    out = _call(mcp, "search", {"query": "管理办法"}).structured_content
    assert {h["kb_id"] for h in out["results"]} == {"标准"}
    assert [f["kb_id"] for f in out["failed"]] == ["制度"] and "读不到" in out["failed"][0]["error"]
    assert "读不到" in _error(_call(mcp, "list_pages", {"kb_id": "制度"}))


def test_search_unexpected_error_only_fails_that_kb(kbs, monkeypatch):
    real = mcp_tools.CorpusCache.search

    def flaky(self, wiki, query, *, limit):
        if wiki.parent == kbs["标准"].resolve():
            raise RuntimeError("坏了")
        return real(self, wiki, query, limit=limit)

    monkeypatch.setattr(mcp_tools.CorpusCache, "search", flaky)
    out = _call(build_mcp(kbs), "search", {"query": "管理办法"}).structured_content
    assert {h["kb_id"] for h in out["results"]} == {"制度"}
    assert out["failed"] == [{"kb_id": "标准", "error": "search 失败：内部错误（RuntimeError）。"}]


@pytest.mark.parametrize("tool", ["read_page", "list_pages", "graph", "health", "lint"])
def test_one_kb_tools_need_a_valid_kb_id(kbs, tool):
    """多库时不猜：漏给、写错都报错并列出可选的库；给对了就读那个库。"""
    mcp = build_mcp(kbs)
    base = {"path": PAGE} if tool == "read_page" else {}
    for bad in ({}, {"kb_id": "没有"}):
        msg = _error(_call(mcp, tool, {**base, **bad}))
        assert "制度" in msg and "标准" in msg
    assert _call(mcp, tool, {**base, "kb_id": "标准"}).is_error is False


def test_read_page_cannot_cross_into_another_kb(kbs):
    r = _call(build_mcp(kbs), "read_page", {"kb_id": "制度", "path": "../b/" + PAGE})
    assert "越界" in _error(r)


def test_search_unknown_kb_is_an_error(kbs):
    assert "可选" in _error(_call(build_mcp(kbs), "search", {"query": "x", "kb_ids": ["制度", "没有"]}))


def test_ask_runs_in_the_chosen_kb(kbs):
    seen = []

    def runner(prompt, **kw):
        seen.append(kw["working_directory"])
        return AgentRunResult(ok=True, final_text="见 [[管理办法]]")

    mcp = build_mcp(kbs, runner=runner)
    out = _call(mcp, "ask", {"question": "q", "kb_ids": ["标准"]}).structured_content
    assert (out["answer"], out["failed"]) == ("见 [[管理办法]]", [])
    assert [(c["ref"], c["kb_id"], c["page"]) for c in out["citations"]] == [("[[管理办法]]", "标准", PAGE)]
    assert "可选" in _error(_call(mcp, "ask", {"question": "q"}))
    assert "可选" in _error(_call(mcp, "ask", {"question": "q", "kb_ids": ["制度", "没有"]}))
    assert "不能为空" in _error(_call(mcp, "ask", {"question": " ", "kb_ids": ["制度", "标准"]}))
    assert seen == [kbs["标准"].resolve()]  # 三次报错都没有起模型


# ───────────────────────── 跨库问答（二期） ─────────────────────────

BOTH = {"question": "怎么管", "kb_ids": ["制度", "标准"]}


def _cross_runner(kbs, *, merged=None, fail=(), calls=None):
    """各库按目录作答；汇总（不挂 skill 的那次）返回 `merged`。"""
    names = {root.resolve(): kb_id for kb_id, root in kbs.items()}

    def runner(prompt, **kw):
        kb_id = names[kw["working_directory"]]
        is_merge = kw["skills"] == ()
        if calls is not None:
            calls.append(("汇总" if is_merge else kb_id, prompt, kw))
        if is_merge:
            return merged if isinstance(merged, AgentRunResult) else AgentRunResult(ok=True, final_text=merged)
        if kb_id in fail:
            return AgentRunResult(ok=False, final_text="模型连不上")
        return AgentRunResult(ok=True, final_text=f"{kb_id}说见 [[管理办法#一|办法]]。")

    return runner


def test_cross_ask_merges_with_kb_tagged_citations(kbs):
    calls = []
    good = "制度要比价 [[制度:管理办法]]，标准要检修 [[标准:管理办法|办法]]。"
    r = _call(build_mcp(kbs, runner=_cross_runner(kbs, merged=good, calls=calls)), "ask", BOTH)
    out = r.structured_content
    assert (out["answer"], out["failed"]) == (good, [])
    assert [(c["ref"], c["kb_id"]) for c in out["citations"]] == [
        ("[[制度:管理办法]]", "制度"),
        ("[[标准:管理办法|办法]]", "标准"),
    ]
    assert sorted(c[0] for c in calls) == sorted(["制度", "标准", "汇总"])  # N+1 次
    name, prompt, kw = calls[-1]
    assert name == "汇总" and kw["permission_mode"] == "read-only"
    assert kw["read_paths"] == ()  # 汇总什么文件都不能读
    for kb_id, _prompt, other in calls[:-1]:  # 各库只能读自己
        assert kbs[kb_id].resolve() / "wiki" in other["read_paths"]
        assert not any(kbs[k].resolve() in p.parents for k in kbs if k != kb_id for p in other["read_paths"])
    assert "[[制度:管理办法#一|办法]]" in prompt and "[[标准:管理办法#一|办法]]" in prompt


@pytest.mark.parametrize(
    "merged",
    [
        "编的 [[制度:没有这页]]",
        "串库 [[管理办法]]",
        "一条引用都没留",
        "  ",
        AgentRunResult(ok=False, final_text="超限"),
    ],
)
def test_cross_ask_falls_back_to_sections(kbs, merged):
    """汇总失败、引用不在各库答案里、或引用全丢了：按库分列，各库答案不丢。"""
    out = _call(build_mcp(kbs, runner=_cross_runner(kbs, merged=merged)), "ask", BOTH).structured_content
    assert "未能汇总" in out["answer"] and out["failed"] == []
    assert "## 制度\n\n制度说见 [[制度:管理办法#一|办法]]" in out["answer"]
    assert "## 标准\n\n标准说见 [[标准:管理办法#一|办法]]" in out["answer"]


def test_cross_ask_partial_failure_is_named_and_skips_merge(kbs):
    """只有一个库答成：不再调模型汇总，引用照样带库；宿主写明没查成的库。"""
    calls = []
    runner = _cross_runner(kbs, fail=("制度",), calls=calls)
    out = _call(build_mcp(kbs, runner=runner), "ask", BOTH).structured_content
    assert out["answer"].startswith("标准说见 [[标准:管理办法#一|办法]]")
    assert "未能查询：制度" in out["answer"]
    assert out["failed"] == [{"kb_id": "制度", "error": "模型连不上"}]
    assert "汇总" not in [c[0] for c in calls]


def test_cross_ask_all_failed_is_an_error(kbs):
    msg = _error(_call(build_mcp(kbs, runner=_cross_runner(kbs, fail=("制度", "标准"))), "ask", BOTH))
    assert "制度：模型连不上" in msg and "标准：模型连不上" in msg


@pytest.mark.skipif(os.name != "posix", reason="假 agentao 是 shell 脚本")
def test_cross_ask_times_out_one_kb_with_real_subprocess(kbs, tmp_path, monkeypatch):
    """真子进程：一个库卡住，到时限整组结束、写进 failed；另一个库照常返回。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agentao"
    slow = kbs["制度"].resolve()
    fake.write_text(
        "#!/bin/sh\ncat >/dev/null\n"
        f'[ "$(pwd -P)" = "{slow}" ] && sleep 60\n'
        """printf '%s' '{"status":"ok","final_text":"见 [[管理办法]]"}'\n""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    # 先空跑一次：macOS 会拖住新脚本的首次运行，偶尔超过下面的 2 秒，正常的库也跟着超时
    subprocess.run([str(fake)], input="", capture_output=True, text=True, check=True)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr("guanlan.skill.ensure_skill_available", lambda *_a, **_k: None)
    monkeypatch.setattr(crossask, "ASK_TIMEOUT_S", 2.0)
    start = time.monotonic()
    out = _call(build_mcp(kbs), "ask", BOTH).structured_content
    assert time.monotonic() - start < 30
    assert [f["kb_id"] for f in out["failed"]] == ["制度"] and "超过 2 秒" in out["failed"][0]["error"]
    assert "[[标准:管理办法]]" in out["answer"]


def test_tagging_leaves_fenced_chart_data_alone():
    text = "见 [[甲]] 与 `[[乙]]`。\n\n```flint\n{\"data\": [[1,2]]}\n```\n"
    tagged = crossask._tag_citations(text, "库")
    assert tagged == text.replace("[[甲]]", "[[库:甲]]").replace("[[乙]]", "[[库:乙]]")
    assert crossask._citations(tagged) == {("库", "甲"), ("库", "乙")}


@pytest.mark.skipif(os.name != "posix", reason="进程组语义只在 POSIX 上")
def test_sigterm_stops_time_limited_children(tmp_path):
    """服务被终止时，跨库问答在自己会话里的子进程也要一起停，不留孤儿。"""
    pid_file = tmp_path / "pid"
    code = f"""
import threading, time
from guanlan import stopscope
from guanlan.mcp.server import _stop_children_on_kill
from guanlan.runtime import _run_in_new_session
_stop_children_on_kill()
def work():
    with stopscope.time_limit(60):
        _run_in_new_session(["sh", "-c", "echo $$ > {pid_file}.tmp; mv {pid_file}.tmp {pid_file}; exec sleep 60"],
                            input="", capture_output=True, text=True, start_new_session=True)
threading.Thread(target=work, daemon=True).start()
time.sleep(60)
"""
    server = subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.DEVNULL)
    child = None
    try:
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        child = int(pid_file.read_text())
        server.terminate()
        assert server.wait(timeout=10) == -signal.SIGTERM
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
        child = None
    finally:
        server.kill()
        server.wait()
        if child is not None:
            os.kill(child, signal.SIGKILL)


def test_http_stop_signal_stops_time_limited_children(kbs, monkeypatch):
    """HTTP 停服（Ctrl+C / SIGTERM）先停跨库子进程，否则 uvicorn 会等它们跑到时限。"""
    import uvicorn

    monkeypatch.setattr(stopscope, "_closing", threading.Event())  # 真标志置位后不复原，别影响其他用例
    seen = []

    def run(self):
        self.started = True
        with stopscope.time_limit(60) as event:
            self.handle_exit(signal.SIGINT, None)
            seen.append((event.is_set(), self.should_exit))

    monkeypatch.setattr(uvicorn.Server, "run", run)
    # 真的 handle_exit 被 sse_starlette 换过，会置进程级的「正在退出」，之后同进程的 HTTP 用例全被断开。
    monkeypatch.setattr(
        uvicorn.Server, "handle_exit", lambda self, sig, frame: setattr(self, "should_exit", True)
    )
    mcp_server._serve_http(build_mcp(kbs), host="127.0.0.1", port=8766, allowed_hosts=None, token=None)
    assert seen == [(True, True)]
    with pytest.raises(stopscope.StopRequested), stopscope.time_limit(60):
        pass  # 退出途中不再起新的子进程


def test_single_kb_needs_no_kb_id_and_descriptions_unchanged(kbs):
    """单库：不带新参数的旧调用照常；工具说明与 instructions 不出现多库文字。"""
    root = kbs["制度"]
    mcp = build_mcp(root)
    assert _call(mcp, "read_page", {"path": PAGE}).is_error is False
    assert _call(mcp, "list_pages").is_error is False
    hit = _call(mcp, "search", {"query": "管理办法"}).structured_content["results"][0]
    assert hit["kb_id"] == "a"
    single, multi = _list_tools(mcp), _list_tools(build_mcp(kbs))
    assert single["search"].description == mcp_server._SEARCH_DESC
    assert single["read_page"].description == mcp_server._READ_PAGE_DESC
    assert mcp.instructions == mcp_server._INSTRUCTIONS
    for name in ("search", "read_page", "list_pages", "graph", "health", "lint", "ask"):
        assert "挂了多个库" in multi[name].description  # 发布的 skill 靠这句话判断是否多库
        assert "挂了多个库" not in single[name].description


@pytest.mark.parametrize("spec", ["没有等号", "=目录", "制度=", "a:b={a}", "a b={a}", "[x]={a}"])
def test_parse_kbs_rejects_bad_spec(kbs, spec):
    with pytest.raises(GuanlanError) as ei:
        parse_kbs([spec.format(a=kbs["制度"])])
    assert ei.value.exit_code == EXIT_USAGE


def test_parse_kbs_rejects_duplicate_and_non_kb(kbs, tmp_path):
    a = kbs["制度"]
    with pytest.raises(GuanlanError, match="重复"):
        parse_kbs([f"x={a}", f"x={kbs['标准']}"])
    (tmp_path / "别名").symlink_to(a, target_is_directory=True)
    for same in (a, tmp_path / "别名"):
        with pytest.raises(GuanlanError, match="指向同一个目录"):
            parse_kbs([f"x={a}", f"y={same}"])
    upper = a.with_name(a.name.upper())
    if upper.exists():  # 大小写不敏感的盘（macOS/Windows）：只差大小写也是同一目录
        with pytest.raises(GuanlanError, match="指向同一个目录"):
            parse_kbs([f"x={a}", f"y={upper}"])
    (tmp_path / "空").mkdir()
    with pytest.raises(GuanlanError, match="不是有效的观澜知识库"):
        parse_kbs([f"x={a}", f"y={tmp_path / '空'}"])


def test_serve_mcp_mounts_all_and_prewarms_each(kbs, monkeypatch):
    warmed, built = [], {}
    monkeypatch.setattr(mcp_server.CorpusCache, "prewarm_async", lambda self, wiki: warmed.append(wiki))
    monkeypatch.setattr(mcp_server.MCPServer, "run", lambda self, transport="stdio": built.update(m=self))
    assert serve_mcp(".", kbs=[f"{k}={v}" for k, v in kbs.items()]) == EXIT_OK
    assert warmed == [v.resolve() / "wiki" for v in kbs.values()]
    assert "制度、标准" in built["m"].instructions


@pytest.mark.parametrize("argv", [["-C", ".", "mcp", "--kb", "a=x"], ["mcp", "-C", ".", "--kb", "a=x"]])
def test_cli_rejects_kb_with_dir(argv, capsys):
    from guanlan.cli import main

    with pytest.raises(SystemExit) as ei:
        main(argv)
    assert ei.value.code == 2 and "不能与 -C/--dir 同用" in capsys.readouterr().err
