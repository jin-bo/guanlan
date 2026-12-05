"""Web 体检（P4.34，见 docs/P4.34-Web体检.md）：把 check / health / lint 与零 LLM 预览汇成一张分组清单。**零 LLM、只读。**

不新增任何检测规则——每一条都来自已有检测，这里只做三件事：

1. **分组**：必须修（写门禁口径的阻断违规）/ 建议处理 / 结构提示。阻断判定直接复用 `gate.partition_violations`，
   不另维护阻断类型白名单（check 新增阻断类型时体检自动跟上）。
2. **去重**：断链在 check、lint 与「缺失实体」里各报一遍。这里只取一份：链接图的结构化断链边（`graph.broken`，
   与 `check.wikilink.broken` 同口径，决策P3-6），按折叠后的目标聚合；被多页引用的目标归「高频缺页」（= heal worklist），
   其余归「其余断链」。不解析任何中文 `detail`。
3. **计数按最终展示项**：断链 / 缺页按目标数、漂移源按组数、待入库按文件数；`total` 不含结构提示。

CLI 的 `check` / `health` / `lint` 不受影响（退出码契约不变）；本模块只供 Web `GET /api/doctor` 用。

另有 `run_doctor_quotes`：体检的「引文核对」深查（P3.14 `run_quotes` 全库一遍，真实库约 12 秒），点击才跑，
不进 `run_doctor`（见 P4.34 §6.1）。同样只分组、不新增规则。

status 组另有两类来自 `conflicts.scan`（`guanlan conflicts` 同一扫描器，全库约 0.1 秒）：双边 `open` 冲突逐条，
冲突节里写法不合约定格式的条目按页计数。都只作信息、不计入 `total`（设计见 gbrain 反向评审笔记 §15.4）。
"""

from __future__ import annotations

import time
from collections import Counter
from pathlib import Path

from . import conflicts
from .audit import audit_preview
from .check import run_check
from .deadsrc import plan_dead_sources
from .gate import partition_violations
from .graph import build_graph
from .health import run_health
from .lint import (
    MISSING_ENTITY_MIN_REFS,
    broken_link_detail,
    lint_from_graph,
    missing_entities_from_graph,
    missing_entity_detail,
)
from .pages import TOPOLOGY_FINDING_KINDS, load_page
from .provenance import RAW_DIGEST_KEY, admit_raw_path, parse_digest_value
from .quotes import _REASONS as _QUOTE_REASONS
from .quotes import run_quotes
from .rawio import raw_ingest_status

__all__ = ["run_doctor", "run_doctor_quotes", "INDEX_KINDS", "TOPOLOGY_KINDS", "QUOTE_UNCHECKED_KINDS"]

INDEX_KINDS = ("health.index_missing_page", "health.index_dangling")
# lint 里只是「图谱上值得看一眼」的拓扑建议：不参与总评。清单与 lint 因果排序的第三档同一份。
TOPOLOGY_KINDS = TOPOLOGY_FINDING_KINDS
# 已由图上结构化断链边按目标聚合的那份代表，lint 里的同类 finding 不再重复列出。
_DEDUPED_LINT_KINDS = ("lint.broken_link", "lint.missing_entity")


def _finding(f) -> dict:
    out = {"page": f.page, "kind": f.kind, "detail": f.detail}
    if f.suggestion:
        out["suggestion"] = f.suggestion
    return out


def _pending_raw(root: Path) -> list[dict]:
    """`raw/*.md` 中还没有对应 source 页的（与 Web 补录列表的「未收录」同一判据：`raw_ingest_status`）。"""
    return [
        {"page": f"raw/{path.name}", "name": path.name}
        for path, ingested in raw_ingest_status(root)
        if not ingested
    ]


def _flash_item(root: Path, page: str) -> dict:
    """待加深的快速收录页（P5.6 D8）：附上 `raw_digest` 指向的 raw，前端据此逐篇「加深」（= 普通 ingest）。

    digest 缺失、格式坏、越界或原文已不在时不带 `raw`，只列页面（前端不给加深按钮）。
    """
    meta, _body = load_page(root / page)
    parsed = parse_digest_value(meta.get(RAW_DIGEST_KEY))
    raw = admit_raw_path(root, parsed[0]) if parsed else None
    if raw is not None and raw.is_file():
        return {"page": page, "raw": parsed[0]}
    return {"page": page}


