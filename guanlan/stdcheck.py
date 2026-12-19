"""`guanlan stdcheck`：标准 raw 的结构体检（P4.30.3 三期 D；零 LLM，只读，只报告）。

整理规则（P4.30.1 / P4.30.2）只修有确定证据的转换缺陷；下面三类要对照原件才能判断，这里**只找出来、不改**，
也不接写门禁、不进 `health`（health 看 wiki 层）：

| 类别 | 判据 |
|---|---|
| 章条编号 | `chapter.start` 正文首章不是 0 / 1；`chapter.gap` 章号不连续；`clause.prefix` 条号前缀与所在章 / 附录不符；
|          | `clause.lost_number` 无号标题之后第一个编号是 X.1 / X.Y.1，而 X / X.Y 没出现过（该标题疑丢了编号） |
| 「式中」符号 | `where.symbol`：「式中」块里的说明行以破折号开头（或「′」「3」接破折号），符号疑在转换中丢失 |
| 图片公式 | `formula.image`：图片行的前一行以「按式…：」「计算…：」结尾，或后一行是式号 / 「式中」 |

只扫带 `standard:` 字段的 raw。拆分件按 `split.parent` 拼回整份（按 `split.index` 排序）再查——章号是否连续要看整份，
结果仍报到各分卷文件的行号。一键入库在整理之后对整份正文跑同一套检查，计数与明细写进任务清单（不写进 raw）。

已知误报（设计见 `docs/P4.30.3-标准库维护.md` §4）：附录里的样例文书、表单标题；正文举例的标准结构（如 GB/T 1.1）；
原件本身如此（附录另起「1」已按附录内编号放过）；原件符号位就是数字；流程图、示意图恰好在计算句之后。
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import GuanlanError
from .normalize import _split_meta
from .paths import require_kb_root

KINDS = {
    "chapter.start": "首章编号不是 1",
    "chapter.gap": "章号不连续",
    "clause.prefix": "条号前缀与所在章 / 附录不符",
    "clause.lost_number": "标题疑丢了编号",
    "where.symbol": "「式中」说明行缺符号",
    "formula.image": "公式疑为图片",
}

_HEAD_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
# 编号：章（1–2 位数字）或附录字母，后接若干 `.N`；编号后须是空白、行尾或汉字（「3术语和定义」漏了空格，号仍在）
_NUM_RE = re.compile(r"^([A-Z]|\d{1,2})((?:\.\d{1,3})*)(?=\s|$|[\u4e00-\u9fff])")
_CHAPTER_RE = re.compile(r"^\d{1,2}(?!\d)\s*[^\s\d.]")  # 章标题须带文字：只有数字的标题行（表格残片、页码）不算章
_APPENDIX_RE = re.compile(r"^附\s*录\s*([A-Z])(?![A-Za-z])")
_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_IMAGE_RE = re.compile(r"^\s*!\[[^\]]*\]\([^)]*\)\s*$")
_WHERE_RE = re.compile(r"^\s*式中\s*[:：]?")
# 说明行：符号丢了只剩破折号；「′——」「3——」是符号被识别成撇号 / 数字的残留
_WHERE_DASH_RE = re.compile(r"^\s*(?:[′'3]\s*)?[—–-]{1,3}")
_EQ_NO_RE = re.compile(r"^\s*[（(]\s*[A-Z]?\.?\d+(?:\.\d+)*\s*[)）]\s*$")
_CALC_RE = re.compile(r"(按式|下式|如下式|计算公式|公式如下|计算)[^。；;]*[:：]\s*$")
_WHERE_SPAN = 2  # 「式中」块：连续两个空行即结束；遇标题也结束
_LOOK = 4  # 图片前后各看几行找最近的非空行
MAX_TASK_ITEMS = 200  # 一键入库任务清单里最多记几条明细（计数不封顶）


@dataclass
class Finding:
    kind: str
    file: str  # 相对库根；整份正文检查（一键入库）时为空
    line: int  # 1 起
    text: str
    detail: str = ""


@dataclass
class StdcheckReport:
    docs_scanned: int = 0
    files_scanned: int = 0
    findings: list[Finding] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        c = Counter(f.kind for f in self.findings)
        return {k: c[k] for k in KINDS if c[k]}


Line = tuple[str, int, str]  # (文件, 行号, 文本)


def check_lines(lines: list[Line]) -> list[Finding]:
    """对一份标准（已按分卷顺序拼好）的全部行做三类检查。"""
    out: list[Finding] = []
    chapters: list[tuple[int, int, Line]] = []  # (章号, 标题级别, 行)
    cur: str | None = None  # 当前所在的章号或附录字母
    in_appendix = False
    seen: set[str] = set()
    pending: Line | None = None  # 最近一个无号标题，等其后的第一个编号来判断它是否丢了号
    in_fence = False
    for k, ln in enumerate(lines):
        _, _, text = ln
        if _FENCE_RE.match(text):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEAD_RE.match(text)
        if m:
            level, title = len(m.group(1)), m.group(2)
            a = _APPENDIX_RE.match(title)
            if a:
                cur, in_appendix, pending = a.group(1), True, None
            else:
                nm = _NUM_RE.match(title)
                if not nm:
                    pending = ln
                else:
                    top, rest = nm.group(1), nm.group(2)
                    num = top + rest
                    if not rest and top.isdigit():
                        # 附录里另起的「1」「2」是附录内编号，不算正文的章
                        if _CHAPTER_RE.match(title) and not in_appendix:
                            chapters.append((int(top), level, ln))
                            cur = top
                    elif rest:
                        if top.isalpha():
                            # 附录标题没识别成标题时，字母编号的条就是进了下一个附录：正文里第一次出现，或比当前附录后一个字母
                            if cur is None or cur.isdigit() or (len(cur) == 1 and ord(top) == ord(cur) + 1):
                                cur, in_appendix = top, True
                            elif top != cur:
                                # 只报跳过附录后的第一条，随即进入新附录：多半是中间附录的标题没识别成标题，不必逐条重复
                                out.append(Finding("clause.prefix", *ln, f"所在附录 {cur}，其间的附录标题可能缺失"))
                                cur = top
                        elif cur is not None and cur.isdigit() and top != cur:
                            out.append(Finding("clause.prefix", *ln, f"所在章 {cur}"))
                    parts = num.split(".")
                    parent = ".".join(parts[:-1])
                    # 两级（X.1）只查数字章：附录标题没识别成标题时，A.1 前的无号标题多半不是丢了号的「A」；
                    # 「引言」不带号而其下编 0.1、0.2（采标 ISO 的写法），也不报
                    if pending and parts[-1] == "1" and parent not in seen and (len(parts) >= 3 or parent.isdigit() and parent != "0"):
                        out.append(Finding("clause.lost_number", *pending, f"其后第一个编号 {num}，{parent} 未出现"))
                    seen.add(num)
                    pending = None
        if _WHERE_RE.match(text):
            blank, j = 0, k + 1
            while j < len(lines) and blank < _WHERE_SPAN:
                t = lines[j][2]
                if not t.strip():
                    blank += 1
                elif _HEAD_RE.match(t) or _FENCE_RE.match(t):
                    break
                else:
                    blank = 0
                    if _WHERE_DASH_RE.match(t):
                        out.append(Finding("where.symbol", *lines[j]))
                j += 1
        if _IMAGE_RE.match(text):
            prev = next((x for x in reversed(lines[max(0, k - _LOOK) : k]) if x[2].strip()), None)
            nxt = next((x for x in lines[k + 1 : k + 1 + _LOOK] if x[2].strip()), None)
            if (prev and _CALC_RE.search(prev[2])) or (nxt and (_EQ_NO_RE.match(nxt[2]) or _WHERE_RE.match(nxt[2]))):
                out.append(Finding("formula.image", *ln))
    if chapters:
        # 章只认最常见的那一级标题：正文里举例的结构、表格里的「8 服务」常落在更深的级别
        level = Counter(c[1] for c in chapters).most_common(1)[0][0]
        chs = [c for c in chapters if c[1] == level]
        if chs[0][0] not in (0, 1):
            out.append(Finding("chapter.start", *chs[0][2], f"首章为 {chs[0][0]}"))
        for a, b in zip(chs, chs[1:]):
            if b[0] != a[0] + 1:
                out.append(Finding("chapter.gap", *b[2], f"前一章为 {a[0]}"))
    return out


def check_body(body: str) -> list[Finding]:
    """正文（不含 frontmatter）的检查，行号相对正文。"""
    return check_lines([("", i, t) for i, t in enumerate(body.split("\n"), 1)])


def check_text(text: str, file: str = "") -> list[Finding]:
    """整份文件（可带 frontmatter）的检查，行号按整个文件计。一键入库对整理稿 `parsed/<样本>.md` 用。"""
    _, body = _split_meta(text)
    off = _body_offset(text, body)
    return check_lines([(file, i + off, t) for i, t in enumerate(body.split("\n"), 1)])


def _body_offset(text: str, body: str) -> int:
    """正文前有几行（frontmatter 连同分隔线）：正文行号 + 它 = 文件行号。"""
    return text[: len(text) - len(body)].count("\n") if body and text.endswith(body) else 0


def scan(root: Path) -> StdcheckReport:
    """扫 `raw/` 下全部标准 raw（frontmatter 带 `standard:`），按整份标准分组检查。"""
    docs: dict[tuple[str, str], list[tuple[int, str, list[Line]]]] = {}
    rep = StdcheckReport()
    raw = root / "raw"
    for p in sorted(raw.rglob("*.md")) if raw.is_dir() else []:
        try:
            text = p.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        meta, body = _split_meta(text)
        if not isinstance(meta.get("standard"), dict):
            continue
        rel = p.relative_to(root).as_posix()
        off = _body_offset(text, body)
        lines = [(rel, i + off, t) for i, t in enumerate(body.split("\n"), 1)]
        split = meta.get("split") if isinstance(meta.get("split"), dict) else {}
        parent = split.get("parent")
        key = (p.parent.as_posix(), str(parent)) if parent else (rel, "")
        index = split.get("index") if isinstance(split.get("index"), int) else 0
        docs.setdefault(key, []).append((index, rel, lines))
        rep.files_scanned += 1
    for parts in docs.values():
        lines = [ln for _, _, ls in sorted(parts, key=lambda x: (x[0], x[1])) for ln in ls]
        rep.findings += check_lines(lines)
    rep.docs_scanned = len(docs)
    return rep


def task_summary(findings: list[Finding], file: str) -> dict:
    """一键入库任务清单里的记录：计数 + 前 MAX_TASK_ITEMS 条明细（行号按整理稿 `file` 整个文件计）。"""
    c = Counter(f.kind for f in findings)
    return {
        "file": file,
        "counts": {k: c[k] for k in KINDS if c[k]},
        "items": [{"kind": f.kind, "line": f.line, "text": f.text[:200], "detail": f.detail} for f in findings[:MAX_TASK_ITEMS]],
    }


def merge_counts(summaries: list[dict]) -> dict[str, int]:
    """批量任务：各份 `stdcheck.counts` 的合计。"""
    c: Counter[str] = Counter()
    for sm in summaries:
        c.update((sm or {}).get("counts") or {})
    return {k: c[k] for k in KINDS if c[k]}


def describe_counts(counts: dict[str, int]) -> str:
    return "、".join(f"{KINDS[k]} {n}" for k, n in counts.items())


def format_report(rep: StdcheckReport, *, json_output: bool) -> str:
    if json_output:
        return json.dumps(
            {
                "docs_scanned": rep.docs_scanned,
                "files_scanned": rep.files_scanned,
                "counts": rep.counts,
                "findings": [asdict(f) for f in rep.findings],
            },
            ensure_ascii=False,
            indent=2,
        )
    head = f"· stdcheck：扫描 {rep.docs_scanned} 份标准（{rep.files_scanned} 个 raw 文件）"
    if not rep.findings:
        return head + "，未发现可疑结构。"
    lines = [head + f"，可疑 {len(rep.findings)} 处：{describe_counts(rep.counts)}"]
    lines.append("  只报告、不改：须对照原件判断。已知误报：附录样例文书、正文举例的标准结构、原件本身如此。")
    by_file: dict[str, list[Finding]] = {}
    for f in rep.findings:
        by_file.setdefault(f.file, []).append(f)
    for file in sorted(by_file):
        lines.append(f"  {file}")
        for f in sorted(by_file[file], key=lambda x: x.line):
            detail = f"（{f.detail}）" if f.detail else ""
            lines.append(f"    :{f.line}  [{KINDS[f.kind]}] {f.text.strip()[:80]}{detail}")
    return "\n".join(lines)


def stdcheck_entrypoint(root_dir: str | Path, *, json_output: bool) -> int:
    try:
        root = require_kb_root(root_dir, writable=False)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    print(format_report(scan(root), json_output=json_output))
    return 0
