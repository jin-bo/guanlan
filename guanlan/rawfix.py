"""raw 重整后的引文行号改写 `guanlan repair raw`（P4.30.3 二期 B，见 docs/P4.30.3-标准库维护.md §2）。**零 LLM。**

raw 对 Agent 只读，但维护者会改：上游整理规则升级后重新整理、手工修转换缺陷。改完 raw，wiki 里
`[[source]]:N`、`` `raw/…md`:N ``、裸 `:N` 三类出处整体错位，`audit --dry-run` 报全部漂移。本命令把
「换 raw → 改行号 → 重写摘要 → 核对」做成一次确定性操作：

1. **计划（默认，只读）**：`--from` 是与 `raw/` 同结构的目录树，其中与现有 raw 不同的 `.md` 逐份建新旧行对照
   （`build_line_map`）；扫描 wiki 页里指向这些 raw 的出处行号，列出旧行 → 新行。对不上的（行已消失、
   空行、多份 raw 无法区分）只列出，不改。
2. **写入（`--yes`）**：前像（改动的 raw 与 wiki 页的原字节、计划 TSV）存库外 `~/.guanlan/jobs/<库摘要>/repair-raw-<时间>/`
   → 换 raw → 改行号 → 只给**改前未漂移**的 source 页重写 `raw_digest`（改前已漂移的保持漂移）。
3. **核对**：写后 `check` 违规数、`health` 建议数不增，`quotes` 逐字通过数不减、strict 不增，`audit` 漂移源
   不新增；任何一项变差 → 按前像整批还原。

出处识别复用 `quotes.cite_marks`（`quotes` 认什么出处，这里就改什么），另认 `quotes` 不认的几种写法：不带反引号的
raw 路径、省略路径 `raw/…:N`、`L数字`、「第 N 行」。
"""

from __future__ import annotations

import argparse
import csv
import difflib
import io
import posixpath
import json
import re
import secrets
import sys
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import EXIT_CHECK_FAILED, EXIT_OK, EXIT_USAGE, GuanlanError
from .pages import (
    is_wiki_file,
    iter_pages,
    link_resolution_index,
    load_page_text,
    mask_code_spans,
    split_frontmatter,
    strip_html_comments,
)
from .paths import require_kb_root
from .provenance import compute_raw_digest, format_digest_value, parse_digest_value, stamp_raw_digest
from .quotes import _BARE_RE, _NAMED_RE, _RAW_CITE_RE, cite_marks, source_owner_of
from .rawio import atomic_write_bytes
from .sourcepage import claimed_raw_paths

__all__ = [
    "LineMap",
    "CiteChange",
    "DigestChange",
    "RawfixPlan",
    "build_line_map",
    "plan_rawfix",
    "apply_rawfix",
    "rawfix_entrypoint",
    "main",
]