def _conflict_items(root: Path) -> tuple[list[dict], list[dict]]:
    """双边 open 冲突逐条列出；写法不合约定格式的按页计数（漏读要看得见）。只读，信息类（§15.4）。"""
    rep = conflicts.scan(root)
    items = [
        {"kind": e.type, "page": e.page, "line": e.line, "claim": e.claim, "claim_b": e.claim_b, "note": e.note}
        for e in conflicts.bilateral_open(rep)
    ]
    by_page = Counter(u.page for u in rep.unrecognized)
    unrec = [{"page": p, "detail": f"{n} 条写法不合约定格式"} for p, n in by_page.most_common()]
    return items, unrec


def _category(key: str, section: str, items: list[dict], action: str | None = None) -> dict:
    return {"key": key, "section": section, "count": len(items), "items": items, "action": action}


def run_doctor(root: Path) -> dict:
    """跑一次体检，返回 `{ok, pages_checked, total, elapsed_s, categories: [...]}`。

    `categories` 按展示顺序排列，每项 `{key, section, count, items, action}`：`section` ∈ blocking / suggest / status / structure；
    status（待加深的快速收录页，P5.6 D8；双边未决冲突与写法不合格式的冲突条目，§15.4）与 structure 一样是信息、不计入 `total`。
    `action` 是修复入口（heal / ingest / audit / reindex / dropsrc / graph，或 None）。`count == len(items)`，即最终展示项数。
    必须修里能一键修的只有失效来源（§6.3 摘除 / §6.4 删页）：这些条目带 `fix: "dropsrc"`，有一条以上时该类 action 为 dropsrc。
    """
    started = time.monotonic()
    root = Path(root)
    wiki = root / "wiki"

    check = run_check(wiki)
    blocking, _warnings = partition_violations(check.violations)  # 断链（警告）不在这里：取下面图上的结构化那份

    g = build_graph(wiki)
    suggestions: dict[str, str | None] = {}
    lint = lint_from_graph(g, suggestions=suggestions)
    # 全部断链按目标聚合（min_refs=1，与 heal / lint 同一聚合点 `_aggregate_missing`）；
    # 被 ≥ MISSING_ENTITY_MIN_REFS 页引用的归「高频缺页」，其余归「其余断链」。
    # 含「/」的标准号断链（P4.30.3）不是缺失实体、不进 heal，但断链照报：一并聚合，只归「其余断链」。
    by_target = missing_entities_from_graph(g, min_refs=1, include_slash_std=True)

    def _item(m) -> dict:
        sugg = suggestions.get(m.target)
        frequent = _frequent(m)
        detail = (
            missing_entity_detail(m.target, m.ref_count, sugg)
            if frequent
            else broken_link_detail(m.target, sugg)
        )
        return {
            "target": m.target,
            "ref_pages": list(m.ref_pages),
            "detail": detail,
            **({"suggestion": sugg} if sugg else {}),
        }

    def _frequent(m) -> bool:
        return m.ref_count >= MISSING_ENTITY_MIN_REFS and m.target not in g.slash_std_targets

    missing = [m for m in by_target if _frequent(m)]
    # 与 heal worklist 同序（引用数降序、target 升序）：前端每类只渲染前若干条，引用最多的要排在前面。
    missing.sort(key=lambda m: (-m.ref_count, m.target))
    missing_items = [_item(m) for m in missing]
    broken_items = [_item(m) for m in by_target if not _frequent(m)]

    health = run_health(wiki)
    index_items = [_finding(f) for f in health.findings if f.kind in INDEX_KINDS]
    quality_items = [_finding(f) for f in health.findings if f.kind not in INDEX_KINDS]
    # lint 的断链 / 缺失实体已由上面按目标聚合的那份代表（去重）；拓扑建议归结构提示；
    # 其余（孤页，以及将来新增的 lint 类型）一律落「页面质量」——兜底计入，不因白名单漏报。
    quality_items += [
        _finding(f) for f in lint.findings if f.kind not in _DEDUPED_LINT_KINDS and f.kind not in TOPOLOGY_KINDS
    ]
    topology_items = [_finding(f) for f in lint.findings if f.kind in TOPOLOGY_KINDS]

    preview = audit_preview(wiki)
    drift_items = list(preview.get("groups") or []) + list(preview.get("postponed") or [])  # 全量：limit 只管一批审几组

    # 失效来源的修复入口（§6.3 / §6.4）：同页另有有效来源 → 摘掉失效项；全部失效的内容页 → 可整页删进回收区。
    # 两种都由同一个预览浮层处理，故按页标到 sources.unresolved 条目上即可，不解析 detail 里的 slug。
    # 全部失效的摘要页两样都不适用（随源走，归撤回 / 恢复），不标。
    # 没有 sources.unresolved 就不必再整库读一遍。
    droppable = (
        {d.page for d in plan_dead_sources(root) if d.droppable or not d.page.startswith("wiki/sources/")}
        if any(v.kind == "sources.unresolved" for v in blocking)
        else set()
    )

    def _blocking_item(v) -> dict:
        item = {"page": v.page, "kind": v.kind, "detail": v.detail}
        if v.kind == "sources.unresolved" and v.page in droppable:
            item["fix"] = "dropsrc"
        return item

    blocking_items = [_blocking_item(v) for v in blocking]
    blocking_action = "dropsrc" if any(i.get("fix") for i in blocking_items) else None

    conflict_items, unrecognized_items = _conflict_items(root)
    categories = [
        _category("blocking", "blocking", blocking_items, blocking_action),
        _category("missing_entity", "suggest", missing_items, "heal"),
        _category("broken_link", "suggest", broken_items, "heal"),  # 前端以 min_refs=1 打开 heal 预览（原顶栏 heal 可调到 1）
        _category("pending_raw", "suggest", _pending_raw(root), "ingest"),
        _category("drift", "suggest", drift_items, "audit"),
        _category("index", "suggest", index_items, "reindex"),  # Web 修复入口见 P4.34 §6.2
        _category("quality", "suggest", quality_items),
        _category("flash_pending", "status", [_flash_item(root, p) for p in health.flash_pending]),
        _category("conflicts", "status", conflict_items),
        _category("conflicts_unrecognized", "status", unrecognized_items),
        _category("topology", "structure", topology_items, "graph"),
    ]
    total = sum(c["count"] for c in categories if c["section"] in ("blocking", "suggest"))
    return {
        "ok": not blocking,
        "pages_checked": check.pages_checked,
        "total": total,
        "elapsed_s": round(time.monotonic() - started, 2),
        "categories": categories,
    }


