"""国家 / 行业标准文件的整理（P4.30.1，零 LLM、纯函数、不写盘）。

由 `normalize.normalize` 调用（识别在去噪之前，其余在去噪之后）：

1. **识别**（§1）：只看第一页（首个分页锚点到第二个锚点；无锚点取正文前 40 个非空行），标准号行与封面特征
   同时成立才判为标准文件。认不出就什么都不做（不出现半启用）。
2. **封面信息**（§2.1）：标准名称 → `title`（「标准号 标准名称」）；`standard:` 结构化字段只写从封面原文抽到的键。
3. **行级预处理**（§2.2、§2.4、§2.5），在按目录定层级之前做：附录多行标题合并、术语条目编号与术语合成一行、
   无标题条降为正文。
4. **接句否决**（§2.6）：`STD_STRUCT_START_RE` 给跨页接句多认几种标准的结构标记。

5. **去冗余**（P4.30.2）：封面行（信息已写进 frontmatter 的）、版权页、目次点线与页码、删空的页锚点删除；
   固定要素标题去空格；OCR 编号错误改正。

P4.30.1 的三步只动行首标记或把相邻几行合成一行，文字一字不改；P4.30.2 的去冗余会删行、改字，每处都记操作。
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field

__all__ = [
    "STD_STRUCT_START_RE",
    "StandardInfo",
    "detect_standard",
    "drop_empty_pages",
    "preprocess",
    "strip_toc_leaders",
]

_FIRST_PAGE_FALLBACK_LINES = 40  # 无分页锚点时，「第一页」取正文前这么多个非空行
_NAME_MAX_CHARS = 60  # 标准名称单行上限
_APPENDIX_TITLE_MAX = 40  # 附录名称上限
_APPENDIX_LOOKAHEAD = 3  # 附录标签后最多看几个非空行
_TERM_MAX_CHARS = 60  # 术语行上限

_ANCHOR_RE = re.compile(r"^\s*<!--\s*page\s+\d+")
_HEADING_MARK_RE = re.compile(r"^(\s{0,3}#{1,6})\s+")
_BOLD_RE = re.compile(r"\*\*|__")

# 标准代号 + 编号 + 年份；其后可跟「/ISO…」采标标识。全角破折号、半角连字符都认
_CODE_RE = re.compile(
    r"^(?P<code>(?:GB(?:/[TZ])?|GA(?:/T)?|SF/[TZ](?:\s*JD)?|RB/T|JJ[FG]|[A-Z]{2}(?:/[TZ])?)\s*[\d.]+\s*[—–\-]+\s*\d{4})"
    r"(?:\s*/\s*(?P<adopt>[A-Z][A-Za-z/ ]*\s*[\d.\-]+(?::\d{4})?))?\s*$"
)
_ICS_RE = re.compile(r"^ICS\s*\d{2}\.\d{3}")
# 封面类别行：「中华人民共和国国家标准」「…××行业标准」「…国家计量技术规范」「…国家职业卫生标准」等整行
_COVER_TITLE_RE = re.compile(r"^(?:中华人民共和国.{0,12}(?:标准|技术规范|指导性技术文件)|司法鉴定技术规范)$")
# 日期里的连字符：转换器有时出 U+2010/U+2011（NFKC 不把它们并成「-」）；「发 布」常被排版拆开
_DASH = "-－‐‑–"
_ISSUED_RE = re.compile(rf"(\d{{4}})\s*[{_DASH}]\s*(\d{{1,2}})\s*[{_DASH}]\s*(\d{{1,2}})\s*发\s*布")
_EFFECTIVE_RE = re.compile(rf"(\d{{4}})\s*[{_DASH}]\s*(\d{{1,2}})\s*[{_DASH}]\s*(\d{{1,2}})\s*实\s*施")
_REPLACES_RE = re.compile(r"^代替\s*(.+)$")
_ADOPTS_RE = re.compile(r"^[(（]\s*((?:ISO|IEC|ITU|EN|IEEE|ASTM|OIML)[^,，)）]*?)\s*[,，]\s*(IDT|MOD|NEQ)\s*[)）]$")
_CJK_RE = re.compile(r"[一-鿿]")
_SENT_END = "。；：:;！？!?"

# 附录：标签行「附录A」，可带「（规范性附录）/（资料性）」
_APPENDIX_LABEL_RE = re.compile(r"^附录\s*([A-Z])\s*(?P<paren>[(（]\s*(?:规范性|资料性)(?:附录)?\s*[)）])?\s*$")
_APPENDIX_PAREN_RE = re.compile(r"^[(（]\s*(?:规范性|资料性)(?:附录)?\s*[)）]$")
# 条款编号：多级数字 / 附录条款
_NUM_ONLY_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3})+$")
_CLAUSE_RE = re.compile(r"^(?:\d{1,3}(?:\.\d{1,3})+|[A-Z]\.\d{1,3}(?:\.\d{1,3})*)\.?\s*(?P<rest>.*)$")
_ANY_NUMBER_START_RE = re.compile(r"^(?:\d{1,3}(?:\.\d{1,3})*|[A-Z]\.\d)")
_TERMS_CHAPTER_RE = re.compile(r"^(\d{1,2})\s*术语(?:和|与)?定义$")
_TOP_CLAUSE_RE = re.compile(r"^(\d{1,2})\s+(?!\d)\S")  # 单级编号 + 空白 + 非数字（「4 通用要求」，不含「4.1」）
_SHALL_RE = re.compile(r"应当|不应|应|宜|可")
_UNTITLED_MIN_CHARS = 20
# 无标题条判定前先抹掉含「应 / 可」却不是情态词的词：「应用」「响应」「可信」「可用性」「不可伪造的」。
# 「应对」不在其列（「应对日志进行审计」是「应 + 对」），「不应用于」的「应用」也不抹（是「不应 + 用于」）
_NON_MODAL_RE = re.compile(
    r"(?<!不)应用|响应|相应|对应|适应|反应|供应|应急|应答|应变|回应|感应|效应|呼应|顺应"
    r"|可能|不?可[\u4e00-\u9fff]{1,2}(?:的|性)"
    r"|可信|可用|可选|可控|可靠|可追溯|可测|可视|可编程|可执行|可移动|可扩展|可审计|可恢复|许可|认可|可疑|可读|可写"
    r"|可见|可达|可识别|可变|可逆|可预|可配置|可管理|可验证|可证明|可度量|可观察|可移植|可维护|可替换|可接受|可承受"
    r"|可计算|可访问|可撤销|可穿戴|可携带|可解释|可伸缩|可插拔|可定制|可删除|可更新|可加载|可升级|可感知|可链接"
    r"|可分离|可组合|可兼容|可迁移|可复制|可交换|可重"
)
# 标题形态，不论是否含情态词都不降：术语条目「3.1.41 软件应用 software application」（英文只在末尾），
# 带组件代码括注的条标题「7.39 影响不可观察性的信息的分配(FPR_UNO.2)」
_TERM_TAIL_RE = re.compile(r"^[^A-Za-z]*[\u4e00-\u9fff）)]\s+[A-Za-z][^\u4e00-\u9fff]*$")
_CODE_TAIL_RE = re.compile(r"[(（][^()（）\u4e00-\u9fff]*[A-Za-z][^()（）\u4e00-\u9fff]*[)）]\s*$")

# 跨页接句：标准模式下多认的页首结构标记（§2.6）。只做否决，不产生新的接合
STD_STRUCT_START_RE = re.compile(
    r"^(?:\d{1,3}(?:\.\d{1,3})+\.?\s|[A-Z]\.\d{1,3}|[a-z][)）]|\d{1,2}[)）]|注\s*\d*\s*[:：]|示例\s*\d*\s*[:：]"
    r"|[表图]\s*[A-Z]?\.?\d+|附录\s*[A-Z](?![A-Za-z])|\[\d{1,3}\])"
)


@dataclass
class StandardInfo:
    code: str
    name: str = ""
    meta: dict = field(default_factory=dict)  # 写进 frontmatter 的 `standard:`

    @property
    def title(self) -> str:
        return f"{self.code} {self.name}" if self.name else ""


def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def _clean(line: str) -> str:
    s = _HEADING_MARK_RE.sub("", line)
    s = re.sub(r"^\s*(?:[-*+]\s+|>\s*)", "", s)
    return _BOLD_RE.sub("", s).strip()


def _first_page(lines: list[str]) -> list[str]:
    anchors = [i for i, ln in enumerate(lines) if _ANCHOR_RE.match(ln)]
    if anchors:
        hi = anchors[1] if len(anchors) > 1 else len(lines)
        return [ln for ln in lines[anchors[0] + 1 : hi] if ln.strip()]
    return [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("<!--")][:_FIRST_PAGE_FALLBACK_LINES]


def _code_match(text: str) -> re.Match[str] | None:
    return _CODE_RE.match(_nfkc(text).replace("　", " ").strip())


def _norm_code(raw: str) -> str:
    """标准号保留原件写法，只把代号与编号之间的空白规整为一个空格（「GB/T27025」→「GB/T 27025」）。"""
    m = re.match(r"^((?:JJ[FG]|[A-Z]{2}(?:/[TZ])?)(?:\s*JD)?)\s*(.+)$", raw.strip())
    if not m:
        return raw.strip()
    head = re.sub(r"\s*JD$", " JD", m.group(1))
    sep = "" if head.endswith("JD") else " "  # 「SF/Z JD0401002—2015」：JD 与编号之间不加空格
    tail = re.sub(r"\s*([—–\-－]+)\s*", r"\1", m.group(2).strip())  # 破折号两侧的空白是排版 / OCR 留下的
    return f"{head}{sep}{tail}"


def detect_standard(lines: list[str]) -> StandardInfo | None:
    """§1：第一页同时有标准号行与封面特征 → 标准文件；否则 None。"""
    page = [_clean(ln) for ln in _first_page(lines)]
    page = [p for p in page if p]
    code_idx = next((i for i, p in enumerate(page) if _code_match(p)), None)
    if code_idx is None:
        return None
    joined = "\n".join(page)
    cover = (
        any(_ICS_RE.match(_nfkc(p)) for p in page)
        or any(_COVER_TITLE_RE.match(re.sub(r"\s+", "", p)) for p in page)
        or (_ISSUED_RE.search(_nfkc(joined)) is not None and _EFFECTIVE_RE.search(_nfkc(joined)) is not None)
    )
    if not cover:
        return None
    m = _code_match(page[code_idx])
    assert m is not None
    # 标准号保留原件写法（全角破折号不改）：取原行到年份为止，去掉其后的「/ISO…」采标标识
    raw = re.match(r"^(.*?[—–\-－]+\s*[\d０-９]{4})", page[code_idx].strip())
    info = StandardInfo(code=_norm_code(raw.group(1) if raw else m.group("code")))
    info.name = _cover_name(page, code_idx)
    info.meta = _cover_meta(page, info.code, m.group("adopt"), info.name)
    return info


def _is_english(s: str) -> bool:
    letters = [ch for ch in s if ch.isalpha()]
    return bool(letters) and sum(1 for ch in letters if ch.isascii()) >= 0.6 * len(letters)


def _cover_name(page: list[str], code_idx: int) -> str:
    """标准号行（及「代替…」行）之后、第一个英文行 / 采标括注 / 发布日期行之前的中文标题行，按一行拼接。"""
    parts: list[str] = []
    for p in page[code_idx + 1 :]:
        q = _nfkc(p)
        if _REPLACES_RE.match(q.strip()) and not parts:
            continue
        if _is_english(p) or _ADOPTS_RE.match(q.strip()) or _ISSUED_RE.search(q) or _EFFECTIVE_RE.search(q):
            break
        if _code_match(p) or _COVER_TITLE_RE.match(re.sub(r"\s+", "", p)) or _ICS_RE.match(q):
            if parts:
                break
            continue
        if not _CJK_RE.search(p) or len(p) > _NAME_MAX_CHARS or p[-1] in _SENT_END:
            break
        parts.append(p.strip())
        if len(parts) >= 3:
            break
    return "　".join(parts)


def _date(m: re.Match[str] | None) -> str | None:
    if not m:
        return None
    y, mo, d = m.groups()
    return f"{y}-{int(mo):02d}-{int(d):02d}"


def _cover_meta(page: list[str], code: str, adopt: str | None, name: str = "") -> dict:
    """§2.1 决策P4.30.1-1：只写从封面原文抽到的键，抽不到就不写，不猜测。"""
    meta: dict = {"code": code}
    replaces: list[str] = []
    adopts = None
    for p in page:
        q = _nfkc(p).strip()
        m = _REPLACES_RE.match(q)
        if m:
            replaces += [_norm_code(x) for x in re.split(r"\s*[、,，;；]\s*", p.strip()[2:].strip()) if _code_match(x)]
        m2 = _ADOPTS_RE.match(q)
        if m2 and adopts is None:
            adopts = f"{m2.group(1).strip()}, {m2.group(2)}"
    if replaces:
        meta["replaces"] = replaces
    if adopts:
        meta["adopts"] = adopts
    elif adopt:
        meta["adopts"] = adopt.strip()
    joined = _nfkc("\n".join(page))
    issued, effective = _date(_ISSUED_RE.search(joined)), _date(_EFFECTIVE_RE.search(joined))
    if issued:
        meta["issued"] = issued
    if effective:
        meta["effective"] = effective
    # P4.30.2 §2.1：封面其余信息也写进 `standard:`，封面行才能在正文里删掉而不丢信息
    for p in page:
        kind, val = _cover_kind(p)
        if kind == "ics":
            ics, ccs = val
            meta.setdefault("ics", ics)
            if ccs:
                meta.setdefault("ccs", ccs)
        elif kind == "ccs":
            meta.setdefault("ccs", val)
        elif kind == "category":
            meta.setdefault("category", val)
    title_en = _cover_title_en(page)
    if title_en:
        meta["title_en"] = title_en
    issuer = _cover_issuer(page, name)
    if issuer:
        meta["issuer"] = issuer
    return meta


# ── 封面行（P4.30.2 §2.1）──────────────────────────────────────────────────────

_ICS_LINE_RE = re.compile(
    r"^ICS\s*(?P<ics>\d{2}\.\d{3}(?:\.\d{2})?(?:\s*[;；,，]?\s*\d{2}\.\d{3}(?:\.\d{2})?)*)"
    r"\s*(?:CCS\s*)?(?P<ccs>[A-Z]\s?\d{2})?$"
)
_CCS_LINE_RE = re.compile(r"^(?:CCS\s*)?(?P<ccs>[A-Z]\s?\d{2})$")
_LOGO_RE = re.compile(r"^(?:GB|GA|SF|JJ[FG]|RB)$")  # 封面左上角的代号徽标字
_ISSUER_RE = re.compile(r"^(?P<org>[一-鿿（）()]{2,40}?)发布$")  # 去空白后比：「中华人民共和国示例部 发 布」
_ORG_RE = re.compile(r"^[一-鿿（）()]{2,30}(?:总局|委员会|部|局|院|厅|署|办公室)$")
_URL_LIKE_RE = re.compile(r"(?:https?://|www\.|\b[\w-]+\.(?:com|net|org|cn|gov)\b)", re.IGNORECASE)
_DATES_ONLY_RE = re.compile(rf"^(?:\d{{4}}[{_DASH}]\d{{1,2}}[{_DASH}]\d{{1,2}}(?:发布|实施))+$")


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", _nfkc(s))


def _cover_kind(p: str) -> tuple[str | None, object]:
    """封面上一行（已 `_clean`）是哪种封面要素；认不出 → (None, None)。"""
    q = _nfkc(p).replace("　", " ").strip()
    sq = _squash(p)
    m = _ICS_LINE_RE.match(q)
    if m:
        ics = re.sub(r"\s*[;；,，]\s*|\s+", " ", m.group("ics")).strip()  # 「01.040;03.120」与「01.040 03.120」一样写
        return "ics", (ics, re.sub(r"\s+", "", m.group("ccs") or ""))
    m = _CCS_LINE_RE.match(q)
    if m:
        return "ccs", re.sub(r"\s+", "", m.group("ccs"))
    if _LOGO_RE.match(sq):
        return "logo", sq
    if _COVER_TITLE_RE.match(sq):
        return "category", sq
    if _code_match(p):
        return "code", None
    if _REPLACES_RE.match(q):
        return "replaces", None
    if _ADOPTS_RE.match(q):
        return "adopts", None
    if _DATES_ONLY_RE.match(sq):
        return "dates", None
    m = _ISSUER_RE.match(sq)
    if m and not re.search(r"\d", sq):
        return "issuer", m.group("org")
    if _ORG_RE.match(sq):
        return "org", sq
    # 网址（封面水印「www.….net」）不是英文名称：不算 english，免得被拼进 title_en 再从正文删掉
    if _is_english(p) and not re.search(r"[一-鿿]", p) and not _URL_LIKE_RE.search(q):
        return "english", q
    return None, None


def _cover_title_en_parts(page: list[str]) -> list[str]:
    """英文名称各行：标准号行之后第一段连续的英文行（长名称常被排成两三行）。
    标准号行之前的英文（封面顶部的英文类别名等）不是名称。"""
    code_idx = next((n for n, p in enumerate(page) if _code_match(p)), -1)
    parts: list[str] = []
    for p in page[code_idx + 1 :]:
        kind, val = _cover_kind(p)
        if kind == "english":
            parts.append(str(val))
        elif parts:
            break
    return parts


def _title_en_run(page: list[str], title_en: str) -> set[str]:
    """封面上拼成 `title_en` 的那一段连续英文行（去空白后的行文本）；找不到 → 空集。
    不靠标准号行定位：删封面时标准号行可能已被当页眉删掉，那样会把号行之前的英文（类别英文名）当名称。"""
    if not title_en:
        return set()
    runs: list[list[str]] = [[]]
    for p in page:
        kind, val = _cover_kind(p)
        if kind == "english":
            runs[-1].append(str(val))
        elif runs[-1]:
            runs.append([])
    for run in runs:
        if run and re.sub(r"\s+", " ", " ".join(run)).strip() == title_en:
            return {_squash(x) for x in run}
    return set()


def _cover_title_en(page: list[str]) -> str:
    """英文名称：_cover_title_en_parts 按一行拼接。"""
    return re.sub(r"\s+", " ", " ".join(_cover_title_en_parts(page))).strip()


def _cover_issuer(page: list[str], name: str = "") -> list[str]:
    """发布机关：「××发布」行，连同紧挨着它的机关名行（「国家市场监督管理总局 / 国家标准化管理委员会 发布」）。"""
    kinds = [_cover_kind(p) for p in page]
    sq_name = _squash(name)
    # 取最后一个「××发布」行：发布机关在封面最下方；名称里带「发布」的行（「互联网信息发布」）也会形如「××发布」，
    # 发布机关行另起一行「发布」（认不出「××发布」）时最后一个就是名称行，所以名称里的行不算
    at = next(
        (
            n
            for n in range(len(kinds) - 1, -1, -1)
            if kinds[n][0] == "issuer" and not (sq_name and _squash(page[n]) in sq_name)
        ),
        None,
    )
    if at is None:
        return []
    out = [str(kinds[at][1])]
    n = at - 1
    while n >= 0 and kinds[n][0] == "org":
        out.insert(0, str(kinds[n][1]))
        n -= 1
    n = at + 1
    while n < len(kinds) and kinds[n][0] == "org":
        out.append(str(kinds[n][1]))
        n += 1
    return out


# ── 行级预处理（§2.2 / §2.4 / §2.5） ────────────────────────────────────────


def _mark(line: str) -> str:
    m = _HEADING_MARK_RE.match(line)
    return m.group(1).strip() + " " if m else ""


def _is_structural(line: str) -> bool:
    """分页锚点、表格、列表、图片、HTML、引用：合并到此为止。"""
    s = line.strip()
    return bool(
        _ANCHOR_RE.match(s) or s.startswith(("|", "!", "<", ">")) or re.match(r"^(?:[-*+]|\d{1,3}[.)])\s+", s)
    )


def _next_nonblank(lines: list[str], i: int, limit: int) -> list[int]:
    out: list[int] = []
    k = i + 1
    while k < len(lines) and len(out) < limit:
        if lines[k].strip():
            out.append(k)
        k += 1
    return out


def _merge_appendices(lines: list[str], ops: list[tuple[str, str]]) -> list[str]:
    drop: set[int] = set()
    for i, line in enumerate(lines):
        if i in drop or _is_structural(line):
            continue
        label = _clean(line)
        m = _APPENDIX_LABEL_RE.match(_nfkc(label))
        if not m:
            continue
        parts = [label]
        has_paren = m.group("paren") is not None
        has_title = False
        for k in _next_nonblank(lines, i, _APPENDIX_LOOKAHEAD):
            if _is_structural(lines[k]):
                break
            s = _clean(lines[k])
            if not s:  # 只剩标记的行（「## 」「****」）：合并到此为止
                break
            if not has_paren and not has_title and _APPENDIX_PAREN_RE.match(_nfkc(s)):
                parts.append(s)
                has_paren = True
                drop.add(k)
                continue
            if (
                not has_title
                and len(s) <= _APPENDIX_TITLE_MAX
                and s[-1] not in _SENT_END
                and not _ANY_NUMBER_START_RE.match(_nfkc(s))
                and not _APPENDIX_LABEL_RE.match(_nfkc(s))
            ):
                parts.append(s)
                has_title = True
                drop.add(k)
            break
        if len(parts) > 1:
            lines[i] = _mark(line) + " ".join(parts)
            ops.append(("std_appendix", lines[i].lstrip("# ").strip()))
    return _drop(lines, drop)


def _terms_ranges(lines: list[str]) -> list[tuple[int, int]]:
    """「N 术语和定义」这一章的行范围：到下一个顶层条款（编号不同的单级数字）/ 附录 / 参考文献为止。
    起止行须是标题行或短的独立行，正文里提到「术语和定义」的句子不算。
    可能不止一处：目次里页码另起一行时，目次条目「3 术语和定义」本身也像章标题——全部返回，正文那一章不被它挡住。"""
    out: list[tuple[int, int]] = []
    start: int | None = None
    top = 0
    for i, line in enumerate(lines):
        s = _nfkc(_clean(line))
        if not s:
            continue
        short = bool(_mark(line)) or len(s) <= 30
        if start is None:
            m = _TERMS_CHAPTER_RE.match(re.sub(r"\s+", "", s))
            if m and short:
                start, top = i, int(m.group(1))
            continue
        m2 = _TOP_CLAUSE_RE.match(s)
        ends = (m2 is not None and int(m2.group(1)) != top) or re.match(r"^(?:附录\s*[A-Z]|参考文献|索引)", s)
        if ends and short:
            out.append((start, i))
            start = None
            m = _TERMS_CHAPTER_RE.match(re.sub(r"\s+", "", s))
            if m:  # 结束行本身就是下一处「术语和定义」
                start, top = i, int(m.group(1))
    if start is not None:
        out.append((start, len(lines)))
    return out


def _merge_terms(lines: list[str], ops: list[tuple[str, str]]) -> list[str]:
    drop: set[int] = set()
    for lo, hi in _terms_ranges(lines):
        _merge_terms_in(lines, lo, hi, drop, ops)
    return _drop(lines, drop)


def _merge_terms_in(lines: list[str], lo: int, hi: int, drop: set[int], ops: list[tuple[str, str]]) -> None:
    for i in range(lo + 1, hi):
        if i in drop:
            continue
        num = _nfkc(_clean(lines[i]))
        if not _NUM_ONLY_RE.match(num):
            continue
        nxt = _next_nonblank(lines, i, 1)
        if not nxt or nxt[0] >= hi or _is_structural(lines[nxt[0]]):
            continue
        k = nxt[0]
        term = _clean(lines[k])
        if not term or len(term) > _TERM_MAX_CHARS or term[-1] in _SENT_END or _ANY_NUMBER_START_RE.match(_nfkc(term)):
            continue
        lines[i] = _mark(lines[i]) + f"{_clean(lines[i])} {term}"
        drop.add(k)
        ops.append(("std_term", f"{_clean(lines[i])}"))


def _requirement_like(rest: str) -> bool:
    """编号后的文字像一句要求（含情态词且长于 _UNTITLED_MIN_CHARS 字），而不是条标题。"""
    if len(rest) <= _UNTITLED_MIN_CHARS or _TERM_TAIL_RE.match(rest) or _CODE_TAIL_RE.search(rest):
        return False
    return bool(_SHALL_RE.search(_NON_MODAL_RE.sub("", rest)))


def _demote_untitled(lines: list[str], ops: list[tuple[str, str]]) -> list[str]:
    """无标题条：编号后直接是要求的标题行 → 去标题标记作正文（目次里有的，按目录定层级时会再提回标题）。"""
    for i, line in enumerate(lines):
        if not _HEADING_MARK_RE.match(line):
            continue
        s = _clean(line)
        m = _CLAUSE_RE.match(_nfkc(s))
        if not m:
            continue
        rest = m.group("rest").strip()
        if not rest:
            continue
        if rest[-1] in "：:。；;" or _requirement_like(rest):
            lines[i] = s
            ops.append(("std_clause", s[:40]))
    return lines


# ── 去冗余（P4.30.2）────────────────────────────────────────────────────────────

# 版权页的出版标记：一页里命中 ≥ _IMPRINT_MIN_MARKS 个不同的才算。「印刷」「网址」正文里也会出现，不在此列
_IMPRINT_MARKS = ("版权专有", "侵权必究", "书号", "出版发行", "开本", "印张", "定价", "服务热线", "正版服务", "举报电话")
_IMPRINT_MIN_MARKS = 3
_FIXED_SPACED = ("前言", "引言", "目次", "目录", "参考文献", "索引")
_APPENDIX_SPACED_RE = re.compile(r"^附\s+录\s*(?=[A-Z](?![A-Za-z]))")
# 目次条目尾部的点引导线与页码：「1 范围.... 1」「前言 …… Ⅰ」。页码只认数字与罗马数字，
# 「Nd-YAG laser .... 3.3.49」这类索引条目（指向条号）不动
_TOC_LEADER_RE = re.compile(
    r"^(?P<head>\s*(?:[-*+]\s+)?)(?P<text>\S.*?)\s*(?:\.{2,}|…+|·{2,}|．{2,})\s*"
    r"(?P<page>[IVXivxⅠ-Ⅻ]{1,6}|\d{1,4})\s*$"
)


def _page_spans(lines: list[str]) -> list[tuple[int, int]]:
    """各页 (锚点行, 下一锚点行或文末)。"""
    anchors = [i for i, ln in enumerate(lines) if _ANCHOR_RE.match(ln)]
    return [(a, anchors[n + 1] if n + 1 < len(anchors) else len(lines)) for n, a in enumerate(anchors)]


def _drop(lines: list[str], drop: set[int]) -> list[str]:
    """删掉命中行；被删行两侧的空行合成一行（只动删除点附近，别处的连续空行不碰，如代码块里的）。"""
    out: list[str] = []
    dropped = False  # 上一个非空行之后删过行
    for n, ln in enumerate(lines):
        if n in drop:
            dropped = True
            continue
        if not ln.strip():
            if dropped and out and not out[-1].strip():
                continue
        else:
            dropped = False
        out.append(ln)
    return out


_FENCE_LINE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")


def _fenced(lines: list[str]) -> set[int]:
    """围栏代码块里的行（含围栏线）：改字的规则不碰代码。"""
    out: set[int] = set()
    mark = ""
    for i, ln in enumerate(lines):
        m = _FENCE_LINE_RE.match(ln)
        if mark:
            out.add(i)
            if m and m.group(1)[0] == mark[0] and len(m.group(1)) >= len(mark) and not ln.strip().strip(mark[0]):
                mark = ""
        elif m:
            out.add(i)
            mark = m.group(1)
    return out


def _respace_fixed(lines: list[str], ops: list[tuple[str, str]]) -> list[str]:
    """§2.4：固定要素标题被排版拆开的空格去掉（「前 言」「参 考 文 献」「附 录 A」）。只动这几个词。"""
    fenced = _fenced(lines)
    for i, line in enumerate(lines):
        if i in fenced or _is_structural(line):
            continue
        s = _clean(line)
        if not s or not re.search(r"[一-鿿]\s+[一-鿿]", s[:8]):
            continue
        sq = _squash(s)
        # 在原行上替换，不用 `_clean` 后的文本重建：加粗等行内标记原样保留（「**附 录 A**（规范性）」）
        if sq in _FIXED_SPACED:
            new = re.sub(r"\s*".join(map(re.escape, sq)), sq, line, count=1)
        elif _APPENDIX_SPACED_RE.match(s):
            new = re.sub(r"附\s+录\s*(?=[A-Z](?![A-Za-z]))", "附录", line, count=1)
        else:
            continue
        if new == line:  # 行内标记夹在字间（「**参** 考 文 献」），原行替换不到：不改也不记
            continue
        lines[i] = new
        ops.append(("std_respace", _clean(lines[i])[:20]))
    return lines


_FRONT_RE = re.compile(r"^(\s{0,3}#{1,6}\s+)前\s*$")
# 条款号点后多一个空格：「10. 14.1」「C. 3.2」「A. 1」。数字那一支右边须是多级编号且后跟空白（「3. 3.5倍」不算）
_SPACED_NO_RE = re.compile(
    r"^(?P<mark>\s{0,3}#{1,6}\s+)?(?P<no>(?P<head>[A-H])\. (?P<tail>\d{1,3}(?:\.\d{1,3})*)(?=[\s一-鿿]|$)"
    r"|(?P<nhead>\d{1,3})\. (?P<ntail>\d{1,3}(?:\.\d{1,3})+)(?=\s|$))"
)


def _clause_head(line: str) -> str | None:
    """行首的多级条款号：数字条款「10.14.1」（后须空白）、附录条款「A.1」（后可直接跟汉字）。"""
    n = re.match(
        r"^(?:\s{0,3}#{1,6}\s+)?(\d{1,3}(?:\.\d{1,3})+(?=\s|$)|[A-Z](?:\.\d{1,3})+(?=[\s一-鿿]|$))",
        _nfkc(_clean(line)),
    )
    return n.group(1) if n else None


def _follows(a: str | None, b: str) -> bool:
    """b 按顺序接在 a 之后：b 是 a 的第一个下级（a.1），或 a 的同级下一条（末位加 1）。"""
    if a is None:
        return False
    if b == f"{a}.1":
        return True
    ap, _, al = a.rpartition(".")
    bp, _, bl = b.rpartition(".")
    return bool(ap) and ap == bp and int(bl) == int(al) + 1


def _fix_ocr_numbers(lines: list[str], ops: list[tuple[str, str]]) -> list[str]:
    """§2.8：OCR 认错的两种编号写法。
    - 标题「## 前」→「## 前言」（「言」字漏识别）；
    - 行首条款号点后多一个空格 → 去掉。要有旁证，否则不改：
      附录条款（「A. 1」）文中要有「附录A」；数字条款（「10. 14.1」）前后都要按顺序接得上：合成编号接在前一个
      多级条款号之后（前一条是上级 10.14 时末位须为 1，是同级 10.14.3 时末位须是它加 1），后一个条款号也须接在
      合成编号之后（它的同级下一条或第一个下级）。列项「3. 3.5 倍」即使碰巧接上前一条 3.3.4，后面也不会紧跟
      3.3.6 / 3.3.5.1，不会被误并；处在一节末尾的真错误因此漏修，漏修只少修一处，误并却静默改了正文。"""
    appendices = {m.group(1) for ln in lines if (m := re.match(r"^附录\s*([A-Z])", _squash(_clean(ln))))}

    def clause_no(line: str) -> str | None:
        """行首的多级条款号；点后多空格的数字条款按合成后的编号算（后一条可能也被拆开）。"""
        m = _SPACED_NO_RE.match(line)
        if m and m.group("nhead"):
            return f"{m.group('nhead')}.{m.group('ntail')}"
        if m and m.group("head"):
            return f"{m.group('head')}.{m.group('tail')}"
        return _clause_head(line)

    fenced = _fenced(lines)
    nos = [None if n in fenced else clause_no(ln) for n, ln in enumerate(lines)]
    prev: str | None = None  # 紧挨在前的多级条款号
    for i, line in enumerate(lines):
        if i in fenced:
            continue
        m = _FRONT_RE.match(line)
        if m:
            lines[i] = m.group(1) + "前言"
            ops.append(("std_ocr_fix", "前 → 前言"))
            continue
        m = _SPACED_NO_RE.match(line)
        joined: str | None = None
        if m and m.group("head") and m.group("head") in appendices:
            # 附录条款：标题行有附录即可；正文行还要顺序旁证（接在前一条之后，或是 A.1 且后一条接得上），
            # 否则选项列项「A. 10 个样本」会被并成「A.10」
            cand = f"{m.group('head')}.{m.group('tail')}"
            nxt = next((n for n in nos[i + 1 :] if n), None)
            if m.group("mark") or _follows(prev, cand) or (
                cand == f"{m.group('head')}.1" and nxt is not None and _follows(cand, nxt)
            ):
                joined = cand
        elif m and m.group("nhead"):
            cand = f"{m.group('nhead')}.{m.group('ntail')}"
            nxt = next((n for n in nos[i + 1 :] if n), None)
            if _follows(prev, cand) and nxt is not None and _follows(cand, nxt):
                joined = cand
        if joined:
            lines[i] = (m.group("mark") or "") + joined + line[m.end("no") :]
            ops.append(("std_ocr_fix", f"{m.group('no')} → {joined}"))
        no = _clause_head(lines[i])
        if no:
            prev = no
    return lines


_CODE_HEAD_RE = re.compile(r"^(.*?[—–\-－]+\s*[\d０-９]{4})")  # 标准号行到年份为止（同 detect_standard）


def _replaces_covered(p: str, replaces: list[str]) -> bool:
    parts = [x for x in re.split(r"\s*[、,，;；]\s*", p.strip()[2:].strip()) if x]
    return bool(parts) and all(_code_match(x) and _norm_code(x) in replaces for x in parts)


def _adopts_value(p: str) -> str | None:
    """采标括注行抽出的值，写法同 _cover_meta 的 `adopts`。"""
    m = _ADOPTS_RE.match(_nfkc(p).strip())
    return f"{m.group(1).strip()}, {m.group(2)}" if m else None


def _strip_cover(lines: list[str], info: StandardInfo, ops: list[tuple[str, str]]) -> list[str]:
    """§2.1：封面页上已写进 `standard:` / `title` 的行删掉；认不出的行、图片一律保留。
    标准名称没取到（title 退回通用规则）时封面是名称的唯一出处，整页不动。"""
    spans = _page_spans(lines)
    if not spans or not info.name:
        return lines
    lo, hi = spans[0]
    meta = info.meta
    name = _squash(info.name)
    dates = {meta.get("issued"), meta.get("effective")}
    issuers = set(meta.get("issuer") or [])
    cover_page = [p for p in (_clean(lines[k]) for k in range(lo + 1, hi)) if p]
    en_parts = _title_en_run(cover_page, meta.get("title_en") or "")
    drop: set[int] = set()
    for i in range(lo + 1, hi):
        if not lines[i].strip() or _is_structural(lines[i]):
            continue
        p = _clean(lines[i])
        if not p:
            continue
        kind, val = _cover_kind(p)
        sq = _squash(p)
        covered = {
            # 只删值与 frontmatter 一致的行：封面上第二行不同的 ICS / CCS 没写进去（setdefault 取第一个）
            "ics": isinstance(val, tuple) and val[0] == meta.get("ics") and (not val[1] or val[1] == meta.get("ccs")),
            "ccs": val == meta.get("ccs"),
            "logo": True,
            "category": meta.get("category") == sq,
            # 只删本标准的标准号行；封面上别的标准号（联合编号等）没写进 frontmatter，保留
            "code": _squash(_CODE_HEAD_RE.match(p.strip()).group(1)) == _squash(meta.get("code", ""))
            if _CODE_HEAD_RE.match(p.strip())
            else False,
            # 「代替」行里每个标准号都写进了 `replaces` 才删；认不出的号（写法不规整）只在原文里有
            "replaces": _replaces_covered(p, meta.get("replaces") or []),
            # 只删与 `adopts` 相同的采标括注：封面上第二条采标括注没写进去（_cover_meta 只取第一条）
            "adopts": _adopts_value(p) == meta.get("adopts"),
            "dates": all(_date(m) in dates for m in re.finditer(rf"(\d{{4}})[{_DASH}](\d{{1,2}})[{_DASH}](\d{{1,2}})", sq)),
            "issuer": val in issuers,
            "org": val in issuers,
            "english": _squash(str(val)) in en_parts,  # 只删拼进 title_en 的那几行（整行比，不按子串）
        }.get(kind or "", False)
        # 名称行也可能被认成「××发布」/ 机关名形态（「互联网信息发布」），按名称再核一次
        if not covered and kind in (None, "issuer", "org") and len(sq) >= 2 and sq in name:  # 中文名称行（拆成两行的各取一段）
            covered = True
        if covered:
            drop.add(i)
    if drop:
        ops.append(("std_cover", f"{len(drop)} 行"))
    return _drop(lines, drop)


# 本标准号页眉（§2.9）：比较时去掉空白与各种破折号（OCR 把「—」认成「--」「——」「— —」），行尾 Word 书签锚点不算
_CODE_KEY_DROP_RE = re.compile(r"[\s—–\-－‐‑_]+")
_BOOKMARK_TAIL_RE = re.compile(r"\s*<a\s+id=\"[^\"]*\"\s*>\s*</a>\s*$")


def _code_key(s: str) -> str:
    return _CODE_KEY_DROP_RE.sub("", _nfkc(s)).upper()


def _strip_code_headers(lines: list[str], info: StandardInfo, ops: list[tuple[str, str]]) -> list[str]:
    """§2.9：正文里单独成行、内容恰为本标准编号的行是页眉，删掉（编号已在 `standard.code`）。

    标题形式（「## GB/T 12345—2020」）、加粗、行尾带 Word 书签锚点的也认。通用页眉规则要求同一行出现在
    全书 ≥30% 的页上，短标准凑不够，这条不看次数：本标准号单独成行在正文里没有别的用处。
    不动：封面页（第一页；没有分页锚点时是第一处出现）、代码块、表格行、别的标准号、编号后还跟着文字的行
    （规范性引用文件条目「GB/T 12345—2020 示例要求」）。"""
    key = _code_key(info.code)
    if not key:
        return lines
    spans = _page_spans(lines)
    cover_hi = spans[0][1] if spans else 0
    fenced = _fenced(lines)
    skip_first = not spans
    drop: set[int] = set()
    for i in range(cover_hi, len(lines)):
        if i in fenced or "|" in lines[i]:
            continue
        s = _clean(_BOOKMARK_TAIL_RE.sub("", lines[i]))
        if not s or _code_key(s) != key:
            continue
        if skip_first:
            skip_first = False
            continue
        drop.add(i)
    if drop:
        ops.append(("std_header", f"{len(drop)} 行"))
    return _drop(lines, drop)


def _imprint_marks(lines: list[str], idxs: list[int]) -> list[str]:
    """这几行里出现的不同出版标记（按 _IMPRINT_MARKS 顺序）。逐行找，不把行拼起来找：拼接会凑出跨行的假标记
    （「…公开」+「本标准…」→「开本」，「…确定」+「价格…」→「定价」）。"""
    sq = [_squash(lines[k]) for k in idxs]
    return [m for m in _IMPRINT_MARKS if any(m in t for t in sq)]


# 版权页上的出版信息（出版标记之外）：出版社地址、电话、网址、版次印次、条码说明等。「印刷」单独不算（正文里有「印刷文件」）
_IMPRINT_WORD_RE = re.compile(
    r"出版社|出版发行|印刷厂|经销|书号|定价|版权|侵权|热线|电话|网址|www\.|邮政编码|邮编|总编室|发行中心|读者服务部"
    r"|印装差错|正版服务|扫一扫|开本|印张|字数|打印日期|ISBN|第[一二三四五六七八九十\d]+(?:版|次印刷)"
    r"|(?:北京|上海|天津|重庆|[省市区县])[^，。,]{0,14}[街路道]\S{0,10}?[\d甲乙]+号",
    re.IGNORECASE,
)
# 版权页顶上重复的类别行与发布行里的固定词
_IMPRINT_CATEGORY_RE = re.compile(
    r"中华人民共和国(?:公安部|国家市场监督管理总局|司法部)?|国家市场监督管理总局|国家标准化管理委员会"
    r"|(?:公共安全|司法|计量|卫生|电子|公共安全行业)?(?:行业|国家|地方)?标准(?:化指导性技术文件)?|公共安全|发布"
)
# 标准号（含 OCR 认坏的「00/T 0000 0000」「CA/T 0000 0000」）
_IMPRINT_CODE_RE = re.compile(
    r"[A-Z0-9]{1,3}(?:/[A-Z0-9])?[\s-]*\d{2,6}(?:\s*\.\s*\d{1,3})*\s*[-—–‐‑\s]+\s*\d{2,4}"
    r"(?:\s*/\s*[A-Z/]+\s*[\d.:\s]*)?"
)
_IMPRINT_NOISE_RE = re.compile(r"^(?:[\\*©•\s]*|\[no ?text(?: detected)?\]|[\d\s\-—–·.()（）]{1,20})$", re.IGNORECASE)


_IMPRINT_DATE_RE = re.compile(r"\d{4}\s*[-—–年]\s*\d{1,2}\s*[-—–月]\s*\d{1,2}\s*日?\s*(?:实施|发布)?")
_CJK_ONLY_RE = re.compile(r"[^\u4e00-\u9fff]")


def _imprint_line(s: str, name: str) -> bool:
    """这一行像版权页上的内容：出版信息、单独的标准号、重复的类别 / 标准名称、条码页的符号。

    名称只比汉字（α、′、上标在封面和版权页上写法常不同），相似度 ≥ 0.8 即算（版权页印「示例检验技术规程」、
    封面是「示例检验规程」）。类别词只从行首剥，名称里的「标准」二字不动。"""
    t = _nfkc(s).strip()
    if t.startswith(("|", "<")):  # 表格行、HTML：正文末页的表（表里的名称会和标准名称撞上）
        return False
    # 以句末标点结尾的句子、条款号开头的行（出版类标准的术语条目「3.1 书号」）是正文，哪怕讲到书号、定价
    # 参考文献条目「[3] …. 北京: 示例出版社, 2015.」常以半角点结尾、带「出版社」，也是正文；不带「[n]」编号的
    # 条目靠文献类型标识（GB/T 7714 的「[M]」「[J]」「[S]」「[EB/OL]」）认
    # 带标题标记的章标题「## 6 定价规则」也是正文（不带标记的「2 GB/T 12345-2020」是版权页上的页码 + 标准号，照收）
    # 标准的列项「a) 书号」「1) 定价」「——开本」也是正文（出版类标准逐项列版权页该载明什么）
    if (
        t[-1] in "。!?;"
        or re.match(r"^(?:[a-z]|\d{1,2})\)\s*\S", t)
        or t.startswith("——")
        or re.match(r"^\[\d{1,3}\]", t)
        or re.search(r"\[(?:M|J|S|C|D|R|N|G|P|Z|DB|CP|EB|A)(?:/(?:OL|CD|MT|DK))?\]", t)
        or re.match(r"^(?:#{1,6}\s+)?(?:\d{1,3}(?:\.\d{1,3})+|[A-Z]\.\d{1,3}(?:\.\d{1,3})*)\s", t)
        or re.match(r"^#{1,6}\s+(?:\d{1,3}|[A-Z])\s", t)
    ):
        return False
    if _IMPRINT_NOISE_RE.match(t):
        return True
    sq = _squash(t)
    if any(m in sq for m in _IMPRINT_MARKS) or _IMPRINT_WORD_RE.search(sq):
        return True
    # 先剥日期再剥标准号：「2018-09-26」的前半截长得像标准号
    rest, n_code = _IMPRINT_CODE_RE.subn(" ", _IMPRINT_DATE_RE.sub(" ", t.lstrip("#$ ").replace("$$", "")))
    rest = _squash(rest).strip("*\\•·0123456789")
    n_cat = 0
    while (m := _IMPRINT_CATEGORY_RE.match(rest)) and m.end():
        rest, n_cat = rest[m.end() :], n_cat + 1
    if not rest.strip("*\\•·0123456789"):
        return True
    if n_cat and n_code:  # 「类别 + 名称 + 标准号」连成一行：版权页顶上的标题块，名称没取到也认得出
        return True
    cjk, ncjk = _CJK_ONLY_RE.sub("", rest), _CJK_ONLY_RE.sub("", name)
    if len(cjk) < 2 or not ncjk:
        return False
    return cjk in ncjk or difflib.SequenceMatcher(None, cjk, ncjk).ratio() >= 0.8


# 整行图片：Markdown「![…](…)」与 HTML「<img …>」（条码、二维码图有时以 HTML 输出）
_IMAGE_LINE_RE = re.compile(r"^\s*(?:!\[|<img\b)", re.IGNORECASE)


def _strip_imprint(lines: list[str], ops: list[tuple[str, str]], name: str = "") -> list[str]:
    """§2.2：版权页（出版社、书号、版权声明）删除，只留分页锚点。

    从页尾往回取「版权页段」：只收像版权页的行（`_imprint_line`：出版信息、单独的标准号、版权页顶上重复的
    类别与标准名称、条码页符号），遇到别的行即停——白名单，不是黑名单：正文末页上不以句号结尾的正文、
    图表题、索引条目、参考文献，不必一类类列出来。图片只在它上面到页首都没有别的正文时才收（版权页顶上的
    徽标）。转换器有时把版权页并进正文末页，这样只截掉页尾那一段；段内须有 ≥ _IMPRINT_MIN_MARKS 个
    不同的出版标记，否则一行不删。"""
    name = _squash(_nfkc(name))
    drop: set[int] = set()
    for a, hi in _page_spans(lines):
        body = [k for k in range(a + 1, hi) if lines[k].strip()]
        if len(_imprint_marks(lines, body)) < _IMPRINT_MIN_MARKS:
            continue
        like = {k: _imprint_line(lines[k], name) for k in body}
        tail: list[int] = []
        for k in reversed(body):
            if _IMAGE_LINE_RE.match(_nfkc(lines[k])):
                if not all(like[j] or _IMAGE_LINE_RE.match(_nfkc(lines[j])) for j in body if j < k):
                    break
            elif not like[k]:
                break
            tail.append(k)
        marks = _imprint_marks(lines, tail)
        if len(marks) < _IMPRINT_MIN_MARKS:
            ops.append(("std_imprint_kept", f"{lines[a].strip()} 这一页的出版标记夹在正文里"))
            continue
        drop.update(tail)
        ops.append(("std_imprint", "、".join(marks[:3]) + ("" if len(tail) == len(body) else "（页尾）")))
    return _drop(lines, drop)


# 目次条目的样子：章条号、附录、前言 / 引言 / 参考文献 / 索引、图表号开头。实际库 2344 条带引导线的目次条目全部合这个样子
_TOC_ENTRY_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:#{1,6}\s+)?(?:\d{1,3}(?:\.\d{1,3})*(?=[\s\u4e00-\u9fff])|[A-Z](?:\.\d{1,3})+"
    r"|附\s*[录件]|前\s*言|引\s*言|参\s*考\s*文\s*献|索\s*引|[图表]\s*[A-Z]?\.?\d|编制说明|术语"
    r"|Foreword|Introduction|Bibliography|Annex|Index)"
)
# 目次区里可以夹着的非条目行：续页标题「目次（续）」、单独的页码、图片
_TOC_FILLER_RE = re.compile(r"^\s*(?:#{1,6}\s+)?(?:目\s*[次录].{0,6}|[IVXivxⅠ-Ⅻ]{1,6}|\d{1,4}|!\[.*)\s*$")


def strip_toc_leaders(lines: list[str], *, region: set[int] | None = None) -> tuple[list[str], int]:
    """§2.5：目次条目去掉点引导线与页码。须在按目录定层级**之后**做（定层级要靠条目页码定位正文）。

    只动目次区，目次区用白名单界定：从「目次 / 目录」标题行起，只要行长得像目次条目（`_TOC_ENTRY_RE`）或是
    续页标题、单独页码、图片就还在目次里；遇到别的非空行（正文段落、正文里「编号依次为 1、2……10」）即结束。
    另有两种结束：不带引导线的标题行（正文开始），以及不带标题标记、重复了已见条目的行（正文章标题
    「1 范围」没排成标题）。写成标题行的条目不去引导线（标题行不动），但照样登记。
    固定要素条目「前 言 …… Ⅰ」去引导线时一并去空格（`_respace_fixed` 在定层级前跑，那时引导线还在，认不出）。
    `region` 给出时，目次区里的非空行（条目、续页标题、单独成行的条目页码）的行号加进去，供接句跳过。"""
    n = 0
    out = list(lines)
    in_toc = False
    entries: set[str] = set()  # 本目次区已见的条目文字（去引导线与页码后）
    for i, line in enumerate(out):
        if _squash(_clean(line)) in ("目次", "目录"):
            in_toc = True
            entries = set()
            continue
        if not in_toc or not line.strip() or _ANCHOR_RE.match(line):
            continue
        m = _TOC_LEADER_RE.match(line)
        heading = bool(_HEADING_MARK_RE.match(line))
        probe = _BOLD_RE.sub("", line)  # 加粗的条目「**前言** …… Ⅰ」、续页标题「**目次（续）**」也认
        if _TOC_FILLER_RE.match(probe):
            if region is not None:
                region.add(i)
            continue
        if not _TOC_ENTRY_RE.match(probe) or (heading and not m):
            in_toc = False
            continue
        if not m:
            if _squash(_clean(line)) in entries:  # 正文章标题「1 范围」没排成标题，重复了目次条目
                in_toc = False
            elif region is not None:
                region.add(i)
            continue
        if region is not None:
            region.add(i)
        if heading:
            entries.add(_squash(_clean(m.group("text"))))
            continue
        text = m.group("text")
        sq = _squash(_clean(text))
        if sq in _FIXED_SPACED:
            text = re.sub(r"\s*".join(map(re.escape, sq)), sq, text, count=1)
        out[i] = m.group("head") + text
        entries.add(_squash(_clean(out[i])))
        n += 1
    return out, n


def drop_empty_pages(lines: list[str]) -> tuple[list[str], int]:
    """§2.6：整页没有内容（空白页、封二，或封面 / 版权页删空后）的分页锚点去掉。"""
    drop = {a for a, hi in _page_spans(lines) if not any(lines[k].strip() for k in range(a + 1, hi))}
    return (_drop(lines, drop) if drop else list(lines)), len(drop)


_CELL_ROW_RE = re.compile(r"^\s*\|([^|]+)\|\s*$")
_CELL_SEP_RE = re.compile(r"^\s*\|\s*:?-{3,}:?\s*\|\s*$")
_TABLE_ROW_RE = re.compile(r"^\s*\|")
_CELL_WATERMARK_MAX = 40  # 水印单元格去空白后的字数上限


def _strip_cell_watermarks(lines: list[str], ops: list[tuple[str, str]]) -> list[str]:
    """删跨页重复的**单格表**水印：`| 某局 专用 |` + `| --- |`，且它是所在页唯一的内容。

    扫描件的页面水印被 MinerU 认成只有一个格的表格，独占一页（实测一库约 2,000 处，同一句话逐页重复）。
    只删「独占一页」且同一文字在 ≥2 页上都这样出现的：与正文同页的单格表可能是解析器认成表格的重复表注
    （「单位为毫米」）或框注，不动；只出现一次的不动；没有分页锚点（判断不了是否独占一页）时不动。代码块里的不算。
    删后变空的页由 `drop_empty_pages` 去锚点。
    """
    fenced = _fenced(lines)
    spans = _page_spans(lines)

    if not spans:
        return lines

    def page_of(i: int) -> int:
        for n, (lo, hi) in enumerate(spans):
            if lo <= i < hi:
                return n
        return -1

    def alone(i: int) -> bool:
        """第 i、i+1 两行之外，所在页（锚点之后）全是空行。"""
        n = page_of(i)
        if n < 0:
            return False
        lo, hi = spans[n]
        return all(not lines[k].strip() for k in range(lo + 1, hi) if k not in (i, i + 1))

    found: dict[str, list[int]] = {}
    for i in range(len(lines) - 1):
        if i in fenced or i + 1 in fenced:
            continue
        m = _CELL_ROW_RE.match(lines[i])
        if not m or not _CELL_SEP_RE.match(lines[i + 1]):
            continue
        if (i > 0 and _TABLE_ROW_RE.match(lines[i - 1])) or (i + 2 < len(lines) and _TABLE_ROW_RE.match(lines[i + 2])):
            continue  # 多行表格的一部分
        text = re.sub(r"\s+", " ", m.group(1)).strip()
        if text and len(re.sub(r"\s+", "", text)) <= _CELL_WATERMARK_MAX and alone(i):
            found.setdefault(text, []).append(i)
    drop: set[int] = set()
    for text, idxs in found.items():
        if len({page_of(i) for i in idxs}) < 2:
            continue
        for i in idxs:
            drop.update((i, i + 1))
        ops.append(("std_cell_watermark", f"{len(idxs)} 处：{text}"))
    return _drop(lines, drop)


def preprocess(lines: list[str], info: StandardInfo | None = None) -> tuple[list[str], list[tuple[str, str]]]:
    """§2.2 / §2.4 / §2.5 的行级预处理（P4.30.1），连同 P4.30.2 的封面、版权页、固定要素空格。
    `info` 给出时才删封面（要用它核对哪些行已写进 frontmatter）。返回 (新行, [(操作种类, 文本)])。"""
    ops: list[tuple[str, str]] = []
    lines = list(lines)
    if info is not None:
        lines = _strip_cover(lines, info, ops)
        lines = _strip_code_headers(lines, info, ops)
    lines = _strip_imprint(lines, ops, info.name if info is not None else "")
    lines = _strip_cell_watermarks(lines, ops)
    lines = _respace_fixed(lines, ops)  # 在编号修正之前：「附 录 A」先合成「附录A」，「A. 1」才有旁证
    lines = _fix_ocr_numbers(lines, ops)
    lines = _merge_appendices(lines, ops)
    lines = _merge_terms(lines, ops)
    lines = _demote_untitled(lines, ops)
    return lines, ops
