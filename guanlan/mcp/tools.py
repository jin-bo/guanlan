"""MCP 只读工具：薄壳，直接调既有核心函数（P4.10，见 docs/P4.10-MCP宿主.md §2/§3）。

**零业务智能**——每个工具只把 `search`/`pages`/`graph`/`health`/`lint`/`runtime` 的只读能力包成
一条 MCP 工具，绝不复制业务逻辑。所有工具：

- **带返回类型注解（`TypedDict`）**：SDK 据此自动生成 output schema，使结果落 `structuredContent`
  + JSON 文本块兜底（决策P4.10-10）；缺注解会退化为纯文本串、失对象契约。
- **统一 in-band error 总壳**（决策P4.10-16）：`@guard` 把任何核函数意外抛出收敛为 `ToolError`
  ——MCPServer/lowlevel 把它转成 MCP in-band tool error 返回调用方，**绝不冒泡杀 server / 破 stdio 帧**。
- **路径单一口径**（决策P4.10-9）：`page`/`path` 字段 = 相对库根、带 `wiki/` 前缀（如
  `wiki/entities/DeFi.md`），与 P5.0 `SearchHit.page` / Web 端点同口径；`read_page` 直接吃
  `search().results[i].page`，链路无拼接/剥前缀。

阻塞（读盘/分词/打分、`ask` 的子进程）由 `server.py` 的 async 包装经 `anyio.to_thread.run_sync`
卸离事件循环（决策P4.10-15）；本模块只放同步核逻辑。
"""

from __future__ import annotations

import functools
import os
import shutil
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

# pydantic 在 Python < 3.12 上要求 `typing_extensions.TypedDict`（非 `typing.TypedDict`）才能为
# TypedDict 生成 core schema——SDK 据返回类型注解生成 output schema 时正走这条路（决策P4.10-10/14）。
# 用 typing.TypedDict 会在 3.10/3.11 上 `PydanticUserError`、令全部工具注册失败（CI 下限 3.10）。
# typing_extensions 由 mcp→pydantic 必带，mcp extra 装上即在；不引新直接依赖。
# SDK v2（P4.18）上此约束不变——3.10 沙箱实测七工具 output schema 照旧全生成。
from typing_extensions import TypedDict

from mcp.server.mcpserver.exceptions import ToolError

from ..citations import CitationResolver, parse_refs
from ..graph import build_graph, graph_to_dict
from ..health import run_health
from ..lint import run_lint
from ..pages import (
    is_link,
    iter_pages,
    link_resolution_index,
    load_page,
    page_title,
    page_type,
    report_dict,
    resolve_owner,
    validate_page_arg,
)
from ..query import build_query_prompt
from ..readscope import readable_paths
from ..runtime import AgentRunner, run_agent_task
from ..search import CorpusCache, search_result_dict
from .oplog import ToolFault, log_error

__all__ = [
    "KbsEnvelope",
    "SearchEnvelope",
    "PageEnvelope",
    "PagesEnvelope",
    "GraphEnvelope",
    "ReportEnvelope",
    "HealthEnvelope",
    "AskEnvelope",
    "guard",
    "fan_out",
    "dir_label",
    "unreadable_kbs",
    "pick_kb",
    "tool_list_kbs",
    "tool_search",
    "tool_search_kbs",
    "tool_read_page",
    "tool_list_pages",
    "tool_graph",
    "tool_health",
    "tool_lint",
    "tool_ask",
    "ask_answer",
]

_F = TypeVar("_F", bound=Callable[..., Any])
_R = TypeVar("_R")


def guard(name: str) -> Callable[[_F], _F]:
    """统一 in-band error 总壳（决策P4.10-16）：核函数任何意外抛出 → `ToolError`。

    SDK 的 lowlevel `call_tool` handler 把 `ToolError`（及任何异常）转成 MCP in-band tool error
    （wire `isError=True`）返回调用方、server 不崩、stdio 帧不破（已核对 SDK 2.0.0：消息前缀
    `Error executing tool <name>: …` 与 v1 逐字同）。这层总壳只为给出
    **受控的中文消息**（不泄漏 traceback 到通道；意外异常的原文可能带服务器绝对路径，只给异常类型，#337）、并显式兑现决策P4.10-16；`search` 的 limit/query
    坏类型防御（决策P4.10-12）是它之内的细化、不替代它。
    """

    def deco(fn: _F) -> _F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except ToolError:
                raise  # 已是受控错误，原样上抛（避免二次包裹）。
            except Exception as exc:  # noqa: BLE001 — 总壳刻意吞一切，转 in-band
                kind = type(exc).__name__
                raise ToolFault(f"{name} 失败：内部错误（{kind}）。", "internal", kind) from exc

        return wrapper  # type: ignore[return-value]

    return deco


