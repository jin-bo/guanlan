"""P4.10 MCP 宿主测试（见 docs/P4.10-MCP宿主.md §7）。**`ask` 的 LLM 打桩，不打真实 LLM。**

主体在装有 `guanlan-wiki[mcp]` 时跑，缺 extra 整体 skip（镜像 test_web 的 `importorskip`）。依赖门控
本身（缺 extra → CLI 优雅降级）在 `tests/test_cli.py::test_mcp_missing_extra_degrades`（不随本组 skip）。

测试经官方 SDK 的 **in-memory client/server 会话**做真实 JSON-RPC 往返：验 `structuredContent` +
文本块 parsed-equal、in-band error、tools/list 等；坏类型防御（决策P4.10-12）直接调 `tools.tool_search`
同步核（绕过 SDK 入参校验，证防御逻辑本身）。

**SDK v2 的 in-memory 双 mode（决策P4.18-11，P4.18 迁移的要点）**：v1 的
`create_connected_server_and_client_session` 已删除，替代品 `Client(server)` **默认 `mode="auto"` 走
`DirectDispatcher` 直调——无流、无 JSON-RPC 帧、无握手**。故本文件全套语义回归挂
`Client(mcp, mode="legacy")`（内存流 + 真 `JSONRPCDispatcher`，与 v1 覆盖逐条等价），另有
`test_in_memory_modern_mode_parity` 用默认 mode 覆盖 2026 现代 per-request 路径。

⚠️ 对 in-process server 而言，**只有** `mode="legacy"` 走真帧：`_connect_inproc` 里除 `"legacy"` 外的
任何 mode（含显式传 `mode="2026-07-28"`）都落到 `DirectDispatcher`。故现代 era 的**真帧**覆盖只能走
真实传输，即 `test_http_serves_modern_protocol_client`（手写 2026 per-request 信封 POST）；真 JSON-RPC
字节 + stdout 洁净的终局证据是 `test_stdio_subprocess_emits_only_jsonrpc_frames`（真子进程逐帧解析）。
"""

import asyncio
import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from guanlan.runtime import AgentRunResult

# 探针必须钉到 **v2 才有**的模块：光探顶层 `mcp` 在装着 1.x 的环境会「探针通过、下面 `from mcp import
# Client` 炸 collection ImportError」，而 collection error 会**中断整场** pytest（连 test_cli.py 里那条
# 1.x 降级用例都跑不到），而不是本文件承诺的整体 skip。
pytest.importorskip("mcp.server.mcpserver")

from mcp import Client  # noqa: E402

from guanlan.mcp import server as mcp_server  # noqa: E402
from guanlan.mcp import tools as mcp_tools  # noqa: E402
from guanlan.mcp.server import build_mcp, serve_mcp  # noqa: E402

# ───────────────────────── 夹具 ─────────────────────────

_FM = "---\ntitle: {title}\ntype: {type}\n{aliases}---\n\n{body}\n"


def _write(wiki: Path, rel: str, *, title: str, type="entity", aliases="", body="正文内容。") -> Path:
    p = wiki / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    al = f"aliases: [{aliases}]\n" if aliases else ""
    p.write_text(_FM.format(title=title, type=type, aliases=al, body=body), encoding="utf-8")
    return p


@pytest.fixture
def kb_mcp(tmp_path: Path) -> Path:
    """带两张内容页 + 一条断链的最小知识库（满足只读 require_kb_root + 有可检索内容）。"""
    (tmp_path / "AGENTAO.md").write_text("# A\n", encoding="utf-8")
    (tmp_path / "SCHEMA.md").write_text("# S\n", encoding="utf-8")
    (tmp_path / "raw").mkdir()
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "index.md").write_text("# 索引\n- [DeFi](entities/DeFi.md)\n", encoding="utf-8")
    (wiki / "log.md").write_text("# 时间线\n", encoding="utf-8")
    (wiki / "overview.md").write_text("综述\n", encoding="utf-8")
    _write(
        wiki,
        "entities/DeFi.md",
        title="DeFi",
        aliases="去中心化金融",
        body="DeFi 是链上借贷与交易的核心，引用 [[流动性挖矿]] 与 [[流动性挖矿]]。",
    )
    _write(wiki, "concepts/Liquidity.md", title="流动性", type="concept", body="流动性是市场深度的度量。")
    return tmp_path


def _as_mcp(kb: Path, cold: dict) -> dict:
    """冷算信封 → MCP `search` 信封：只多出每条的 `kb_id`、`citation` 与 `failed`（P4.38 / P4.39），其余逐字段相同。"""
    hits = [{"kb_id": kb.name, **h, "citation": None} for h in cold["results"]]
    return {**cold, "results": hits, "failed": []}


def _ok_runner(prompt, **kw):
    return AgentRunResult(ok=True, final_text="DeFi 是去中心化金融，见 [[DeFi]]。")


def _run(mcp, coro_fn, *, mode="legacy"):
    """开一个 in-memory client/server 会话、跑 `coro_fn(client)`、返回其结果。

    `mode="legacy"`（默认，决策P4.18-11）= 内存流 + 真 `JSONRPCDispatcher`，与 v1
    `create_connected_server_and_client_session` 的覆盖等价（信封真序列化/反序列化一遍）。
    `mode="auto"` = SDK v2 默认的 `DirectDispatcher` 直调（现代 per-request 路径，**不产生 JSON-RPC 帧**）
    ——只在 `test_in_memory_modern_mode_parity` 里显式用，避免把全套断言悄悄降级成"没过传输"。
    """

    async def _main():
        async with Client(mcp, mode=mode) as client:
            return await coro_fn(client)

    return asyncio.run(_main())


# ───────────────────────── 工具集形态 / 写工具不存在 ─────────────────────────


def test_tools_listed(kb_mcp):
    """tools/list = 八个只读工具，且**无**任何写工具（决策P4.10-3/5/§7 写工具不存在）。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    res = _run(mcp, lambda c: c.list_tools())
    names = {t.name for t in res.tools}
    assert names == {"list_kbs", "search", "read_page", "list_pages", "graph", "health", "lint", "ask"}
    # 写工具不是「注册后拒绝」，是**根本不注册**。
    for forbidden in ("ingest", "heal", "backfill", "raw", "upload", "write_file"):
        assert forbidden not in names


def test_every_tool_has_output_schema(kb_mcp):
    """每个工具据返回类型注解（TypedDict）自动生成 output schema（决策P4.10-10/14）。

    漏注解会退化为纯文本串、失对象契约——本断言即捕获该退化。
    """
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    res = _run(mcp, lambda c: c.list_tools())
    for t in res.tools:
        assert t.output_schema, f"{t.name} 缺 output schema（漏返回类型注解？）"


def test_every_tool_declares_read_only_annotations(kb_mcp):
    """八个工具都经 `ToolAnnotations` 声明只读、非 destructive（决策P4.10-3 的线上表达）。

    带只读门的客户端（agentao read-only 模式：`trust` + `readOnlyHint` 才放行）缺注解即一律拒——
    某只读记忆客户端曾因此调不动任何工具。wire 上走 camelCase，故断言 by_alias 形态。
    """
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    res = _run(mcp, lambda c: c.list_tools())
    assert len(res.tools) == 8
    for t in res.tools:
        assert t.annotations is not None, f"{t.name} 缺 ToolAnnotations"
        wire = t.annotations.model_dump(by_alias=True, exclude_none=True)
        assert wire.get("readOnlyHint") is True, f"{t.name} 未声明 readOnlyHint"
        assert wire.get("destructiveHint") is False, f"{t.name} 未声明非 destructive"
    ask = next(t for t in res.tools if t.name == "ask")
    assert ask.annotations.model_dump(by_alias=True)["openWorldHint"] is True  # ask 调外部 LLM


# ───────────── SDK v2 in-memory 双 mode（P4.18，决策P4.18-11）─────────────


def test_in_memory_modern_mode_parity(kb_mcp):
    """默认 `Client(mcp)`（`mode="auto"` → 现代 per-request 路径）与 legacy mode 结果一致。

    全套用例挂 legacy mode（保住 v1 那份"信封真序列化一遍"的 JSON-RPC 覆盖，决策P4.18-11）；本例专门
    覆盖 SDK v2 默认走的 `DirectDispatcher` 直调路径，证两条 era 上工具行为无分叉——否则"迁移后默认
    mode 其实没被任何用例走过"。
    """
    mcp = build_mcp(kb_mcp, runner=_ok_runner)

    async def probe(c):
        tools = await c.list_tools()
        res = await c.call_tool("search", {"query": "去中心化金融"})
        return c.protocol_version, {t.name for t in tools.tools}, res

    modern_ver, modern_names, modern_res = _run(mcp, probe, mode="auto")
    legacy_ver, legacy_names, legacy_res = _run(mcp, probe, mode="legacy")

    assert modern_names == legacy_names  # 同一工具集
    assert modern_res.is_error is False
    assert modern_res.structured_content == legacy_res.structured_content  # 同一结果，零分叉
    # 两条 era 各自协商到自己那一档协议版本（现代 = per-request 信封；legacy = 握手时代）。
    # **按 SDK 自己的集合断言、不按日期前缀**：`[mcp] = mcp>=2,<3` 允许任意 2.x，写死 `startswith("2026-")`
    # 会在 SDK 发出下一个修订（该协议大致按年修订）时把测试搞红，而 guanlan 一行没改——正是 91dd9de
    # 那次 ruff 钉版要消除的「上游浮动 → 未改代码变红」时间炸弹，别在这里重新装一颗。
    from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS

    assert modern_ver in MODERN_PROTOCOL_VERSIONS
    assert legacy_ver in HANDSHAKE_PROTOCOL_VERSIONS
    assert modern_ver != legacy_ver  # 两条 era 确实不同，不是都退化到同一档


# ───────────────────────── 结构化输出契约 + 零 LLM 工具正确性 ─────────────────────────


def test_search_structured_and_text_parsed_equal(kb_mcp):
    """search 回 structuredContent + JSON 文本块，两路 parsed-equal（决策P4.10-10），
    且与 CLI/Web `search_result_dict` 字段同形。"""
    from guanlan.search import search_pages, search_result_dict

    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _run(mcp, lambda c: c.call_tool("search", {"query": "去中心化金融", "limit": 5}))
    assert r.is_error is False
    assert r.structured_content  # 结构化对象
    assert json.loads(r.content[0].text) == r.structured_content  # 文本块 parsed-equal
    # 与冷算 search_pages 经 search_result_dict 同形（薄壳、无逻辑分叉）。
    cold = search_result_dict(search_pages(kb_mcp / "wiki", "去中心化金融", limit=5))
    assert r.structured_content == _as_mcp(kb_mcp, cold)
    assert r.structured_content["results"][0]["page"] == "wiki/entities/DeFi.md"


def test_read_page_matches_core(kb_mcp):
    """read_page 与 load_page 容错档同源：path/title/content 一致（薄壳）。"""
    from guanlan.pages import load_page, page_title

    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _run(mcp, lambda c: c.call_tool("read_page", {"path": "wiki/entities/DeFi.md"}))
    meta, body = load_page(kb_mcp / "wiki/entities/DeFi.md")
    assert r.structured_content == {
        "path": "wiki/entities/DeFi.md",
        "title": page_title(meta, "DeFi"),
        "content": body,
        "citations": [],
    }


def test_list_pages_matches_core(kb_mcp):
    """list_pages 与 iter_pages + page_title/page_type 同源（非 config 页、带 wiki/ 前缀）。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _run(mcp, lambda c: c.call_tool("list_pages", {}))
    paths = {p["path"] for p in r.structured_content["pages"]}
    assert paths == {"wiki/entities/DeFi.md", "wiki/concepts/Liquidity.md"}
    # config 页不在清单。
    assert not any("index.md" in p for p in paths)


