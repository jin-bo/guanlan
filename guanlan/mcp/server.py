"""`serve_mcp(...)`：起只读 MCP 服务（P4.10 stdio + P4.17 Streamable HTTP，见 docs/P4.10-MCP宿主.md
§1/§2、docs/P4.17-MCP远程传输.md）。

**底座**：官方 `mcp` SDK **v2**（`MCPServer`，P4.18 从 v1 的 `FastMCP` 迁来，见 docs/P4.18-MCP2.0迁移.md）
——命令契约/工具集/只读契约/退出码全部逐字保留（决策P4.18-1），改的只是 import、`serverInfo.version`
（决策P4.18-12）与 http 姿态的传参位置（决策P4.18-4）。SDK v2 同时服务协议 `2026-07-28` 与握手时代旧
修订（客户端首帧决定本连接 era），故已注册的 stdio/http 客户端零改（决策P4.18-7）。

P4「可选宿主层」的**第二种传输**（stdio ⇄ Web 的 HTTP+SSE）：把同一套只读核心暴露给任意 MCP
客户端（Claude Code / Codex / Cursor）。**方向澄清（决策P4.10-6）**：guanlan 在此作 MCP **服务端**，
把 wiki 只读暴露给外部 Agent；与 DESIGN §1.22「Tool 注入」（Agentao 作 MCP **客户端**消费外部工具）
同名、**方向相反**。

P4.17 在此之上加**第二种 MCP 传输**——官方 **Streamable HTTP**（`--transport http`），让 wiki 能被
跨进程/跨机 MCP 客户端消费，而不必与调用方同机、由其作子进程拉起。**同一套只读工具逻辑、同一零写契约、
只换传输**：`tools.py` 零改、`build_mcp` 仅加一个 `allow_ask` 注册门（http 默认不暴露昂贵的 `ask`），
传输/绑定/鉴权全部接线收在 `serve_mcp`（见下 §http 姿态）。**安全默认**：仍绑 `127.0.0.1`（决策P4.17-2，
沿用决策P4-4 红线）、非环回强制 bearer token 否则拒启、无状态 `stateless_http` + DNS-rebinding 防护、
TLS 外置。完整 OAuth / 多租户 source 级 scoping 显式推 E2（本文不做）。

姿态（镜像 P4.9 reader）：

- **只读、KB 零字节写入**（决策P4.10-3）：`require_kb_root(writable=False)`（只需 `wiki/` 在）；
  **不注册任何写工具**。`ask` 走 CLI query 只读子进程路径（与 `guanlan query` 字节同源）。
- **stdio 通道洁净**（决策P4.10-13，最高优先不变量）：stdout 即 JSON-RPC 传输帧——server 路径
  **绝不向 stdout 写非协议字节**（一个杂散 print 即破帧）。故只调**核函数（返对象）**、绝不调
  `*_entrypoint`/`format_report` 等打印壳；SDK 日志默认走 stderr。P4.18 起在**真 stdio 子进程**上逐帧
  实证（`tests/test_mcp.py::test_stdio_subprocess_emits_only_jsonrpc_frames`）。
  实证的**边界**（v2 实测，别当成"全程由我们的测试保护"）：v2 的 `stdio_server()` 在服务期把 **fd 1 改指
  stderr**，故服务期任何 print / `os.write(1, …)`（含 OTel 若某天真吐字节——它默认只依赖
  `opentelemetry-api`、无 SDK/无 exporter 故为 no-op）都进不了帧，这层是 SDK 的**结构性保证**；我们的
  用例真正守的是 SDK 接管 fd 1 **之前**那段窗口（`require_kb_root` / P5.4 预热 / `build_mcp` / argparse），
  也正是我们自己的代码可能泄漏的地方。两层叠起来才是完整的洁净保证。
- **handler 异步姿态**（决策P4.10-15）：MCP 是异步 JSON-RPC、客户端可并发多 in-flight，故每个工具
  注册为 `async def`、阻塞核逻辑经 `anyio.to_thread.run_sync` 卸离事件循环（一次慢 `ask` 不饿死并发
  廉价 `search`）。并发 `search` 对共享 `CorpusCache` 的临界区靠 cache 自持锁兜底。
- **无新退出码**（决策P4.10-7）：正常停服 `EXIT_OK`；非知识库根 / 用法错由 `require_kb_root` 抛
  `GuanlanError(EXIT_USAGE)`、CLI 捕获。工具内错误走 MCP in-band tool error、不映射进程退出码。
"""

from __future__ import annotations