SIMILAR_MIN = 0.6  # 改动段内找「挪了位置的同一行」的相似度下限
# 改动段内逐行配对只在按比例对应位置前后这么多行里找：整份重排时改动段可达数千行，全段两两比相似度是平方级（800 行约 7 秒）。
# 去空白后完全相同的行不受此限（整段查表）。
MOVE_WINDOW = 200
_REWRITE = ("ok", "moved", "frontmatter")  # 这三种状态改写行号；其余（gone / blank / out_of_range）只列出
# 裸行号 `:N` 前一个字符须是这些之一才认作出处：`**：3.1`、`第 5.4.` 这类章条编号不是行号。
_BARE_PREV_OK = set("…（(、，,–-上篇 \t；;")
# 不带反引号的 raw 路径出处（`raw/x.md:12`）：quotes 不认，但页里常见，行号同样要跟着改。
_PLAIN_RAW_RE = re.compile(r"(?<![`\w/])(raw/[^\s`）)」，,；;]+?\.md)[:：](\d+)")
# 省略路径的本页出处（`raw/…:34`、`…:34`，常写在反引号里）：指本页主资料，同裸行号。
_ABBR_RAW_RE = re.compile(r"(?:raw/)?(?:…|\.\.\.)[:：](\d+)")
# 行号区间的后半（`:32–63`、`:12-15`）：与前半指同一份 raw，一起改。
_RANGE_END_RE = re.compile(r"\s*[–~～\-]\s*(\d+)")
# `L94`、`L33–L37`：前后不得紧挨字母数字，排除 `L1=65dB`、`L-2`、`L2 级`。引物名 `L16047` 形式上分不出，靠行号越界拦下。
_L_RE = re.compile(
    r"(?<![A-Za-z0-9_/\-\[])(?P<body>L\d{1,6}(?:\s*[-–—~～]\s*L?\d+)?)(?![\w\-/%]|\.\d|\s*[=＝級级层])"
)
# 「第 94 行」「第 36–40、52 行」。
_NTH_RE = re.compile(r"第\s?(?P<body>\d+(?:\s?[-–—~～、,，]\s?\d+)*)\s?行(?!业)")
_NUM_SEP_RE = re.compile(r"(\d+)")
# 「表 2 第 6 行」「第 5 行第 16 列」：表格的行，不是 raw 行号。
_TABLE_BEFORE_RE = re.compile(r"表\s?[A-Z]?[.\d]*[^。；，,]{0,8}$")
# 「CCS L80」是中国标准文献分类号；「本页第 44 行」指 wiki 页自己的行。都不是 raw 行号。
_CCS_BEFORE_RE = re.compile(r"(?:CCS|分类号|\bICS\s?[\d.]+)[^（(。；;，,]{0,16}$")
_OWN_PAGE_BEFORE_RE = re.compile(r"(?:本页|该页|旧页)[^。；;，,]{0,6}$")
_COLUMN_AFTER_RE = re.compile(r"\s?[、与和/]?\s?第?\s?\d*\s?列")
_LINE_MIN = 10  # 单个数字小于此数时多半不是 raw 行号（`L1`、`L2` 是引物名、声级；「第 2 行」是表格行）：只列出
_NEAR = 60  # `L数字` / 「第 N 行」往前这么多字内出现别篇来源时，source 页里的指代不明
_SRC_REF_RE = re.compile(r"\[\[([^\]|#]+)|(raw/[^\s`）)」，,；;]+?\.md)")
_QUOTE_RE = re.compile(r"[「“\"]([^」”\"]{4,})[」”\"]")
_EOL_SPLIT = re.compile(r"(\r\n|\r|\n)")

LineMap = dict[int, tuple[int | None, str]]  # 旧行号（1 起）→ (新行号或 None, 状态)


def _k(rel: str) -> str:
    """raw 相对路径的比较键：normpath + NFC（macOS 落盘的 NFD 文件名与页内 NFC 写法对得上，同 quotes）。"""
    return unicodedata.normalize("NFC", posixpath.normpath(rel))


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s))


def _fm_line(old_line: str, new_lines: list[str]) -> int | None:
    """旧正文行的内容已写进新 frontmatter（封面行）→ 对应键所在行号；找不到 → None。"""
    s = _squash(old_line).replace("—", "-").lower()
    if len(s) < 4 or not new_lines or new_lines[0].strip() != "---":
        return None
    best: tuple[int, int] | None = None
    for j in range(1, len(new_lines)):
        if new_lines[j].strip() == "---":
            break
        key, _, v = new_lines[j].partition(":")
        v = _squash(v.strip().strip("'\"").strip("- ")).replace("—", "-").lower()
        if len(v) < 4 or not (v in s or s in v):
            continue
        score = 2 if v == s else 1
        k = key.strip()
        if ("实施" in s and k == "effective") or ("发布" in s and k == "issued"):
            score += 2
        if best is None or score > best[0]:
            best = (score, j + 1)
    return best[1] if best else None


