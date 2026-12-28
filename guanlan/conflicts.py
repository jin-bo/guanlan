"""`guanlan conflicts`：全库「资料冲突与待核」清单（零 LLM，只读，建议非门禁）。

读 `wiki/` 各页的 `## ⚠️ 资料冲突与待核` 节（兼容旧标题 `## ⚠️ 矛盾与存疑`），**只认**
`skills/guanlan-wiki/references/conventions.md` §冲突与待核标记 的两种格式：

    - <断言 A>（[[a]]）↔ <断言 B>（[[b]]）— <open|resolved> · <类型> · <备注>   （双边，类型可省）
    - <待核断言>（[[s]]）— <open|resolved> · 待核 · <备注>                     （单边）

判定只看条目末段的 `— 状态 · 类型 · 备注`：状态须是 open / resolved，类型须是约定四种之一
（双边可省，按约定归 `数据冲突`；单边不可省）。`↔` 紧跟出处括号（`）↔`）记双边，否则单边。冲突节内其余列表项
一律计为「无法识别」并记页与行号——**不猜类型、不当作没有记录**（漏读须看得见）。

能力上限：只读写法合格式的条目，不判断冲突真假，也不改状态；结案仍由 Agent 按 conventions 做。
扫描含 `overview.md`（只排除 `index.md` / `log.md`），不读 `raw/`。设计见
`docs/backlog/notes/gbrain-反向评审结论.md` §15.4。
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import GuanlanError
from .pages import iter_wiki_md
from .paths import require_kb_root

TYPES = ("时序变化", "数据冲突", "解释分歧", "待核")
DEFAULT_BILATERAL_TYPE = "数据冲突"

_HEADING = re.compile(r"^##\s+(?:⚠\ufe0f?\s*)?(资料冲突与待核|矛盾与存疑)\s*$")
_SECTION_END = re.compile(r"^#{1,2}\s")
_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+")
# 末段：`— 状态` [`· 类型`] [`· 备注`]。状态后若不是 ` · ` 或行尾，就不是约定格式。
# 状态 / 类型外的反引号是同一格式的排版变体（旧条目常见），容忍；括号式 `（open · 类型）` 不认。
_TAIL = re.compile(r"—\s*`?(open|resolved)`?(?:\s*·\s*(.*))?$", re.S)
# 双边分隔：约定写法是 `<A>（[[a]]）↔ <B>`——↔ 紧跟在 A 的出处括号后。正文里的「文档↔程序」这类用词不算。
_BILATERAL = re.compile(r"[）)]\s*↔\s*")
# 目标段不吃表格转义 `[[目标\|别名]]` 里紧贴分隔符的 `\`（见 `pages.split_wikilink`）。
_LINK = re.compile(r"\[\[([^\]|#]+?)\\?(?:#[^\]|]*?)?(?:\\?\|[^\]]*)?\]\]")
_SKIP_PAGES = frozenset({"index.md", "log.md"})
TOP_UNRECOGNIZED_PAGES = 10
_REASON_TYPE_MAX = 20  # 错误说明里引述「自造类型」的最大字数（可能是整段备注）


@dataclass
class Entry:
    page: str  # 相对库根 posix
    line: int  # 条目首行行号（1 起）
    side: str  # "bilateral" / "single"
    status: str  # "open" / "resolved"
    type: str
    text: str  # 原记录（多行续行以空格拼接）
    claim: str = ""  # 单边：待核断言；双边：A 侧（含出处括号）
    claim_b: str = ""  # 双边：B 侧；单边为空
    note: str = ""  # 类型之后的备注
    links: list[str] = field(default_factory=list)


@dataclass
class Unrecognized:
    page: str
    line: int
    text: str


@dataclass
class ConflictReport:
    pages_scanned: int = 0
    pages_with_section: int = 0
    entries: list[Entry] = field(default_factory=list)
    unrecognized: list[Unrecognized] = field(default_factory=list)


def _iter_pages(wiki: Path):
    for path in iter_wiki_md(wiki):
        if not (path.parent == wiki and path.name in _SKIP_PAGES):
            yield path


def _section_items(lines: list[str]):
    """逐个冲突节产出 `(首行行号, 条目文本)`；条目 = 列表项（`-`/`*`/`+`/有序，嵌套子项各算一条）+ 其后续行。

    节内围栏代码块整段跳过（其中的 `#` 行不结束本节，也不算条目）；无缩进的懒续行照样并入当前条目。
    """
    i, n = 0, len(lines)
    in_fence = False
    while i < n:
        if _FENCE.match(lines[i]):
            in_fence = not in_fence
        if in_fence or not _HEADING.match(lines[i]):
            i += 1
            continue
        i += 1
        cur: tuple[int, str] | None = None
        sec_fence = False
        while i < n and (sec_fence or not _SECTION_END.match(lines[i])):
            ln = lines[i]
            if _FENCE.match(ln):
                if cur:
                    yield cur
                    cur = None
                sec_fence = not sec_fence
            elif sec_fence:
                pass
            elif _ITEM.match(ln):
                if cur:
                    yield cur
                cur = (i + 1, ln.strip())
            elif cur and ln.strip():
                cur = (cur[0], f"{cur[1]} {ln.strip()}")
            elif cur:
                yield cur
                cur = None
            i += 1
        if cur:
            yield cur
        yield None  # 节界（供计数含节页数）


def parse_entry(text: str) -> dict | None:
    """合格式 → `{side, status, type, claim, claim_b, note}`；否则 None。

    状态后第一段是约定四种之一即为类型。双边条目第一段不是类型时视作「省略类型」（按约定归
    `数据冲突`，整段算备注）；单边条目必须写类型（只认四种）。
    """
    m = _TAIL.search(text)
    if not m:
        return None
    status, rest = m.group(1), (m.group(2) or "")
    body = _ITEM.sub("", text[: m.start()], count=1).strip()
    sep = _BILATERAL.search(body)
    parts = re.split(r"\s*·\s*", rest.strip(), maxsplit=1)
    first = parts[0].strip("`")
    after = parts[1].strip() if len(parts) > 1 else ""
    if first in TYPES:
        typ, note = first, after
    elif sep:
        typ, note = DEFAULT_BILATERAL_TYPE, rest.strip()
    else:
        return None
    if sep:
        return {"side": "bilateral", "status": status, "type": typ,
                "claim": body[: sep.start() + 1].strip(), "claim_b": body[sep.end():].strip(), "note": note}
    return {"side": "single", "status": status, "type": typ, "claim": body, "claim_b": "", "note": note}


def scan(root: Path) -> ConflictReport:
    root = Path(root)
    wiki = root / "wiki"
    rep = ConflictReport()
    for path in _iter_pages(wiki):
        rep.pages_scanned += 1
        rel = path.relative_to(root).as_posix()
        try:
            lines = path.read_text(encoding="utf-8").split("\n")
        except (OSError, UnicodeDecodeError):
            continue  # 非 UTF-8 等由 check 报（page.not_utf8），这里不重复
        seen_section = False
        for item in _section_items(lines):
            if item is None:
                seen_section = True
                continue
            line, text = item
            parsed = parse_entry(text)
            if parsed is None:
                rep.unrecognized.append(Unrecognized(rel, line, text))
                continue
            links = [m.group(1).strip() for m in _LINK.finditer(text)]
            rep.entries.append(Entry(rel, line, text=text, links=links, **parsed))
        if seen_section:
            rep.pages_with_section += 1
    return rep


def malformed_reason(text: str) -> str:
    """不合格式的条目（`parse_entry` 返回 None）错在哪、怎么改：按 ASD-STE100 写成短句，给人和自愈轮的 Agent 看。

    只由条目文本决定（写门禁拿它比基线）。与 `parse_entry` 用同一个 `_TAIL`，不另立格式。"""
    m = _TAIL.search(text)
    if not m:
        if re.search(r"\b(?:open|resolved)\b", text):
            return "状态的位置或写法不对。把状态写成 `— open · ` 或 `— resolved · `，不加括号或其他文字。"
        return "没有状态。在末尾加 `— open · 待核 · <缺什么>`。如果这条是正文，把它移到所属的节。"
    first = re.split(r"\s*·\s*", (m.group(2) or "").strip(), maxsplit=1)[0].strip("`")
    if not first:
        return f"状态后没有类型。写成 `— {m.group(1)} · 待核 · <备注>`。"
    bare = first.rstrip("。.，,；;：:")
    if bare in TYPES:
        return f"类型「{bare}」后面有多余的标点。删除这个标点。"
    shown = first if len(first) <= _REASON_TYPE_MAX else first[: _REASON_TYPE_MAX - 1] + "…"
    return f"「{shown}」不是类型。类型只有 {'、'.join(TYPES)}。先写类型，再把「{shown}」写进备注。"


def malformed_entries(text: str) -> list[tuple[int, str]]:
    """一页全文里冲突节中不合约定格式的条目：`[(首行行号, 条目文本)]`。供 `check` 的非阻断警告用，与
    `scan` 的 `unrecognized` 同一口径（同一个 `_section_items` + `parse_entry`）。"""
    return [
        item
        for item in _section_items(text.split("\n"))
        if item is not None and parse_entry(item[1]) is None
    ]


def bilateral_open(rep: ConflictReport) -> list[Entry]:
    return [e for e in rep.entries if e.side == "bilateral" and e.status == "open"]


def summary(rep: ConflictReport) -> dict:
    """计数：`{side: {status: {type: n}}}`，外加无法识别数与最多的页。"""
    counts: dict = {}
    for e in rep.entries:
        counts.setdefault(e.side, {}).setdefault(e.status, Counter())[e.type] += 1
    by_page = Counter(u.page for u in rep.unrecognized)
    return {
        "pages_scanned": rep.pages_scanned,
        "pages_with_section": rep.pages_with_section,
        "counts": {s: {st: dict(c) for st, c in d.items()} for s, d in counts.items()},
        "unrecognized": len(rep.unrecognized),
        "unrecognized_top_pages": by_page.most_common(TOP_UNRECOGNIZED_PAGES),
    }


def format_report(rep: ConflictReport, *, json_output: bool) -> str:
    bil = bilateral_open(rep)
    s = summary(rep)
    if json_output:
        return json.dumps(
            {
                **s,
                "bilateral_open": [asdict(e) for e in bil],
                "unrecognized_items": [asdict(u) for u in rep.unrecognized],
            },
            ensure_ascii=False,
            indent=2,
        )
    out = [f"扫描 {s['pages_scanned']} 页，{s['pages_with_section']} 页有冲突与待核节。", ""]
    out.append(f"双边 open：{len(bil)} 条")
    for e in bil:
        out += ["", f"[{e.type}] {e.page} 第 {e.line} 行", f"  A：{e.claim}", f"  B：{e.claim_b}"]
        if e.note:
            out.append(f"  备注：{e.note}")
    out.append("")
    single_open = s["counts"].get("single", {}).get("open", {})
    if single_open:
        parts = " / ".join(f"{t} {single_open[t]}" for t in TYPES if t in single_open)
        out.append(f"单边 open：{sum(single_open.values())} 条（{parts}）")
    resolved = sum(sum(d.get("resolved", {}).values()) for d in s["counts"].values())
    out.append(f"resolved：{resolved} 条")
    if rep.unrecognized:
        out += ["", f"无法识别：{len(rep.unrecognized)} 条（写法不合 conventions 约定格式，未计入上面各数）。条目最多的页："]
        out += [f"  {p}  {n}" for p, n in s["unrecognized_top_pages"]]
        n_pages = len({u.page for u in rep.unrecognized})
        if n_pages > TOP_UNRECOGNIZED_PAGES:
            out.append(f"  ……另有 {n_pages - TOP_UNRECOGNIZED_PAGES} 页未列出（--json 见全部）")
    return "\n".join(out)


def conflicts_entrypoint(root_dir: str | Path, *, json_output: bool) -> int:
    try:
        root = require_kb_root(root_dir, writable=False)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    print(format_report(scan(root), json_output=json_output))
    return 0