import functools
import hmac
import logging
import os
import re
import signal
import threading
from pathlib import Path

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from .. import __version__, stopscope
from ..errors import EXIT_OK, GuanlanError
from ..paths import require_kb_root
from ..runtime import AgentRunner
from ..search import CorpusCache
from .crossask import tool_ask_kbs
from .defaults import DEFAULT_HOST, DEFAULT_PORT, DEFAULT_TRANSPORT
from .oplog import HEALTHZ_PATH, Readiness, observe, stderr_log
from .skills import GuanlanSkills, load_query_skill
from .tools import (
    AskEnvelope,
    GraphEnvelope,
    KbsEnvelope,
    PageEnvelope,
    PagesEnvelope,
    HealthEnvelope,
    ReportEnvelope,
    SearchEnvelope,
    dir_label,
    pick_kb,
    tool_graph,
    tool_health,
    tool_list_kbs,
    tool_list_pages,
    tool_lint,
    tool_read_page,
    tool_search_kbs,
    unreadable_kbs,
)

__all__ = ["build_mcp", "serve_mcp"]

_logger = logging.getLogger(__name__)

# 帮助客户端区分「服务端」与「Tool 注入」反向（决策P4.10-6，§7 方向不混）。
_INSTRUCTIONS = (
    "观澜（GuānLán）只读 MCP **服务端**：把一个本地 wiki 知识库的检索/读页/图谱/体检能力暴露为只读工具。"
    "本服务是 guanlan 作 MCP 服务端（与 Agentao 作 MCP 客户端的『Tool 注入』方向相反）。"
    "建议工作流：先用 `search`+`read_page` 召回并读取候选页自行综合（正文里的 `[[链接]]` 可直接 "
    "`read_page(name=…)` 顺链）；仅当需要观澜式带 `[[引用]]` 的"
    "服务端综合时才用较慢、较贵的 `ask`。`list_pages`/`graph` 无分页，大库上先 `search` 收窄。"
    "支持 MCP Skills 扩展的客户端可发现并激活 `guanlan-query` skill，内含上述查询工作流。"
)

# 只读契约（决策P4.10-3）经 MCP `ToolAnnotations` 显式告知客户端：带只读门的客户端（如 agentao
# read-only 模式）只放行 `readOnlyHint=true` 且非 destructive 的工具，缺注解即一律拒——某只读
# 记忆客户端正是撞在这里。零 LLM 工具只读 + 幂等 + 闭域；`ask` 同样只读，但综合结果不幂等、且会调
# 外部 LLM（openWorld）。
_READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
_READ_ONLY_ASK = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)

_SEARCH_DESC = (
    "确定性整页召回（BM25 + 中文 2-gram + 标题/别名加权），按相关度降序返回候选页 + 片段。"
    "**优先用它召回候选页**再 `read_page` 综合，比裸列目录更全（命中正文、别名、跨义）。"
    "page 字段带 `wiki/` 前缀、可直接喂 `read_page`。命中 source 页时，`citation` 给出它的来源文档与版本。"
    "纯读、不写盘。"
)
_READ_PAGE_DESC = (
    "读取单页正文。`path` 与 `name` 恰好给一个：`path` 用 `search` 结果里的 page 字段（相对库根、"
    "带 `wiki/` 前缀，如 `wiki/entities/DeFi.md`）；`name` 传页名、别名或正文里 `[[链接]]` 的文字，"
    "按页名/别名解析到库内页——用于顺着正文内链读页，省一次 `search`。返回的 path 是实际读到的页。"
    "坏/缺 frontmatter 不报错。`with_citations=true` 时另返回 `citations`：本页的来源文档，以及正文中带行号的引用"
    "对应的原文位置。它可能比正文还长，只在要做可点击引用时才开。纯读、不写盘。"
)
_LIST_PAGES_DESC = (
    "枚举库内全部非 config 内容页（path/title/type）。**无分页**——大库上请先用 `search` 收窄。"
    "纯读、不写盘。"
)
_GRAPH_DESC = (
    "返回 wiki 链接图（节点/边/统计，含社区若已落）。**无分页**，大库上体量可能很大。"
    "只读、**不写** `graph/` 派生物。"
)
_HEALTH_DESC = (
    "文件级结构体检：桩页 + index↔磁盘同步 + source 页原文（零 LLM，建议非门禁）。纯读、不写盘。"
    "另带 `flash_pending`：待加深的快速收录页（只建了摘要页），是状态不是问题，没有时为空列表。"
)
_LINT_DESC = "图感知结构 lint：孤儿 / 断链 / 缺失实体（零 LLM，建议非门禁）。纯读、不写盘。"
_ASK_DESC = (
    "把问题交给观澜自己的只读 Agentao，综合出**带 `[[引用]]`** 的答案（重路径：慢 + 费 token）。"
    "**不是检索面的替代**——优先 `search`+`read_page` 自行综合，仅当需要观澜式带引用综合时才用它。"
    "`citations` 按答案中的原样引用文本（`ref`）给出对应的页、来源文档与原文位置。"
)