def build_line_map(old_text: str, new_text: str) -> LineMap:
    """新旧 raw 的行对照。相等段 → `ok`；改动段内去空白后包含或相似度 ≥ 0.6 的最近行 → `moved`；
    内容进了 frontmatter → `frontmatter`；其余 → `gone`（空行 `blank`），不给新行号。"""
    old, new = old_text.split("\n"), new_text.split("\n")
    out: LineMap = {}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag != "equal" and j2 > j1:
            sq = [_squash(new[j]) for j in range(j1, j2)]
            exact: dict[str, list[int]] = {}
            for j, t in zip(range(j1, j2), sq):
                exact.setdefault(t, []).append(j)
        for i in range(i1, i2):
            if tag == "equal":
                out[i + 1] = (j1 + (i - i1) + 1, "ok")
                continue
            s = _squash(old[i])
            if not s:
                out[i + 1] = (None, "blank")
                continue
            best = (0.0, -1)
            if j2 > j1:
                # 按比例对应的位置；同样内容的行取离它最近的一行
                pivot = j1 + (i - i1) * (j2 - j1) // max(1, i2 - i1)
                if s in exact:
                    best = (1.0, min(exact[s], key=lambda j: abs(j - pivot)))
                else:
                    sm = difflib.SequenceMatcher(None, "", s)
                    for j in range(max(j1, pivot - MOVE_WINDOW), min(j2, pivot + MOVE_WINDOW + 1)):
                        t = sq[j - j1]
                        if len(s) >= 4 and s in t:
                            r = 1.0
                        else:
                            sm.set_seq1(t)
                            if sm.real_quick_ratio() <= best[0] or sm.quick_ratio() <= best[0]:
                                continue
                            r = sm.ratio()
                        if r > best[0]:
                            best = (r, j)
            if best[1] >= 0 and best[0] >= SIMILAR_MIN:
                out[i + 1] = (best[1] + 1, "moved")
            elif (fm := _fm_line(old[i], new)) is not None:
                out[i + 1] = (fm, "frontmatter")
            else:
                out[i + 1] = (None, "gone")
    return out


@dataclass(frozen=True)
class CiteChange:
    page: str
    line: int
    raw: str  # 有歧义时是 `|` 连接的候选
    old: int
    new: int | None
    status: str  # ok / moved / frontmatter / gone / blank / out_of_range / ambiguous / unsure（可能不是行号）


@dataclass(frozen=True)
class DigestChange:
    page: str
    raw: str
    action: str  # restamp / drifted_before（改前已漂移，不动）


@dataclass
class RawfixPlan:
    raws: list[str] = field(default_factory=list)  # 有改动的 raw（相对库根）
    not_in_raw: list[str] = field(default_factory=list)  # --from 里有、raw/ 里没有的 .md（不处理）
    cites: list[CiteChange] = field(default_factory=list)
    digests: list[DigestChange] = field(default_factory=list)
    # 写入用：raw → 新字节；wiki 页 → 新全文
    raw_bytes: dict[str, bytes] = field(default_factory=dict, repr=False)
    page_texts: dict[str, str] = field(default_factory=dict, repr=False)


def _read_changed(root: Path, src: Path, plan: RawfixPlan) -> dict[str, tuple[str, str]]:
    changed: dict[str, tuple[str, str]] = {}
    for p in sorted(src.rglob("*.md")):
        if not p.is_file() or any(part.startswith(".") for part in p.relative_to(src).parts):
            continue
        rel = "raw/" + p.relative_to(src).as_posix()
        target = root / rel  # 写盘用 --from 里的实际写法；比较一律用 `_k`
        if target.is_symlink():
            # 原子换名会把链接本身换成普通文件（不写穿到被链接的文件），还原时也一样：不处理，请人直接改链接目标。
            raise GuanlanError(f"{rel} 是符号链接，rawfix 不替换链接；请直接改它指向的文件", exit_code=EXIT_USAGE)
        if not target.is_file():
            plan.not_in_raw.append(rel)
            continue
        new_b, old_b = p.read_bytes(), target.read_bytes()
        if new_b == old_b:
            continue
        try:
            changed[_k(rel)] = (old_b.decode("utf-8-sig"), new_b.decode("utf-8-sig"))
        except UnicodeDecodeError as exc:
            raise GuanlanError(f"{rel} 不是 UTF-8 文本：{exc}") from exc
        plan.raws.append(rel)
        plan.raw_bytes[rel] = new_b
    return changed