# ───────────────────────── 返回类型（驱动 FastMCP output schema） ─────────────────────────


class _KbRef(TypedDict):
    kb_id: str
    name: str


class KbsEnvelope(TypedDict):
    """`list_kbs` 信封：本服务挂的知识库（P4.38）。"""

    kbs: list[_KbRef]


class _KbFailure(TypedDict):
    kb_id: str
    error: str


class Citation(TypedDict):
    """一条结构化引用（P4.39，字段含义见 docs/P4.39-结构化引用.md §2）。拿不准的字段一律为空。"""

    ref: str | None  # 文中的原样引用文本，供调用方在正文里定位并换成链接
    kb_id: str
    page: str | None  # 找不到这一页 → None
    title: str | None
    raw: str | None
    raw_sha256: str | None
    source_sha256: str | None  # 上传原件的指纹
    version_status: str | None  # verified / drifted / unknown / missing；不是 source 页 → None
    line: int | None
    line_end: int | None
    pdf_page: int | None
    heading: str | None


class _SearchHit(TypedDict):
    kb_id: str
    page: str
    title: str
    type: str
    score: float
    snippet: str
    citation: Citation | None  # 命中 source 页时是它的来源文档，否则 None


class SearchEnvelope(TypedDict):
    """`search` 信封：`search_result_dict` 的字段，另加每条的 `kb_id` 与查不了的库 `failed`（P4.38）。

    多库时 `pages_searched` / `matched` 是各库之和，`results` 按库分组、不混排。
    """

    ok: bool
    query: str
    pages_searched: int
    matched: int  # 过收录门槛的页数；results 只是其中 top-limit。
    results: list[_SearchHit]
    failed: list[_KbFailure]


class PageEnvelope(TypedDict):
    """`read_page` 信封：单页正文（容错档，坏 frontmatter 不崩）。"""

    path: str
    title: str
    content: str
    citations: list[Citation]  # 只在 `with_citations` 时填，否则为空列表


class _PageRef(TypedDict):
    path: str
    title: str
    type: str


class PagesEnvelope(TypedDict):
    """`list_pages` 信封：非 config 页清单（从磁盘实时枚举）。"""

    pages: list[_PageRef]


class GraphEnvelope(TypedDict):
    """`graph` 信封：与 `graph_to_dict` 同形（节点/边/stats，含 P3.5 社区若已落）。"""

    generated_from: str
    stats: dict[str, int]
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]


class ReportEnvelope(TypedDict):
    """`health` / `lint` 信封：经 `pages.report_dict` 直接产出（不绕 `format_report` 字符串往返）。"""

    ok: bool
    pages_checked: int
    findings: list[dict[str, Any]]


class HealthEnvelope(ReportEnvelope):
    """`health` 信封：在 `ReportEnvelope` 上多一个 `flash_pending`（P5.6 待加深的快速收录页，没有时为空列表）。

    始终带这个键：SDK 按 TypedDict 生成输出 schema，可选键缺省时会被填成 null、过不了 schema 校验。
    CLI `health --json` 则只在非空时才带（守原字节契约），两边内容同源（`HealthReport.flash_pending`）。
    """

    flash_pending: list[str]


class AskEnvelope(TypedDict):
    """`ask` 信封：观澜只读 Agentao 综合出的带 `[[引用]]` 答案；`failed` 同 `search`（P4.38）。"""

    answer: str
    citations: list[Citation]
    failed: list[_KbFailure]


# ───────────────────────── 多库（P4.38，见 docs/P4.38-MCP多库.md） ─────────────────────────

# 同时检索的库数上限。
_SEARCH_WORKERS = 8


def _known_kb(kbs: dict[str, Path], kb_id: str) -> Path:
    root = kbs.get(kb_id)
    if root is None:
        raise ToolFault(f"没有这个知识库：{kb_id}。可选：{'、'.join(kbs)}。", "bad_request")
    return root