_LIST_KBS_DESC = "列出本服务挂的知识库（`kb_id` 与名称）。只有一个库时用不到它。纯读、不写盘。"

# 只在挂了多个库时追加到说明里：单库客户端看到的文字不变。
_MULTI_SEARCH = " 本服务挂了多个库：`kb_ids` 选要查的库，不给即查全部；`limit` 是每库条数，结果按库分组，查不了的库列在 `failed`。"
_MULTI_ONE = " 本服务挂了多个库，必须用 `kb_id` 指定一个。"
_MULTI_ASK = (
    " 本服务挂了多个库，必须用 `kb_ids` 指定要问哪些。问多个时各库并行作答再汇总，引用写成 `[[库:页]]`；"
    "问 N 个库要调 N+1 次模型。没查成的库列在 `failed`。"
)

# 库标识会写进引用 `[[库:页]]`，故不许含 `:`、`[`、`]`、空白等；`\w` 含中文。
_KB_ID_RE = re.compile(r"[\w.-]+")


def parse_kbs(specs: list[str]) -> dict[str, Path]:
    """`--kb ID=目录`（可重复）→ {kb_id: 库根}；写法不对、标识或目录重复、目录无效都拒启（P4.38）。"""
    kbs: dict[str, Path] = {}
    for spec in specs:
        kb_id, sep, path = spec.partition("=")
        if not sep or not path or not _KB_ID_RE.fullmatch(kb_id):
            raise GuanlanError(
                f"--kb 写法不对：{spec}。应为 `--kb 标识=目录`，标识只能用文字、数字、`_`、`-`、`.`。"
            )
        if kb_id in kbs:
            raise GuanlanError(f"--kb 标识重复：{kb_id}。")
        root = require_kb_root(path, writable=False)
        for other, mounted in kbs.items():
            # 多半是抄错目录：放行会把同一篇当成两个库的来源。用 samefile 不比字符串：大小写不敏感的盘上
            # （macOS/Windows）`resolve` 不规范化大小写，写法不同也可能是同一目录。
            if os.path.samefile(mounted, root):
                raise GuanlanError(f"--kb {other} 与 {kb_id} 指向同一个目录：{root}。")
        kbs[kb_id] = root
    return kbs


def _as_kbs(root: Path | dict[str, Path]) -> dict[str, Path]:
    """单个库根或 `{kb_id: 库根}` → 后者，路径已 resolve；单个库根的 `kb_id` 取目录名。"""
    if isinstance(root, dict):
        return {kb_id: Path(p).resolve() for kb_id, p in root.items()}
    single = Path(root).resolve()
    return {dir_label(single) or "kb": single}