def plan_rawfix(root: Path, src: Path) -> RawfixPlan:
    """只读：算出要换的 raw、要改的出处行号、要重写的 `raw_digest`。"""
    plan = RawfixPlan()
    changed = _read_changed(root, src, plan)
    if not changed:
        return plan
    maps: dict[str, LineMap] = {}
    old_lines = {rel: old.split("\n") for rel, (old, _new) in changed.items()}

    def lines_of(rel: str) -> list[str]:
        """多份 raw 消歧用：改动的取旧文本，没改的读盘上现文本（读不了当空）。"""
        if rel not in old_lines:
            try:
                old_lines[rel] = (root / rel).read_text(encoding="utf-8-sig").split("\n")
            except (OSError, UnicodeDecodeError, ValueError):
                old_lines[rel] = []
        return old_lines[rel]

    def mapn(rel: str, n: int) -> tuple[int | None, str]:
        if rel not in maps:
            maps[rel] = build_line_map(*changed[rel])
        return maps[rel].get(n, (None, "out_of_range"))

    wiki = root / "wiki"
    idx = link_resolution_index(wiki)
    claims: dict[str, list[str]] = {}

    def raws_of(page_rel: str | None) -> list[str]:
        if not page_rel:
            return []
        if page_rel not in claims:
            try:
                text = (root / page_rel).read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                claims[page_rel] = []
            else:
                meta, body = load_page_text(text)
                claims[page_rel] = sorted({_k(r) for r in claimed_raw_paths(meta, body)})
        return claims[page_rel]

    # 页面范围同 quotes：内容页 + overview（活体综述，也写出处）
    pages = [*iter_pages(wiki), *(p for p in (wiki / "overview.md",) if is_wiki_file(wiki, p))]
    for path in sorted(pages):
        rel_page = path.relative_to(root).as_posix()
        if path.is_symlink():
            continue  # 同 provenance：不改符号链接页（原子写会把链接换成普通文件）
        try:
            raw_text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue  # 读不了的页由 check 报
        bom = raw_text.startswith("﻿")
        text = raw_text[1:] if bom else raw_text
        meta, body = load_page_text(text)
        if rel_page.startswith("wiki/sources/"):
            main = raws_of(rel_page)
        else:
            srcs = (meta or {}).get("sources")
            main = sorted({r for s in (srcs if isinstance(srcs, list) else []) if isinstance(s, str)
                           for r in raws_of(source_owner_of(wiki, idx, s))})
        _block, body_part = split_frontmatter(text)
        # frontmatter 占的行数：与下面切行同一口径（裸 `\r` 也算行尾），否则裸 CR 页的行号错位
        start_line = len(_EOL_SPLIT.split(text[: len(text) - len(body_part)])[0::2]) - 1
        parts = _EOL_SPLIT.split(text)
        lines, eols = parts[0::2], parts[1::2] + [""]
        masked = _EOL_SPLIT.split(mask_code_spans(strip_html_comments(text)))[0::2]
        dirty = False

        def map_span(own: str, a: int, b: int) -> tuple[tuple[int | None, str], tuple[int | None, str]]:
            """区间 → 区间内对得上的行的首尾。不单看两个端点：端点常是空行、被删的行，或封面行（进了 frontmatter，
            排到正文前面）。正文行优先，全在 frontmatter 才用它；对得上的非空行不到一半 → 视为已消失。"""
            got = [mapn(own, n) for n in range(a, b + 1)]
            if got[-1][1] == "out_of_range":
                return (None, "out_of_range"), (None, "out_of_range")
            text = [(v, st) for (v, st), s in zip(got, lines_of(own)[a - 1 : b]) if s.strip()]
            hits = [(v, st) for v, st in text if v is not None]
            if not hits or len(hits) * 2 < len(text):
                return (None, "gone"), (None, "gone")
            use = sorted([h for h in hits if h[1] != "frontmatter"] or hits)
            return use[0], use[-1]

        def word_cite(m: re.Match[str], line: str, ln: int, edits: list[tuple[int, int, str]]) -> None:
            """`L数字` / 「第 N 行」：一处里的几个数字一起改；有一个对不上就整处不改，只列出。"""
            pos, body_s = m.start(), m.group("body")
            parts = _NUM_SEP_RE.split(body_s)  # 奇数位是数字，偶数位是分隔
            olds = [int(x) for x in parts[1::2]]
            is_range = [any(c in "-–—~～" for c in sep) for sep in parts[2:-1:2]]

            def note(raw: str, status: str) -> None:
                plan.cites.extend(CiteChange(rel_page, ln, raw, n, None, status) for n in olds)

            refs = []
            for x in _SRC_REF_RE.finditer(line, 0, pos):
                got = [_k(x.group(2))] if x.group(2) else raws_of(source_owner_of(wiki, idx, x.group(1)))
                if got:
                    refs.append((x.end(), got))
            if rel_page.startswith("wiki/sources/"):
                tg = main
                if any(got != main for end, got in refs if pos - end <= _NEAR):
                    if any(r in changed for r in [*main, *refs[-1][1]]):
                        note("|".join(dict.fromkeys([*main, *refs[-1][1]])), "ambiguous")
                    return
            else:
                tg = refs[-1][1] if refs else main
            if not any(r in changed for r in tg):
                return
            if len(tg) > 1:
                note("|".join(tg), "ambiguous")
                return
            own = tg[0]
            table = m.re is _NTH_RE and (_TABLE_BEFORE_RE.search(line[:pos]) or _COLUMN_AFTER_RE.match(line, m.end()))
            if table or (len(olds) == 1 and olds[0] < _LINE_MIN):
                note(own, "unsure")
                return
            got_n = [mapn(own, n) for n in olds]
            for i, rng in enumerate(is_range):
                if rng and olds[i] < olds[i + 1]:
                    got_n[i], got_n[i + 1] = map_span(own, olds[i], olds[i + 1])
            news = [v[0] for v in got_n]
            if None in news:
                # 对得上的那几个也没改，不能记成 ok；整处按对不上的那个状态列出
                note(own, next(st for v, st in got_n if v is None))
                return
            if olds == sorted(olds) and news != sorted(news):
                note(own, "unsure")
                return
            plan.cites.extend(CiteChange(rel_page, ln, own, n, v, st) for n, (v, st) in zip(olds, got_n))
            if news != olds:
                parts[1::2] = [str(v) for v in news]
                for i in reversed(range(len(is_range))):
                    if is_range[i] and news[i] == news[i + 1]:
                        del parts[2 * i + 2 : 2 * i + 4]  # 区间缩成一行：`L28–L28` 写成 `L28`
                edits.append((*m.span("body"), "".join(parts)))

        for li in range(start_line, len(lines)):
            line = lines[li]
            wordy = [m for pat in (_L_RE, _NTH_RE) for m in pat.finditer(line)]
            if not wordy and ":" not in line and "：" not in line:
                continue
            mline = masked[li] if li < len(masked) else line
            edits: list[tuple[int, int, str]] = []
            last: list[str] | None = None

            def record(own: str, n: int, s: int, e: int) -> None:
                new_n, status = mapn(own, n)
                plan.cites.append(CiteChange(rel_page, li + 1, own, n, new_n, status))
                if status in _REWRITE and new_n is not None and new_n != n:
                    edits.append((s, e, str(new_n)))

            abbr = [(m.start(), m.end()) for m in _ABBR_RAW_RE.finditer(line)]
            marks = [mk for mk in cite_marks(line) if not any(s <= mk[0] < e for s, e in abbr)]
            marks += [(m.start(), "plain", m.group(1)) for m in _PLAIN_RAW_RE.finditer(line)]
            marks += [(s, "abbr", None) for s, _e in abbr]
            for pos, kind, target in sorted(marks):
                if kind not in ("raw", "plain", "abbr") and mline[pos] != line[pos]:
                    continue  # 代码、整行注释里的不是出处（raw 路径本就常写在反引号里）
                if kind == "abbr":
                    tg = main
                    m = _ABBR_RAW_RE.match(line, pos)
                    last = tg
                elif kind == "plain":
                    if mline[pos] != line[pos]:
                        continue
                    tg = [_k(target)]
                    m = _PLAIN_RAW_RE.match(line, pos)
                    last = tg
                elif kind == "named":
                    tg = raws_of(source_owner_of(wiki, idx, target))
                    m = _NAMED_RE.match(line, pos)
                    last = tg
                elif kind == "raw":
                    tg = [_k(target)]
                    m = _RAW_CITE_RE.match(line, pos)
                    last = tg
                else:
                    if pos and line[pos - 1] not in _BARE_PREV_OK:
                        continue
                    tg = last if last is not None else main
                    m = _BARE_RE.match(line, pos) or re.compile(r"[:：](\d+)").match(line, pos)
                if m is None:
                    continue
                hit = [r for r in tg if r in changed]
                if not hit:
                    continue
                n = int(m.group(m.lastindex))
                s, e = m.span(m.lastindex)
                own = hit[0] if len(tg) == 1 else None
                if own is None:
                    vals = {mapn(r, n) for r in hit}
                    if len(hit) == len(tg) and len(vals) == 1:
                        own = hit[0]
                    else:
                        # 多份 raw：用出处前最近一段引语，在各份旧 raw 的第 n 行里找
                        qs = _QUOTE_RE.findall(line[max(0, pos - 120) : pos])
                        key = _squash(qs[-1])[:8] if qs else ""
                        cand = [r for r in tg if key and 0 < n <= len(lines_of(r)) and key in _squash(lines_of(r)[n - 1])]
                        if len(cand) == 1 and cand[0] in changed:
                            own = cand[0]
                        elif len(cand) == 1:
                            continue  # 指的是没改的那份
                        else:
                            plan.cites.append(CiteChange(rel_page, li + 1, "|".join(tg), n, None, "ambiguous"))
                            continue
                record(own, n, s, e)
                if (r := _RANGE_END_RE.match(line, e)) is not None:
                    record(own, int(r.group(1)), *r.span(1))
            for m in wordy:
                skip = _CCS_BEFORE_RE if m.re is _L_RE else _OWN_PAGE_BEFORE_RE
                # 代码、整行注释里的不是出处
                if mline[m.start()] == line[m.start()] and not skip.search(line[: m.start()]):
                    word_cite(m, line, li + 1, edits)
            for s, e, t in sorted(edits, reverse=True):
                line = line[:s] + t + line[e:]
                dirty = True
            lines[li] = line
        if dirty:
            plan.page_texts[rel_page] = ("﻿" if bom else "") + "".join(a + b for a, b in zip(lines, eols))

    for sp in sorted((wiki / "sources").glob("*.md")):
        if not is_wiki_file(wiki, sp):
            continue
        try:
            meta, _ = load_page_text(sp.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError):
            continue  # 读不了的页由 check 报
        d = parse_digest_value((meta or {}).get("raw_digest"))
        if not d or _k(d[0]) not in changed:
            continue
        try:
            before = compute_raw_digest(root / d[0])
        except OSError:
            continue  # 页里写的路径读不到（写法与盘上不一致）：不重写，留给 audit
        action = "restamp" if d[1] == before else "drifted_before"
        plan.digests.append(DigestChange(sp.relative_to(root).as_posix(), d[0], action))
    return plan