# 引文核对里「没能核对」的几类：没有出处、出处读不到、raw 遍历不完整。不是引语有错，是核对没做成。
QUOTE_UNCHECKED_KINDS = ("no_source", "source_unreadable", "scan_incomplete")
# 每类明细最多带回这么多条（= 前端每类渲染上限）；`count` 仍是全量。真实 1743 页库「需人判断」一类上千条，
# 全量返回约 700 KB 且每次打开体检都要再取一遍；完整清单用 CLI `guanlan quotes --json`。
QUOTE_ITEMS_LIMIT = 50
# 文案 → 原因代号（strict / label_like / ocr / unsupported / misattributed / unchecked）：前端按代号取中英文，
# 不转发 `quotes._REASONS` 的中文原文。与 `_strict_of` 同出一张表，新增原因时这里自动跟上。
_QUOTE_REASON_KEY = {v: k for k, v in _QUOTE_REASONS.items()}


def _quote_item(f) -> dict:
    return {
        "page": f.page,
        "line": f.line,
        "kind": f.kind,
        "quote": f.quote,
        "reason": _QUOTE_REASON_KEY.get(f.strict_reason, "unchecked"),
        "best_raw": f.best_raw,
        "coverage": f.coverage,
        "checked_raw": list(f.checked_raw),
    }


def run_doctor_quotes(root: Path) -> dict:
    """体检深查：全库引文核对（`quotes.run_quotes`，非 strict 模式、默认参数，同 `guanlan quotes`），按三类分组。

    - `strict`：计入 `--strict` 的那一档（altered ∧ 无 OCR 提示 ∧ 非标签形态）——最值得先看。
    - `review`：其余 altered 与 unsupported，要人判断（OCR 错字、标签样引语、转述）。
    - `unchecked`：`QUOTE_UNCHECKED_KINDS`，核对没做成。
    「措辞属实、出处未能核实」（misattributed）与 CLI 默认一样只计数、不列条目。`summary` 与 `quotes --json` 同口径。
    与 `run_doctor` 不同，`items` 截到前 `QUOTE_ITEMS_LIMIT` 条（`count` 仍是全量）。
    """
    started = time.monotonic()
    report = run_quotes(Path(root))
    strict = [f for f in report.findings if f.strict]
    review = [f for f in report.findings if not f.strict and f.kind in ("altered", "unsupported")]
    unchecked = [f for f in report.findings if f.kind in QUOTE_UNCHECKED_KINDS]
    counts = report.counts
    return {
        "pages_checked": report.pages_checked,
        "candidates": counts.get("candidates", 0),
        "passed": counts.get("passed", 0),
        "misattributed": counts.get("misattributed", 0),
        "raw_unreachable": report.raw_unreachable,
        "elapsed_s": round(time.monotonic() - started, 2),
        "categories": [
            {"key": key, "count": len(items), "items": [_quote_item(f) for f in items[:QUOTE_ITEMS_LIMIT]]}
            for key, items in (("strict", strict), ("review", review), ("unchecked", unchecked))
        ],
    }