def build_mcp(
    root: Path | dict[str, Path],
    *,
    model: str | None = None,
    runner: AgentRunner | None = None,
    search_cache: CorpusCache | None = None,
    allow_ask: bool = True,
) -> MCPServer:
    """构造注册了只读工具的 MCPServer（不跑事件循环，供测试直接 `call_tool`）。

    `root` 是单个库根，或多库的 `{kb_id: 库根}`（P4.38）；单个库根的 `kb_id` 取目录名。

    `search_cache` 缺省新建一个长驻 `CorpusCache`（决策P4.10-11）——`search` 工具的多次调用复用它、
    只重建变更页。`model` 仅 `ask` 用（覆盖其 Agentao 模型）；`runner` 注入点供测试打桩、不打真实 LLM。

    `allow_ask`（P4.17 唯一增量，决策P4.17-11）：零 LLM 只读工具**无条件注册**；
    仅 `ask` 的注册包进 `if allow_ask:`。stdio 传输恒传 `True`；http 传输默认
    `False`，须 `--allow-ask` 显式补 `ask`（决策P4.17-6：不把昂贵 LLM 工具默认放上网络面）。
    传输/绑定/鉴权一律不进 build_mcp——那些全在 `serve_mcp`（保 build_mcp 单一职责，决策P4.17-11）。
    """
    # 归一化根（决策P4.10-9）：`_safe_wiki_file` 内部 `.resolve()` 后做 `relative_to(root)`——root
    # 未 resolve 时（如 macOS /var→/private/var 符号链接、或直建测试传相对路径）会 ValueError。
    # serve_mcp 经 require_kb_root 已 resolve，这里对**直建调用**再兜一层，保 read_page 路径口径稳定。
    kbs = _as_kbs(root)
    multi = len(kbs) > 1
    cache = search_cache if search_cache is not None else CorpusCache()
    startup_model = model  # 闭包捕获启动 --model：ask 工具的 `model` 入参会同名遮蔽，须先存别名。
    # log_level=WARNING：压掉 MCPServer 每请求一行的 INFO（"Processing request…"）。这些走 **stderr**
    # （非协议通道，不破 stdio 帧），但对直接拉起本 server 的客户端是噪声；降到 WARNING 更像个好公民。
    # 注：这是 **Python logging 级别**，不是协议 `logging` 能力（后者被 SEP-2577 废弃、我们本就没用）。
    # version=__version__（决策P4.18-12）：SDK v1 在 `initialize.serverInfo.version` 回的是**所装 mcp SDK
    # 的版本**（实测 1.29 回 '1.29.0'）、v2 默认回空串——两者都不是 guanlan 的版本，故显式传自己的，
    # 单一来源 `guanlan/__init__.py`。这是本半阶段唯一主动引入的 wire 变化。
    # P4.24：经 Skills 扩展发布只读 `guanlan-query`（两种传输都挂、无旗标，决策P4.24-1）。skill 文件若坏只
    # 可能是打包错误——`load_query_skill` 记 WARNING 返回 None，此处就不挂扩展、工具照常（决策P4.24-10）。
    bundle = load_query_skill()
    mcp = MCPServer(
        "guanlan",
        version=__version__,
        instructions=_INSTRUCTIONS
        + (f"本服务挂了多个知识库，`kb_id` 为：{'、'.join(kbs)}。" if multi else ""),
        log_level="WARNING",
        extensions=[GuanlanSkills(bundle)] if bundle is not None else [],
    )

    # 各工具一律 async：阻塞核逻辑卸 to_thread（决策P4.10-15/决策P4.18-5——v2 会把同步 handler 自动卸
    # worker thread，但我们保留显式卸载：零行为风险，且 ask 的慢子进程仍须自己控）；返回类型注解
    # （TypedDict）驱动 SDK 自动生成 output schema → structuredContent + JSON 文本块兜底（决策P4.10-10）。

    async def in_thread(name: str, chosen: list[str] | None, fn):
        """在工作线程里跑工具，失败时记一行日志（#300）。调用方乱填的库标识不进日志。"""
        picked = [k for k in dict.fromkeys(chosen or ()) if k]  # 去重：重复的标识不能把日志行撑长
        if not picked and (name == "search" or not multi):  # 不给即全部 / 唯一的那个
            picked = list(kbs)
        known = [k for k in picked if k in kbs]
        return await anyio.to_thread.run_sync(lambda: observe(name, known, fn))

    @mcp.tool(name="list_kbs", description=_LIST_KBS_DESC, annotations=_READ_ONLY)
    async def list_kbs() -> KbsEnvelope:
        return tool_list_kbs(kbs=kbs)

    @mcp.tool(
        name="search", description=_SEARCH_DESC + (_MULTI_SEARCH if multi else ""), annotations=_READ_ONLY
    )
    async def search(query: str, limit: int = 10, kb_ids: list[str] | None = None) -> SearchEnvelope:
        return await in_thread(
            "search",
            kb_ids,
            functools.partial(tool_search_kbs, query, limit, kb_ids, kbs=kbs, search_cache=cache),
        )

    one = _MULTI_ONE if multi else ""

    async def on_kb(name: str, tool, chosen: str, *args, **kwargs):
        """在工作线程里选库并跑单库工具：选库要探目录，库在网络盘上卡住时不能拖住事件循环。"""
        return await in_thread(name, [chosen], lambda: tool(*args, root=pick_kb(kbs, chosen), **kwargs))

    @mcp.tool(name="read_page", description=_READ_PAGE_DESC + one, annotations=_READ_ONLY)
    async def read_page(
        path: str = "", name: str = "", kb_id: str = "", with_citations: bool = False
    ) -> PageEnvelope:
        # P4.24：`name` 是新增的可选入参（按页名顺链）；只传 `path` 的旧调用字节等价（决策P4.24-12）。
        # 注解**必须是纯 `str`**、不能写 `str | None`：SDK 对非纯 str 注解的入参会先 `json.loads`，解析出
        # 列表/对象/布尔/null 就替换原值——`name="[[2024]]"` 会变成列表、`name="null"` 会变成 None。
        # 故用空串表「未提供」（代价：`path=""` 从「越界」改报「须恰好提供一个」，两者都是错误返回）。
        return await on_kb(
            "read_page",
            tool_read_page,
            kb_id,
            path or None,
            name or None,
            with_citations,
            kb_id=kb_id or next(iter(kbs)),
        )

    @mcp.tool(name="list_pages", description=_LIST_PAGES_DESC + one, annotations=_READ_ONLY)
    async def list_pages(kb_id: str = "") -> PagesEnvelope:
        return await on_kb("list_pages", tool_list_pages, kb_id)

    @mcp.tool(name="graph", description=_GRAPH_DESC + one, annotations=_READ_ONLY)
    async def graph(kb_id: str = "") -> GraphEnvelope:
        return await on_kb("graph", tool_graph, kb_id)

    @mcp.tool(name="health", description=_HEALTH_DESC + one, annotations=_READ_ONLY)
    async def health(kb_id: str = "") -> HealthEnvelope:
        return await on_kb("health", tool_health, kb_id)

    @mcp.tool(name="lint", description=_LINT_DESC + one, annotations=_READ_ONLY)
    async def lint(kb_id: str = "") -> ReportEnvelope:
        return await on_kb("lint", tool_lint, kb_id)

    # `ask` 是唯一 LLM 工具：stdio 恒注册（allow_ask=True）；http 默认不注册（决策P4.17-6）——
    # 任意能连到端口的客户端都能触发付费 LLM 子进程 = 成本/DoS 放大 + 子进程写探问放大，故须
    # `--allow-ask` 显式承担。零 LLM 工具已无条件注册在上、与此门无关。
    if allow_ask:

        @mcp.tool(
            name="ask", description=_ASK_DESC + (_MULTI_ASK if multi else ""), annotations=_READ_ONLY_ASK
        )
        async def ask(
            question: str, model: str | None = None, kb_ids: list[str] | None = None
        ) -> AskEnvelope:
            # ask 子进程可数十秒，须卸 to_thread——否则一次 ask 饿死并发廉价 search（决策P4.10-15）。
            # model（工具入参）or startup_model（启动 --model）or None，在 crossask / tool_ask 内解析（决策P4.10-5）。
            return await in_thread(
                "ask",
                kb_ids,
                functools.partial(
                    tool_ask_kbs,
                    question,
                    model,
                    kb_ids,
                    kbs=kbs,
                    startup_model=startup_model,
                    runner=runner,
                    search_cache=cache,  # 宿主召回复用 server 级（已预热的）cache，免每问全库冷算
                ),
            )

    return mcp