def test_graph_matches_core(kb_mcp):
    """graph 与 graph_to_dict(build_graph) 同源（节点/边/stats）。"""
    from guanlan.graph import build_graph, graph_to_dict

    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _run(mcp, lambda c: c.call_tool("graph", {}))
    assert r.structured_content == graph_to_dict(build_graph(kb_mcp / "wiki"))


def test_health_lint_match_core_and_report_dict(kb_mcp):
    """health/lint 经 pages.report_dict 直接产 dict，与 run_health/run_lint 同源（决策P4.10-10）。"""
    from guanlan.health import run_health
    from guanlan.lint import run_lint
    from guanlan.pages import report_dict

    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    rh = _run(mcp, lambda c: c.call_tool("health", {}))
    rl = _run(mcp, lambda c: c.call_tool("lint", {}))
    hr = run_health(kb_mcp / "wiki")
    lr = run_lint(kb_mcp / "wiki")
    assert rh.structured_content == {
        **report_dict(ok=hr.ok, pages_checked=hr.pages_checked, items_key="findings", items=hr.findings),
        "flash_pending": [],  # P5.6：始终带（无快速收录页时为空）
    }
    assert rl.structured_content == report_dict(
        ok=lr.ok, pages_checked=lr.pages_checked, items_key="findings", items=lr.findings
    )


def test_health_carries_flash_pending(kb_mcp):
    """快速收录页在 MCP health 里与 CLI `health --json` 同口径列出，不进 findings、不影响 ok（P5.6 D8）。"""
    import json as _json

    from guanlan.health import format_report, run_health

    page = kb_mcp / "wiki" / "sources" / "快收.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(
        "---\ntitle: 快收\ntype: source\ntags: []\nsources: ['快收']\nlast_updated: 2026-11-24\n"
        "ingest_depth: flash\n---\n\n正文足够长，避免被判为桩页，再多写一些字。\n",
        encoding="utf-8",
    )
    rh = _run(build_mcp(kb_mcp, runner=_ok_runner), lambda c: c.call_tool("health", {}))
    cli = _json.loads(format_report(run_health(kb_mcp / "wiki"), json_output=True))
    assert rh.structured_content["flash_pending"] == cli["flash_pending"] == ["wiki/sources/快收.md"]
    assert rh.structured_content["findings"] == cli["findings"]


def test_report_dict_split_preserves_report_json_bytes(kb_mcp):
    """`report_json` 拆出 `report_dict` 后对 CLI/Web 既有 JSON 字节契约零变更（无尾随换行）。"""
    from guanlan.health import run_health
    from guanlan.pages import report_dict, report_json

    hr = run_health(kb_mcp / "wiki")
    rj = report_json(
        ok=hr.ok, pages_checked=hr.pages_checked, items_key="findings", items=hr.findings
    )
    assert rj == json.dumps(
        report_dict(ok=hr.ok, pages_checked=hr.pages_checked, items_key="findings", items=hr.findings),
        ensure_ascii=False,
        indent=2,
    )
    assert not rj.endswith("\n")  # 无尾随换行


# ───────────────────────── path 单一口径 + search→read 链路 ─────────────────────────


def test_search_to_read_page_chain(kb_mcp):
    """search().results[i].page 带 wiki/ 前缀，**直接**喂 read_page 能读到同一页（无拼接/剥前缀）。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)

    async def chain(c):
        s = await c.call_tool("search", {"query": "流动性"})
        page = s.structured_content["results"][0]["page"]
        rp = await c.call_tool("read_page", {"path": page})
        return page, rp

    page, rp = _run(mcp, chain)
    assert page.startswith("wiki/")
    assert rp.is_error is False
    assert rp.structured_content["path"] == page  # 不读成 wiki/wiki/...


def test_list_pages_path_feeds_read_page(kb_mcp):
    """list_pages().pages[i].path 同口径、可直接喂 read_page。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)

    async def chain(c):
        lp = await c.call_tool("list_pages", {})
        path = lp.structured_content["pages"][0]["path"]
        return await c.call_tool("read_page", {"path": path})

    rp = _run(mcp, chain)
    assert rp.is_error is False and rp.structured_content["path"].startswith("wiki/")


# ───────────────────────── 路径越界 / error 总壳 ─────────────────────────


@pytest.mark.parametrize("bad", ["../outside.md", "/etc/passwd", "wiki/../../x.md"])
def test_read_page_traversal_blocked(kb_mcp, bad):
    """read_page 越界（../ / 绝对路径）→ in-band error，不读到 wiki/ 外（决策P4.10-9/16）。

    并断言错误**出自我们的** `_safe_wiki_file`（受控中文文案）：SDK v2 起默认带
    `ResourceSecurity(reject_path_traversal=True, reject_absolute_paths=True)`，若某个 2.x minor 把它扩到
    tool 入参，越界就会被 SDK 先拦下、换成英文/协议级错误——决策P4.10-9 承诺的消息形状悄悄变了，而只断言
    `is_error` 的用例照旧全绿。故把「守卫仍在我们手里」写成断言，而不是只写在文档里。
    """
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _run(mcp, lambda c: c.call_tool("read_page", {"path": bad}))
    assert r.is_error is True
    assert "路径越界（须在 wiki/ 内）" in r.content[0].text


# ───────────────────────── P4.24：read_page 按名读页 ─────────────────────────


def _read(mcp, args):
    return _run(mcp, lambda c: c.call_tool("read_page", args))


def test_read_page_schema_keeps_path_and_adds_optional_name(kb_mcp):
    """入参 schema：`path` 仍在、由必填变可选，新增可选 `name`（只传 path 的旧客户端无感）。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    tools = _run(mcp, lambda c: c.list_tools())
    schema = next(t for t in tools.tools if t.name == "read_page").input_schema
    assert {"path", "name"} <= set(schema["properties"])
    assert not set(schema.get("required", [])) & {"path", "name"}


@pytest.mark.parametrize(
    "name",
    ["DeFi", "defi", "去中心化金融", "[[DeFi]]", "  [[去中心化金融]]  ", "DeFi|显示名", "DeFi#某节"],
)
def test_read_page_by_name_equals_path_route(kb_mcp, name):
    """精确 stem / 大小写 / 别名 / `[[ ]]` / `|显示名` / `#锚点` → 与 path 路由的信封**完全相等**。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    by_path = _read(mcp, {"path": "wiki/entities/DeFi.md"})
    by_name = _read(mcp, {"name": name})
    assert by_name.is_error is False, by_name.content[0].text
    assert by_name.structured_content == by_path.structured_content


