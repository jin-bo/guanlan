"""索引回填 reindex（P3.4，见 docs/P3.4-索引回填.md）。**零 LLM。**

`guanlan reindex`：把"磁盘存在但未收录进 index.md"的内容页（`health.index_missing_page`）
**确定性地**登记进 `index.md` 对应分区；可选 `--prune` 删除指向不存在文件的悬空行（`index_dangling`）。

- **检测复用 `pages.index_sync_state`**（与 `health` 同一归口，决策P3.4-4），登记纯 Python；
- **零 LLM**：分区由目录定、路径由文件位置定、锚文本取 frontmatter title、别名注记取 aliases；
- 唯一非确定性的"一句话摘要"**不在此生成**，留待后续 ingest / 人工补（§0、决策P3.4-1）；
- 只写 `wiki/index.md`，不碰 `raw/`、不起 Agentao、无写门禁、不写 `log.md`（决策P3.4-6）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path

from .errors import EXIT_OK, GuanlanError
from .pages import (
    index_md_links,
    index_sync_state,
    is_link,
    iter_pages,
    load_page,
    page_title,
    strip_html_comments,
)
from .paths import require_kb_root
from .rawio import (  # 读写成对逐字节：避免半写，且不静默改行尾
    atomic_write_text,
    detect_eol,
    read_text_verbatim,
    split_eol_lines,
)

__all__ = [
    "ReindexEntry",
    "ReindexResult",
    "run_reindex",
    "reindex_entrypoint",
    "main",
]

# 内容页目录 → index.md 分区标题（决策P3.4：分区由目录确定，零 LLM）。
_DIR_TO_SECTION = {
    "sources": "Sources",
    "entities": "Entities",
    "concepts": "Concepts",
    "syntheses": "Syntheses",
}

# `## <标题>` ATX 二级标题（index.md 分区行）。
_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$")

# `--sort` 的分区顺序（与 init 模板一致）：条目少、常要翻看的实体/概念/综合在前，动辄上千行的 Sources 殿后。
SORTED_SECTION_ORDER = ("Overview", "Entities", "Concepts", "Syntheses", "Sources")
# 登记行：列表项、以 markdown 链接开头。排序键取链接文字。
_ENTRY_RE = re.compile(r"^[-*+]\s+\[([^\]\r\n]*)\]\(")
_DIGITS_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class ReindexEntry:
    """一条登记：`page` 相对库根 posix，`section` 分区标题，`line` 写入 index 的整行。"""

    page: str
    section: str
    line: str


@dataclass(frozen=True)
class ReindexResult:
    ok: bool
    pages_checked: int
    added: list[ReindexEntry]
    pruned: list[str]  # 被 --prune 删除的整行原文（默认空）。
    resorted: bool = False  # --sort 改变了条目或分区顺序
    # 注：是否有改动不另设字段，由 `run_reindex` 第二返回值 `new_text is None` 即唯一信号，免冗余。


def _aliases(meta: dict | None) -> list[str]:
    """容错取 frontmatter aliases：非映射 / 非列表 → 空；保留显示形（去首尾空白、滤空）。"""
    if not isinstance(meta, dict):
        return []
    raw = meta.get("aliases")
    if not isinstance(raw, list):
        return []
    return [a.strip() for a in raw if isinstance(a, str) and a.strip()]


def _safe_anchor(text: str) -> str:
    """中和 markdown 链接文字里的裸 `]`（→ 全角 `］`）。

    `index_md_links` 的链接文字段是 `[^\\]\\n]*`，遇 `]` 即截断（且不识转义 `\\]`）。标题含裸
    `]`（如 `[草稿]稿`）会让生成行**无法被自己解析**→ 该页登记不被 `health` 看见→ 下一轮重复登记，
    破坏幂等。`[` 不截断（在文字段内合法），故只换 `]`。
    """
    return text.replace("]", "］")


def _format_entry(path: Path, wiki: Path) -> str:
    """构造一行 index 登记 `- [标题](相对路径)[ — （别名：…）]`（零 LLM，全来自 frontmatter/位置）。"""
    meta, _body = load_page(path)
    title = _safe_anchor(page_title(meta, path.stem))
    target = path.relative_to(wiki).as_posix()
    line = f"- [{title}]({target})"
    aliases = _aliases(meta)
    if aliases:
        line += f" — （别名：{'/'.join(aliases)}）"
    return line


def _section_for(path: Path, wiki: Path) -> str | None:
    """页所属分区标题 = 相对 wiki 的首段目录名映射；落在四目录外 → None（跳过、不猜）。"""
    parts = path.relative_to(wiki).parts
    if len(parts) >= 2:
        return _DIR_TO_SECTION.get(parts[0])
    return None


def _split_lines(text: str) -> tuple[list[str], str, bool]:
    """拆 index.md 为 (无换行行列表, 检测到的 EOL, 是否以换行结尾)，供最小扰动重组。

    切行与探 EOL 都走 `rawio` 归口：只认 CRLF/CR/LF 三种真行终止符（不像 `str.splitlines` 连
    `\\v`/`\\f`/`\\u2028` 也切），EOL 取首个出现者。配合 `read_text_verbatim` 读盘，CRLF 的 index.md
    过一遍 `reindex`/`remove` 后**仍是 CRLF**——旧实现读侧被 `Path.read_text` 归一，这里探到的永远是
    `\\n`，等于每次重写都把整份文件的行尾静默改掉。
    """
    return split_eol_lines(text), detect_eol(text), text.endswith(("\n", "\r"))


def _join_lines(lines: list[str], eol: str, trailing: bool) -> str:
    if not lines:
        return ""
    return eol.join(lines) + (eol if trailing else "")


def _apply_additions(lines: list[str], by_section: dict[str, list[str]]) -> list[str]:
    """把各分区待加行插到该分区末尾（最后一条非空行之后）；分区标题缺失则文末补建（§3.3）。"""
    # 现有分区边界：标题行号 → (heading_idx, 下一个标题/EOF)。
    headings = [(i, m.group(1)) for i, ln in enumerate(lines) if (m := _SECTION_RE.match(ln))]
    bounds: dict[str, tuple[int, int]] = {}
    for k, (idx, title) in enumerate(headings):
        end = headings[k + 1][0] if k + 1 < len(headings) else len(lines)
        bounds.setdefault(title, (idx, end))

    inserts: list[tuple[int, list[str]]] = []
    missing_sections: list[tuple[str, list[str]]] = []
    for section, new_lines in by_section.items():
        if not new_lines:
            continue
        if section in bounds:
            heading_idx, end = bounds[section]
            insert_at = heading_idx + 1  # 分区为空（仅标题）时紧跟标题。
            for j in range(end - 1, heading_idx, -1):
                if lines[j].strip():
                    insert_at = j + 1  # 最后一条非空行（已有条目/占位注释）之后。
                    break
            inserts.append((insert_at, new_lines))
        else:
            missing_sections.append((section, new_lines))

    # 已有分区的插入：从高行号到低行号施加，避免前面的插入移位后面的下标。
    for insert_at, new_lines in sorted(inserts, key=lambda x: -x[0]):
        lines[insert_at:insert_at] = new_lines

    # 缺失分区：文末补建 `## <Section>` 再追加（与上面无下标耦合，最后做）。
    for section, new_lines in missing_sections:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"## {section}")
        lines.extend(new_lines)
    return lines


def _comment_touched_lines(lines: list[str]) -> set[int]:
    """**可能**属于某段 HTML 注释的行号（宽松口径，只用来决定"不删"）。

    与 `pages.strip_html_comments` 的严格口径**分工相反、各自保守**：
    - 严格口径（只认独占整行的注释）决定**忽略什么**——放宽会让门禁漏报真断链；
    - 本函数这份宽松口径决定**保护什么不被删**——收紧会让 `--prune` 铰碎用户注释掉的内容。

    两者都朝"少犯致命错"的方向偏，且互不继承对方的失效模式：本函数过度匹配的后果只是少删几行。

    按行扫（不按字符偏移）以避开行分隔符口径差异。未闭合的 `<!--` 之后的行全部视为受保护——
    `--prune` 少删永远比删错强。
    """
    touched: set[int] = set()
    in_comment = False
    for i, line in enumerate(lines):
        if in_comment:
            touched.add(i)
            if "-->" in line:
                in_comment = False
            continue
        if "<!--" in line:
            touched.add(i)
            if "-->" not in line.rsplit("<!--", 1)[1]:  # 本行最后一个 <!-- 之后没有闭合
                in_comment = True
    return touched


def _prune_dangling(text: str, dangling: set[str]) -> tuple[list[str], list[str]]:
    """删除整行链接目标**全部** ∈ dangling 的行（单行单链接、精确匹配，不误删正常行）。

    收整份 `text` 而非两列表：函数**自己**切出「原行」与「判定行」，"两列逐位等长"于是成为
    本函数的内部不变式，而不是外包给调用方的口头约定——三个调用点（reindex 一处、remove 两处）
    谁少传一份或传错一份，都会让"模板提示行被整行剪掉"那个 bug 静默复发，而 `strict=True`
    挡不住它（两列等长，只是判定错）。

    判定读**抹掉整行注释后**的行、删的是**原行**：注释里的链接不算收录项，模板那四行
    `<!-- ingest 自动追加：… -->` 一度被当悬空项整行剪掉。独占整行的注释（含跨行块的每一行）
    抹后无链接，`targets` 为空即不删。

    **凡沾注释的行一律不删**（`_comment_touched_lines` 的宽松口径）：`strip_html_comments` 只认
    独占整行的注释，行尾开块的写法（`- [死页](…) — 悬空 <!--` + 若干行 + `-->`）不被它识别，其内容
    会按普通登记行参与判定。若照删，注释块会被**拆开**——块内被注掉的行就此「转正」，下一轮
    `--prune` 再把它当真悬空删掉，用户「暂时收起、勿删」的内容两步内静默蒸发。宁可少删几行。
    """
    lines = _split_lines(text)[0]
    # strict=True：抹注释保行数（见 strip_html_comments），此处兜住"万一不保"——宁可抛也不错删。
    scan_lines = _split_lines(strip_html_comments(text))[0]
    protected = _comment_touched_lines(lines)
    kept: list[str] = []
    removed: list[str] = []
    for i, (ln, scan) in enumerate(zip(lines, scan_lines, strict=True)):
        targets = index_md_links(scan)
        if targets and targets <= dangling and i not in protected:
            removed.append(ln)
        else:
            kept.append(ln)
    return kept, removed


def _natural_key(text: str) -> tuple:
    """自然序：数字段按数值比（「GA/T 122」在「GA/T 7201」前、「第 2 部分」在「第 10 部分」前），其余 NFKC + casefold
    后按码位比——中文按码位而不是拼音，只保证稳定、同前缀聚在一起。"""
    parts = _DIGITS_RE.split(unicodedata.normalize("NFKC", text).casefold())
    return tuple((0, int(p), "") if i % 2 else (1, 0, p) for i, p in enumerate(parts))


def _sort_runs(lines: list[str], protected: set[int]) -> list[str]:
    """每段**连续**登记行（连同其后缩进的续行）各自按链接文字自然序排；非登记行（空行、注释、小标题、说明）原位不动、当作分隔。"""
    out = list(lines)
    i = 0
    while i < len(out):
        if i in protected or not _ENTRY_RE.match(out[i]):
            i += 1
            continue
        # 登记行连同其后缩进的续行 / 子项算一块整体搬动，免得续行留在原位、挂到别的条目下面
        blocks: list[list[str]] = []
        j = i
        while j < len(out) and j not in protected and _ENTRY_RE.match(out[j]):
            k = j + 1
            while k < len(out) and k not in protected and out[k][:1] in (" ", "\t") and out[k].strip():
                k += 1
            blocks.append(out[j:k])
            j = k
        blocks.sort(key=lambda b: (_natural_key(_ENTRY_RE.match(b[0]).group(1)), b[0]))
        out[i:j] = [ln for b in blocks for ln in b]
        i = j
    return out


def _sort_index(lines: list[str]) -> list[str]:
    """`--sort`：分区按 `SORTED_SECTION_ORDER` 重排，分区内连续登记行按自然序排。

    只搬动认得的分区（`## Overview`…`## Sources`），放回它们中最早那个的位置；认不得的分区与首个 `## `
    之前的内容原位不动。任何分区标题落在 HTML 注释里（含未闭合的 `<!--`）→ 只排条目、不搬分区：
    搬动会把注释拆开。被注释沾到的行不参与排序（同 `--prune` 的宽松保护口径）。
    """
    protected = _comment_touched_lines(lines)
    # 只排认得的分区里的条目：首个 `## ` 之前与认不得的分区（用户自定的顺序）不动
    in_known = False
    for i, ln in enumerate(lines):
        m = _SECTION_RE.match(ln)
        if m:
            in_known = m.group(1) in SORTED_SECTION_ORDER
        if not in_known:
            protected.add(i)
    lines = _sort_runs(lines, protected)
    protected = _comment_touched_lines(lines)
    heads = [i for i, ln in enumerate(lines) if _SECTION_RE.match(ln)]
    if not heads or any(i in protected for i in heads):
        return lines
    blocks: list[tuple[str | None, list[str]]] = [(None, lines[: heads[0]])]
    for k, h in enumerate(heads):
        end = heads[k + 1] if k + 1 < len(heads) else len(lines)
        title = _SECTION_RE.match(lines[h]).group(1)
        blocks.append((title, lines[h:end]))
    known = [b for b in blocks[1:] if b[0] in SORTED_SECTION_ORDER]
    if len({b[0] for b in known}) != len(known):
        return lines  # 同名分区出现两次：不猜哪个算数，只排条目
    ordered = sorted(known, key=lambda b: SORTED_SECTION_ORDER.index(b[0]))
    if [b[0] for b in ordered] == [b[0] for b in known]:
        return lines
    first = next(k for k, b in enumerate(blocks) if b[0] in SORTED_SECTION_ORDER)
    rest = [b for b in blocks if b[0] not in SORTED_SECTION_ORDER]  # 含 preamble（首位）
    new_blocks = rest[:first] + ordered + rest[first:]
    out: list[str] = []
    for k, (_title, body) in enumerate(new_blocks):
        body = list(body)
        while body and not body[-1].strip():
            body.pop()
        if not body:
            continue
        out.extend(body)
        if k < len(new_blocks) - 1:
            out.append("")
    return out


def run_reindex(
    wiki: Path, *, prune: bool = False, sort: bool = False
) -> tuple[ReindexResult, str | None]:
    """算并构造 index.md 回填后的新文本。**纯函数、不写盘**（写由 entrypoint 决定）。

    返回 `(result, new_text)`：无任何改动时 `new_text=None`（即"是否改动"的唯一信号）。
    `index.md` 是链接 → `GuanlanError`：重写会把链接指向的内容抄进库里。
    """
    wiki = Path(wiki)
    if is_link(wiki / "index.md"):
        raise GuanlanError("wiki/index.md 是链接，不读取也不改写；请换成普通文件后重试")
    root = wiki.parent
    pages = list(iter_pages(wiki))  # 只 walk 一次，detection 复用此快照（免二次遍历）。
    missing, dangling = index_sync_state(wiki, pages)

    index_path = wiki / "index.md"
    # 逐字读（不做换行归一）：与 `atomic_write_text` 的逐字写成对，CRLF 库重写后行尾不变。
    text = read_text_verbatim(index_path) if index_path.is_file() else ""
    lines, eol, trailing = _split_lines(text)

    # 1) 可选剪枝（先删悬空，再登记——登记行指向真实文件，不会被随后剪掉）。
    pruned: list[str] = []
    if prune and dangling:
        lines, pruned = _prune_dangling(text, set(dangling))

    # 2) 登记缺失页（按 _DIR_TO_SECTION 固定序聚合，分区内按 iter_pages 稳定序）。
    by_section: dict[str, list[str]] = {section: [] for section in _DIR_TO_SECTION.values()}
    added: list[ReindexEntry] = []
    for path in missing:
        section = _section_for(path, wiki)
        if section is None:
            print(
                f"  跳过 {path.relative_to(root).as_posix()}：不在 "
                f"{'/'.join(_DIR_TO_SECTION)} 任一目录下，无法归区。",
                file=sys.stderr,
            )
            continue
        line = _format_entry(path, wiki)
        by_section[section].append(line)
        added.append(ReindexEntry(path.relative_to(root).as_posix(), section, line))

    lines = _apply_additions(lines, by_section)
    resorted = False
    if sort:  # 3) 可选重排：在登记之后做，新登记的行一并归位
        new_lines = _sort_index(lines)
        resorted = new_lines != lines
        lines = new_lines
    new_text = _join_lines(lines, eol, trailing)

    result = ReindexResult(
        ok=True, pages_checked=len(pages), added=added, pruned=pruned, resorted=resorted
    )
    return result, (new_text if new_text != text else None)


def format_result(
    result: ReindexResult, *, dry_run: bool, json_output: bool, sort: bool = False
) -> str:
    """渲染回执：`--json` 走稳定契约；否则人类可读。"""
    if json_output:
        payload = {
            "ok": result.ok,
            "pages_checked": result.pages_checked,
            "added": [asdict(e) for e in result.added],
            "pruned": result.pruned,
        }
        if sort:  # 只在 --sort 时带，否则与原契约逐字节相同
            payload["sorted"] = result.resorted
        return json.dumps(payload, ensure_ascii=False, indent=2)

    sort_note = ""
    if sort:
        if result.resorted:
            sort_note = "已" if not dry_run else "将"
            sort_note += f"按自然序重排条目、分区按 {' / '.join(SORTED_SECTION_ORDER)} 排列。"
        else:
            sort_note = "条目与分区已是排序后的顺序。"
    if not result.added and not result.pruned:
        head = "✓ reindex：index 与磁盘已同步，无需登记。"
        if sort and result.resorted:
            head = f"· reindex{'（dry-run，未写盘）' if dry_run else ''}：index 与磁盘已同步，无需登记。"
        return head + (sort_note and f"\n  {sort_note}")

    verb = "将登记" if dry_run else "登记"
    head = f"· reindex{'（dry-run，未写盘）' if dry_run else ''}：{verb} {len(result.added)} 页"
    if result.pruned:
        head += f"，{'将删除' if dry_run else '删除'} {len(result.pruned)} 条悬空"
    lines = [head + "："]
    for e in result.added:
        lines.append(f"    + [{e.section}] {e.line}")
    for ln in result.pruned:
        lines.append(f"    - {ln}")
    if sort_note:
        lines.append(f"  {sort_note}")
    return "\n".join(lines)


def reindex_entrypoint(
    root_dir: str | Path, *, prune: bool, dry_run: bool, json_output: bool, sort: bool = False
) -> int:
    """`guanlan reindex` 的单一落地：算 → （非 dry-run 则写）→ 渲染 → 退出码。"""
    try:
        # 只读 wiki/、写其下 config catalog index.md，与 graph/health/lint 同属零 LLM 维护族。
        root = require_kb_root(root_dir, writable=False)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code

    wiki = root / "wiki"
    try:
        result, new_text = run_reindex(wiki, prune=prune, sort=sort)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    if not dry_run and new_text is not None:
        atomic_write_text(wiki / "index.md", new_text)
    print(format_result(result, dry_run=dry_run, json_output=json_output, sort=sort))
    return EXIT_OK


SORT_HELP = (
    "另把各分区连续的登记行按链接文字自然序重排（数字按数值），分区按 Overview/Entities/Concepts/Syntheses/Sources 排列"
)


def main(argv: list[str] | None = None) -> int:
    """`python -m guanlan.reindex` 入口（与 `guanlan reindex` 共享 reindex_entrypoint）。"""
    parser = argparse.ArgumentParser(
        prog="python -m guanlan.reindex",
        description="索引回填：把磁盘已存在但未收录的内容页登记进 index.md（零 LLM）。",
    )
    parser.add_argument("-C", "--dir", default=".", help="知识库根目录（默认当前目录）")
    parser.add_argument("--dry-run", action="store_true", help="只打印 worklist，不写盘")
    parser.add_argument("--prune", action="store_true", help="额外删除指向不存在文件的悬空行")
    parser.add_argument("--sort", action="store_true", help=SORT_HELP)
    parser.add_argument("--json", action="store_true", help="输出 JSON 契约")
    args = parser.parse_args(argv)
    return reindex_entrypoint(
        args.dir, prune=args.prune, dry_run=args.dry_run, json_output=args.json, sort=args.sort
    )


if __name__ == "__main__":
    raise SystemExit(main())