# ───────────────────────── P4.17：Streamable HTTP 传输接线 ─────────────────────────

# 环回三件套：`serve_mcp` 用它判「非环回强制 token」（决策P4.17-2），`_http_security` 用它恒放行同机
# 客户端的 Host 头。`0.0.0.0`/`::` 是**绑定通配**、不是环回，故不在此集合（绑它们须显式 token）。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# DNS-rebinding 白名单的环回默认档（与 mcp SDK 默认一致）：同机客户端恒可连（Host 头校验层面）。
_LOCALHOST_HOST_PATTERNS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
_LOCALHOST_ORIGIN_PATTERNS = ("http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*")


def _host_label(host: str) -> str:
    """把裸 IPv6 字面量（绑定地址）包成 Host 头形态 `[addr]`；IPv4/域名/已加括的原样返回。

    IPv6 客户端发的 `Host` 是 `[fe80::1]:port`（带方括号），故派生白名单也须用括号形，否则 SDK 的
    `startswith` 通配匹配对不上、每个请求 421（决策P4.17-5 修正）。含 `:` 且未加括即判为 IPv6 字面量。
    """
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _allowed_host_patterns(entry: str) -> list[str]:
    """一个 `--allowed-host` 值 → 白名单里的 Host 档：精确 + 任意端口通配，大小写归一为小写。

    DNS 名大小写不敏感、SDK 却按字节精确匹配，故统一小写（决策P4.17-5 修正）。已带 `:*` 的原样收；否则
    额外补一档任意端口通配（剥掉显式端口后加 `:*`），兼容『反代 TLS 终止后裸域名』与『域名:端口』两形。
    """
    entry = entry.strip().lower()
    if not entry:
        return []
    pats = [entry]
    if entry.endswith(":*"):
        return pats
    if entry.startswith("["):  # IPv6 字面量 [addr] 或 [addr]:port
        base = entry.split("]", 1)[0] + "]"
    else:  # 域名/IPv4：仅当末段是纯数字端口才剥
        head, sep, tail = entry.rpartition(":")
        base = head if (sep and tail.isdigit()) else entry
    wildcard = f"{base}:*"
    if wildcard != entry:
        pats.append(wildcard)
    return pats