def test_read_page_by_name_resolves_fold_variant(kb_mcp):
    """安全 fold 变体（P3.8）：`multi_head_attention` 落到 `multi-head-attention.md`——与 check/graph 同口径。"""
    _write(kb_mcp / "wiki", "concepts/multi-head-attention.md", title="多头注意力", type="concept")
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _read(mcp, {"name": "multi_head_attention"})
    assert r.is_error is False
    assert r.structured_content["path"] == "wiki/concepts/multi-head-attention.md"


def test_read_page_by_name_uses_the_shared_owner_index(kb_mcp):
    """不另写解析逻辑：结果与 P3.8 单一 owner 归口 `resolve_owner(link_resolution_index)` 逐个一致。"""
    from guanlan.pages import link_resolution_index, resolve_owner

    idx = link_resolution_index(kb_mcp / "wiki")
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    for name in ["DeFi", "去中心化金融", "流动性", "Liquidity"]:
        r = _read(mcp, {"name": name})
        expected = resolve_owner(name, idx)
        if expected is None:
            assert r.is_error is True
        else:
            assert r.structured_content["path"] == expected


@pytest.mark.parametrize(
    "args",
    [{}, {"path": "wiki/entities/DeFi.md", "name": "DeFi"}],
    ids=["neither", "both"],
)
def test_read_page_requires_exactly_one_of_path_or_name(kb_mcp, args):
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _read(mcp, args)
    assert r.is_error is True and "恰好提供 path 或 name 之一" in r.content[0].text
    assert _read(mcp, {"name": "DeFi"}).is_error is False  # server 存活


@pytest.mark.parametrize("bad", ["   ", "[[]]", "[[  ]]", "x" * 201, "De\nFi", "De\x00Fi"])
def test_read_page_rejects_invalid_names_without_echoing_them(kb_mcp, bad):
    """空白 / 超长 / 控制字符 → in-band error（与 IM `/page` 同一把尺），且不回显原值。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _read(mcp, {"name": bad})
    assert r.is_error is True and "页名不合法" in r.content[0].text
    if bad.strip():
        assert bad not in r.content[0].text


def test_read_page_empty_string_counts_as_not_provided(kb_mcp):
    """入参注解是纯 `str`、空串 = 未提供（见 server.read_page 注释）；`path=""` 不再报「越界」而是这条。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    for args in ({"name": ""}, {"path": ""}, {"path": "", "name": ""}):
        r = _read(mcp, args)
        assert r.is_error is True and "恰好提供 path 或 name 之一" in r.content[0].text
    assert _read(mcp, {"path": "", "name": "DeFi"}).is_error is False


@pytest.mark.parametrize("name, stem", [("[[2024]]", "2024"), ("null", "null"), ("true", "true"),
                                        ('["DeFi"]', None), ("[1, 2]", None)])
def test_read_page_name_is_never_json_pre_parsed(kb_mcp, name, stem):
    """回归：SDK 会对非纯 str 注解的入参先 `json.loads`——`[[2024]]` 成了列表、`null` 成了 None。
    入参必须原样作为字符串到达解析器：能解析的命中、不能的报「未找到」，**绝不**是类型校验错误。"""
    for s in ("2024", "null", "true"):
        _write(kb_mcp / "wiki", f"entities/{s}.md", title=s)
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _read(mcp, {"name": name})
    if stem is None:
        assert r.is_error is True and "未找到页面" in r.content[0].text
    else:
        assert r.is_error is False, r.content[0].text
        assert r.structured_content["path"] == f"wiki/entities/{stem}.md"


def test_read_page_unknown_name_is_not_found(kb_mcp):
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _read(mcp, {"name": "根本不存在的页"})
    assert r.is_error is True and "未找到页面：根本不存在的页" in r.content[0].text


def test_read_page_name_can_only_land_on_kb_pages(kb_mcp):
    """`name` 沿用既有页名语义（`link_stem` 取末段）——断言**落点**而非「未找到」（决策P4.24-12）：
    库里没有 `passwd.md` 时未找到；有时命中**那一页**、与 `name="passwd"` 相等；任何命中都在 wiki/ 内。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    assert "未找到页面" in _read(mcp, {"name": "../../etc/passwd"}).content[0].text

    _write(kb_mcp / "wiki", "entities/passwd.md", title="passwd")
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    hit = _read(mcp, {"name": "../../etc/passwd"})
    assert hit.structured_content["path"] == "wiki/entities/passwd.md"
    assert hit.structured_content == _read(mcp, {"name": "passwd"}).structured_content

    # 可达集 = wiki/ 下全部 .md（含 config 页 index/log/overview：它们是合法链接目标，`[[index]]` 在
    # check/`/page` 里同样解析到 index.md，且 `path="wiki/index.md"` 本就可读）——与 path 路由可达集相同。
    on_disk = {p.relative_to(kb_mcp).as_posix() for p in (kb_mcp / "wiki").rglob("*.md")}
    for name in ["../../etc/passwd", "/etc/passwd", "..\\..\\passwd", "wiki/../../DeFi", "../index"]:
        r = _read(mcp, {"name": name})
        if not r.is_error:
            assert r.structured_content["path"] in on_disk, name


def test_read_page_path_stays_strict_even_when_a_same_named_page_exists(kb_mcp):
    """反向守卫（决策P4.24-12）：`path` 路由**不**退回按名解析——库里有 `passwd.md` 时越界路径仍被拒，
    文案不变。若有人图省事把两条路由合成一个参数，这条会红。"""
    _write(kb_mcp / "wiki", "entities/passwd.md", title="passwd")
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    r = _read(mcp, {"path": "../../etc/passwd"})
    assert r.is_error is True and "路径越界（须在 wiki/ 内）" in r.content[0].text


def test_read_page_by_name_output_path_feeds_path_route(kb_mcp):
    """按名读到的 `path` 可原样再喂 `read_page(path=…)`（口径同 search().page，决策P4.10-9）。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    first = _read(mcp, {"name": "去中心化金融"})
    again = _read(mcp, {"path": first.structured_content["path"]})
    assert again.structured_content == first.structured_content


def test_read_page_by_name_modern_and_legacy_agree(kb_mcp):
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    call = lambda c: c.call_tool("read_page", {"name": "[[去中心化金融]]"})  # noqa: E731
    assert _run(mcp, call, mode="auto").structured_content == _run(mcp, call).structured_content


def test_validate_page_arg_has_a_single_home():
    """决策P4.24-15：校验器下沉到 `pages.py` 后，IM 侧取到的是**同一个对象**——防将来又各写一份。"""
    from guanlan import pages
    from guanlan.im import pageview

    assert pageview.validate_page_arg is pages.validate_page_arg
    assert pageview.MAX_PAGE_ARG is pages.MAX_PAGE_ARG


def test_error_total_shell_server_survives(kb_mcp, monkeypatch):
    """核函数抛异常 → in-band tool error、server 不崩、stdio 帧不破（决策P4.10-16）。

    令 `run_health` 注入抛错；断言 health 工具回 in-band 错误，**之后** search 仍正常——证 server 存活。
    """

    def boom(_wiki):
        raise RuntimeError("注入：health 崩了")

    monkeypatch.setattr(mcp_tools, "run_health", boom)
    mcp = build_mcp(kb_mcp, runner=_ok_runner)

    async def seq(c):
        bad = await c.call_tool("health", {})
        good = await c.call_tool("search", {"query": "去中心化金融"})
        return bad, good

    bad, good = _run(mcp, seq)
    assert bad.is_error is True
    assert good.is_error is False and good.structured_content["results"]  # server 存活、其余工具可用


# ───────────────────────── limit / query 坏类型自防（决策P4.10-12，直接调核） ─────────────────────────


def test_search_tool_limit_clamp_and_bad_type(kb_mcp):
    """limit=0/负数 → clamp 到 1（至多 1 条）；None/"abc" → 回默认 10，均不 raise。"""
    from guanlan.search import CorpusCache

    cache = CorpusCache()
    wiki = kb_mcp / "wiki"
    # 0 / 负数 → clamp 到 1：结果至多 1 条（fixture 有多页命中"流动性"才稳，故用宽 query）。
    r0 = mcp_tools.tool_search("流动性", 0, search_cache=cache, wiki=wiki)
    assert len(r0["results"]) <= 1
    rneg = mcp_tools.tool_search("流动性", -5, search_cache=cache, wiki=wiki)
    assert len(rneg["results"]) <= 1
    # 坏类型 → 回默认 10，不崩。
    for bad in (None, "abc", [1, 2]):
        rb = mcp_tools.tool_search("流动性", bad, search_cache=cache, wiki=wiki)
        assert rb["ok"] is True  # 不 raise、回正常信封


@pytest.mark.parametrize("bad_query", [None, 123, ["a", "b"]])
def test_search_tool_bad_query_type(kb_mcp, bad_query):
    """query 非 str（None/number/array）→ str() 归一（None→空串），回正常空命中信封、不让 TypeError 冒泡。"""
    from guanlan.search import CorpusCache

    r = mcp_tools.tool_search(bad_query, 10, search_cache=CorpusCache(), wiki=kb_mcp / "wiki")
    assert r["ok"] is True and isinstance(r["results"], list)