def _live_kb(kb_id: str, root: Path) -> Path:
    """服务运行中库目录被移走、卸载、没有读权限时明说，不当成「空库、没有命中」。

    用 `scandir` 真打开一次，不用 `is_dir()`：后者遇权限、挂载错误会抛 `OSError`（3.14 前），
    而目录在、却列不了时又返回真，随后 `rglob` 吞掉错误、得出空库。

    `wiki/` 在运行中被换成链接同样算读不到（启动时由 `require_kb_root` 拦，#337）：宿主自己的检索、读页不经
    agentao，不受 `read_paths` 限制，会跟着链接读到知识库以外。
    """
    if is_link(root / "wiki"):
        raise ToolFault(f"知识库 {kb_id} 当前读不到（wiki/ 是链接，不支持）。", "kb_unavailable")
    try:
        with os.scandir(root / "wiki"):
            pass
    except (FileNotFoundError, NotADirectoryError):
        raise ToolFault(f"知识库 {kb_id} 当前读不到（缺 wiki/ 目录）。", "kb_unavailable") from None
    except OSError as exc:
        raise ToolFault(
            f"知识库 {kb_id} 当前读不到（{exc.strerror or type(exc).__name__}）。", "kb_unavailable", type(exc).__name__
        ) from exc
    return root


def unreadable_kbs(kbs: dict[str, Path], checking: Callable[[str], None]) -> list[str]:
    """当前读不到的库（探活用，#300）；判据与工具选库时相同。查每个库之前先调 `checking(kb_id)`。"""
    bad = []
    for kb_id, root in kbs.items():
        checking(kb_id)
        try:
            _live_kb(kb_id, root)
        except ToolError:
            bad.append(kb_id)
    return bad


def pick_kb(kbs: dict[str, Path], kb_id: str) -> Path:
    """单库工具选库：只挂一个库时可省略 `kb_id`；多库时省略即报错并列出可选项，不猜。"""
    if not kb_id:
        if len(kbs) > 1:
            raise ToolFault(f"本服务挂了多个知识库，请指定要用哪个。可选：{'、'.join(kbs)}。", "bad_request")
        kb_id = next(iter(kbs))
    return _live_kb(kb_id, _known_kb(kbs, kb_id))


def dir_label(root: Path) -> str:
    """目录名，供写进返回值。Linux 上非 UTF-8 的目录名带代理字符，原样返回会让整个结果无法转成 JSON。"""
    return root.name.encode("utf-8", "replace").decode("utf-8")


def tool_list_kbs(*, kbs: dict[str, Path]) -> KbsEnvelope:
    return {"kbs": [{"kb_id": kb_id, "name": dir_label(root) or kb_id} for kb_id, root in kbs.items()]}


def fan_out(
    kbs: dict[str, Path], kb_ids: list[str], fn: Callable[[Path], _R], *, tool: str, workers: int
) -> tuple[dict[str, _R], list[_KbFailure]]:
    """在选定的各库上并行跑 `fn(库根)`，返回（按所选顺序的各库结果, 失败的库）。

    一个库失败只进失败清单，全部失败才报错。写错库名是调用方的错，一个都不跑、整次报错。

    部分失败时整次调用仍算成功，外层看不到，故每个失败的库在这里各记一行日志（#300）；只选了一个库时外层会记。
    """
    roots = [_known_kb(kbs, kb_id) for kb_id in kb_ids]

    def one(kb_id: str, root: Path) -> _R | ToolError:
        started = time.monotonic()
        try:
            return fn(_live_kb(kb_id, root))
        except ToolError as exc:
            if len(kb_ids) > 1:
                log_error("单库失败", tool, [kb_id], exc, started)
            return exc

    with ThreadPoolExecutor(max_workers=min(len(kb_ids), workers)) as pool:
        outcomes = dict(zip(kb_ids, pool.map(one, kb_ids, roots)))
    failed: list[_KbFailure] = [
        {"kb_id": k, "error": str(r)} for k, r in outcomes.items() if isinstance(r, ToolError)
    ]
    found = {k: r for k, r in outcomes.items() if not isinstance(r, ToolError)}
    if not found:
        message = "；".join(f"{f['kb_id']}：{f['error']}" for f in failed)
        only = next(iter(outcomes.values())) if len(outcomes) == 1 else None
        raise ToolFault(message, getattr(only, "kind", "all_failed"), getattr(only, "detail", None))
    return found, failed