def _http_security(host: str, allowed_hosts: list[str] | None) -> TransportSecuritySettings:
    """据 `--host` / `--allowed-host` 派生 DNS-rebinding 白名单（决策P4.17-5）。

    环回三件套恒放行（同机客户端）；绑到**具体非环回地址**时补该地址（IPv6 加方括号）；`--allowed-host`
    显式补反代对外域名（否则反代透传的外部 `Host` 会被 rebinding 防护拒掉，见 §4/§5）。`allowed_hosts`
    派生自 `--host`、**不写死 localhost**；只校 `Host`（origins 同步派生以免误杀反代下的浏览器客户端），
    不做复杂 origin 策略。注：`0.0.0.0`/`::` 绑定通配本身不是可用 `Host` 值，须由 `--allowed-host` 声明
    对外 Host（serve_mcp 在缺失时拒启）。
    """
    hosts = list(_LOCALHOST_HOST_PATTERNS)
    origins = list(_LOCALHOST_ORIGIN_PATTERNS)
    # 绑到具体非环回地址（非 0.0.0.0/:: 绑定通配）时，放行该地址自身的任意端口。
    if host not in _LOOPBACK_HOSTS and host not in ("0.0.0.0", "::", ""):
        label = _host_label(host)
        hosts.append(f"{label}:*")
        origins.extend((f"http://{label}:*", f"https://{label}:*"))
    for entry in allowed_hosts or ():
        for pat in _allowed_host_patterns(entry):
            hosts.append(pat)
            origins.extend((f"http://{pat}", f"https://{pat}"))
    # 去重保序（dict 保插入序）。
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(hosts)),
        allowed_origins=list(dict.fromkeys(origins)),
    )


class _BearerTokenMiddleware:
    """最小 ASGI 中间件：仅对 http 请求做 `Authorization: Bearer <token>` **常量时间**比对，失败即 401。

    P4.17 唯一的鉴权代码（决策P4.17-2），约十余行：**明确不引** OAuth / resource-server 元数据 / scope /
    用户模型 / token 轮换（那些是 E2）。非 http scope（lifespan / websocket）**原样透传**——保住
    `streamable_http_app()` 的 lifespan（`session_manager.run()`）不被这层拦掉。

    唯一的例外是 `GET /healthz`（决策P4.17-12）：路径与方法都逐字相等才免 token，其余（含 HEAD、尾斜杠）照旧要。
    它仍会走到内层路由，在那里过 Host / Origin 校验。
    """

    def __init__(self, app, token: str) -> None:
        self._app = app
        self._token = token.encode()  # serve_mcp 已 strip；此处只存凭据本体、scheme 单独判。

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or (
            scope.get("method") == "GET" and scope.get("path") == HEALTHZ_PATH
        ):
            await self._app(scope, receive, send)
            return
        presented = b""
        for key, value in scope.get("headers") or ():
            if key == b"authorization":
                presented = value
                break
        # 拆 `Bearer <token>`：scheme 按 RFC 7235 大小写不敏感（`bearer` 亦合法）、容多空格；凭据本体走
        # compare_digest 抗时序侧信道（长度会泄漏、内容不泄漏，标准做法可接受）。
        parts = presented.split(None, 1)
        ok = (
            len(parts) == 2
            and parts[0].lower() == b"bearer"
            and hmac.compare_digest(parts[1].strip(), self._token)
        )
        if not ok:
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"text/plain; charset=utf-8"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b"Unauthorized"})
            return
        await self._app(scope, receive, send)