# ---------- 写入与核对 ----------


def _metrics(root: Path) -> dict:
    """写前写后对比的四项（都零 LLM、只读）。"""
    from .audit import _scan_drifted_sources
    from .check import run_check
    from .health import run_health
    from .quotes import run_quotes

    wiki = root / "wiki"
    q = run_quotes(root)
    return {
        "check": len(run_check(wiki).violations),
        "health": len(run_health(wiki).findings),
        "quotes_passed": q.counts.get("passed", 0),
        "quotes_strict": sum(f.strict for f in q.findings),
        # 不符的引语（页、行、原文）：写后新出现的逐条列给人看
        "quotes_bad": sorted({(f.page, f.line, f.quote) for f in q.findings if f.kind in ("altered", "unsupported")}),
        "drifted": sorted(_scan_drifted_sources(wiki, root)),
    }


def _quotes_worse(before: dict, after: dict) -> list[str]:
    bad = []
    if after["quotes_passed"] < before["quotes_passed"]:
        bad.append(f"quotes 逐字通过 {before['quotes_passed']} → {after['quotes_passed']}")
    if after["quotes_strict"] > before["quotes_strict"]:
        bad.append(f"quotes strict {before['quotes_strict']} → {after['quotes_strict']}")
    return bad


def _new_bad_quotes(before: dict, after: dict) -> list[tuple[str, int, str]]:
    """写后新出现的不符引语。行号是写后的（出处行号可能刚改过），只按页 + 原文比对。"""
    old = {(p, q) for p, _ln, q in before["quotes_bad"]}
    return [t for t in after["quotes_bad"] if (t[0], t[2]) not in old]


