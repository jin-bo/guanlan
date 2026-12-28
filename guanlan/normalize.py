"""一键入库的规范化整理（P4.30 §3，决策P4.30-3/11/13）。**全部确定性、零 LLM、不写盘。**

输入转换器产出的 `<sample>.origin.md` 文本，返回 `(整理后文本, 操作日志)`：

1. **分页**（§3.2）：按 `<!-- page N of M -->` / `<!-- page N -->` 锚点切页；没有锚点 → 跳过 2–3，只写 frontmatter。
2. **去噪**（§3.3）：页边行号（草案逐页行号块 + 并进段落的行号）、页码、页眉页脚（全书 ≥30%、奇偶分计、
   同行页码剥离、章节页眉连续 ≥3 次）、
   明确模式的水印。只动页首尾窗口里的命中行；标题/列表/表格/代码/引用/图片一概不当页码与水印删。
   证据不足一律保留，疑似项只记日志。
3. **跨页接句**（§3.4）：去噪之后再接，把被锚点切开的句子挪到长的一侧；锚点本身保留。
4. **frontmatter**（§3.1）：title / origin / parsed_by / source_sha256 / pages / chars / normalized。

国家 / 行业标准文件（P4.30.1，`stdnorm.detect_standard` 认出时）另做：标题取「标准号 标准名称」并写 `standard:`、
按目录定层级之前的行级预处理（附录合并、术语条目、无标题条）、目录里附录与固定要素定为第 1 级、
跨页接句多认几种标准的结构标记。认不出就完全照通用规则。

阈值与窗口都是本模块的内置常量（决策P4.30-11：不暴露给用户）。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

import yaml

from .pages import split_frontmatter
from .rawio import dump_frontmatter
from .stdnorm import STD_STRUCT_START_RE, detect_standard, drop_empty_pages, strip_toc_leaders
from .stdnorm import preprocess as std_preprocess
from .tocnorm import TocReviewer, normalize_by_toc

__all__ = [
    "EDGE_WINDOW",
    "HEADER_MAX_CHARS",
    "HEADER_MIN_PAGES",
    "HEADER_MIN_RATIO",
    "CHAPTER_HEADER_RUN",
    "PAGE_ANCHOR_RE",
    "Op",
    "NormalizeResult",
    "count_chars",
    "normalize",
]

# ── 内置常量（§3.3；集中定义、带测试） ─────────────────────────────────────────
EDGE_WINDOW = 3  # 页首/页尾各看几个非空行
HEADER_MAX_CHARS = 60  # 页眉页脚/水印候选的最大非空白字数
HEADER_MIN_PAGES = 3  # 至少出现在几页
HEADER_MIN_RATIO = 0.30  # 至少占（同奇偶）有内容页面的比例
CHAPTER_HEADER_RUN = 3  # 章节页眉：同奇偶序列连续出现次数
PAGE_NUMBER_SLACK = 20  # 页码值上限 = 最大页号 + 余量（挡掉孤行的年份等大数字）
LINE_NO_RUN_MIN = 5  # 页边行号块：至少连续几行纯数字
LINE_NO_STEP_RATIO = 0.6  # 行号块里相邻两行「+1」的比例下限（草案行号偶有跳号：2 4 5 6 …）
INLINE_LINE_NO_RUN_MIN = 4  # 段内行号：至少几个连续递增的数字才删
INLINE_LINE_NO_GAP = (20, 200)  # 段内相邻两个行号之间的字数（约一行的长度）
_STD_PAGE_MIN_SUPPORT = 2  # 标准文件页内页码：同一偏移至少在几页上出现（P4.30.2 §2.3）
_TOC_TITLE_RE = re.compile(r"^(?:目次|目录)(?:[(（]续[)）])?$")  # 续页标题「目次（续）」也是目次页

# 分页锚点：mineru `<!-- page 24 of 539 -->`；pypdf `<!-- page 3 -->` / `<!-- page 3 (no text) -->`。
PAGE_ANCHOR_RE = re.compile(r"^\s*<!--\s*page\s+(\d+)(?:\s+of\s+(\d+))?(?:\s*\([^)]*\))?\s*-->\s*$")

# 明确的水印模式（§3.3.1 第 3 步）：全行匹配，少而明确；泛化词（仅供学习/内部资料/网址/版权）不在此列。
_WATERMARK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:由)?\s*扫描全能王\s*扫描创建$"),
    re.compile(r"^(?:由)?\s*全能扫描王\s*扫描创建$"),
    re.compile(r"^Scanned\s+(?:with|by)\s+CamScanner$", re.IGNORECASE),
)

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")


def fence_closes(open_mark: str, line: str) -> bool:
    """CommonMark 围栏闭合：同种字符、长度不短于开栏、其后只有空白。四个反引号的块里出现 ``` 不算闭合。"""
    m = _FENCE_RE.match(line)
    if not m:
        return False
    mark, rest = m.group(1), m.group(2)
    return mark[0] == open_mark[0] and len(mark) >= len(open_mark) and not rest.strip()
_IMAGE_LINE_RE = re.compile(r"^\s*!\[")
_COMMENT_RE = re.compile(r"^\s*<!--")
_HTML_TAG_RE = re.compile(r"^\s*</?[A-Za-z][^>]*>\s*$")
# 以块级 HTML 标签起头的行（转换器把整张表输出成一行 `<table>…</table>`）：分类上仍算正文（计字数），
# 但跨页接句不碰它——从表格行里切「残句」会把 `</td></tr></table>` 挪到下一页
# 页末以网址收尾：网址后不会接着写正文，接合只会把网址与下一页正文粘成一串
_URL_TAIL_RE = re.compile(r"(?:https?|ftp)://\S+$")
_HTML_BLOCK_START_RE = re.compile(r"^\s*</?(?:table|thead|tbody|tr|td|th|div|ul|ol|li|dl|figure|details)\b", re.IGNORECASE)

# 转换器常把整张表压成一行，可达数万字。agentao `read_file` 每行只回前 2,000 字（同 `catalog.READ_FILE_MAX_LINE_CHARS`），
# 出处行号也只能指到整张表；超过这个长度的才断开
TABLE_WRAP_MIN_CHARS = 2000
# 一行 `</tr>`（及其后收尾、新开的表格标签）与下一个 `<tr` 之间：只在这里加换行，单元格内容一个字不动
_TABLE_ROW_GAP_RE = re.compile(
    r"(</tr\s*>(?:\s*</?(?:table|thead|tbody|tfoot)\b[^<>]*>)*[ \t]*)(?=<tr\b)", re.IGNORECASE
)

# 多行表格里的一行（不含整张表写在一行的 `<table>…</table>`）：续表的表头、合计行每页相同，不能当页眉页脚删，
# 否则丢表行、丢 `<table>` / `</table>`。整理过的稿子（表已断开）再次导入时就是这种形态
_TABLE_FRAGMENT_RE = re.compile(
    r"^\s*(?!<table\b.*</table\s*>\s*$)</?(?:table|thead|tbody|tfoot|tr)\b", re.IGNORECASE
)

# 罗马页码只认 i/v/x 组成、≤ xxxix 的形态（前言页码的实际范围）：c/d/l/m 会把试卷的选项行「C」「D」、
# 单词「Mix」误当页码；单个大写字母（I/V/X）同样常是选项或编号，只认小写的单字母。
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_ROMAN_RE = re.compile(r"^(?:x{0,3})(?:ix|iv|v?i{0,3})$", re.IGNORECASE)
_PAGE_NUMBER_FORMS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^[-–—]?\s*(\d{1,4})\s*[-–—]?$"),  # 15 / - 15 - / —15—
    re.compile(r"^第\s*(\d{1,4})\s*页$"),  # 第 15 页
    re.compile(r"^(\d{1,4})\s*/\s*\d{1,4}$"),  # 15/539
    re.compile(r"^[Pp](?:age|\.)?\s*(\d{1,4})$"),  # Page 15 / P.15
)
# 页码与页眉同行：行首/行尾、带空白分隔的数字字段（含全角空格）。
_LEAD_NUM_RE = re.compile(r"^(\d{1,4})[\s　]+(\S.*)$")
_TAIL_NUM_RE = re.compile(r"^(.*\S)[\s　]+(\d{1,4})$")

# 句末标点（§3.4）：末字是这些之一 → 不算被切开。`:`/`：` 结尾的列表引导同样不接。
_SENTENCE_END = set("。！？；…」』”）】.!?;:：\"')]")
# 断点标点（锚点后第一段的第一个）与句读标点（上一页残句的起点）。
_BREAK_PUNCT = set("，。；：！？,;:!?")
_CLAUSE_PUNCT = _BREAK_PUNCT | set("、")

# 接句否决（#171）：页末 / 页首是独立文本时不接——误拼会改坏原文与页码归属。规则都要求文本**本身**
# 像独立文本：页末恰好只有一小段的正文残句很常见，不能仅凭「短、无标点」就不接。
# 孤立短行：前面是空行 / 锚点 / 文首，且无句读标点、不超过这么多字。
_STANDALONE_MAX_CHARS = 30
_CN_NUM = "一二三四五六七八九十百千零〇○"
# 整行是日期：2023年5月1日 / 二〇二三年五月一日 / 2023-05-01 / 2023.5.1
_DATE_LINE_RE = re.compile(
    rf"^\s*(?:[\d{_CN_NUM}]{{2,4}}\s*年\s*[\d{_CN_NUM}]{{1,2}}\s*月(?:\s*[\d{_CN_NUM}]{{1,3}}\s*日)?"
    r"|\d{4}\s*[-./]\s*\d{1,2}\s*[-./]\s*\d{1,2})\s*$"
)
# 整行是文号：某发〔2023〕1号 / 文件编号 某发〔2023〕1号（机关代字 ≤6 字；「依据国发〔2023〕1号」是句中引用）
_DOCNO_LINE_RE = re.compile(
    r"^(?:(?:文件)?编号|文号)?[:：\s]*\S{0,6}[〔\[［(（]\s*\d{4}\s*[〕\]］)）]\s*第?\s*\d+\s*号\s*$"
)
# 下一页首段以结构标记开头：第X条/章/节/编、一、、（一）、1.、附件（后跟编号 / 冒号 / 空白 / 行尾，
# 「附件所列清单」这类续句不算）
_STRUCT_START_RE = re.compile(
    rf"^(?:第[\d{_CN_NUM}]+[条章节编款]|[{_CN_NUM}]+、|[（(][\d{_CN_NUM}]+[)）]|\d+[.．、](?!\d)"
    rf"|附[件表]\s*[\d{_CN_NUM}]*\s*(?:[:：\s]|$)|附[:：])"
)
# 孤立短行像标题 / 落款：第X编/章/节起头、文档标题、机关名结尾
_HEADING_LIKE_RE = re.compile(rf"^第\s*[\d{_CN_NUM}]+\s*[编章节部]")
_ORG_TAIL_RE = re.compile(
    r"(?:局|部|委员会|办公厅|办公室|人民政府|政府|人民法院|法院|人民检察院|检察院|厅|署|银行|公司|中心|协会|学会|研究院|研究所|大学)$"
)
# 文档标题（splitdoc 的标题形状也用它）：以 条例/规定/办法/… 或「法」结尾、不以「第」开头
DOC_TITLE_RE = re.compile(
    r"^(?!第).{2,58}?(?:条例|规定|办法|细则|决定|规则|解释|通知|意见|批复|章程|准则|纲要|公告|通告|决议|(?<![方做说用手想写算语文书兵句章技看司立执守办])法)"
    r"(?:[（(][^）)]{1,30}[）)])?$"
)
# 下一页首段是「标签：」字段（标签短、不含句读）：发布日期：… / 文号：…
_FIELD_START_RE = re.compile(r"^[^\s，。、；：,;:！？!?]{1,10}[：:](?!//)")  # (?!//)：https:// 不是字段

_URL_PART_RE = re.compile(r"(!?\[[^\]]*\])\([^)]*\)")
_WS_RE = re.compile(r"\s+")
_LINE_NO_RE = re.compile(r"^\s*(\d{1,3})\s*$")
_INLINE_LINE_NO_RE = re.compile(r"(?:(?<=\s)|^)(\d{1,3}) (?=[^\s\d])")
# 转换器把页脚注包成带样式的 HTML（MinerU 客户端：`data-block-type="page_footnote"`）：整行压成引用块
# 压成引用块的页脚注（以脚注号开头）：跨页接句往回找正文末行时跳过它们
_FOOTNOTE_QUOTE_RE = re.compile(r"^\s*>\s*(?:[①-⑳]|\d{1,3}(?!\d))")
_PAGE_FOOTNOTE_RE = re.compile(
    r'^\s*<small>\s*<span\b[^>]*\bdata-block-type="page_footnote"[^>]*>(.*?)</span>\s*</small>\s*$'
)


# 页眉/页脚里的日期：「2021 年 11 月 30 日」「2023年5月」「2026-12-31」「2026.12.31」。年份限 19xx/20xx，挡掉编号里的四位数
_DATE_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月"
    r"|(?<!\d)(?:19|20)\d{2}[-./]\d{1,2}[-./]\d{1,2}(?!\d)"
)


@dataclass(frozen=True)
class Op:
    """一条整理操作（进作业输出 / 任务日志，供事后核对）。"""

    kind: str  # page_number | line_number | footnote | header | watermark | watermark_suspect | heading_kept | header_date_kept | join | control | table_wrap
    page: int | None
    text: str
    rule: str = ""

    def describe(self) -> str:
        where = f"第 {self.page} 页" if self.page is not None else "—"
        label = {
            "page_number": "删页码",
            "line_number": "删行号",
            "footnote": "脚注压成引用块",
            "header": "删页眉/页脚",
            "watermark": "删水印",
            "watermark_suspect": "疑似水印（保留）",
            "heading_kept": "保留首个同名标题",
            "header_date_kept": "保留首个带日期的页眉/页脚",
            "join": "跨页接句",
            "control": "清除控制字符",
            "table_wrap": "超长表格行按行断开",
            "toc": "按目录定标题层级",
            "toc_skipped": "未按目录改层级",
            "toc_review": "目录审校",
            "standard": "识别为标准文件",
            "standard_title_fallback": "标准名称未取到，标题沿用通用规则",
            "std_appendix": "合并附录标题",
            "std_term": "术语编号与术语合成一行",
            "std_clause": "无标题条降为正文",
            "std_cover": "删封面行（信息已写进 frontmatter）",
            "std_header": "删本标准号页眉",
            "std_cell_watermark": "删跨页重复的单格表水印",
            "std_imprint": "删版权页",
            "std_imprint_kept": "疑似版权页（保留）",
            "std_toc_leader": "去目次点线与页码",
            "std_empty_page": "去空页锚点",
            "std_respace": "固定要素标题去空格",
            "std_ocr_fix": "改正 OCR 编号",
            "ocr_chatter": "删 OCR 模型自言自语",
            "ocr_numseq": "删编造的数列行",
        }.get(self.kind, self.kind)
        rule = f"［{self.rule}］" if self.rule else ""
        return f"{label} {where}{rule}：{self.text}"


@dataclass
class NormalizeResult:
    text: str  # 含 frontmatter 的完整文本（写 parsed/<sample>.md）
    body: str  # 去 frontmatter 的正文
    meta: dict  # frontmatter 映射
    ops: list[Op] = field(default_factory=list)
    title: str = ""
    pages: int | None = None
    chars: int = 0
    toc: list[dict] = field(default_factory=list)  # 采用的目录条目（#175），供落盘核对

    @property
    def summary(self) -> dict:
        return dict(self.meta.get("normalized") or {})


def count_chars(body: str) -> int:
    """字数口径（§4.1）：非空白字符数，不计分页锚点、markdown 图片/链接的 URL 部分。"""
    total = 0
    for line in body.split("\n"):
        if PAGE_ANCHOR_RE.match(line):
            continue
        line = _URL_PART_RE.sub(r"\1", line)
        total += len(_WS_RE.sub("", line))
    return total


def _nonws_len(s: str) -> int:
    return len(_WS_RE.sub("", s))


def _key(s: str) -> str:
    """页眉比对键：只去首尾空白、合并连续空白；保留数字与标点（§3.3）。"""
    return _WS_RE.sub(" ", s.strip())


def _page_number_value(s: str) -> int | None:
    t = s.strip()
    for pat in _PAGE_NUMBER_FORMS:
        m = pat.match(t)
        if m:
            return int(m.group(1))
    if t and _ROMAN_RE.match(t) and (len(t) > 1 or t.islower()):
        return _roman_value(t)  # 前置页的罗马页码：同样按跨页偏移一致性取证
    return None


def _roman_value(t: str) -> int:
    vals = {"i": 1, "v": 5, "x": 10}
    total = 0
    digits = [vals[c] for c in t.lower()]
    for k, d in enumerate(digits):
        total += -d if k + 1 < len(digits) and d < digits[k + 1] else d
    return total


# ── 行分类 ───────────────────────────────────────────────────────────────────


def _classify(lines: list[str]) -> list[str]:
    """逐行标注结构：blank / anchor / fence（围栏内或围栏线）/ heading / list / table / quote / image / html / text。"""
    kinds: list[str] = []
    in_fence = False
    fence_mark = ""
    for line in lines:
        m = _FENCE_RE.match(line)
        if in_fence:
            kinds.append("fence")
            if fence_closes(fence_mark, line):
                in_fence = False
            continue
        if m:
            in_fence, fence_mark = True, m.group(1)
            kinds.append("fence")
            continue
        s = line.strip()
        if not s:
            kinds.append("blank")
        elif PAGE_ANCHOR_RE.match(line):
            kinds.append("anchor")
        elif _HEADING_RE.match(line):
            kinds.append("heading")
        elif s.startswith("|"):
            kinds.append("table")
        elif s.startswith(">"):
            kinds.append("quote")
        elif _LIST_RE.match(line):
            kinds.append("list")
        elif _IMAGE_LINE_RE.match(line):
            kinds.append("image")
        elif _COMMENT_RE.match(line) or _HTML_TAG_RE.match(line):
            kinds.append("html")
        else:
            kinds.append("text")
    return kinds


@dataclass
class _Page:
    number: int
    lines: list[int]  # 本页非空、非锚点行的下标（文档序）


def _paginate(lines: list[str], kinds: list[str]) -> tuple[list[_Page], int | None]:
    pages: list[_Page] = []
    total: int | None = None
    max_no = 0
    cur: _Page | None = None
    for i, k in enumerate(kinds):
        if k == "anchor":
            m = PAGE_ANCHOR_RE.match(lines[i])
            assert m
            no = int(m.group(1))
            max_no = max(max_no, no)
            if m.group(2):
                total = int(m.group(2))
            cur = _Page(no, [])
            pages.append(cur)
        elif k != "blank" and cur is not None:
            cur.lines.append(i)
    if pages and total is None:
        total = max_no
    return pages, total


# ── 去噪（§3.3） ─────────────────────────────────────────────────────────────


def _strip_same_line_page_no(text: str, page_no: int) -> str | None:
    """同行页码（§3.3 补充二）：行首/行尾带分隔、且等于锚点页号的数字字段剥掉后的剩余；不匹配 → None。"""
    s = text.strip()
    m = _LEAD_NUM_RE.match(s)
    if m and int(m.group(1)) == page_no:
        return m.group(2)
    m = _TAIL_NUM_RE.match(s)
    if m and int(m.group(2)) == page_no:
        return m.group(1)
    return None


def _edge_hits(page: _Page, skip: set[int] | frozenset[int] = frozenset()) -> list[tuple[int, str]]:
    """页首尾窗口内的 (行下标, 位置 top|bottom)；短页首尾重叠时同一行记一次（优先 top）。

    `skip`：已判为页边行号的行不占窗口——草案每页开头一列行号，真正的页眉在它后面。
    """
    rest = [i for i in page.lines if i not in skip]
    top = rest[:EDGE_WINDOW]
    bottom = rest[-EDGE_WINDOW:]
    out = [(i, "top") for i in top]
    out += [(i, "bottom") for i in bottom if i not in top]
    return out


def _line_number_blocks(page: _Page, lines: list[str], kinds: list[str]) -> list[list[tuple[int, int]]]:
    """页边行号块（草案、法律文书每页左侧印的行号，转换器抽成一串纯数字行）：贴着页首或页尾、
    连续 ≥ LINE_NO_RUN_MIN 行纯数字、相邻两行多数是「+1」。返回各块的 [(行下标, 数值)]。"""
    runs: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    for i in page.lines:
        m = _LINE_NO_RE.match(lines[i]) if kinds[i] == "text" else None
        if m:
            cur.append((i, int(m.group(1))))
            continue
        if cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    pos = {i: n for n, i in enumerate(page.lines)}
    out = []
    for run in runs:
        if len(run) < LINE_NO_RUN_MIN:
            continue
        vals = [v for _, v in run]
        steps = sum(1 for a, b in zip(vals, vals[1:]) if b == a + 1)
        if steps < LINE_NO_STEP_RATIO * (len(vals) - 1):
            continue
        if pos[run[0][0]] < EDGE_WINDOW or pos[run[-1][0]] >= len(page.lines) - EDGE_WINDOW:
            out.append(run)
    return out


def _strip_inline_line_numbers(line: str) -> tuple[str, list[int]]:
    """段内行号（转换器把页边行号并进了段落：「2 This draft … 3 language models …」）：
    找相隔约一行字数、连续递增 ≥ INLINE_LINE_NO_RUN_MIN 个的数字链，删掉链上的数字。返回 (新行, 删掉的数值)。"""
    lo, hi = INLINE_LINE_NO_GAP
    chains: list[list[re.Match[str]]] = []
    for m in _INLINE_LINE_NO_RE.finditer(line):
        v = int(m.group(1))
        for ch in chains:
            last = ch[-1]
            if int(last.group(1)) == v - 1 and lo <= m.start() - last.end() <= hi:
                ch.append(m)
                break
        else:
            chains.append([m])
    hits = sorted((m for ch in chains if len(ch) >= INLINE_LINE_NO_RUN_MIN for m in ch), key=lambda m: m.start())
    if not hits:
        return line, []
    out, last = [], 0
    for m in hits:
        out.append(line[last : m.start()])
        last = m.end()  # 连同数字后的一个空格
    out.append(line[last:])
    return "".join(out), [int(m.group(1)) for m in hits]


def _arabic_page_value(t: str) -> int | None:
    """只认阿拉伯页码形态（_PAGE_NUMBER_FORMS），罗马页码 → None。"""
    t = t.strip()
    for pat in _PAGE_NUMBER_FORMS:
        m = pat.match(t)
        if m:
            return int(m.group(1))
    return None


def _std_roman(t: str) -> int | None:
    """标准前置页的罗马页码：大写单字母（I/V/X）与全角罗马数字（Ⅰ–Ⅻ）也认（通用规则不认，见 _ROMAN_RE）。"""
    t = unicodedata.normalize("NFKC", t.strip())
    if t and _ROMAN_RE.match(t):
        return _roman_value(t)
    return None


def _std_page_numbers(
    lines: list[str], kinds: list[str], pages: list[_Page], max_page: int, delete: dict[int, Op]
) -> None:
    """P4.30.2 §2.3：标准文件的页码补删（就地加进 `delete`）。

    MinerU 常把页脚页码排进页中间（两段正文之间的独立一行「3」），落不进页首尾窗口；短标准正文只有三四页，
    凑不够 HEADER_MIN_PAGES 页的偏移证据。标准文件的页码规律固定（前置页罗马、正文阿拉伯从 1 起），所以：
    - 阿拉伯页码：页内任何位置的**独立**纯数字行（上下都是空行），偏移（印刷页码 − 锚点页号）在
      ≥ _STD_PAGE_MIN_SUPPORT 页上一致；
    - 罗马页码：首个阿拉伯页码页之前的独立罗马数字行（大写单字母、全角 Ⅰ 也认）；
    - 每页最多删一个，取最靠页尾的那个；已按通用规则删过页码的页不再删；
    - 目次页：条目页码可能单独成行，只删页尾最后一行的罗马页码（目次页自己的页码）。
    """
    have = {op.page for op in delete.values() if op.kind == "page_number"}
    # 通用规则已删的阿拉伯页码（「3」「- 3 -」「第 3 页」都算；罗马的「ii」不算）同样算偏移证据
    generic_arabic = {
        op.page: v
        for op in delete.values()
        if op.kind == "page_number" and op.page is not None and (v := _arabic_page_value(op.text)) is not None
    }
    support: dict[int, set[int]] = {}
    for page_no, v in generic_arabic.items():
        support.setdefault(v - page_no, set()).add(page_no)
    arabic: dict[int, list[tuple[int, int]]] = {}  # 页号 → [(行, 偏移)]
    roman: dict[int, list[int]] = {}
    for p in pages:
        if p.number in have:
            continue
        rest = [i for i in p.lines if i not in delete]
        if any(_TOC_TITLE_RE.match(re.sub(r"[\s#*_]", "", lines[i])) for i in rest):  # 「## **目 次**」也认
            if rest and kinds[rest[-1]] == "text" and _std_roman(lines[rest[-1]]) is not None:
                roman.setdefault(p.number, []).append(rest[-1])
            continue
        for i in rest:
            if kinds[i] != "text":
                continue
            if not ((i == 0 or kinds[i - 1] in ("blank", "anchor")) and (i + 1 >= len(kinds) or kinds[i + 1] in ("blank", "anchor"))):
                continue
            s = lines[i].strip()
            # isdecimal 而非 isdigit：「①」「²」isdigit 为真但 int() 会抛 ValueError（图注圈号常独占一行）
            if s.isdecimal() and len(s) <= 3:
                v = int(s)
                if 1 <= v <= min(p.number, max_page + PAGE_NUMBER_SLACK):  # 印刷页码不会大于 PDF 页序
                    arabic.setdefault(p.number, []).append((i, v - p.number))
            elif _std_roman(s) is not None:
                roman.setdefault(p.number, []).append(i)
    # 偏移证据：至少一页是「页内恰有一个候选」的页（或通用规则已删的页），多候选的页只能凑数。
    # 图注编号「1」「2」逐页重复时，几个候选的偏移会碰巧在两页上一致，但没有单候选页作证；
    # 而真页码所在的页常另有一个独立数字（第 7 页「6」「3」），完全不认多候选页又会把真页码漏掉
    anchored = {off for off in support}  # 通用规则的证据本身可靠
    for no, hits in arabic.items():
        for _i, off in hits:
            support.setdefault(off, set()).add(no)
        if len(hits) == 1:
            anchored.add(hits[0][1])
    chosen: dict[int, tuple[int, str]] = {}  # 页号 → (行, 规则)
    for no, hits in arabic.items():
        ok = [i for i, off in hits if off in anchored and len(support.get(off, ())) >= _STD_PAGE_MIN_SUPPORT]
        if ok:
            chosen[no] = (ok[-1], "标准页码（页内）")
    # 通用规则删的罗马页码（「ii」「III」）不算阿拉伯页码页，否则前置页的锚会提前，后面的「V」删不到
    arabic_pages = set(generic_arabic) | set(chosen)
    first_arabic = min(arabic_pages) if arabic_pages else None
    for no, idxs in roman.items():
        # 罗马页码靠「在首个阿拉伯页码页之前」定位前置页；一个阿拉伯页码都没认出时没有这个锚，独立的「V」「X」
        # 可能是公式量符号、图注，不删
        if no in chosen or first_arabic is None or no >= first_arabic:
            continue
        chosen[no] = (idxs[-1], "标准前置页罗马页码")
    _std_footer_numbers(lines, kinds, pages, delete, have, chosen, arabic_pages)
    for no, (i, rule) in chosen.items():
        delete[i] = Op("page_number", no, lines[i].strip(), rule)


_FOOTER_ROMAN_MAX = 4  # 页尾罗马页码只认 I–IV


def _std_footer_numbers(
    lines: list[str],
    kinds: list[str],
    pages: list[_Page],
    delete: dict[int, Op],
    have: set[int],
    chosen: dict[int, tuple[int, str]],
    arabic_pages: set[int],
) -> None:
    """标准文件**页尾位置**的页码补删（就地加进 `chosen`）。

    上面的偏移规则要求同一偏移在 ≥2 页上出现，三类实测残留凑不够（一个 946 份标准的库里约 1,100 处紧挨分页锚点
    的孤立页码）：只有一页正文的标准（全书唯一的阿拉伯页码「1」）、从大书拆出的分件（第 1 页印「27」，中间夹着
    无页码的空白页，偏移逐页不同）、以及因此没有阿拉伯页码作锚而留下的前置页罗马页码。这里只看位置：页内最后一个
    非空行、其后只有空行接下一个分页锚点（或文末），且独立成行（上下都是空行或锚点）。
    - 阿拉伯（≤3 位）：不大于本页 PDF 页序，或全书这类页尾数字随页序严格递增且至少两处；
    - 罗马：只认 I–IV（前言页码的实际范围；单独的「V」「X」可能是公式量符号、图注），所在页在首个阿拉伯页码页
      之前，或全书没有阿拉伯页码页。
    已有页码删除的页、目次页不再删。
    """
    arabic: list[tuple[int, int, int]] = []  # (页号, 行, 值)
    roman: list[tuple[int, int]] = []
    for p in pages:
        if p.number in have or p.number in chosen:
            continue
        rest = [i for i in p.lines if i not in delete]
        if not rest or any(_TOC_TITLE_RE.match(re.sub(r"[\s#*_]", "", lines[k])) for k in rest):
            continue  # 目次页：条目页码可能单独成行落在页尾，由上面的目次页规则处理
        i = rest[-1]
        if kinds[i] != "text" or not (i == 0 or kinds[i - 1] in ("blank", "anchor")):
            continue
        j = i + 1
        while j < len(kinds) and kinds[j] == "blank":
            j += 1
        if j < len(kinds) and kinds[j] != "anchor":  # 其后只能是下一页锚点或文末
            continue
        s = lines[i].strip()
        if s.isdecimal() and len(s) <= 3 and int(s) >= 1:
            arabic.append((p.number, i, int(s)))
        elif (r := _std_roman(s)) is not None and r <= _FOOTER_ROMAN_MAX:
            roman.append((p.number, i))
    values = [v for _no, _i, v in arabic]
    increasing = len(values) >= 2 and all(a < b for a, b in zip(values, values[1:]))
    for no, i, v in arabic:
        if increasing or v <= no:
            chosen[no] = (i, "标准页码（页尾）")
            arabic_pages.add(no)
    first_arabic = min(arabic_pages) if arabic_pages else None
    for no, i in roman:
        if first_arabic is None or no < first_arabic:
            chosen[no] = (i, "标准前置页罗马页码（页尾）")


def _detect_noise(
    lines: list[str], kinds: list[str], pages: list[_Page], max_page: int, *, standard: bool = False
) -> tuple[dict[int, Op], list[Op]]:
    """返回 (待删行 → Op, 只记日志的 Op)。"""
    delete: dict[int, Op] = {}
    notes: list[Op] = []
    content_pages = [p for p in pages if p.lines]
    if not content_pages:
        return delete, notes

    # 0) 页边行号块（草案逐页行号）：须有跨页证据——至少 HEADER_MIN_PAGES 页都有，单页一串数字不算。
    #    先删它们，后面的页码 / 页眉窗口才落在真正的页首尾（否则页眉被挤出窗口，一处也认不出）。
    blocks = [(p, b) for p in content_pages for b in _line_number_blocks(p, lines, kinds)]
    if len({p.number for p, _b in blocks}) >= HEADER_MIN_PAGES:
        for p, b in blocks:
            op = Op("line_number", p.number, f"{b[0][1]}–{b[-1][1]}（{len(b)} 行）", "页边行号")
            for i, _v in b:
                delete[i] = op
    skip = set(delete)

    # 1) 页码：首尾窗口内整行只有页码形态（非标题/列表/表格等结构行），且**跨页有证据**——
    #    印刷页码与锚点页号的差（偏移，前置页 / 跳页会让它分段变化）至少在 HEADER_MIN_PAGES 页上一致。
    #    孤零零一个数字（页尾一行「42」、列表项「- 12」）凑不出同一偏移，证据不足就保留。
    cands: list[tuple[_Page, int, int]] = []
    for p in content_pages:
        for i, _pos in _edge_hits(p, skip):
            if kinds[i] not in ("text", "list"):
                continue
            v = _page_number_value(lines[i])
            if v is not None and v <= max_page + PAGE_NUMBER_SLACK:
                cands.append((p, i, v - p.number))
    support: dict[int, set[int]] = {}
    for p, _i, off in cands:
        support.setdefault(off, set()).add(p.number)
    for p, i, off in cands:
        if len(support[off]) >= HEADER_MIN_PAGES:
            delete[i] = Op("page_number", p.number, lines[i].strip())
    if standard:
        _std_page_numbers(lines, kinds, content_pages, max_page, delete)

    # 2) 页眉/页脚：统计 (键, 位置) 出现在哪些页。标题行可参与（标题形式的页眉），其余结构行不参与。
    occ: dict[tuple[str, str], list[tuple[_Page, int]]] = {}
    for p in content_pages:
        seen: set[tuple[str, str]] = set()
        for i, pos in _edge_hits(p, skip):
            if i in delete or kinds[i] not in ("text", "heading") or _TABLE_FRAGMENT_RE.match(lines[i]):
                continue
            raw = lines[i].strip()
            stripped = _strip_same_line_page_no(raw, p.number) if kinds[i] == "text" else None
            key = _key(stripped if stripped is not None else raw)
            if not key or _nonws_len(key) > HEADER_MAX_CHARS:
                continue
            if (key, pos) in seen:
                continue
            seen.add((key, pos))
            occ.setdefault((key, pos), []).append((p, i))

    n_all = len(content_pages)
    parity_pages = {par: [p for p in content_pages if p.number % 2 == par] for par in (0, 1)}
    # 页号 → 在同奇偶序列里的位置（章节页眉判「连续」用）：每个候选键都要查，只建一次。
    parity_pos = {par: {p.number: n for n, p in enumerate(seq)} for par, seq in parity_pages.items()}

    def qualifies(count: int, n: int) -> bool:
        return count >= HEADER_MIN_PAGES and n > 0 and count >= HEADER_MIN_RATIO * n

    for (key, pos), hits in occ.items():
        chosen: list[tuple[_Page, int, str]] = []
        if qualifies(len(hits), n_all):
            chosen = [(p, i, "全书重复") for p, i in hits]
        else:
            for par in (0, 1):
                ph = [(p, i) for p, i in hits if p.number % 2 == par]
                if qualifies(len(ph), len(parity_pages[par])):
                    chosen += [(p, i, "奇偶页重复") for p, i in ph]
                elif pos == "top" and not key.startswith("#"):
                    # 章节页眉：页首、同奇偶序列里连续 ≥ CHAPTER_HEADER_RUN 次（§3.3 补充三）。
                    # 只认页首的普通文本行：标题形式的页眉须达到全书/奇偶页门槛（决策P4.30-13），
                    # 否则连续几页各自小节开头的同名小标题（「（一）适用范围」）会被误删。
                    pos_of = parity_pos[par]
                    ordered = sorted(ph, key=lambda t: pos_of[t[0].number])
                    run: list[tuple[_Page, int]] = []
                    for item in ordered + [None]:  # type: ignore[list-item]
                        if run and (item is None or pos_of[item[0].number] != pos_of[run[-1][0].number] + 1):
                            if len(run) >= CHAPTER_HEADER_RUN:
                                chosen += [(p, i, "章节页眉") for p, i in run]
                            run = []
                        if item is not None:
                            run.append(item)
        for p, i, rule in chosen:
            delete[i] = Op("header", p.number, lines[i].strip(), rule)

    # 标题形式的页眉：文档里首个同文标题保留（通常就是真实的章/书名标题，§3.3 补充一）。
    first_heading: dict[str, int] = {}
    for i, k in enumerate(kinds):
        if k == "heading":
            first_heading.setdefault(_key(lines[i]), i)
    for i in list(delete):
        if kinds[i] == "heading" and first_heading.get(_key(lines[i])) == i:
            op = delete.pop(i)
            notes.append(Op("heading_kept", op.page, op.text, op.rule))

    # 带日期的页眉/页脚：首次出现的那一处保留。标准、规范把「××××年×月×日发布 / 实施」印在每页页边，
    # 全删之后正文里就再也找不到发布、实施日期（封面上那行同样是页脚，也一并被删）。
    # 「首次」按全文第一次出现算：那一处本来就没删（如封面上只出现一次），就不再另留一份。
    first_line: dict[str, int] = {}
    for i in sorted(delete):
        op = delete[i]
        if op.kind != "header" or not _DATE_RE.search(lines[i]):
            continue
        key = _key(lines[i])
        if key not in first_line:
            first_line[key] = next(j for j, s in enumerate(lines) if _key(s) == key)
        if first_line[key] == i:
            delete.pop(i)
            notes.append(Op("header_date_kept", op.page, op.text, op.rule))

    # 3) 水印（§3.3.1）：独立短文本行候选（≥3 页且 ≥30%），再须全行命中明确模式才删。
    page_of: dict[int, int] = {}
    for p in content_pages:
        for i in p.lines:
            page_of[i] = p.number
    wm: dict[str, list[int]] = {}
    for i, k in enumerate(kinds):
        if k != "text" or i in delete or i not in page_of:
            continue
        standalone = (i == 0 or kinds[i - 1] in ("blank", "anchor")) and (
            i == len(kinds) - 1 or kinds[i + 1] in ("blank", "anchor")
        )
        key = _key(lines[i])
        if standalone and key and _nonws_len(key) <= HEADER_MAX_CHARS:
            wm.setdefault(key, []).append(i)
    for key, idxs in wm.items():
        npages = len({page_of[i] for i in idxs})
        if not qualifies(npages, n_all):
            continue
        if any(pat.match(key) for pat in _WATERMARK_PATTERNS):
            for i in idxs:
                delete[i] = Op("watermark", page_of[i], key, "明确模式")
        else:
            pages_list = sorted({page_of[i] for i in idxs})
            shown = ",".join(str(n) for n in pages_list[:10]) + ("…" if len(pages_list) > 10 else "")
            notes.append(Op("watermark_suspect", None, f"{key}（出现于第 {shown} 页）", "未命中明确模式"))
    return delete, notes


def _apply_deletions(lines: list[str], delete: set[int]) -> list[str]:
    """删命中行，并顺带删掉一个相邻空行，避免留下成串空行。"""
    drop = set(delete)
    n = len(lines)
    for i in sorted(delete):
        if i + 1 < n and not lines[i + 1].strip() and (i + 1) not in drop:
            drop.add(i + 1)
        elif i - 1 >= 0 and not lines[i - 1].strip() and (i - 1) not in drop:
            drop.add(i - 1)
    return [ln for i, ln in enumerate(lines) if i not in drop]


# ── OCR 产物（P4.30.2 §2.8） ─────────────────────────────────────────────────

# OCR 模型在空白页、条码页上「自言自语」：整行英文、句式固定。只认这几种开头，且只在中文为主的文档里删——
# 英文文档里「The image contains no text…」可能是正文。全字母句「The quick brown fox…」不收：
# 字体、字符集类文档会把它当示例正文，而 OCR 编出它的证据只有一例（dstation 的人工核对仍会查到）
# 「contains no / does not contain / has no」后须几词内说到文字：双语标准的英文正文「The image contains no
# defects larger than…」不是自言自语
_OCR_CHATTER_RE = re.compile(
    r"^(?:The (?:provided )?image (?:(?:contains no|does not contain(?: any)?|has no)\s+(?:[A-Za-z-]+\s+){0,3}?"
    r"(?:text|characters|words|content)\b"
    r"|is (?:a|an) (?:graphical |blank )?(?:barcode|QR code|blank))"
    r"|The OCR result should|The Ground Truth image|The following table structure is:"
    r"|\(\d+\) If the value in the source image is zero)"
)
# 编造的数列行：「1. 2. 3. 4. …」8 项以上，整行只有它
_OCR_NUMSEQ_RE = re.compile(r"^(?:\d+\.\s+){7,}\d+\.?\s*$")


def _is_ocr_numseq(s: str) -> bool:
    """编造的数列：整行 8 项以上、逐项加 1（「1. 2. 3. …」）。不连续的「10. 20. 30. …」可能是真内容，不算。"""
    if not _OCR_NUMSEQ_RE.match(s):
        return False
    nums = [int(x) for x in re.findall(r"\d+", s)]
    return all(b == a + 1 for a, b in zip(nums, nums[1:]))


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{3,}")
_OCR_CJK_PARAS = 20  # 含汉字的段落达到这么多，也算中文为主（双语、带大量序列 / 数据行的标准）


def _strip_ocr_artifacts(lines: list[str]) -> tuple[list[str], list[Op]]:
    """删 OCR 模型编造的整行：自言自语（中文为主的文档才删）与「1. 2. 3. …」数列。围栏代码块里不动。

    数列只在它是本页唯一的正文行时删：OCR 是在空白页上编出这一行；答题卡、问卷里的「1. 2. 3. …」
    有上下文，不删。没有分页锚点的文档因此一行不删。"""
    kinds = _classify(lines)
    # 「中文为主」按正文段落计，不按字数：标准里的 HTML 表格、长串字母序列与数据行会让英文字母远多于汉字
    paras = [ln for ln, k in zip(lines, kinds) if k in ("text", "list")]
    n_cjk = sum(1 for ln in paras if _CJK_CHAR_RE.search(ln))
    n_latin = sum(1 for ln in paras if not _CJK_CHAR_RE.search(ln) and _LATIN_WORD_RE.search(ln))
    cjk_doc = n_cjk >= n_latin or n_cjk >= _OCR_CJK_PARAS
    # 每页的正文行数（锚点之前不算一页）
    page_of: list[int | None] = []
    cur: int | None = None
    n_text: dict[int, int] = {}
    for ln, k in zip(lines, kinds):
        if k == "anchor":
            m = PAGE_ANCHOR_RE.match(ln)
            cur = int(m.group(1)) if m else cur
        elif k not in ("blank", "anchor") and cur is not None:
            n_text[cur] = n_text.get(cur, 0) + 1
        page_of.append(cur)
    page: int | None = None
    drop: set[int] = set()
    ops: list[Op] = []
    for i, (ln, k) in enumerate(zip(lines, kinds)):
        if k == "anchor":
            m = PAGE_ANCHOR_RE.match(ln)
            page = int(m.group(1)) if m else page
            continue
        if k not in ("text", "list"):
            continue
        s = ln.strip()
        if _is_ocr_numseq(s) and page_of[i] is not None and n_text.get(page_of[i]) == 1:
            drop.add(i)
            ops.append(Op("ocr_numseq", page, s[:40]))
        elif cjk_doc and not _CJK_CHAR_RE.search(s) and _OCR_CHATTER_RE.match(s):
            drop.add(i)
            ops.append(Op("ocr_chatter", page, s[:60]))
    return (_apply_deletions(lines, drop) if drop else lines), ops


# ── 跨页接句（§3.4） ─────────────────────────────────────────────────────────


def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _join(a: str, b: str) -> str:
    """接合两段：CJK 直接拼；拉丁字母间补空格；行尾连字符断词去掉连字符。"""
    if not a or not b:
        return a + b
    if a.endswith("-") and len(a) >= 2 and _is_ascii_word(a[-2]) and _is_ascii_word(b[0]):
        return a[:-1] + b
    if _is_ascii_word(a[-1]) and _is_ascii_word(b[0]):
        return a + " " + b
    return a + b


def _standalone_short(lines: list[str], kinds: list[str], j: int) -> bool:
    """j 是孤立短行：自成一段（上一行是空行 / 锚点 / 文首），且无句读标点、不超过 _STANDALONE_MAX_CHARS 字。"""
    if j > 0 and kinds[j - 1] not in ("blank", "anchor"):  # 紧贴上一行：多行段落的末行
        return False
    s = lines[j].strip()
    return _nonws_len(s) <= _STANDALONE_MAX_CHARS and not any(ch in _CLAUSE_PUNCT for ch in s)


def _join_vetoed(
    lines: list[str], kinds: list[str], j: int, prev: str, nxt: str, *, standard: bool = False
) -> bool:
    """页末 / 页首是独立文本（落款、日期、文号、标题行、条款起头、字段）→ 不接（#171）。
    `standard`：标准文件另认「5.2.1」「a)」「注：」等页首结构标记（P4.30.1 §2.6，只否决、不新增接合）。"""
    if _DATE_LINE_RE.match(prev) or _DATE_LINE_RE.match(nxt):
        return True
    if _STRUCT_START_RE.match(nxt) or _FIELD_START_RE.match(nxt):
        return True
    if standard and STD_STRUCT_START_RE.match(nxt):
        return True
    if kinds[j] != "text" or not _standalone_short(lines, kinds, j):
        return False
    # 页末孤立短行：本身像标题 / 落款 / 文号才不接；正文残句（「所谓单位是指依法设立并从事」）照接
    s = prev.strip().replace("《", "").replace("》", "")
    return bool(_HEADING_LIKE_RE.match(s) or _ORG_TAIL_RE.search(s) or DOC_TITLE_RE.match(s) or _DOCNO_LINE_RE.match(s))


def _join_sentences(
    lines: list[str], *, standard: bool = False, no_join_after: frozenset[str] = frozenset()
) -> tuple[list[str], list[Op]]:
    """`no_join_after`：这些行（按 `_key` 比对）后面不接句——保留下来的带日期页脚不是被切断的句子。"""
    ops: list[Op] = []
    kinds = _classify(lines)
    remove: set[int] = set()
    anchors = [i for i, k in enumerate(kinds) if k == "anchor"]
    for a in anchors:
        j = a - 1
        # 页末的脚注（引用块，脚注号开头）夹在正文末行与锚点之间：跳过它们，接正文真正的末行
        while j >= 0 and (kinds[j] == "blank" or (kinds[j] == "quote" and _FOOTNOTE_QUOTE_RE.match(lines[j]))):
            j -= 1
        k = a + 1
        while k < len(lines) and kinds[k] == "blank":
            k += 1
        if j < 0 or k >= len(lines) or j in remove or k in remove:
            continue
        # 上一段须是正文/列表项；锚点后第一段须是普通正文（不是标题、列表、表格、图片、引用块）。
        if kinds[j] not in ("text", "list") or kinds[k] != "text":
            continue
        prev = lines[j].rstrip()
        nxt = lines[k].lstrip()
        if not prev or not nxt or prev[-1] in _SENTENCE_END or _key(prev) in no_join_after:
            continue
        if _HTML_BLOCK_START_RE.match(prev) or _HTML_BLOCK_START_RE.match(nxt) or _URL_TAIL_RE.search(prev):
            continue
        if _join_vetoed(lines, kinds, j, prev, nxt, standard=standard):
            continue
        m = PAGE_ANCHOR_RE.match(lines[a])
        page_no = int(m.group(1)) if m else None
        # head = 锚点后第一段到第一个断点标点为止；找不到 → 整段。
        # `https://` 的冒号不是断点
        cut = next((n for n, ch in enumerate(nxt) if ch in _BREAK_PUNCT and not (ch == ":" and nxt.startswith("//", n + 1))), None)
        if cut is None:
            head, rest = nxt, ""
        else:
            head, rest = nxt[: cut + 1], nxt[cut + 1 :].lstrip()
        head_len = _nonws_len(head.rstrip("".join(_BREAK_PUNCT)))
        # 与 head 同理：`http://` 的冒号不是残句起点（否则 `//www…` 被挪到下一页）
        last = max(
            (n for n, ch in enumerate(prev) if ch in _CLAUSE_PUNCT and not (ch == ":" and prev.startswith("//", n + 1))),
            default=-1,
        )
        residual = prev[last + 1 :]
        if _nonws_len(residual) >= head_len:
            lines[j] = _join(prev, head)
            ops.append(Op("join", page_no, head, "后段前移"))
            if rest:
                indent = lines[k][: len(lines[k]) - len(lines[k].lstrip())]
                lines[k] = indent + rest
            else:
                remove.add(k)
        else:
            moved = residual.lstrip()
            if not moved:  # 上一页恰好停在逗号等句读处：没有残句可挪
                continue
            kept = prev[: last + 1]
            lines[k] = lines[k][: len(lines[k]) - len(nxt)] + _join(moved, nxt)
            ops.append(Op("join", page_no, moved, "残句后移"))
            if kept.strip():
                lines[j] = kept
            else:
                remove.add(j)
        # 只有 j / k 两行变了：就地重分类，不必每个锚点都重扫全文（数百页的书是 O(页数×行数)）。
        # 两行都在围栏外；改完后若意外成了围栏线，围栏状态会波及后文，才退回全量重分类。
        local = [_classify([lines[i]])[0] for i in (j, k)]
        if "fence" in local:
            kinds = _classify(lines)
        else:
            kinds[j], kinds[k] = local
    if remove:
        lines = _apply_deletions(lines, remove)
    return lines, ops