# ───────────────────────── search 走长驻 cache（决策P4.10-11/15） ─────────────────────────


def test_search_uses_persistent_cache(kb_mcp, monkeypatch):
    """连续 search 复用同一 server CorpusCache：首搜建库、后续命中 memo 不重建未变页；
    且结果与冷算 search_pages 字节等价（长驻路径不引入逻辑分叉）。"""
    import guanlan.search as search_mod
    from guanlan.search import CorpusCache, search_pages, search_result_dict

    calls = {"build_doc": 0}
    real_build_doc = search_mod.build_doc

    def counting_build_doc(path, *, root):
        calls["build_doc"] += 1
        return real_build_doc(path, root=root)

    monkeypatch.setattr(search_mod, "build_doc", counting_build_doc)

    cache = CorpusCache()
    mcp = build_mcp(kb_mcp, runner=_ok_runner, search_cache=cache)

    async def two_searches(c):
        a = await c.call_tool("search", {"query": "去中心化金融"})
        b = await c.call_tool("search", {"query": "流动性"})
        return a, b

    a, b = _run(mcp, two_searches)
    # 两页内容页，首搜各 build 一次；第二搜全命中 memo → 不再 build。
    assert calls["build_doc"] == 2
    cold = search_result_dict(search_pages(kb_mcp / "wiki", "去中心化金融"))
    assert a.structured_content == _as_mcp(kb_mcp, cold)


def test_concurrent_searches_consistent(kb_mcp):
    """并发多个 search → 结果均正确、CorpusCache 无错乱重建（决策P4.10-15）。"""
    mcp = build_mcp(kb_mcp, runner=_ok_runner)

    async def many(c):
        tasks = [c.call_tool("search", {"query": "去中心化金融"}) for _ in range(8)]
        return await asyncio.gather(*tasks)

    results = _run(mcp, many)
    first = results[0].structured_content
    for r in results:
        assert r.is_error is False
        assert r.structured_content == first  # 并发不串、确定性一致


# ───────────────────────── ask 路径（决策P4.10-5/7/15） ─────────────────────────


def test_ask_returns_cited_answer(kb_mcp):
    """有模型（mock runner ok）→ 返回带 [[引用]] 的答案，read-only 姿态透传。"""
    seen = {}

    def runner(prompt, **kw):
        seen.update(kw)
        return AgentRunResult(ok=True, final_text="见 [[DeFi]]。")

    mcp = build_mcp(kb_mcp, runner=runner)
    r = _run(mcp, lambda c: c.call_tool("ask", {"question": "什么是 DeFi?"}))
    assert r.is_error is False
    out = r.structured_content
    assert (out["answer"], out["failed"]) == ("见 [[DeFi]]。", [])
    assert [(c["ref"], c["page"], c["raw"]) for c in out["citations"]] == [("[[DeFi]]", "wiki/entities/DeFi.md", None)]
    assert seen["permission_mode"] == "read-only"  # 只读姿态（与 CLI query 同源）


def test_ask_ignores_default_profile(kb_mcp):
    """P5.5.1 决策D2：`~/.guanlan/USER.md` 存在时 ask 也不带画像——MCP 客户端是另一个 Agent，不是宿主机主人。"""
    prof = Path.home() / ".guanlan" / "USER.md"  # conftest 已把 ~ 指到临时目录
    prof.parent.mkdir(parents=True, exist_ok=True)
    prof.write_text("## 回答方式\n先给结论。", encoding="utf-8")
    seen = {}

    def runner(prompt, **kw):
        seen.update(kw)
        return AgentRunResult(ok=True, final_text="x")

    mcp = build_mcp(kb_mcp, runner=runner)
    _run(mcp, lambda c: c.call_tool("ask", {"question": "q"}))
    assert seen and "instructions" not in seen


def test_ask_model_resolution(kb_mcp):
    """model = 工具入参 or 启动 --model or None（不照搬 Web body.model 口径）。"""
    seen = []

    def runner(prompt, **kw):
        seen.append(kw.get("model"))
        return AgentRunResult(ok=True, final_text="x")

    mcp = build_mcp(kb_mcp, model="startup-M", runner=runner)
    _run(mcp, lambda c: c.call_tool("ask", {"question": "q"}))  # 无入参 → 用启动 model
    _run(mcp, lambda c: c.call_tool("ask", {"question": "q", "model": "arg-M"}))  # 入参覆盖
    assert seen == ["startup-M", "arg-M"]


@pytest.mark.parametrize("blank", ["", "   ", "\n\t "])
def test_ask_blank_question_rejected_without_calling_agent(kb_mcp, blank):
    """空/纯空白 question 就地拒（in-band error），**不**拉起 agentao 子进程（与 Web backfill 同口径）。"""
    called = {"n": 0}

    def runner(prompt, **kw):
        called["n"] += 1
        return AgentRunResult(ok=True, final_text="x")

    mcp = build_mcp(kb_mcp, runner=runner)
    r = _run(mcp, lambda c: c.call_tool("ask", {"question": blank}))
    assert r.is_error is True
    assert called["n"] == 0  # 未白白拉起昂贵子进程


@pytest.mark.parametrize(
    "error_type",
    ["runtime_error", "permission_denied", "invalid_spec", None],
)
def test_ask_failure_is_in_band(kb_mcp, error_type):
    """任意 AgentRunResult(ok=False) → in-band tool error（无模型只是其一），且不影响零 LLM 工具。"""

    def bad_runner(prompt, **kw):
        return AgentRunResult(ok=False, final_text="失败原因", error_type=error_type)

    mcp = build_mcp(kb_mcp, runner=bad_runner)

    async def seq(c):
        ask = await c.call_tool("ask", {"question": "q"})
        search = await c.call_tool("search", {"query": "去中心化金融"})
        return ask, search

    ask, search = _run(mcp, seq)
    assert ask.is_error is True
    assert search.is_error is False  # 零 LLM 工具不受 ask 失败影响


# ───────────────────────── stdout 通道洁净（决策P4.10-13） ─────────────────────────


def test_stdout_clean_during_full_suite(kb_mcp):
    """跑完整套工具（含 ask 的 mock 路径）后，**进程 stdout 无任何非协议字节**（决策P4.10-13）。

    in-memory 传输不经真实 stdout，故任何落到 sys.stdout 的字节都是核函数/降级文案泄漏（破帧元凶）。
    """
    mcp = build_mcp(kb_mcp, runner=_ok_runner)
    buf = io.StringIO()

    async def all_tools(c):
        await c.list_tools()
        await c.call_tool("search", {"query": "去中心化金融"})
        await c.call_tool("read_page", {"path": "wiki/entities/DeFi.md"})
        await c.call_tool("list_pages", {})
        await c.call_tool("graph", {})
        await c.call_tool("health", {})
        await c.call_tool("lint", {})
        await c.call_tool("ask", {"question": "q"})
        await c.call_tool("read_page", {"path": "../bad.md"})  # 触发 in-band 错误路径

    with redirect_stdout(buf):
        _run(mcp, all_tools)
    assert buf.getvalue() == ""  # stdout 全程零字节