def _build_http_app(
    mcp: MCPServer,
    *,
    host: str,
    allowed_hosts: list[str] | None,
    token: str | None,
    kbs: dict[str, Path] | None = None,
):
    """配置 http 姿态（无状态 + DNS-rebinding 白名单）并返回（按需裹 token 闸的）ASGI app。

    姿态经 `streamable_http_app()` 的 **kwargs** 传入（决策P4.18-4）：SDK v2 把传输参数从构造期/`settings`
    移到了 app 工厂与 `run()`——`stateless_http`/`transport_security`/`host` 已**不在** `Settings` 里
    （v1 那条"后置赋值 `mcp.settings.*`"的路子在 v2 上直接 `ValueError: "Settings" object has no field`）。
    `host=` 只影响 SDK 的"环回且未给 transport_security 时自动补默认白名单"兜底分支；我们**总是**显式传
    `transport_security`，故该兜底不生效，传它只为不与 SDK 语义打架。端口不在此处——由 `_serve_http`
    直接给 uvicorn。token 非空则外裹一层 `_BearerTokenMiddleware`（决策P4.17-2）。

    返回的 Starlette app **自带** `lifespan=session_manager.run()`（v2 与 v1 同）——故 `_serve_http` 直接
    `uvicorn.run(app)` 即可；迁移指南里"宿主须自己进 `session_manager.run()`"只针对把它 mount 进别的
    ASGI 宿主，我们不 mount。

    `kbs`：给了就挂上探活端点 `GET /healthz`（#300），检查这些库读不读得到。
    """
    security = _http_security(host, allowed_hosts)  # 决策P4.17-5
    if kbs is not None:
        ready = Readiness(functools.partial(unreadable_kbs, kbs), security)

        @mcp.custom_route(HEALTHZ_PATH, methods=["GET"], include_in_schema=False)
        async def healthz(request):
            return await ready(request)

    app = mcp.streamable_http_app(
        stateless_http=True,  # 决策P4.17-7：无 Mcp-Session-Id、无事件重放
        transport_security=security,
        host=host,
    )
    if token is not None:
        app = _BearerTokenMiddleware(app, token)
    return app


def _serve_http(
    mcp: MCPServer,
    *,
    host: str,
    port: int,
    allowed_hosts: list[str] | None,
    token: str | None,
    kbs: dict[str, Path] | None = None,
) -> None:  # pragma: no cover - 真起 uvicorn 阻塞长驻，单测走 _build_http_app + 线程内起服
    import uvicorn

    app = _build_http_app(mcp, host=host, allowed_hosts=allowed_hosts, token=token, kbs=kbs)
    # log_level=warning：与 stdio 分支 build_mcp 的 MCPServer log_level 同调，压掉 uvicorn 每请求 INFO。
    # 不用 `uvicorn.run`：它停服时先等请求做完，而跨库 `ask` 的子进程收不到终端的 Ctrl+C，会一直等到时限。
    # 故停服信号一到就停掉它们；其余收尾与 `uvicorn.run` 相同。
    class _Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)  # 端口被占等在这里就退出，走不到下一行
            _logger.info(
                "MCP 服务已启动 http://%s:%d/mcp 知识库 %d 个", _host_label(host), port, len(kbs or ())
            )

        def handle_exit(self, sig, frame):
            stopscope.stop_limited(0)  # 只置标志、不等：各工作线程自己结束子进程
            super().handle_exit(sig, frame)

    server = _Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    with stderr_log():
        try:
            server.run()
        except KeyboardInterrupt:
            pass
    if not server.started:
        raise SystemExit(3)  # 与 uvicorn 的 STARTUP_FAILURE 相同


def _stop_children_on_kill() -> None:
    """收到 SIGTERM / SIGHUP 时先停掉跨库 `ask` 的子进程，再按默认方式退出（P4.38）。

    stdio 客户端断开时终止的是本服务的进程组，而跨库的 Agentao 子进程各在自己的会话里、收不到。
    客户端通常只等 2 秒就改发 SIGKILL，故最多等 1.5 秒。http 下 SIGTERM / SIGINT 由 `_serve_http` 处理。
    """
    if threading.current_thread() is not threading.main_thread():
        return  # 只有主线程能装信号处理

    def handler(signum: int, _frame: object) -> None:
        stopscope.stop_limited(1.5)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        # 只接管默认处置：`nohup` 继承来的「忽略」照旧忽略。
        if sig is not None and signal.getsignal(sig) is signal.SIG_DFL:
            signal.signal(sig, handler)


