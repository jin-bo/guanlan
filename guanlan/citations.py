"""把 `[[引用]]` 解析成结构化字段：Wiki 页、来源文档、文档版本、原文位置（P4.39，见 docs/P4.39-结构化引用.md）。

**零 LLM、只读、不落盘**，每次请求现算。原则是「宁可不给，不给错」：

- 不解析裸行号 `:N`（指代不明，P3.14 已证实），只认带名引用 `[[X]]:N` 与明确写出的本页 raw 路径；
- 当前 raw 与摘要页记录的版本不一致、或没有版本记录时，不给行号、页码、章节，也不给原件指纹；
- 一条引用解析不了，只让这一条的字段为空，不影响其他引用，更不影响检索、读页、问答本身。
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import unicodedata
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

from .check import source_resolves
from .normalize import PAGE_ANCHOR_RE
from .pages import (
    WIKILINK_RE,
    _mask_fenced_blocks,
    _split_md_lines,
    link_resolution_index,
    load_page,
    load_page_text,
    page_title,
    resolve_owner,
    split_frontmatter,
    split_wikilink,
)
from .provenance import RAW_DIGEST_KEY, admit_raw_path, parse_digest_value
from .quotes import source_owner_of
from .sourcepage import claimed_raw_paths

__all__ = ["Ref", "CitationResolver", "parse_refs"]

# 行号后缀 `:31`、`：31-35`。后面紧跟文字、小数、时刻、日期、千分位、单位符号的是正文
# （「[[甲]]：2024年起」「[[甲]]：10:30」「[[甲]]：100,000 元」「[[甲]]：5 ℃」），不是行号。
# 半角冒号后「空格 + 文字」仍算行号：`[[甲]]:31 和 [[乙]]:56` 是常见写法。
_DASH = r"[-–—~～]"
_SP = r"[^\S\r\n]"  # 行内空白：不能跨行，否则下一行列表项「- 50 元」会被当成止行
# 半角逗号可能是并列行号（`:120,125`），只有后面跟着单位才当千分位。范围的止行可再带冒号：`:31-:35`。
_NOT_LINE = (
    rf"(?![^\W和与及或]|[.:：/×]\d|,\d{{3}}[ \t]?(?![和与及或])[^\W\d]|[ \t]*[%％‰℃℉°]|{_SP}*{_DASH}{_SP}*[:：]?{_SP}*\d)"
)
_RANGE = rf"(\d{{1,7}})(?:{_SP}?{_DASH}{_SP}?[:：]?(\d{{1,7}}))?{_NOT_LINE}"
_REF_RE = re.compile(rf"{WIKILINK_RE.pattern}(?:[ \t]*(?::{_RANGE}|：{_RANGE}(?![ \t]+\w|,\d{{3}})))?")
# 全角冒号后「数字 + 空格 + 文字」是正文（「`raw/x.md`：3 个原因」），与 `_REF_RE` 同口径。
_RAW_COLON = rf"(?::|：(?!\d+(?:{_SP}?{_DASH}{_SP}?[:：]?\d+)?[ \t]+\w))"
# 三种写法：`raw/x.md`:69、`raw/x.md:55-57`（整段在反引号里）、raw/x.md:69。
_RAW_REF_RE = re.compile(
    rf"`(raw/[^`\r\n]+?\.(?i:md))(?:`{_SP}*{_RAW_COLON}{_RANGE}|[:：]{_RANGE}`)"
    rf"|(?<![`\w/])(raw/[^\s`）)」，,；;]+?\.(?i:md)){_RAW_COLON}{_RANGE}"
)
_HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")  # 收尾的 `#` 前须有空格：「使用 C#」是标题文字
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class Ref(NamedTuple):
    """文中一处引用：`text` 是原样文本（含行号后缀），`target` 是方括号里的内容。"""

    text: str
    target: str
    line: int | None
    line_end: int | None


def _lines_of(*groups: str | None) -> tuple[int | None, int | None]:
    """从互斥的几组 (起, 止) 里取出匹配上的那组；止行不大于起行时不要它。"""
    for start, end in zip(groups[::2], groups[1::2]):
        if start:
            a, b = int(start), int(end) if end else None
            return a, b if b is not None and b > a else None
    return None, None


def _mask_fences(text: str) -> str:
    """围栏代码块抹成等长空白；行内 code 不抹——模型常给引用套反引号（与 crossask 同口径）。"""
    return "".join(_mask_fenced_blocks(_split_md_lines(text)))


def parse_refs(text: str) -> list[Ref]:
    """文中的 `[[页]]` 与 `[[页]]:行`，按原样文本去重、保序。同页不同行号各算一条。"""
    refs = {}
    for m in _REF_RE.finditer(_mask_fences(text)):
        refs.setdefault(m.group(0), Ref(m.group(0), m.group(1).strip(), *_lines_of(*m.groups()[1:])))
    return list(refs.values())


class _Raw(NamedTuple):
    """一篇当前 raw：指纹、原件指纹、各行（围栏已抹，分页锚点除外）、正文起始行（0 起）、正文开头所在页。"""

    sha256: str
    source_sha256: str | None
    lines: list[str]
    body_start: int
    first_page: int | None


class CitationResolver:
    """单个库的解析器。**一次请求建一个**：解析表、页面、raw 各只读一次，请求之间不缓存。"""

    def __init__(self, root: Path, kb_id: str) -> None:
        self.root = root
        self.wiki = root / "wiki"
        self.kb_id = kb_id
        self._index: dict[str, str] | None = None
        self._names: set[str] | None = None
        self._sources: dict[str, dict[str, Any]] = {}
        self._raws: dict[Path, _Raw] = {}

    # ---------- 对外 ----------

    def ref(self, ref: Ref, *, locate: bool = True) -> dict[str, Any]:
        """一处引用 → 记录；页面找不到时 `page` 等字段为空，仍保留 `ref`。

        `locate=False`：行号不可信，只给到页；但它仍是带行号的引用，同名时照样取 source 页。
        """
        try:
            page = self._owner(ref.target, as_source=ref.line is not None)
            return self._record(page, ref.text, ref.line if locate else None, ref.line_end)
        except Exception:  # noqa: BLE001 —— 只降级这一条
            return self._blank(ref.text)

    def source(self, page: str) -> dict[str, Any] | None:
        """source 页自己的来源记录（`ref` 为空）；不是 source 页、或读不了 → None。"""
        if not page.startswith("wiki/sources/"):
            return None
        try:
            return self._record(page, None, None, None)
        except Exception:  # noqa: BLE001
            return None

    def page(self, page: str, meta: dict | None, body: str) -> list[dict[str, Any]]:
        """读一页时的引用：本页来源（source 页）、`sources:` 各条、正文中带行号的引用。"""
        own = self.source(page)
        out = [own] if own else []
        seen = {page}
        declared = (meta or {}).get("sources")
        for slug in declared if isinstance(declared, list) else []:
            try:
                owner = self._declared(str(slug))
            except Exception:  # noqa: BLE001
                continue
            if owner and owner not in seen and (rec := self.source(owner)):
                seen.add(owner)
                out.append(rec)
        out += [self.ref(r) for r in parse_refs(body) if r.line is not None]
        if own and own["raw"]:
            out += self._own_raw_refs(page, own["raw"], body)
        return out

    # ---------- 解析 ----------

    def _own_raw_refs(self, page: str, raw: str, body: str) -> Iterable[dict[str, Any]]:
        """正文里明确写出本页 raw 路径的行号引用。指向别篇 raw 的不解析。"""
        found: dict[str, dict[str, Any]] = {}
        for m in _RAW_REF_RE.finditer(_mask_fences(body)):
            g = m.groups()
            if _norm_raw(g[0] or g[5]) != _norm_raw(raw) or m.group(0) in found:
                continue
            line, end = _lines_of(*g[1:5], *g[6:8])
            try:
                found[m.group(0)] = self._record(page, m.group(0), line, end)
            except Exception:  # noqa: BLE001
                continue
        return found.values()

    def _declared(self, slug: str) -> str | None:
        """`sources:` 的一条 → source 页。条目是页名、不是链接：先逐字直取，否则 `C#入门` 会按锚点切成 `C`、给错页。"""
        if source_resolves(self.wiki, slug):
            return self._on_disk(f"wiki/sources/{slug}.md")
        return self._owner(slug, as_source=True)

    def _owner(self, target: str, *, as_source: bool) -> str | None:
        """引用目标 → 页面路径。带行号、`sources:` 里的、写明 `sources/` 的指来源，同名时取 source 页。"""
        name = split_wikilink(target)[0].strip().removeprefix("wiki/")
        if as_source or name.startswith("sources/"):
            hit = source_owner_of(self.wiki, {}, target)  # 直取文件，多数引用到此为止，不必建解析表
            if hit or (hit := source_owner_of(self.wiki, self._idx(), target)):
                return self._on_disk(hit)
        return resolve_owner(target, self._idx())

    def _on_disk(self, page: str) -> str:
        """直取命中的页换成磁盘上的真名：macOS 上 `[[defi]]:3` 也能打开 `DeFi.md`，照抄会与检索给的 `page` 对不上。"""
        head, _, name = page.rpartition("/")
        if self._names is None:
            self._names = {p.name for p in (self.wiki / "sources").iterdir()}
        if name in self._names:
            return page
        same = [n for n in self._names if _fold_name(n) == _fold_name(name)]
        return f"{head}/{same[0]}" if len(same) == 1 else page

    def _idx(self) -> dict[str, str]:
        if self._index is None:
            self._index = link_resolution_index(self.wiki)
        return self._index

    def _blank(self, ref: str | None) -> dict[str, Any]:
        return {
            "ref": ref,
            "kb_id": self.kb_id,
            "page": None,
            "title": None,
            "raw": None,
            "raw_sha256": None,
            "source_sha256": None,
            "version_status": None,
            "line": None,
            "line_end": None,
            "pdf_page": None,
            "heading": None,
        }

    def _record(self, page: str | None, ref: str | None, line: int | None, end: int | None) -> dict[str, Any]:
        rec = self._blank(ref)
        if page is None:
            return rec
        if page not in self._sources:
            self._sources[page] = self._page_fields(page)
        rec.update(self._sources[page])
        if line is not None and rec["version_status"] == "verified":
            path = admit_raw_path(self.root, rec["raw"])
            if path is not None:
                rec.update(_locate(self._raw(path), line, end))
        return rec

    def _page_fields(self, page: str) -> dict[str, Any]:
        """一页的字段：标题；source 页另有来源文档与版本状态。"""
        path = self.root / page
        meta, body = load_page(path)
        fields: dict[str, Any] = {"page": page, "title": page_title(meta, path.stem)}
        if not page.startswith("wiki/sources/"):
            return fields
        fields["version_status"] = "unknown"
        digest = parse_digest_value((meta or {}).get(RAW_DIGEST_KEY))
        if digest is None:
            claimed = claimed_raw_paths(meta, body)
            if len(claimed) != 1:  # 没有声明，或声明了几篇、无从选定
                return fields
            digest = (next(iter(claimed)), None)
        rel, recorded = digest
        file = admit_raw_path(self.root, rel)
        if file is None:  # 越界或写坏的路径：不外传
            return fields
        fields.update(raw=posixpath.normpath(rel), raw_sha256=recorded)
        try:
            raw = self._raw(file) if recorded is not None and file.is_file() else None
            missing = raw is None and not file.is_file()
        except OSError:  # 没有读权限等：页面照给，只是核对不了原文
            raw, missing = None, True
        if missing:
            fields["version_status"] = "missing"
        elif raw is not None:
            if raw.sha256 == recorded:
                fields.update(version_status="verified", source_sha256=raw.source_sha256)
            else:
                fields["version_status"] = "drifted"  # 原件指纹属于新版，不能和旧版记录放在一起
        return fields

    def _raw(self, path: Path) -> _Raw:
        if path not in self._raws:
            data = path.read_bytes()  # 指纹与正文取自同一次读取
            text = data.decode("utf-8-sig", errors="replace")
            meta, _ = load_page_text(text)
            block, body = split_frontmatter(text)
            lines = _split_md_lines(text)
            start = len(lines) - len(_split_md_lines(body)) if block is not None else 0
            sha = str((meta or {}).get("source_sha256") or "").lower()
            # 落单的围栏标记会把中间几页一起抹掉；锚点须留下，否则页码停在更早的一页。
            masked = [
                line if PAGE_ANCHOR_RE.match(line) else blank for line, blank in zip(lines, _mask_fenced_blocks(lines))
            ]
            self._raws[path] = _Raw(
                hashlib.sha256(data).hexdigest(),
                sha if _SHA256_RE.fullmatch(sha) else None,
                masked,
                start,
                _first_page(meta, masked[start:]),
            )
        return self._raws[path]


def _fold_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _norm_raw(rel: str) -> str:
    return unicodedata.normalize("NFC", posixpath.normpath(rel))


def _first_page(meta: dict | None, body: list[str]) -> int | None:
    """分卷正文开头所在的 PDF 页，取 `split.pages` 的起始页。

    在页中间（多半是标题处）切开时，该页的锚点留在上一卷，本卷首个锚点已是下一页，单看锚点会漏掉这一段。
    首个锚点就是起始页的：之前若有内容，是整本第一个锚点之前的，不属于任何页，不给。
    """
    split = (meta or {}).get("split")
    pages = split.get("pages") if isinstance(split, dict) else None
    if not isinstance(pages, list) or not pages or type(pages[0]) is not int:
        return None
    anchor = next((m for line in body if (m := PAGE_ANCHOR_RE.match(line))), None)
    return pages[0] if anchor is None or int(anchor.group(1)) > pages[0] else None


def _locate(raw: _Raw, line: int, end: int | None) -> dict[str, Any]:
    """行号 → 行号、PDF 页码、章节。行号超出原文时都不给。"""
    if not 1 <= line <= len(raw.lines):
        return {}
    out: dict[str, Any] = {"line": line, "line_end": end if end and end <= len(raw.lines) else None}
    for text in reversed(raw.lines[raw.body_start : line]):
        text = text.rstrip("\r\n")
        if "heading" not in out and (m := _HEADING_RE.match(text)):
            out["heading"] = m.group(1)
        elif "pdf_page" not in out and (m := PAGE_ANCHOR_RE.match(text)):
            out["pdf_page"] = int(m.group(1))
        if "heading" in out and "pdf_page" in out:
            break
    if "pdf_page" not in out and line > raw.body_start and raw.first_page is not None:
        out["pdf_page"] = raw.first_page
    return out