def _stdio_exchange(kb: Path, requests: list[dict], *, timeout=60) -> tuple[list[str], str]:
    """真起 `python -u -m guanlan.cli -C <kb> mcp`（stdio），喂 JSON-RPC 帧、收 (stdout 行, stderr)。

    四个设计点都是实测逼出来的，别"简化"回去：

    ① **逐帧一问一答**（不是"写完全部再 communicate"）：后者会让 stdin 的 EOF 追上仍在 to_thread 里跑的
       慢调用（实测 `tools/call` 的响应就这样丢了一帧）。有 `id` 的请求读一行响应、通知（无 `id`）不读。
    ② **`-u`**（子进程 stdout 无缓冲）：这是本 helper 能证明「pre-serving 窗口不吐字节」的**前提**。SDK v2
       的 `stdio_server()` 在服务期把 fd 1 改指 stderr，于是一个不 flush 的 `print()` 会一直躺在 Python
       缓冲里、等到 flush 时 fd 1 已被改指——泄漏落到 stderr、stdout 断言看不见（已实测：同一个泄漏带 `-u`
       抓得到、不带 `-u` 抓不到）。`-u` 让 pre-run 写入立刻落到**真** stdout，覆盖才是确定的而非碰运气。
    ③ **`encoding="utf-8"`**（不是裸 `text=True`）：SDK 无条件按 UTF-8 写 stdout（`mcp/server/stdio.py`
       注明"the std handles' platform encodings are unreliable"）。裸 `text=True` 按平台 locale 解码：
       非 UTF-8 locale 上首帧的中文 `instructions` 直接 UnicodeDecodeError（伪装成"服务端一帧没吐"），
       Windows ANSI 代码页上则中文乱码但 `json.loads` 仍成功——洁净检查静默降级。
    ④ **stderr 独立线程抽干**：SDK 的 `configure_logging` 会挂 `RichHandler(rich_tracebacks=True)`，一次
       故障渲染出的 traceback 就可能超过约 64 KB 管道缓冲；不抽干则子进程卡在写 stderr 上、再不回应挂起的
       请求，测试白等满 timeout 才以"服务端太慢"失败——指向的方向完全错。也因此收尾**不用**
       `communicate()`（它会先 flush stdin，手工 close 过的 stdin 会 ValueError；实测踩过）。
    """
    import subprocess
    import sys
    import threading

    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "guanlan.cli", "-C", str(kb), "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        bufsize=1,
    )
    lines: list[str] = []
    err_chunks: list[str] = []

    def drain_stderr():
        for chunk in proc.stderr:  # 读到 EOF，全程不让管道写满
            err_chunks.append(chunk)

    def pump():
        for req in requests:
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            if "id" not in req:  # 通知（notifications/*）无响应，不读、免阻塞
                continue
            line = proc.stdout.readline()
            if not line:  # server 提前关流 → 交给调用方的帧数断言暴露
                return
            lines.append(line)

    err_thread = threading.Thread(target=drain_stderr, daemon=True)
    err_thread.start()
    worker = threading.Thread(target=pump, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():  # pragma: no cover - 超时是环境异常，不进常规覆盖
        proc.kill()
        proc.wait(timeout=15)
        pytest.fail(f"stdio server 未在 {timeout}s 内回完 {len(requests)} 个请求的响应")

    proc.stdin.close()  # EOF → server 收尾退出
    tail: list[str] = []
    tail_thread = threading.Thread(target=lambda: tail.extend(proc.stdout.read().splitlines()), daemon=True)
    tail_thread.start()
    tail_thread.join(15)
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:  # pragma: no cover - 收尾卡住同属环境异常
        proc.kill()
        proc.wait(timeout=15)
    err_thread.join(5)
    lines.extend(tail)  # 退出阶段若吐了字节，一并纳入洁净断言
    # **不过滤空白行**：空行同样不是合法 JSON-RPC 帧（严格实现的客户端按协议错误处理），过滤掉会让
    # "stdout 只承载合法帧"对纯空白污染恒为真——实测过：首帧前一个裸 `print()` 空行能让全套断言照过。
    return lines, "".join(err_chunks)


def test_stdio_subprocess_emits_only_jsonrpc_frames(kb_mcp):
    """**真 stdio 传输**上逐帧断言（决策P4.18-6）：stdout 只承载合法 JSON-RPC 帧、无任何杂散字节。

    此前只有 in-memory 的 `redirect_stdout` 断言——它抓的是我们核函数/降级文案的 print 泄漏（仍保留在
    上一个用例），但那是在内存传输上推断真实 stdout 的行为。本例在真子进程上逐帧解析。

    **覆盖边界说清楚**（已实测，别把它当成"服务期 stdout 全程受本用例保护"）：SDK v2 的 `stdio_server()`
    在服务期把 **fd 1 改指 stderr**（`mcp/server/stdio.py`：\"While serving, fd 0 points at the null device
    and fd 1 at stderr\"）。实测一个 tool handler 里的 `print()`、`sys.stdout.write()`、乃至 `os.write(1, …)`
    全部落到 stderr，stdout 只剩干净的 JSON-RPC 帧。所以：
    - **服务期**的 stdout 洁净是 SDK 的**结构性保证**（含 OTel——它默认只依赖 `opentelemetry-api`、无
      exporter 故应为 no-op，即便某天真吐字节也进不了帧），不是本用例证出来的；
    - 本用例真正守的是 SDK **接管 fd 1 之前**那段窗口——`require_kb_root` / P5.4 预热 / `build_mcp` /
      argparse，即我们自己的代码最可能泄漏的地方。`-u` 是这段覆盖成立的前提（见 `_stdio_exchange` ②）。

    顺带覆盖决策P4.18-7（旧协议客户端不掉线）与决策P4.18-12（serverInfo 报 guanlan 自己的版本）。
    ⚠️ **一条连接只测一个 era**——客户端首帧决定本连接 era，先发现代信封再发旧 `initialize` 会得
    `-32022`（那是正确行为，不是兼容性缺陷）。本例首帧即旧 `initialize`；现代 era 的真帧覆盖在
    `test_http_serves_modern_protocol_client`。
    """
    from guanlan import __version__

    lines, stderr = _stdio_exchange(
        kb_mcp,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "legacy-client", "version": "1"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "去中心化金融"}},
            },
        ],
    )

    # ① stdout 每一行都必须是合法 JSON-RPC 帧（一个杂散 print / 一行日志 / **一个空行**即破帧）。
    frames = []
    for line in lines:
        if not line.strip():  # pragma: no cover - 破帧即失败，不需要覆盖
            pytest.fail("stdout 出现空行（同样不是合法 JSON-RPC 帧）")
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:  # pragma: no cover - 破帧即失败，不需要覆盖
            pytest.fail(f"stdout 出现非 JSON 字节（破帧）：{line[:200]!r}")
        assert frame.get("jsonrpc") == "2.0", f"非 JSON-RPC 帧：{line[:200]!r}"
        frames.append(frame)
    assert len(frames) == 3  # initialize / tools/list / tools/call 三个响应（通知无响应）

    by_id = {f["id"]: f for f in frames}
    # ② 旧协议客户端不掉线（决策P4.18-7）：协商回它请求的修订，后续调用正常。
    init = by_id[1]["result"]
    assert init["protocolVersion"] == "2025-06-18"
    # ③ serverInfo 报 guanlan 自己的名字与版本（决策P4.18-12；v1 曾在此回所装 mcp SDK 的版本）。
    assert init["serverInfo"] == {"name": "guanlan", "version": __version__}
    # ④ 工具集与信封形状在真传输上同样成立（wire 仍 camelCase）。
    assert {t["name"] for t in by_id[2]["result"]["tools"]} == {
        "list_kbs", "search", "read_page", "list_pages", "graph", "health", "lint", "ask",
    }
    call = by_id[3]["result"]
    assert call["isError"] is False and call["structuredContent"]["results"]
    # ⑤ stderr 允许有日志，但不该有 traceback（起服即崩会被这条抓住）。
    assert "Traceback" not in stderr


# ───────────────────────── 只读保证：KB 零字节写入（决策P4.10-3） ─────────────────────────