# ── 入口 ─────────────────────────────────────────────────────────────────────


def _wrap_table_rows(lines: list[str]) -> tuple[list[str], int]:
    """超过 `TABLE_WRAP_MIN_CHARS` 的 HTML 表格行在表行之间换行；返回（新行，断开了几行）。

    只加换行：去掉这些换行就是原文。代码块、管道表、引用块里换行会改变结构，不碰；列表项里新开的表同理
    （单元格内自带换行时，表格中段的行也会长得像列表项，如「2005）</td>…」，那种照断）。
    """
    out: list[str] = []
    n = 0
    for line, kind in zip(lines, _classify(lines)):
        if len(line) > TABLE_WRAP_MIN_CHARS and kind not in ("fence", "table", "quote", "heading"):
            m = _TABLE_ROW_GAP_RE.search(line)
            if m and not (kind == "list" and "<table" in line[: m.start()].lower()):
                out.extend(_TABLE_ROW_GAP_RE.sub(r"\1\n", line).split("\n"))
                n += 1
                continue
        out.append(line)
    return out, n


def _first_h1(body: str) -> str | None:
    in_fence = False
    fence_mark = ""
    for line in body.split("\n"):
        m_f = _FENCE_RE.match(line)
        if m_f:  # 与 _classify 同口径：只有同种围栏线（``` / ~~~）才闭合，别把代码块里的 `# 注释` 当书名
            if not in_fence:
                in_fence, fence_mark = True, m_f.group(1)
            elif fence_closes(fence_mark, line):
                in_fence = False
            continue
        if not in_fence:
            m = re.match(r"^\s{0,3}#\s+(.+?)\s*#*\s*$", line)
            if m:
                return m.group(1).strip()
    return None