@guard("search")
def tool_search_kbs(
    query: object,
    limit: object,
    kb_ids: list[str] | None,
    *,
    kbs: dict[str, Path],
    search_cache: CorpusCache,
) -> SearchEnvelope:
    """在选定的库（不给即全部）里各自 `tool_search`，按库分组拼起来；`limit` 是每库的条数。

    不跨库混排：BM25 的 IDF 按各库语料算，两库的分数不可比。
    """
    chosen = list(dict.fromkeys(kb_ids)) if kb_ids else list(kbs)
    found, failed = fan_out(
        kbs,
        chosen,
        lambda root: tool_search(query, limit, search_cache=search_cache, wiki=root / "wiki"),
        tool="search",
        workers=_SEARCH_WORKERS,
    )
    return {
        "ok": True,
        "query": next(iter(found.values()))["query"],
        "pages_searched": sum(r["pages_searched"] for r in found.values()),
        "matched": sum(r["matched"] for r in found.values()),
        "results": [
            {"kb_id": k, **hit, "citation": resolver.source(hit["page"])}
            for k, r in found.items()
            for resolver in (CitationResolver(kbs[k], k),)
            for hit in r["results"]
        ],
        "failed": failed,
    }


# ───────────────────────── 零 LLM 检索工具（无模型、可离线） ─────────────────────────


@guard("search")
def tool_search(
    query: object, limit: object, *, search_cache: CorpusCache, wiki: Path
) -> dict[str, Any]:
    """单个库的确定性整页召回（BM25 + CJK 2-gram + 标题/别名加权），复用 P5.0 内核 + P5.1 长驻 cache。

    `search_cache.search(wiki, q, limit=lim)`——走 server 级 `CorpusCache` 单一入口（P5.3 决策P5.3-4：
    内部配好 corpus + 反链文档先验 + 打分，无从漏传 inlinks），与 P5.1 Web 同款性能路径（corpus 按
    (mtime_ns,size) 增量重建、反链按语料签名 memo），**不**冷算 `search_pages`（决策P4.10-11）。并发临界区
    靠 `CorpusCache` 自持锁（决策P4.10-15）。`page` 带 `wiki/` 前缀、可直接喂 `read_page`。

    坏参数自防（决策P4.10-12，无 HTTP `Query(ge=1)` 兜底）：`limit` 经 `try/except (TypeError,
    ValueError)`——0/负值 clamp 到 1、坏类型（`None`/`"abc"`）回默认 10，绝不让 `score` 的 `limit<1`
    `ValueError` 冒泡；`query` 非 str 一律 `str()` 归一（`None`→空串），否则 `tokenize`→`re.finditer`
    抛 `TypeError`。空/纯标点 query 不必额外管——`score` 对零 query-token 短路回空命中、安全。
    """
    try:
        lim = max(1, int(limit))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        lim = 10
    if not isinstance(query, str):
        query = "" if query is None else str(query)
    # P5.3：`CorpusCache.search` 单一入口内部配好 corpus + 反链文档先验 + 打分（决策P5.3-4/5），无从漏传
    # inlinks 而静默丢重排；反链由语料签名 memo（签名变才 build_graph）。
    result = search_cache.search(wiki, query, limit=lim)
    # search_result_dict 是 CLI/Web/MCP 三处字段 + 取整单一归口（决策P5.1-4 / P4.10-10）。
    return search_result_dict(result)


def _safe_wiki_file(root: Path, rel: str) -> Path:
    """把请求 path 解析为 `wiki/` 内存在的文件；越界/缺失 → `ToolError`（与 Web `_safe_wiki_file` 同款）。

    `rel` 是相对库根带 `wiki/` 前缀的 posix 路径（即 `search().results[i].page`，决策P4.10-9）。
    绝对路径 / `..` 越界经 `resolve()` + `relative_to(wiki)` 夹断（与 Web 同口径，但不依赖 fastapi
    的 HTTPException——MCP 子包不 import web；越界/缺失抛 `ToolError`、由调用方收 in-band）。
    """
    wiki = (root / "wiki").resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(wiki)
    except ValueError:
        raise ToolFault(f"路径越界（须在 wiki/ 内）：{rel}", "bad_request") from None
    if not candidate.is_file():
        raise ToolFault(f"页面不存在：{rel}", "bad_request")
    return candidate