def serve_mcp(
    root: str | Path,
    *,
    transport: str = DEFAULT_TRANSPORT,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    auth_token_env: str | None = None,
    allowed_host: list[str] | None = None,
    allow_ask: bool = False,
    kbs: list[str] | None = None,
    model: str | None = None,
    runner: AgentRunner | None = None,
) -> int:
    """起只读 MCP 服务，前台长驻直到客户端断开；正常停服返回 `EXIT_OK`。

    `transport="stdio"`（默认，与 P4.10 字节等价）：`mcp.run("stdio")` 阻塞跑事件循环，stdout 仅承载
    JSON-RPC 帧（决策P4.10-13）。`transport="http"`（P4.17）：Streamable HTTP，默认绑 `127.0.0.1:8766`。

    前置 `require_kb_root(writable=False)`（只需 `wiki/` 在）可能抛 `GuanlanError(EXIT_USAGE)`、由 CLI
    捕获转退出码（决策P4.10-3/7）。**绑定红线（决策P4.17-2）**：`--host` 非环回时**必须**经
    `--auth-token-env <ENVVAR>` 提供 bearer token（从环境变量读、绝不命令行明文/落盘），否则拒启
    `EXIT_USAGE`、不监听任何端口。`--allow-ask` 默认 `False`：stdio 恒有 `ask`，http 须 `--allow-ask`
    才有（决策P4.17-6）。

    `kbs`（P4.38）：`--kb ID=目录` 的原始写法；给了就挂这些库、不看 `root`。
    """
    target = parse_kbs(kbs) if kbs else require_kb_root(root, writable=False)
    if transport not in ("stdio", "http"):  # argparse 已 choices 约束；直建调用兜底。
        raise GuanlanError(f"未知 --transport：{transport}（应为 stdio 或 http）")

    # ── 绑定红线 + token 闸（决策P4.17-2），须在预热/建 server/绑端口**之前**校验、拒则零副作用 ──
    token: str | None = None
    if transport == "http":
        # 端口范围就地校验（否则越界端口会到 uvicorn.run 抛 OverflowError、_cmd_mcp 只捕 GuanlanError
        # → 裸 traceback）；与 web 宿主 `_ensure_port_free` 首检同口径。
        if not 1 <= port <= 65535:
            raise GuanlanError(
                f"端口须在 1–65535 之间：{port}。换一个端口：`guanlan mcp --transport http --port <N>`。"
            )
        if auth_token_env:
            # strip：空白-only（如误设 ' ' 或 `$(cat)` 带尾换行）不得被当作有效 token（否则弱鉴权裸暴露）。
            token = os.environ.get(auth_token_env, "").strip()
            if not token:
                raise GuanlanError(
                    f"--auth-token-env {auth_token_env} 指向的环境变量为空、纯空白或未设置；"
                    f"请先 `export {auth_token_env}=<token>` 再起服。"
                )
        if host not in _LOOPBACK_HOSTS and token is None:
            raise GuanlanError(
                f"--host {host} 绑定到非环回地址，必须经 --auth-token-env <ENVVAR> 提供 bearer token"
                "（决策P4.17-2）：拒绝把无鉴权的 wiki 裸暴露到网络。"
            )
        # 0.0.0.0/:: 是绑定通配符、不是客户端可用的 Host 值：不配 --allowed-host 则 DNS-rebinding 白名单
        # 只含环回、每个远程请求都 421（起而不可达）。拒启并明示，替代『静默不可达』（决策P4.17-5）。
        if host in ("0.0.0.0", "::") and not allowed_host:
            raise GuanlanError(
                f"--host {host} 是绑定通配符、不是客户端可用的 Host 值；请用 --allowed-host "
                "<对外域名或 IP[:端口]>（可重复）声明客户端连接用的 Host，否则请求会被 DNS-rebinding "
                "防护全部拒掉（决策P4.17-5）。"
            )

    # P5.4 候选①（决策P5.4-1）：MCP（stdio/http 皆）长驻，首个 `search` 工具调用同样付冷全扫。起服前
    # 自建 `CorpusCache` 并后台预热（daemon、失败静默，归口 `prewarm_async`），把冷算移出客户端首搜关键
    # 路径；预热只读 wiki/、零写盘、不碰 stdout（stdio 帧洁净不破，决策P4.10-13）。http 同样受益。
    cache = CorpusCache()
    for kb in target.values() if isinstance(target, dict) else (target,):
        cache.prewarm_async(kb / "wiki")
    # ask 门控（决策P4.17-6）：stdio 恒有 ask；http 须 --allow-ask。
    mcp = build_mcp(
        target,
        model=model,
        runner=runner,
        search_cache=cache,
        allow_ask=(transport == "stdio" or allow_ask),
    )
    _stop_children_on_kill()
    if transport == "stdio":
        mcp.run(transport="stdio")
    else:  # http：全部传输/绑定/鉴权接线在 serve_mcp（§4），build_mcp 不参与。
        _serve_http(mcp, host=host, port=port, allowed_hosts=allowed_host, token=token, kbs=_as_kbs(target))
    return EXIT_OK