def _split_meta(text: str) -> tuple[dict, str]:
    """切出已有 frontmatter（键值映射）；坏块/非映射 → 视为无块，全文当正文。"""
    block, body = split_frontmatter(text)
    if block is None:
        return {}, text
    try:
        meta = yaml.safe_load(block)
    except yaml.YAMLError:
        return {}, text
    if meta is None:
        return {}, body
    if not isinstance(meta, dict):
        return {}, text
    return meta, body


# 观澜写进 frontmatter 的出处类键：网址导入时不从原文 frontmatter 继承
_PROVENANCE_KEYS = frozenset(
    {"origin", "origin_url", "fetched", "fetched_via", "parsed_by", "source_sha256", "pages", "chars", "normalized", "split"}
)


def normalize(
    text: str,
    *,
    title_hint: str,
    origin: str | None = None,
    provenance: dict | None = None,
    parsed_by: str | None = None,
    source_sha256: str | None = None,
    toc_reviewer: TocReviewer | None = None,
) -> NormalizeResult:
    """规范化整理（§3）。顺序固定：分页 → 去噪 → 跨页接句 → 超长表格行断开 → 统计正文、写元数据。

    `provenance`：紧跟 `origin` 写入的出处键（网址导入的 `origin_url` / `fetched`，P4.31 §5）；值为空的键不写。
    给出的键以它为准：原文 frontmatter 里的同名键（下载来的 Markdown 自带的）不再保留，免得冒充出处。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # 转换器常带出换页符 \x0c 等 C0 控制字符：raw/ 的文本闸（rawio.check_text_admission）会拒收整本。
    # 换页符换成换行（它本来就是分隔），其余清掉；记一条操作供核对。
    text, n_ctrl = _CONTROL_RE.subn(lambda m: "\n" if m.group() == "\x0c" else "", text)
    old_meta, body = _split_meta(text)
    lines = body.split("\n")

    ops: list[Op] = []
    if n_ctrl:
        ops.append(Op("control", None, f"{n_ctrl} 个", "C0 控制字符（换页符改为换行）"))
    # 页脚注（转换器包成带样式的 HTML）：压成引用块。引用块不参与页眉 / 页码判定，跨页接句也不会把下一页正文接到脚注后面
    n_footnotes = 0
    for i, line in enumerate(lines):
        m = _PAGE_FOOTNOTE_RE.match(line)
        if m:
            note = m.group(1).strip()
            lines[i] = f"> {note}" if note else ""
            n_footnotes += 1
    if n_footnotes:
        ops.append(Op("footnote", None, f"{n_footnotes} 条", "页脚注 HTML"))
    lines, ocr_ops = _strip_ocr_artifacts(lines)
    ops.extend(ocr_ops)
    # 标准文件识别在去噪之前：封面上的标准号行常与每页页眉相同，落在第一页页首窗口里会先被当页眉删掉
    std = detect_standard(lines)
    kinds = _classify(lines)
    pages, total = _paginate(lines, kinds)

    n_line_numbers = 0
    if pages:
        delete, notes = _detect_noise(lines, kinds, pages, total or 0, standard=std is not None)
        seen: set[int] = set()
        for i in sorted(delete):  # 同一个行号块整块记一条
            if id(delete[i]) not in seen:
                seen.add(id(delete[i]))
                ops.append(delete[i])
        ops.extend(notes)
        n_line_numbers = sum(1 for op in delete.values() if op.kind == "line_number")
        lines = _apply_deletions(lines, set(delete))
        if n_line_numbers:
            # 有页边行号块为证，才去段落里找并进来的行号（没有这条证据时不碰正文里的数字）
            kinds = _classify(lines)
            for i, k in enumerate(kinds):
                if k != "text":
                    continue
                new, vals = _strip_inline_line_numbers(lines[i])
                if vals:
                    lines[i] = new
                    n_line_numbers += len(vals)
                    ops.append(Op("line_number", None, f"{vals[0]}–{vals[-1]}：{new.strip()[:30]}…", "段内行号"))
    # 书名在按目录改层级之前取：封面标题会被降级，免得与目录第 1 级争层级
    h1 = _first_h1("\n".join(lines))
    # 标准文件（P4.30.1）：认出才做行级预处理，让目录比对看到合并好的行（封面在去噪之前已认过）
    if std is not None:
        ops.append(Op("standard", None, std.code))
        lines, std_ops = std_preprocess(lines, std)
        ops.extend(Op(kind, None, text) for kind, text in std_ops)
    # 按目录规范化标题层级（#175）：在接句之前——目录条目所在行改成标题后，不会被接进上一页的残句
    toc = normalize_by_toc(lines, reviewer=toc_reviewer, line_numbered=n_line_numbers > 0, standard=std is not None)
    lines = toc.lines
    ops.extend(Op("toc", page, text, f"目录第 {level} 级") for page, level, text in toc.promoted)
    if toc.review and toc.review != "ok":
        ops.append(Op("toc_review", None, toc.review.split(":", 1)[-1], "目录审校未采用，沿用规则解析"))
    if toc.entries and not toc.applied:
        ops.append(Op("toc_skipped", None, f"目录 {toc.entries} 条，正文命中 {toc.matched} 条", "命中率不足，未按目录改层级"))
    n_leaders = 0
    toc_keys: frozenset[str] = frozenset()
    if std is not None:  # P4.30.2 §2.5：目次页码在定层级时还要用，定完再去
        region: set[int] = set()
        lines, n_leaders = strip_toc_leaders(lines, region=region)
        # 目次条目不以句末标点结尾：页尾一条会被接句接上下一页的条目（「1 范围2 规范性引用文件」）；
        # 单独成行的条目页码同理（「3」接上续页标题成「3目次（续）」）
        toc_keys = frozenset(_key(lines[i]) for i in region)
        if n_leaders:
            ops.append(Op("std_toc_leader", None, f"{n_leaders} 条"))
    if pages:
        dated = frozenset(_key(o.text) for o in ops if o.kind == "header_date_kept")
        lines, join_ops = _join_sentences(lines, standard=std is not None, no_join_after=dated | toc_keys)
        ops.extend(join_ops)
    n_empty_pages = 0
    if std is not None and pages:  # P4.30.2 §2.6：接句之后（接句靠锚点找页尾 / 页首）
        lines, n_empty_pages = drop_empty_pages(lines)
        if n_empty_pages:
            ops.append(Op("std_empty_page", None, f"{n_empty_pages} 页"))
    # 最后一步：前面的去噪、接句都把一张表当一行看，提前断开会让表行落进页首尾窗口
    lines, n_wrapped = _wrap_table_rows(lines)
    if n_wrapped:
        ops.append(Op("table_wrap", None, f"{n_wrapped} 处"))
    new_body = "\n".join(lines)

    title = h1 or str(old_meta.get("title") or "").strip() or title_hint
    if std is not None:
        if std.title:
            title = std.title
        else:
            ops.append(Op("standard_title_fallback", None, title))
    chars = count_chars(new_body)
    summary = {
        # P4.30.2 §2.9：标准模式补删的本标准号页眉同样计入（同 §2.7 页码的做法）
        "headers_removed": sum(1 for o in ops if o.kind == "header")
        + sum(int(o.text.split()[0]) for o in ops if o.kind == "std_header"),
        "page_numbers_removed": sum(1 for o in ops if o.kind == "page_number"),
        "line_numbers_removed": n_line_numbers,
        "watermarks_removed": sum(1 for o in ops if o.kind == "watermark"),
        "sentences_joined": sum(1 for o in ops if o.kind == "join"),
    }
    if n_ctrl:
        summary["control_chars_removed"] = n_ctrl
    n_ocr = sum(1 for o in ops if o.kind in ("ocr_chatter", "ocr_numseq"))
    if n_ocr:
        summary["ocr_lines_removed"] = n_ocr
    if n_footnotes:
        summary["footnotes_flattened"] = n_footnotes
    if n_wrapped:
        summary["table_lines_wrapped"] = n_wrapped
    if toc.entries:
        summary["toc_entries"] = toc.entries
        summary["toc_matched"] = toc.matched
        summary["toc_applied"] = toc.applied
        summary["toc_source"] = toc.source
    if toc.review:
        summary["toc_review"] = toc.review.split(":", 1)[0]
    if std is not None:
        summary["profile"] = "standard"
        for kind, key in (
            ("std_appendix", "appendices_merged"),
            ("std_term", "terms_merged"),
            ("std_clause", "clauses_demoted"),
            ("std_imprint", "imprint_pages_removed"),
            ("std_respace", "headings_respaced"),
            ("std_ocr_fix", "ocr_numbers_fixed"),
        ):
            n = sum(1 for o in ops if o.kind == kind)
            if n:
                summary[key] = n
        cells = sum(int(o.text.split()[0]) for o in ops if o.kind == "std_cell_watermark")
        if cells:
            summary["cell_watermarks_removed"] = cells
        cover = next((o.text for o in ops if o.kind == "std_cover"), None)
        if cover:
            summary["cover_lines_removed"] = int(cover.split()[0])
        if n_leaders:
            summary["toc_leaders_removed"] = n_leaders
        if n_empty_pages:
            summary["empty_pages_removed"] = n_empty_pages
    if provenance is not None:
        # 网址导入：原文自带的 frontmatter 来自对方网站，其中观澜自己会写的出处类键（parsed_by、pages、source_sha256…）
        # 一律不认，免得一份下载来的 Markdown 冒充出处（P4.31 代码评审）
        old_meta = {k: v for k, v in old_meta.items() if k not in _PROVENANCE_KEYS}
    meta: dict = {"title": title}
    if origin:
        meta["origin"] = origin
    for key, value in (provenance or {}).items():
        if value:
            meta[key] = value
    pb = parsed_by or old_meta.get("parsed_by")
    if pb:
        meta["parsed_by"] = pb
    if source_sha256:
        meta["source_sha256"] = source_sha256
    if total:
        meta["pages"] = total
    meta["chars"] = chars
    meta["normalized"] = summary
    if std is not None:
        meta["standard"] = std.meta  # 决策P4.30.1-1：只含从封面原文抽到的键
    for key, value in old_meta.items():  # 转换器自带的其它键原样保留在后面（网址导入时出处类键已在上面滤掉）
        meta.setdefault(key, value)

    full = dump_frontmatter(meta, new_body.lstrip("\n"))
    return NormalizeResult(
        text=full,
        body=new_body.lstrip("\n"),
        meta=meta,
        ops=ops,
        title=title,
        pages=total,
        chars=chars,
        toc=toc.toc,
    )