def _resolve_page_name(root: Path, name: object) -> str:
    """页名 → 拥有页相对库根路径（P4.24 §4.2）；不合法 / 未命中 → `ToolError`。

    **直接沿用既有页名语义，不另加过滤**（决策P4.24-12）：剥一层外围 `[[ ]]` 后过
    `validate_page_arg`（与 IM `/page` 同一把尺），再走 P3.8 单一 owner 归口 `resolve_owner`
    （精确 stem → 别名 → 安全 fold 变体）。`link_stem` 取**末段**，故 `../../etc/passwd` 与 `passwd`
    同义——库里有 `passwd.md` 就命中那一页，与 `[[../../etc/passwd]]` 在 check/graph/`/page` 里的解析一致。
    安全性来自候选集本身：owner 是索引表里的值（由 `wiki.rglob` 生成），**只可能**是库内页。
    """
    text = name if isinstance(name, str) else str(name)
    stripped = text.strip()
    if stripped.startswith("[[") and stripped.endswith("]]"):
        stripped = stripped[2:-2]  # 只剥一层：模型常把正文里的链接原样抄过来
    valid = validate_page_arg(stripped)
    if valid is None:
        # 不回显原值：可能超长或带控制字符（正是被拒的原因）。
        raise ToolFault("页名不合法：须非空、不超过 200 字符、不含控制字符。", "bad_request")
    rel = resolve_owner(valid, link_resolution_index(root / "wiki"))
    if rel is None:
        raise ToolFault(f"未找到页面：{valid}（已按页名 / 别名 / 变体解析）；可先用 search 检索。", "bad_request")
    return rel


@guard("read_page")
def tool_read_page(
    path: str | None = None,
    name: str | None = None,
    with_citations: bool = False,
    *,
    root: Path,
    kb_id: str,
) -> PageEnvelope:
    """读单页正文（容错档：坏/缺 frontmatter 不崩，`page_title` 回退 stem）。

    **`path` 与 `name` 恰好给一个**（P4.24 §4.2）：

    - `path` = 相对库根带 `wiki/` 前缀（即 `search().results[i].page`），经 `_safe_wiki_file` 防越界
      到 `wiki/` 外（决策P4.10-9）。这条路由与 P4.24 之前**字节等价**，越界照旧拒绝。
    - `name` = 页名 / 别名 / `[[链接]]` 文字（顺着正文内链读页），见 `_resolve_page_name`。

    为什么是两个参数而不是让 `path` 在「不是文件」时退回按名解析（决策P4.24-12）：那样
    `path="../../etc/passwd"` 会从「越界拒绝」变成「也许读到 `passwd.md`」——越界请求的语义被悄悄改写。

    `content` = 正文 body（剥 frontmatter）；信封里的 `path` 恒为实际读到的那页（按名命中时客户端据此
    引用，也看得出别名落到了哪页）。

    `with_citations` 默认关：有的页带几百条来源，总是附上会让模型客户端多读几倍于正文的内容（P4.39 D4）。
    """
    if (path is None) == (name is None):
        raise ToolFault("read_page 须恰好提供 path 或 name 之一。", "bad_request")
    rel = path if path is not None else _resolve_page_name(root, name)
    page_file = _safe_wiki_file(root, rel)  # 按名命中的 owner 也过这一道：读页只有一个出口
    meta, body = load_page(page_file)
    rel = page_file.relative_to(root).as_posix()
    return {
        "path": rel,
        "title": page_title(meta, page_file.stem),
        "content": body,
        "citations": CitationResolver(root, kb_id).page(rel, meta, body) if with_citations else [],
    }


@guard("list_pages")
def tool_list_pages(*, root: Path) -> PagesEnvelope:
    """非 config 页清单（≈ index.md 目录，但从磁盘 `iter_pages` 实时枚举，与 check/graph 同口径）。

    **无分页/无上限**（决策P4.10-10 附）：大 wiki 上全量枚举可能很长，调用方可先 `search` 收窄。
    """
    wiki = root / "wiki"
    pages: list[_PageRef] = []
    for page_path in iter_pages(wiki):
        meta, _body = load_page(page_path)  # 容错档：坏 frontmatter 不抛。
        pages.append(
            {
                "path": page_path.relative_to(root).as_posix(),
                "title": page_title(meta, page_path.stem),
                "type": page_type(meta),
            }
        )
    return {"pages": pages}


