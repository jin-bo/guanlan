"""含「/」的标准号链接（P4.30.3 一期 A，见 docs/P4.30.3-标准库维护.md §1）。**零 LLM。**

`[[GA/T 122]]` 这类链接按路径解析：`pages.link_stem` 取「/」后的末段，键成了「t 122」，永远断链；
`heal` 还会把它当高频缺失实体去建页。解析归口不改（决策P3.8-2），本模块只做三件事：

- **认出来**：`is_slash_std_link` 供 `check`（换一条说明原因的文案）与 `graph`（让 `heal` / `lint` 的
  缺失实体聚合跳过它）共用；
- **找得到**：`std_source_index` 按 source 页的 `title` / `aliases` 开头的标准号建「标准号 → source 页」表；
- **修得掉**：`plan_relink` / `apply_relink` 把当前断链的标准号链接改成 `[[页名|原文字]]`，库里没有的去括号
  （`guanlan repair links`，默认预览、`--yes` 才写）。

代号不靠固定词表，按形状认：两个大写字母（地方标准可带行政区划码）加 `/T` 或 `/Z`（GB/T、GA/T、SF/Z、
DB11/T…），以及团体标准 `T/<社团代号>`。不含「/」的代号（GB、GA、JJF）不会按路径解析，默认不在本模块范围。

`--all-std`（`plan_relink(all_std=True)`）把范围扩到**所有**标准号形状的断链：模型为避开「/」改写的短横写法
（`[[GA-T 5001]]`、`[[GB-T 6001]]`）、强制性/无斜杠代号（`[[GA 3001]]`、`[[GB 7001]]`、`[[JJF 1059]]`）与
`ISO` / `IEC` 国际标准（`parse_any_std_ref`）。同一套规则：库内有的链到 source 页，没有的去括号。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import EXIT_CHECK_FAILED, EXIT_OK, GuanlanError
from .pages import (
    WIKILINK_RE,
    is_wiki_file,
    iter_pages,
    link_resolution_index,
    link_scan_text,
    load_page,
    resolve_owner,
    split_frontmatter,
    split_wikilink,
)
from .paths import require_kb_root
from .provenance import RAW_DIGEST_KEY, admit_raw_path, parse_digest_value
from .rawio import atomic_write_text, read_text_verbatim

__all__ = [
    "StdRef",
    "RelinkEdit",
    "RelinkSkip",
    "RelinkPlan",
    "parse_std_ref",
    "parse_any_std_ref",
    "is_slash_std_link",
    "slash_std_hint",
    "std_source_index",
    "plan_relink",
    "apply_relink",
    "relink_entrypoint",
    "main",
]

_SLASH_STD_RE = re.compile(
    r"^(?P<code>[A-Z]{2}(?:\d{2,4})?/[TZ]|T/[A-Z][A-Z0-9]*)\s*"
    r"(?P<num>(?:JD\s*)?\d+(?:\.\d+)*)"
    r"(?:\s*[—–\-－]{1,2}\s*(?P<year>\d{4}))?"
    # 编号之后只能是结束、空白引出的名称，或直接接汉字等非 ASCII 名称（「GA/T 122—2021法庭科学…」）
    r"(?P<rest>(?:\s.*|[^\x00-\x7f].*)?)$"
)


@dataclass(frozen=True)
class StdRef:
    """解析出的标准号。`key` = 「代号 编号」（不含年号），用于在库内查找。"""

    code: str
    num: str
    year: str | None

    @property
    def key(self) -> str:
        return f"{self.code} {self.num}"


def parse_std_ref(text: str) -> StdRef | None:
    """文本开头是带「/」代号的标准号 → `StdRef`；否则 None。先做 NFKC（全角「／」「ＧＢ」）。"""
    s = unicodedata.normalize("NFKC", text).strip()
    m = _SLASH_STD_RE.match(s)
    if not m:
        return None
    num = re.sub(r"^JD\s*", "JD", m.group("num"))
    return StdRef(m.group("code"), num, m.group("year"))


# `--all-std` 的识别范围（`parse_any_std_ref`）。国内标准：代号 = 两个大写字母（可带行政区划码）或 JJF/JJG，
# 后接可选的 `/T`、`/Z`（不带时只有地方标准 `DB<区划码>` 可带数字，且须空格隔开编号：`GB7001` 不能拆成
# 「GB70 01」）——斜杠也可写成短横、全角「／」「－」（模型为避开「/」断链常写 `GA-T`）；团体标准
# `T/<社团代号>`。**不带 /T、/Z 的代号要求编号整数部分至少 3 位**（GA 3001、GB 7001）：两个大写字母 + 一两位数
# （`[[PM 2.5]]`、`[[PS 2]]`）太常见，不当标准号。
_ANY_CN_STD_RE = re.compile(
    r"^(?:(?P<code>(?:[A-Z]{2}(?:\d{2,4})?|JJ[FG])\s*[/\-]\s*[TZ]|T/[A-Z][A-Z0-9]*)"
    r"|(?P<bare>DB\d{2,4}(?=\s)|[A-Z]{2}|JJ[FG])(?=\s*(?:JD\s*)?\d{3}))\s*"
    r"(?P<num>(?:JD\s*)?\d+(?:\.\d+)*)"
    r"(?:\s*[—–\-]{1,2}\s*(?P<year>\d{4}))?"
    r"(?P<rest>(?:\s.*|[^\x00-\x7f].*)?)$"
)
# 国际标准：`ISO 27001`、`ISO/IEC 27001:2013`、`ISO/IEC TR 20000-2`、`IEC 62443-3-3`；年号跟在冒号后。
_ISO_STD_RE = re.compile(
    r"^(?P<code>(?:ISO|IEC)(?:\s*/\s*(?:IEC|IEEE))?(?:\s*/?\s*(?:TR|TS|PAS))?)\s*"
    r"(?P<num>\d+(?:-\d+)*)(?::(?P<year>\d{4}))?"
    r"(?P<rest>(?:\s.*|[^\x00-\x7f].*)?)$"
)


def parse_any_std_ref(text: str) -> StdRef | None:
    """`--all-std` 用：文本开头是**任意形状**的标准号 → `StdRef`（代号归一：短横 → 「/」、去空白）；否则 None。

    含「/」的写法与 `parse_std_ref` 结果相同（同一个 `key`），故两种写法链到同一张 source 页。
    """
    s = unicodedata.normalize("NFKC", text).strip()
    m = _ANY_CN_STD_RE.match(s)
    if m:
        code = re.sub(r"\s*[/\-]\s*", "/", m.group("code") or m.group("bare"))
        num = re.sub(r"^JD\s*", "JD", m.group("num"))
        return StdRef(code, num, m.group("year"))
    m = _ISO_STD_RE.match(s)
    if m:
        code = re.sub(r"\s*/\s*", "/", m.group("code"))
        code = re.sub(r"(?<=[A-Z])/?\s*(TR|TS|PAS)$", r" \1", code)  # 「ISO/IEC/TR」「ISO/IEC TR」同键
        return StdRef(code, m.group("num"), m.group("year"))
    return None


def _link_parts(raw: str) -> tuple[str, str, str | None]:
    """`[[raw]]` 拆成 (目标, `#锚点` 原文含 #, 显示别名或 None)。"""
    target, alias = split_wikilink(raw)
    target, hash_, anchor = target.partition("#")
    return target.strip(), (hash_ + anchor if hash_ else ""), alias


def is_slash_std_link(raw: str) -> bool:
    """`[[raw]]` 的目标含「/」且整体是标准号 → True（这类目标会被按路径解析成「t 122」）。"""
    target, _, _ = _link_parts(raw)
    return "/" in target and parse_std_ref(target) is not None


def slash_std_hint(raw: str, stem: str) -> str:
    """`check` 对这类断链的文案。只由链接本身决定（写门禁按文案比对基线，见 `gate._vkey`）。"""
    target, _, _ = _link_parts(raw)
    return (
        f"[[{raw.strip()}]] 含「/」，按路径解析成「{stem}」；"
        f"标准号链接请写 [[页名|{target}]]，库内没有的写纯文字（guanlan repair links 可批量修）"
    )


def _raw_standard_code(root: Path, meta: dict) -> str | None:
    """source 页 `raw_digest` 指向的 raw 的 frontmatter `standard.code`（P4.30.1 §2.1 封面识别写入）；没有 → None。

    title 没以标准号开头的 source 页（模型改写了标题）靠这一条仍能被认出来。只读 raw，读不了就当没有。
    """
    parsed = parse_digest_value(meta.get(RAW_DIGEST_KEY))
    if parsed is None:
        return None
    raw_file = admit_raw_path(root, parsed[0])  # 越界 / 符号链接逃逸 → 当没有
    if raw_file is None:
        return None
    try:
        raw_meta, _ = load_page(raw_file)
    except (OSError, UnicodeDecodeError):
        return None
    std = raw_meta.get("standard") if isinstance(raw_meta, dict) else None
    code = std.get("code") if isinstance(std, dict) else None
    return code if isinstance(code, str) else None


def std_source_index(wiki: Path) -> dict[str, list[tuple[str | None, str]]]:
    """`wiki/sources/` 里标准 source 页：「代号 编号」→ [(年号, 页名)]。

    认三处：title / aliases **开头**的标准号（任意形状，`parse_any_std_ref`——含「/」的与 `parse_std_ref` 同键），
    以及 `raw_digest` 指向的 raw 的 `standard.code`。
    """
    out: dict[str, set[tuple[str | None, str]]] = {}
    sources = wiki / "sources"
    if not sources.is_dir():
        return {}
    for path in sorted(sources.glob("*.md")):
        if not is_wiki_file(wiki, path):
            continue
        meta, _ = load_page(path)
        if not isinstance(meta, dict):
            continue
        names: list[str] = []
        if isinstance(meta.get("title"), str):
            names.append(meta["title"])
        aliases = meta.get("aliases")
        if isinstance(aliases, list):
            names.extend(a for a in aliases if isinstance(a, str))
        code = _raw_standard_code(wiki.parent, meta)
        if code:
            names.append(code)
        for name in names:
            ref = parse_any_std_ref(name)
            if ref is not None:
                out.setdefault(ref.key, set()).add((ref.year, path.stem))
    return {k: sorted(v, key=lambda t: (t[0] or "", t[1])) for k, v in out.items()}


@dataclass(frozen=True)
class RelinkEdit:
    page: str  # 相对库根 posix
    line: int
    old: str  # 原链接全文 `[[…]]`
    new: str  # 改后文本
    action: str  # "link" | "plain"
    target: str | None  # action=link 时的 source 页名
    assumed_latest: bool  # 链接没写年号、按库内最新年号补的（预览里请人确认）


@dataclass(frozen=True)
class RelinkSkip:
    page: str
    line: int
    old: str
    reason: str


@dataclass
class RelinkPlan:
    edits: list[RelinkEdit] = field(default_factory=list)
    skipped: list[RelinkSkip] = field(default_factory=list)
    # 每页的新全文（只含有改动的页），apply 时写盘。
    texts: dict[str, str] = field(default_factory=dict, repr=False)


def _decide(
    raw: str, ref: StdRef, std_idx: dict[str, list[tuple[str | None, str]]], *, in_table: bool
) -> tuple[str, str | None, bool, str | None]:
    """返回 (新文本, 目标页名或 None, 是否按最新年号, 跳过原因或 None)。

    `in_table`：链接在表格行里——别名分隔符写成 `\\|`（`pages.split_wikilink` 认这种写法），不然多出的
    「|」会被渲染器当列分隔，把单元格拆成两列。
    """
    target, anchor, alias = _link_parts(raw)
    display = alias if alias is not None else target
    cands = std_idx.get(ref.key, [])
    if ref.year:
        cands = [c for c in cands if c[0] == ref.year]
        assumed = False
    else:
        years = sorted({c[0] or "" for c in cands})
        cands = [c for c in cands if (c[0] or "") == years[-1]] if years else []
        assumed = bool(cands) and years[-1] != ""
    if not cands:
        return display, None, False, None
    if len(cands) > 1:
        names = "、".join(c[1] for c in cands)
        return "", None, False, f"库内同号同年有 {len(cands)} 页（{names}），请人工选定"
    stem = cands[0][1]
    bar = "\\|" if in_table else "|"
    return f"[[{stem}{anchor}{bar}{display}]]", stem, assumed, None


def plan_relink(wiki: Path, *, all_std: bool = False) -> RelinkPlan:
    """只读：找出所有**当前断链**的含「/」链接，算出改法。不是标准号形状的列入 `skipped`。

    `all_std`：另外处理**不含「/」**但整体是标准号形状的断链（`parse_any_std_ref`：`GA-T 5001`、`GA 3001`、
    `ISO 27001`…）；不含「/」又不是标准号的断链与本命令无关，不列。
    """
    root = wiki.parent
    idx = link_resolution_index(wiki)
    std_idx = std_source_index(wiki)
    plan = RelinkPlan()
    for path in iter_pages(wiki):
        rel = path.relative_to(root).as_posix()
        try:
            text = read_text_verbatim(path)
        except (OSError, UnicodeDecodeError):
            continue  # 读不了的页由 check 报，这里不动
        _, body = split_frontmatter(text)
        offset = len(text) - len(body)
        scan = link_scan_text(body)  # 与 check / graph 同口径：注释、代码、转义里的不算链接（等长抹空）
        spans: list[tuple[int, int, str]] = []
        for m in WIKILINK_RE.finditer(scan):
            raw = body[m.start(1) : m.end(1)]
            target = _link_parts(raw)[0]
            if resolve_owner(raw, idx) is not None:
                continue
            ref = parse_std_ref(target) if "/" in target else None
            if ref is None and all_std:
                ref = parse_any_std_ref(target)
            if ref is None and "/" not in target:
                continue
            start, end = offset + m.start(), offset + m.end()
            line = text.count("\n", 0, start) + 1
            old = text[start:end]
            if ref is None:
                plan.skipped.append(RelinkSkip(rel, line, old, "不是标准号，未处理"))
                continue
            # 表格行：链接自带的别名竖线不算，剩下的竖线是表格分隔。
            ls = text.rfind("\n", 0, start) + 1
            le = text.find("\n", end)
            row = text[ls : len(text) if le < 0 else le]
            in_table = "|" in WIKILINK_RE.sub("", row)
            new, stem, assumed, why = _decide(raw, ref, std_idx, in_table=in_table)
            if why:
                plan.skipped.append(RelinkSkip(rel, line, old, why))
                continue
            plan.edits.append(
                RelinkEdit(rel, line, old, new, "link" if stem else "plain", stem, assumed)
            )
            spans.append((start, end, new))
        if spans:
            for start, end, new in reversed(spans):
                text = text[:start] + new + text[end:]
            plan.texts[rel] = text
    return plan


def apply_relink(root: Path, plan: RelinkPlan) -> None:
    """按计划写盘；写后 `check` 违规数若比写前多，整批还原并抛错（只改链接，理应只减不增）。"""
    from .check import run_check  # check 依赖 pages，延迟导入免环

    wiki = root / "wiki"
    before = len(run_check(wiki).violations)
    originals = {rel: (root / rel).read_bytes() for rel in plan.texts}
    try:
        for rel, text in plan.texts.items():
            atomic_write_text(root / rel, text)
        after = len(run_check(wiki).violations)
    except BaseException:
        _restore(root, originals)
        raise
    if after > before:
        _restore(root, originals)
        raise GuanlanError(
            f"repair links 写后 check 违规数由 {before} 增到 {after}，已全部还原。", exit_code=EXIT_CHECK_FAILED
        )


def _restore(root: Path, originals: dict[str, bytes]) -> None:
    from .rawio import atomic_write_bytes

    for rel, data in originals.items():
        atomic_write_bytes(root / rel, data)


def format_plan(plan: RelinkPlan, *, applied: bool, json_output: bool, all_std: bool = False) -> str:
    if json_output:
        return json.dumps(
            {
                "ok": True,
                "applied": applied,
                "edits": [asdict(e) for e in plan.edits],
                "skipped": [asdict(s) for s in plan.skipped],
            },
            ensure_ascii=False,
            indent=2,
        )
    if not plan.edits and not plan.skipped:
        return "✓ repair links：没有" + ("标准号形状" if all_std else "含「/」") + "的断链。"
    links = sum(1 for e in plan.edits if e.action == "link")
    plains = len(plan.edits) - links
    head = "· repair links" + ("" if applied else "（预览，未写盘；确认后加 --yes）")
    head += f"：{'改' if applied else '将改'} {len(plan.edits)} 处（链到 source 页 {links}、改纯文字 {plains}）"
    if plan.skipped:
        head += f"，{len(plan.skipped)} 处未处理"
    lines = [head]
    for e in plan.edits:
        mark = "  ← 未写年号，按库内最新版补，请确认" if e.assumed_latest else ""
        lines.append(f"    {e.page}:{e.line}  {e.old} → {e.new}{mark}")
    for s in plan.skipped:
        lines.append(f"    ? {s.page}:{s.line}  {s.old}：{s.reason}")
    return "\n".join(lines)


def relink_entrypoint(root_dir: str | Path, *, yes: bool, json_output: bool, all_std: bool = False) -> int:
    """`guanlan repair links` 的单一落地：算计划 →（`--yes` 才）写 → 渲染。"""
    try:
        root = require_kb_root(root_dir, writable=yes)
        plan = plan_relink(root / "wiki", all_std=all_std)
        if yes and plan.texts:
            apply_relink(root, plan)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    print(format_plan(plan, applied=yes, json_output=json_output, all_std=all_std))
    return EXIT_OK


ALL_STD_HELP = "也修不含「/」的标准号断链（GA-T 5001、GA 3001、GB 7001、ISO 27001…），规则相同"


def main(argv: list[str] | None = None) -> int:
    """`python -m guanlan.stdlink` 入口（与 `guanlan repair links` 共享 relink_entrypoint）。"""
    parser = argparse.ArgumentParser(
        prog="python -m guanlan.stdlink",
        description="修含「/」的标准号断链：库内有的链到 source 页，没有的改纯文字（零 LLM，默认预览）。",
    )
    parser.add_argument("-C", "--dir", default=".", help="知识库根目录（默认当前目录）")
    parser.add_argument("--yes", action="store_true", help="确认写盘（不带则只预览）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 契约")
    parser.add_argument("--all-std", action="store_true", help=ALL_STD_HELP)
    args = parser.parse_args(argv)
    return relink_entrypoint(args.dir, yes=args.yes, json_output=args.json, all_std=args.all_std)


if __name__ == "__main__":
    raise SystemExit(main())