def _worse(before: dict, after: dict) -> list[str]:
    """结构性变差（换 raw、改行号本不该造成）：一律还原。"""
    bad = []
    if after["check"] > before["check"]:
        bad.append(f"check 违规 {before['check']} → {after['check']}")
    if after["health"] > before["health"]:
        bad.append(f"health 建议 {before['health']} → {after['health']}")
    new_drift = sorted(set(after["drifted"]) - set(before["drifted"]))
    if new_drift:
        bad.append(f"audit 新增漂移源 {len(new_drift)}（{'、'.join(new_drift[:3])}…）")
    return bad


def _tsv(plan: RawfixPlan) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter="\t", lineterminator="\n")
    w.writerow(["page", "line", "raw", "old", "new", "status"])
    for c in plan.cites:
        w.writerow([c.page, c.line, c.raw, c.old, "" if c.new is None else c.new, c.status])
    return buf.getvalue()


def apply_rawfix(root: Path, plan: RawfixPlan, backup: Path, *, accept_quotes: bool = False) -> dict:
    """按计划写盘：前像 → 换 raw → 改行号 → 重写摘要 → 核对；变差则整批还原并抛错。返回写前写后指标。

    `check` / `health` / 漂移源变差一律还原——换 raw、改行号本不该造成。`quotes` 变差可能是 raw 正文本身改了
    （重新整理删字、改字），由人判断：默认还原并列出新增的不符引语，`accept_quotes` 时保留写入。"""
    restamp = [d for d in plan.digests if d.action == "restamp"]
    touched = sorted({*plan.raw_bytes, *plan.page_texts, *(d.page for d in restamp)})
    before = _metrics(root)
    originals = {rel: (root / rel).read_bytes() for rel in touched}
    files = backup / "files"
    for rel, data in originals.items():
        (files / rel).parent.mkdir(parents=True, exist_ok=True)
        (files / rel).write_bytes(data)
    (backup / "plan.tsv").write_text(_tsv(plan), encoding="utf-8")
    (backup / "manifest.json").write_text(
        json.dumps({"root": str(root), "files": touched, "before": before}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    def restore() -> None:
        for rel, data in originals.items():
            atomic_write_bytes(root / rel, data)

    try:
        for rel, data in plan.raw_bytes.items():
            atomic_write_bytes(root / rel, data)
        for rel, text in plan.page_texts.items():
            atomic_write_bytes(root / rel, text.encode("utf-8"))
        for d in restamp:
            if not stamp_raw_digest(root / d.page, format_digest_value(d.raw, compute_raw_digest(root / d.raw))):
                raise GuanlanError(f"{d.page} 的 raw_digest 重写失败")
        after = _metrics(root)
    except BaseException:
        restore()
        raise
    bad = _worse(before, after)
    qbad = _quotes_worse(before, after)
    new_q = _new_bad_quotes(before, after)
    if bad or (qbad and not accept_quotes):
        restore()
        lines = ["repair raw 写后核对变差，已按前像全部还原：" + "；".join(bad + qbad) + f"（前像与计划：{backup}）"]
        if new_q:
            lines.append(f"  新增不符引语 {len(new_q)} 条（原文改了时属正常；确认后加 --accept-quotes 重跑）：")
            lines += [f"    {p}:{ln} 「{q[:60]}」" for p, ln, q in new_q[:30]]
        raise GuanlanError("\n".join(lines), exit_code=EXIT_CHECK_FAILED)
    return {"before": before, "after": after, "new_bad_quotes": new_q}


# ---------- 输出 ----------


def format_plan(plan: RawfixPlan, *, applied: bool, json_output: bool, backup: Path | None = None,
                metrics: dict | None = None) -> str:
    counts: dict[str, int] = {}
    for c in plan.cites:
        counts[c.status] = counts.get(c.status, 0) + 1
    edits = sum(1 for c in plan.cites if c.status in _REWRITE and c.new is not None and c.new != c.old)
    restamp = sum(1 for d in plan.digests if d.action == "restamp")
    if json_output:
        return json.dumps(
            {
                "ok": True,
                "applied": applied,
                "raws": plan.raws,
                "not_in_raw": plan.not_in_raw,
                "pages": sorted(plan.page_texts),
                "cites": [asdict(c) for c in plan.cites],
                "cite_counts": counts,
                "digests": [asdict(d) for d in plan.digests],
                "backup": str(backup) if backup else None,
                "metrics": metrics,
            },
            ensure_ascii=False,
            indent=2,
        )
    if not plan.raws:
        out = ["✓ repair raw：--from 里没有与 raw/ 不同的 .md。"]
        if plan.not_in_raw:
            out.append(f"  另有 {len(plan.not_in_raw)} 份 raw/ 里没有，不处理（repair raw 不新增资料）。")
        return "\n".join(out)
    head = "· repair raw" + ("" if applied else "（预览，未写盘；确认后加 --yes）")
    out = [
        f"{head}：换 {len(plan.raws)} 份 raw，{'改' if applied else '将改'} {len(plan.page_texts)} 页 {edits} 处出处行号，"
        f"重写 {restamp} 张 source 页的 raw_digest",
        "  出处：" + " · ".join(f"{k} {v}" for k, v in sorted(counts.items())),
    ]
    drifted = [d for d in plan.digests if d.action == "drifted_before"]
    if drifted:
        out.append(f"  改前已漂移、raw_digest 不动：{len(drifted)} 页（仍需 audit）")
    if plan.not_in_raw:
        out.append(f"  raw/ 里没有、不处理：{len(plan.not_in_raw)} 份（{'、'.join(plan.not_in_raw[:3])}…）")
    manual = [c for c in plan.cites if c.status not in _REWRITE]
    if manual:
        out.append(f"  需人工看（不改）{len(manual)} 处：")
        for c in manual[:30]:
            out.append(f"    {c.page}:{c.line}  :{c.old} [{c.status}] {c.raw}")
        if len(manual) > 30:
            out.append(f"    ……另有 {len(manual) - 30} 处，用 --json 查看")
    if backup:
        out.append(f"  前像与计划（plan.tsv）：{backup}")
    if metrics:
        b, a = metrics["before"], metrics["after"]
        out.append(
            f"  核对：check {b['check']}→{a['check']} · health {b['health']}→{a['health']} · "
            f"quotes 通过 {b['quotes_passed']}→{a['quotes_passed']}、strict {b['quotes_strict']}→{a['quotes_strict']} · "
            f"漂移源 {len(b['drifted'])}→{len(a['drifted'])}"
        )
        new_q = metrics.get("new_bad_quotes") or []
        if new_q:
            out.append(f"  按 --accept-quotes 保留写入；新增不符引语 {len(new_q)} 条：")
            out += [f"    {p}:{ln} 「{q[:60]}」" for p, ln, q in new_q[:30]]
    return "\n".join(out)


def rawfix_entrypoint(
    root_dir: str | Path, *, src: str, yes: bool, json_output: bool, accept_quotes: bool = False
) -> int:
    """`guanlan repair raw` 的单一落地。"""
    from .preimage import jobs_home

    try:
        root = require_kb_root(root_dir, writable=yes)
        src_dir = Path(src).expanduser().resolve()
        if not src_dir.is_dir():
            raise GuanlanError(f"--from 不是目录：{src}", exit_code=EXIT_USAGE)
        if src_dir == (root / "raw").resolve() or (root / "raw").resolve() in src_dir.parents:
            raise GuanlanError("--from 不能是库里的 raw/ 本身或其子目录", exit_code=EXIT_USAGE)
        plan = plan_rawfix(root, src_dir)
        backup = metrics = None
        if yes and plan.raws:
            backup = jobs_home(root) / f"repair-raw-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
            backup.mkdir(parents=True, exist_ok=False)
            metrics = apply_rawfix(root, plan, backup, accept_quotes=accept_quotes)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    print(format_plan(plan, applied=yes, json_output=json_output, backup=backup, metrics=metrics))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m guanlan.rawfix",
        description="换入重新整理过的 raw，并改写 wiki 引文行号、重写 raw_digest（零 LLM，默认预览）。",
    )
    parser.add_argument("-C", "--dir", default=".", help="知识库根目录（默认当前目录）")
    parser.add_argument("--from", dest="src", required=True, help="与 raw/ 同结构的目录（新 raw 树）")
    parser.add_argument("--yes", action="store_true", help="确认写盘（不带则只预览）")
    parser.add_argument("--accept-quotes", action="store_true", help="写后引语不符增多时仍保留写入（原文改了时）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 契约")
    args = parser.parse_args(argv)
    return rawfix_entrypoint(
        args.dir, src=args.src, yes=args.yes, json_output=args.json, accept_quotes=args.accept_quotes
    )


if __name__ == "__main__":
    raise SystemExit(main())