@guard("graph")
def tool_graph(*, root: Path) -> GraphEnvelope:
    """节点/边/stats（含 P3.5 社区若已落），复用 `graph_to_dict(build_graph(wiki))`。**只读，不写 `graph/`。**

    **无上限**（决策P4.10-10 附）：大 wiki 上 `graph()` 倾倒全图，调用方自行决定是否先 `search` 收窄。
    """
    return graph_to_dict(build_graph(root / "wiki"))  # type: ignore[return-value]


@guard("health")
def tool_health(*, root: Path) -> HealthEnvelope:
    """文件级结构体检（桩页 + index↔磁盘同步 + source 页原文），经 `pages.report_dict` 直接产 dict（决策P4.10-10）。

    另带 `flash_pending`（待加深的快速收录页，P5.6 D8：状态，不进 findings、不影响 ok）。
    """
    report = run_health(root / "wiki")
    out = report_dict(
        ok=report.ok,
        pages_checked=report.pages_checked,
        items_key="findings",
        items=report.findings,
    )
    out["flash_pending"] = list(report.flash_pending)
    return out  # type: ignore[return-value]


@guard("lint")
def tool_lint(*, root: Path) -> ReportEnvelope:
    """图感知结构 lint（孤儿/断链/缺失实体），经 `pages.report_dict` 直接产 dict（决策P4.10-10）。"""
    report = run_lint(root / "wiki")
    return report_dict(  # type: ignore[return-value]
        ok=report.ok,
        pages_checked=report.pages_checked,
        items_key="findings",
        items=report.findings,
    )


# ───────────────────────── 唯一 LLM 工具 ask（复用 CLI query 只读子进程） ─────────────────────────


@guard("ask")
def tool_ask(question: str, model: str | None, *, root: Path, kb_id: str, **kwargs: Any) -> AskEnvelope:
    """问一个库：`ask_answer` 的答案原样，另附从答案里解析出的引用（P4.39）。"""
    answer = ask_answer(question, model, root=root, **kwargs)
    resolver = CitationResolver(root, kb_id)
    return {"answer": answer, "citations": [resolver.ref(r) for r in parse_refs(answer)], "failed": []}


@guard("ask")
def ask_answer(
    question: str,
    model: str | None,
    *,
    root: Path,
    startup_model: str | None,
    runner: AgentRunner | None,
    search_cache: CorpusCache | None = None,
) -> str:
    """把问题交给观澜只读 Agentao 综合出**带 `[[引用]]`** 的答案（决策P4.10-5/15）。

    复用 CLI query 只读子进程路径（`run_agent_task(build_query_prompt(...),
    permission_mode="read-only")`，query.py 同款）：故 **P4-8 嵌入四坑不适用**（走子进程，与
    heal/backfill 同理）、**无 session 状态**（单次无状态调用），与 `guanlan query` 同一提示。
    与 CLI 不同的是限制了读取范围（`readable_paths`）：调用方可能在别的机器上，不该借提问读到库外文件。

    `model` = 工具入参 `or` 启动 `--model` `or None`（可解析到 None，由 Agentao 兜底；MCP 无 HTTP
    body，**不**照搬 Web 的 `body.model` 口径）。`run_agent_task` 把**所有**失败归一为
    `AgentRunResult(ok=False)`（无模型 / agentao 不在 PATH / 输出不可解析 / LLM API marker 等同列），
    故 `ok=False` 一律 → in-band tool error（`ToolError`），不影响零 LLM 工具可用（决策P4.10-7）。

    空/纯空白 question 先就地拒（in-band error），与 Web backfill 的 `field_validator` strip-非空同口径
    （app.py `RawBody`/backfill）——否则把空问题灌进查询提示白白拉起一次昂贵的 agentao 子进程。
    """
    if not isinstance(question, str) or not question.strip():
        raise ToolFault("question 不能为空（含纯空白）。", "bad_request")
    run_result = run_agent_task(
        build_query_prompt(root, question, search_cache=search_cache),
        working_directory=root,
        permission_mode="read-only",
        model=model or startup_model,
        read_paths=readable_paths(root),
        runner=runner,
    )
    if not run_result.ok:
        detail = run_result.error_type
        if runner is None and shutil.which("agentao") is None:
            detail = "agentao_not_found"  # 服务单元没把虚拟环境的 bin 放进 PATH 时最常见，单独分出来
        raise ToolFault(run_result.final_text or "Agentao 运行失败。", "agent_failed", detail)
    return run_result.final_text