def _snapshot(root: Path) -> dict:
    """库内全文件 (相对路径 → (size, mtime_ns))，用于断言零字节变动。"""
    return {
        p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_full_suite_zero_kb_write(kb_mcp):
    """跑完整套工具**包括 ask**（mock runner）后，KB 字节零变动：无新文件、无 agentao.log、
    无 .agentao/sessions/（决策P4.10-3）。

    注：`ask` 真实子进程的零写须实测（设计 §决策P4.10-3 标为待实证）；本用例用注入 runner 覆盖
    宿主自身零写——宿主不落 session、不开 agent_log，与 P4.9 reader 零写契约同姿态。
    """
    before = _snapshot(kb_mcp)
    mcp = build_mcp(kb_mcp, runner=_ok_runner)

    async def all_tools(c):
        await c.call_tool("search", {"query": "去中心化金融"})
        await c.call_tool("read_page", {"path": "wiki/entities/DeFi.md"})
        await c.call_tool("list_pages", {})
        await c.call_tool("graph", {})  # 只读、**不写** graph/
        await c.call_tool("health", {})
        await c.call_tool("lint", {})
        await c.call_tool("ask", {"question": "q"})

    _run(mcp, all_tools)
    assert _snapshot(kb_mcp) == before  # 零字节变动
    assert not (kb_mcp / "agentao.log").exists()
    assert not (kb_mcp / ".agentao").exists()
    assert not (kb_mcp / "graph").exists()  # graph 工具不落派生物


# ───────────────────────── serve_mcp 前置校验 / 方向不混 ─────────────────────────


def test_serve_mcp_rejects_non_kb(tmp_path):
    """非知识库根（缺 wiki/）→ GuanlanError(EXIT_USAGE)，由 CLI 捕获（决策P4.10-3/7）。"""
    from guanlan.errors import EXIT_USAGE, GuanlanError

    with pytest.raises(GuanlanError) as excinfo:
        serve_mcp(tmp_path)  # 空目录，无 wiki/
    assert excinfo.value.exit_code == EXIT_USAGE


def test_serve_mcp_readonly_require(kb_mcp, monkeypatch):
    """serve_mcp 只需 wiki/（writable=False）：删 raw//AGENTAO.md 仍能起（不跑事件循环，打桩 run）。"""
    (kb_mcp / "AGENTAO.md").unlink()
    (kb_mcp / "SCHEMA.md").unlink()
    ran = {}
    monkeypatch.setattr(
        mcp_server.MCPServer, "run", lambda self, transport="stdio": ran.update(t=transport)
    )
    from guanlan.errors import EXIT_OK

    assert serve_mcp(kb_mcp) == EXIT_OK
    assert ran["t"] == "stdio"


def test_direction_clarified_as_server():
    """方向不混（决策P4.10-6）：server instructions 写明『服务端』、区分『Tool 注入』反向。"""
    assert "服务端" in mcp_server._INSTRUCTIONS
    assert "Tool 注入" in mcp_server._INSTRUCTIONS


# ═════════════════════ P4.17 Streamable HTTP 传输（见 docs/P4.17-MCP远程传输.md §7）═════════════════════


# ───────────────────────── ask 门控（决策P4.17-6/11）─────────────────────────


def test_build_mcp_allow_ask_gates_ask_only(kb_mcp):
    """`allow_ask=False` → 七个零 LLM 工具、**无** ask；`True` → 八工具。七工具集合两档逐字节同。"""
    base = _run(build_mcp(kb_mcp, runner=_ok_runner, allow_ask=False), lambda c: c.list_tools())
    full = _run(build_mcp(kb_mcp, runner=_ok_runner, allow_ask=True), lambda c: c.list_tools())
    base_names = {t.name for t in base.tools}
    full_names = {t.name for t in full.tools}
    assert base_names == {"list_kbs", "search", "read_page", "list_pages", "graph", "health", "lint"}
    assert "ask" not in base_names
    assert full_names == base_names | {"ask"}


def test_build_mcp_defaults_allow_ask_true(kb_mcp):
    """`build_mcp` 默认 `allow_ask=True`（stdio 恒八工具，与 P4.10 等价、不因 P4.17 漂移）。"""
    res = _run(build_mcp(kb_mcp, runner=_ok_runner), lambda c: c.list_tools())
    assert "ask" in {t.name for t in res.tools}


# ─────────────────── serve_mcp 传输分派 + ask 门控公式（决策P4.17-1/6）───────────────────


def _capture_build(monkeypatch):
    """打桩 build_mcp：记录 allow_ask、返回一个 run() 打桩过的假 mcp，避免真跑事件循环。"""
    captured = {}
    real_build = mcp_server.build_mcp

    def fake_build(root, **kw):
        captured["allow_ask"] = kw.get("allow_ask")
        mcp = real_build(root, **kw)
        monkeypatch.setattr(type(mcp), "run", lambda self, transport="stdio": captured.update(ran=transport), raising=False)
        return mcp

    monkeypatch.setattr(mcp_server, "build_mcp", fake_build)
    return captured


def test_serve_mcp_stdio_default_registers_ask(kb_mcp, monkeypatch):
    """默认（stdio）：allow_ask 传 True（八工具）、`mcp.run("stdio")`（决策P4.17-1/6）。"""
    from guanlan.errors import EXIT_OK

    captured = _capture_build(monkeypatch)
    assert serve_mcp(kb_mcp) == EXIT_OK
    assert captured["allow_ask"] is True
    assert captured["ran"] == "stdio"


def test_serve_mcp_http_gates_ask_by_default(kb_mcp, monkeypatch):
    """http 默认：allow_ask 传 False（七工具）；`--allow-ask` 才传 True（决策P4.17-6 公式）。"""
    from guanlan.errors import EXIT_OK

    captured = _capture_build(monkeypatch)
    monkeypatch.setattr(mcp_server, "_serve_http", lambda mcp, **kw: None)
    assert serve_mcp(kb_mcp, transport="http") == EXIT_OK
    assert captured["allow_ask"] is False
    assert serve_mcp(kb_mcp, transport="http", allow_ask=True) == EXIT_OK
    assert captured["allow_ask"] is True


def test_serve_mcp_unknown_transport_rejected(kb_mcp):
    """未知 transport（直建调用绕过 argparse choices）→ GuanlanError(EXIT_USAGE)。"""
    from guanlan.errors import EXIT_USAGE, GuanlanError

    with pytest.raises(GuanlanError) as ei:
        serve_mcp(kb_mcp, transport="sse")
    assert ei.value.exit_code == EXIT_USAGE


# ───────────────── 绑定红线 + token 闸（决策P4.17-2）：拒启不监听任何端口 ─────────────────


def test_serve_mcp_nonloopback_without_token_refuses(kb_mcp, monkeypatch):
    """`--host 0.0.0.0` 且无 token → 拒启 EXIT_USAGE，**且从不进 _serve_http**（不监听端口）。"""
    from guanlan.errors import EXIT_USAGE, GuanlanError

    served = {"n": 0}
    monkeypatch.setattr(mcp_server, "_serve_http", lambda *a, **k: served.update(n=served["n"] + 1))
    with pytest.raises(GuanlanError) as ei:
        serve_mcp(kb_mcp, transport="http", host="0.0.0.0")
    assert ei.value.exit_code == EXIT_USAGE
    assert served["n"] == 0  # 拒启即零副作用，未起服


def test_serve_mcp_empty_env_token_refuses(kb_mcp, monkeypatch):
    """`--auth-token-env` 指向的环境变量未设置/为空 → 拒启 EXIT_USAGE（不当作『有 token』）。"""
    from guanlan.errors import EXIT_USAGE, GuanlanError

    monkeypatch.delenv("GUANLAN_MCP_TOKEN_TEST", raising=False)
    monkeypatch.setattr(mcp_server, "_serve_http", lambda *a, **k: None)
    with pytest.raises(GuanlanError) as ei:
        serve_mcp(kb_mcp, transport="http", host="0.0.0.0", auth_token_env="GUANLAN_MCP_TOKEN_TEST")
    assert ei.value.exit_code == EXIT_USAGE


def test_serve_mcp_nonloopback_with_token_proceeds(kb_mcp, monkeypatch):
    """`--host 0.0.0.0` + 有效 token env → 起服，token/host/allowed_hosts 正确透传给 _serve_http。"""
    from guanlan.errors import EXIT_OK

    monkeypatch.setenv("GUANLAN_MCP_TOKEN_TEST", "s3cr3t")
    captured = {}
    monkeypatch.setattr(mcp_server, "_serve_http", lambda mcp, **kw: captured.update(kw))
    rc = serve_mcp(
        kb_mcp,
        transport="http",
        host="0.0.0.0",
        auth_token_env="GUANLAN_MCP_TOKEN_TEST",
        allowed_host=["kb.example.internal"],
    )
    assert rc == EXIT_OK
    assert captured["token"] == "s3cr3t"
    assert captured["host"] == "0.0.0.0"
    assert captured["allowed_hosts"] == ["kb.example.internal"]


def test_serve_mcp_loopback_without_token_ok(kb_mcp, monkeypatch):
    """默认环回 `127.0.0.1` 无 token 可起（与 Web 同姿态）；token 透传为 None。"""
    from guanlan.errors import EXIT_OK

    captured = {}
    monkeypatch.setattr(mcp_server, "_serve_http", lambda mcp, **kw: captured.update(kw))
    assert serve_mcp(kb_mcp, transport="http") == EXIT_OK
    assert captured["token"] is None and captured["host"] == "127.0.0.1"


def test_serve_mcp_whitespace_token_refuses(kb_mcp, monkeypatch):
    """token env 为纯空白（' '）→ 拒启 EXIT_USAGE，不当作有效 token（决策P4.17-2 修正）。"""
    from guanlan.errors import EXIT_USAGE, GuanlanError

    monkeypatch.setenv("GUANLAN_MCP_TOKEN_TEST", "   ")
    monkeypatch.setattr(mcp_server, "_serve_http", lambda *a, **k: None)
    with pytest.raises(GuanlanError) as ei:
        serve_mcp(kb_mcp, transport="http", host="0.0.0.0", auth_token_env="GUANLAN_MCP_TOKEN_TEST")
    assert ei.value.exit_code == EXIT_USAGE


def test_serve_mcp_token_is_stripped(kb_mcp, monkeypatch):
    """token env 带首尾空白/尾换行 → strip 后透传（`$(cat)` 常带尾 \\n，须容错）。"""
    from guanlan.errors import EXIT_OK

    monkeypatch.setenv("GUANLAN_MCP_TOKEN_TEST", "  s3cr3t\n")
    captured = {}
    monkeypatch.setattr(mcp_server, "_serve_http", lambda mcp, **kw: captured.update(kw))
    assert (
        serve_mcp(
            kb_mcp,
            transport="http",
            host="0.0.0.0",
            auth_token_env="GUANLAN_MCP_TOKEN_TEST",
            allowed_host=["kb.example.internal"],
        )
        == EXIT_OK
    )
    assert captured["token"] == "s3cr3t"


def test_serve_mcp_wildcard_bind_requires_allowed_host(kb_mcp, monkeypatch):
    """`--host 0.0.0.0`（绑定通配）有 token 但**无** --allowed-host → 拒启 EXIT_USAGE、不起服。

    否则 DNS-rebinding 白名单只含环回、每个远程请求 421（起而不可达），故明确拒启（决策P4.17-5）。
    """
    from guanlan.errors import EXIT_USAGE, GuanlanError

    monkeypatch.setenv("GUANLAN_MCP_TOKEN_TEST", "s3cr3t")
    served = {"n": 0}
    monkeypatch.setattr(mcp_server, "_serve_http", lambda *a, **k: served.update(n=served["n"] + 1))
    with pytest.raises(GuanlanError) as ei:
        serve_mcp(
            kb_mcp, transport="http", host="0.0.0.0", auth_token_env="GUANLAN_MCP_TOKEN_TEST"
        )
    assert ei.value.exit_code == EXIT_USAGE
    assert served["n"] == 0


@pytest.mark.parametrize("bad_port", [0, -1, 70000, 99999])
def test_serve_mcp_http_port_out_of_range_refuses(kb_mcp, monkeypatch, bad_port):
    """越界 --port → 就地 EXIT_USAGE（不放到 uvicorn 抛 OverflowError → 裸 traceback）、不起服。"""
    from guanlan.errors import EXIT_USAGE, GuanlanError

    served = {"n": 0}
    monkeypatch.setattr(mcp_server, "_serve_http", lambda *a, **k: served.update(n=served["n"] + 1))
    with pytest.raises(GuanlanError) as ei:
        serve_mcp(kb_mcp, transport="http", port=bad_port)
    assert ei.value.exit_code == EXIT_USAGE
    assert served["n"] == 0


# ───────────────── DNS-rebinding 白名单派生（决策P4.17-5）─────────────────


def test_http_security_derives_allowed_hosts():
    """`_http_security`：环回三件套恒放行；具体 IP 补自身；--allowed-host 补精确+通配端口两档。"""
    loop = mcp_server._http_security("127.0.0.1", None)
    assert loop.enable_dns_rebinding_protection is True
    assert set(loop.allowed_hosts) == {"127.0.0.1:*", "localhost:*", "[::1]:*"}
    # 具体非环回 IP → 放行该地址（不写死 localhost）。
    ip = mcp_server._http_security("192.168.1.5", None)
    assert "192.168.1.5:*" in ip.allowed_hosts
    # 反代域名：精确（TLS 终止后裸域名）+ 通配端口两档，且不误删环回默认。
    rp = mcp_server._http_security("0.0.0.0", ["kb.example.internal"])
    assert "kb.example.internal" in rp.allowed_hosts
    assert "kb.example.internal:*" in rp.allowed_hosts
    assert "127.0.0.1:*" in rp.allowed_hosts  # 环回默认仍在
    # 0.0.0.0 绑定通配本身不作为 Host 放行（它不是可连的 Host 值）。
    assert "0.0.0.0:*" not in rp.allowed_hosts


def test_http_security_ipv6_and_case_normalization():
    """IPv6 字面量 --host 加方括号（对上客户端 `[addr]:port`）；--allowed-host 大小写归一为小写。"""
    # 具体 IPv6 绑定：Host 头是 `[fe80::1]:port`，白名单须是 `[fe80::1]:*`（决策P4.17-5 修正）。
    v6 = mcp_server._http_security("fe80::1", None)
    assert "[fe80::1]:*" in v6.allowed_hosts
    assert "fe80::1:*" not in v6.allowed_hosts  # 不写无括号形（永不匹配）
    # DNS 名大小写不敏感、SDK 却按字节精确匹配 → 混大小写的 --allowed-host 须被小写归一。
    mixed = mcp_server._http_security("0.0.0.0", ["KB.Example.Internal:8443"])
    assert "kb.example.internal:8443" in mixed.allowed_hosts
    assert "kb.example.internal:*" in mixed.allowed_hosts  # 端口通配档
    assert not any(h != h.lower() for h in mixed.allowed_hosts)  # 无残留大写


# ───────────────── bearer token 中间件（决策P4.17-2）─────────────────


def _drive_asgi(mw, authorization):
    """驱动 ASGI 中间件一个 http 请求，返回响应 status（authorization=None 表示不带头）。"""

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"OK"})

    mw._app = inner
    headers = [(b"authorization", authorization)] if authorization is not None else []
    sent = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    asyncio.run(mw({"type": "http", "headers": headers}, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def test_bearer_token_middleware_gate():
    """缺/错 token → 401；正确 → 放行 200（常量时间比对，决策P4.17-2）。"""
    mw = mcp_server._BearerTokenMiddleware(None, "s3cr3t")
    assert _drive_asgi(mw, None) == 401
    assert _drive_asgi(mw, b"Bearer wrong") == 401
    assert _drive_asgi(mw, b"s3cr3t") == 401  # 缺 "Bearer " 前缀也拒
    assert _drive_asgi(mw, b"Bearer s3cr3t") == 200
    # RFC 7235：auth-scheme 大小写不敏感——`bearer`/`BEARER` + 正确凭据须放行。
    assert _drive_asgi(mw, b"bearer s3cr3t") == 200
    assert _drive_asgi(mw, b"BEARER s3cr3t") == 200
    # 容多空格；错 scheme 仍拒。
    assert _drive_asgi(mw, b"Bearer   s3cr3t") == 200
    assert _drive_asgi(mw, b"Basic s3cr3t") == 401


def test_bearer_token_middleware_passes_lifespan():
    """非 http scope（lifespan）原样透传——不拦掉 streamable_http_app 的 session_manager 生命周期。"""
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["type"])

    mw = mcp_server._BearerTokenMiddleware(inner, "s3cr3t")
    asyncio.run(mw({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


# ───────────────── http 端到端冒烟：真起 uvicorn + streamable-http 客户端 ─────────────────

import contextlib  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

# SDK v2 只留新名 `streamable_http_client`（旧名 `streamablehttp_client` 已删除），且：
# ① yield **二元组** `(read, write)`——第三项 `get_session_id` 随协议 session 一起删除，仍按三元组解包会在
#    进入握手**之前**就 ValueError（P4.18 B9）；
# ② 不再收 `headers=`——要带 Authorization 须自建 `httpx2.AsyncClient(headers=…)` 传 `http_client=`（B6/B7）。
from mcp.client.streamable_http import streamable_http_client as _http_client  # noqa: E402


@contextlib.contextmanager
def _running_http(app, host="127.0.0.1"):
    """在后台线程真起 uvicorn（端口 0 自选），yield base_url，退出时优雅停服。"""
    import uvicorn

    config = uvicorn.Config(app, host=host, port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 15
        while not server.started and time.time() < deadline:
            time.sleep(0.02)
        if not server.started:
            raise RuntimeError("uvicorn 未在超时内启动")
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://{host}:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_http_end_to_end_roundtrip(kb_mcp):
    """真 Streamable HTTP 往返：tools/list = 七个零 LLM 工具（无 ask）、search 结果与冷算同形。"""
    from mcp import ClientSession

    from guanlan.search import search_pages, search_result_dict

    mcp = build_mcp(kb_mcp, runner=_ok_runner, allow_ask=False)
    app = mcp_server._build_http_app(mcp, host="127.0.0.1", allowed_hosts=None, token=None)

    async def roundtrip(base):
        async with _http_client(f"{base}/mcp") as (read, write):  # v2：二元组（B9）
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                res = await session.call_tool("search", {"query": "去中心化金融"})
                return tools, res

    with _running_http(app) as base:
        tools, res = asyncio.run(roundtrip(base))

    names = {t.name for t in tools.tools}
    assert names == {"list_kbs", "search", "read_page", "list_pages", "graph", "health", "lint"}
    assert "ask" not in names  # http 默认门控
    cold = search_result_dict(search_pages(kb_mcp / "wiki", "去中心化金融"))
    assert res.structured_content == _as_mcp(kb_mcp, cold)  # 只换传输、无逻辑分叉


def test_http_serves_legacy_protocol_client(kb_mcp):
    """http 上**明确旧修订**的客户端不掉线（决策P4.18-7）：`initialize` 报 `2025-06-18` → 协商回同一修订。

    与上一个用例的区别：`ClientSession` 协商的是 SDK 自己的最新握手版本，证不了"钉在 2025-06-18 的现役
    客户端仍能连"；这里直接手写该修订的 `initialize` 帧。顺带断言 `serverInfo` 报 guanlan 自己的版本
    （决策P4.18-12）。一条连接只测一个 era（本例＝握手 era）。
    """
    import httpx2

    from guanlan import __version__

    mcp = build_mcp(kb_mcp, runner=_ok_runner, allow_ask=False)
    app = mcp_server._build_http_app(mcp, host="127.0.0.1", allowed_hosts=None, token=None)

    with _running_http(app) as base:
        resp = httpx2.post(
            f"{base}/mcp",
            headers={"content-type": "application/json", "accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "legacy-client", "version": "1"},
                },
            },
        )
    assert resp.status_code == 200
    # Streamable HTTP 默认以 SSE 回帧：取 `data:` 行。
    frame = next(
        json.loads(ln[len("data:") :].strip())
        for ln in resp.text.splitlines()
        if ln.startswith("data:")
    )
    result = frame["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"] == {"name": "guanlan", "version": __version__}


def test_http_serves_modern_protocol_client(kb_mcp):
    """**现代 era 的真帧覆盖**（决策P4.18-11）：首帧即 2026 per-request 信封、无 `initialize` 握手。

    为什么必须走 http 手写帧：对 in-process server，`Client(mcp, mode=…)` 除 `"legacy"` 外**任何** mode
    （含显式传 `mode="2026-07-28"`）都落到 `DirectDispatcher`——无流、无 JSON-RPC 帧。于是若只有内存用例，
    SDK v2 两条 era 服务循环里「升级后的新客户端将走的那条」在真帧路径上一个断言都没有。本例补上：工具集、
    `structuredContent` 信封、in-band 越界文案、http 的 ask 门控，在现代 era 上逐条与握手 era 同形。

    ⚠️ **完整的现代请求缺一不可**（P4.24 实现期实测；本例此前只在 `_meta` 里放了协议版本、缺
    `Mcp-Protocol-Version` 头，于是**每个请求都落在握手时代**（`2025-03-26`），只因 `tools/*` 两个 era 都可用才
    一直是绿的）：① `Mcp-Protocol-Version` 头——没有它服务端按握手时代处理；② `Mcp-Method` 头（`tools/call`
    再加 `Mcp-Name`）——带了版本头后服务端**强制**它们与 body 一致，否则 400 / `-32020`；③ `_meta` 里的协议
    版本与客户端能力（缺则 `-32602`）。故本例不再「以为」在测现代 era，而是**断言**落点：现代 era 的响应是
    纯 JSON（非 SSE）、带 `resultType: "complete"` 与 `serverInfo` 戳；并留一个只带 `_meta` 的反例确认它确实
    落在握手时代。
    """
    import httpx2
    from mcp.types import (
        CLIENT_CAPABILITIES_META_KEY,
        LATEST_PROTOCOL_VERSION,
        PROTOCOL_VERSION_META_KEY,
    )

    mcp = build_mcp(kb_mcp, runner=_ok_runner, allow_ask=False)
    app = mcp_server._build_http_app(mcp, host="127.0.0.1", allowed_hosts=None, token=None)
    envelope = {PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION, CLIENT_CAPABILITIES_META_KEY: {}}
    base_headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

    def raw(base, method, params, headers):
        return httpx2.post(
            f"{base}/mcp",
            headers={**base_headers, **headers},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )

    def post(base, method, params):
        """一个**完整**的现代请求；断言它真的落在现代 era 后返回 result。"""
        headers = {"mcp-protocol-version": LATEST_PROTOCOL_VERSION, "mcp-method": method}
        if method == "tools/call":
            headers["mcp-name"] = params["name"]
        resp = raw(base, method, {**params, "_meta": envelope}, headers)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/json")  # 现代 era：非 SSE
        result = resp.json()["result"]
        assert result["resultType"] == "complete"
        assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "guanlan"
        return result

    with _running_http(app) as base:
        tools = post(base, "tools/list", {})
        ok = post(base, "tools/call", {"name": "search", "arguments": {"query": "去中心化金融"}})
        bad = post(base, "tools/call", {"name": "read_page", "arguments": {"path": "../bad.md"}})
        gated = post(base, "tools/call", {"name": "ask", "arguments": {"question": "q"}})
        # 反例：本例旧写法（只在 `_meta` 里放协议版本、无头）→ 握手时代：SSE、无 resultType。
        legacy = raw(base, "tools/list", {"_meta": {PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION}}, {})
        # 带了版本头，路由头就被强制：缺 `Mcp-Name` 或与 body 不符 → 400 / -32020。
        modern_hdr = {"mcp-protocol-version": LATEST_PROTOCOL_VERSION, "mcp-method": "tools/call"}
        call = {"name": "search", "arguments": {"query": "x"}, "_meta": envelope}
        no_name = raw(base, "tools/call", call, modern_hdr)
        wrong_name = raw(base, "tools/call", call, {**modern_hdr, "mcp-name": "ask"})

    # 现代 era 上工具集与门控同形（http 默认无 ask，决策P4.17-3）。
    assert {t["name"] for t in tools["tools"]} == {
        "list_kbs", "search", "read_page", "list_pages", "graph", "health", "lint",
    }
    assert gated["isError"] is True and "ask" in gated["content"][0]["text"]
    # wire 仍 camelCase；结构化信封与握手 era 一致。
    assert ok["isError"] is False and ok["structuredContent"]["results"]
    # in-band 越界仍是**我们的**受控中文文案（不是 SDK 接管，见 test_read_page_traversal_blocked）。
    assert bad["isError"] is True and "路径越界（须在 wiki/ 内）" in bad["content"][0]["text"]

    assert legacy.status_code == 200 and legacy.headers["content-type"].startswith("text/event-stream")
    legacy_result = next(
        json.loads(ln[len("data:") :].strip()) for ln in legacy.text.splitlines() if ln.startswith("data:")
    )["result"]
    assert "resultType" not in legacy_result

    for resp in (no_name, wrong_name):
        assert resp.status_code == 400 and resp.json()["error"]["code"] == -32020


@pytest.mark.parametrize(
    ("app_host", "app_allowed"),
    [
        ("127.0.0.1", None),  # 默认本机形态
        ("192.168.1.5", ["kb.example.internal"]),  # 反向代理形态（决策P4.17-5 要求显式 --allowed-host）
    ],
)
def test_http_rejects_forged_host_and_origin(kb_mcp, app_host, app_allowed):
    """DNS-rebinding 防护在**真传输上**生效（决策P4.17-5/P4.18-4）：伪造 `Host` → 421、伪造 `Origin` → 403。

    `test_http_security_derives_allowed_hosts` 只校验 `_http_security()` 这个纯函数的推导，证不了它抵达了
    传输层。**非环回那档是变异检测的关键**：已实测，把 `_build_http_app` 里的 `transport_security=` kwarg
    去掉后——
    - 绑环回时 SDK 的自动兜底白名单（仅 127.0.0.1/localhost/::1）照样回 421，这档抓不到；
    - 给非环回 `host` 时兜底不生效、**完全没有** Host/Origin 校验，伪造请求返回 200。
    当时既有的全部 http 用例在该状态下依旧全绿，所以这一档必须在。
    """
    import httpx2

    mcp = build_mcp(kb_mcp, runner=_ok_runner, allow_ask=False)
    app = mcp_server._build_http_app(mcp, host=app_host, allowed_hosts=app_allowed, token=None)
    hdr = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "c", "version": "1"},
        },
    }

    # 注：不论 app 的 `host` 参数是什么，uvicorn 都绑环回（测试不真占内网地址）；环回三件套恒在白名单里，
    # 故这条"正常请求"在两档下都该放行。
    with _running_http(app) as base:
        ok = httpx2.post(f"{base}/mcp", headers=hdr, json=init)
        forged_host = httpx2.post(f"{base}/mcp", headers={**hdr, "host": "evil.example.com"}, json=init)
        forged_origin = httpx2.post(
            f"{base}/mcp", headers={**hdr, "origin": "http://evil.example.com"}, json=init
        )

    assert ok.status_code == 200  # 环回 Host 正常放行
    assert forged_host.status_code == 421
    assert forged_origin.status_code == 403


def test_http_is_stateless(kb_mcp):
    """无状态姿态在**真传输上**生效（决策P4.17-7/P4.18-4）：响应不发 `Mcp-Session-Id`，后续 POST 也不需要。

    已实测：`_build_http_app` 里少传 `stateless_http=True`，`initialize` 的响应立刻带上
    `mcp-session-id: <hex>`（服务端会话状态），而 SDK 客户端往返用例照旧全绿——客户端会透明回传 session
    id，手写帧用例又只发一次 POST，没人会发现。故把"没有 session"写成断言。
    """
    import httpx2

    mcp = build_mcp(kb_mcp, runner=_ok_runner, allow_ask=False)
    app = mcp_server._build_http_app(mcp, host="127.0.0.1", allowed_hosts=None, token=None)
    hdr = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

    with _running_http(app) as base:
        first = httpx2.post(
            f"{base}/mcp",
            headers=hdr,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "c", "version": "1"},
                },
            },
        )
        # 第二个 POST 是**另一条**连接，且不带任何 session 头——有状态服务端会在此拒绝。
        second = httpx2.post(
            f"{base}/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )

    assert first.status_code == 200 and "mcp-session-id" not in first.headers
    assert second.status_code == 200 and "mcp-session-id" not in second.headers
    frame = next(
        json.loads(ln[len("data:") :].strip())
        for ln in second.text.splitlines()
        if ln.startswith("data:")
    )
    assert frame["result"]["tools"]  # 无 session 也照样服务


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_http_end_to_end_token_gate(kb_mcp):
    """裹 token 中间件后：缺/错 Authorization → 真 401；正确 Bearer → MCP 握手成功。"""
    import httpx2
    from mcp import ClientSession

    mcp = build_mcp(kb_mcp, runner=_ok_runner, allow_ask=False)
    app = mcp_server._build_http_app(mcp, host="127.0.0.1", allowed_hosts=None, token="s3cr3t")

    async def initialize_ok(base):
        # v2 的 `streamable_http_client` 不再收 `headers=`（B6）：带 Authorization 须自备 http 客户端。
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer s3cr3t"}) as http_client:
            async with _http_client(f"{base}/mcp", http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    return (await session.initialize()) is not None

    with _running_http(app) as base:
        # 缺 token / 错 token：token 中间件在最外层，直接 401（先于 MCP 内容协商）。
        no_auth = httpx2.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        wrong = httpx2.post(
            f"{base}/mcp",
            headers={"Authorization": "Bearer nope"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert no_auth.status_code == 401 and wrong.status_code == 401
        # 正确 token：MCP 握手成功。
        assert asyncio.run(initialize_ok(base)) is True
