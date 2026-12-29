"""共享页面原语（P3，见 docs/P3-健康与图谱.md §3 决策P3-2 / P3-8）。**零 LLM。**

从 P2 `check.py` 抽取，供 `check` / `health` / `lint` / `graph` 复用**同一套**页面遍历、
frontmatter 解析与链接解析口径——杜绝大小写 / `|别名` / `#锚点` / `.md` 后缀剥离规则在
四个模块间漂移（决策P3-2）。

frontmatter 读取**分两档、不可混用**：

- **严格档（`check` 专用）**：`split_frontmatter` + `parse_frontmatter`——块缺失/无法解析/
  非映射各返回一条 fatal `Violation`，**不吞错**（即 P2 `check.py` 原行为，写门禁靠此兜底）。
- **容错档（`health`/`lint`/`graph` 专用）**：`load_page(path)` 返回 `(meta_or_None, body)`，
  坏/缺 frontmatter 时 `meta=None`、**绝不抛**（决策P3-8：审计命令不因坏数据中断，
  frontmatter 正确性单一归口 `check`）。

**严禁让 `check` 改用 `load_page`**——否则写门禁会静默吞掉 frontmatter 错误。
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import unicodedata
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

# 优先用 libyaml 的 C 实现 SafeLoader（CSafeLoader）：纯 Python SafeLoader 是全库 frontmatter 解析的
# 热点（`build_graph` 冷算里约 78%）。CSafeLoader 与 SafeLoader 同一套安全 schema、解析结果等价，仅 C
# 加速；未随 PyYAML 装上 libyaml 时优雅回落纯 Python。报错仍是 `yaml.YAMLError` 子类，下游 except 不变。
try:
    from yaml import CSafeLoader as _SafeLoader
except ImportError:  # pragma: no cover - 取决于 PyYAML 是否带 libyaml
    from yaml import SafeLoader as _SafeLoader

__all__ = [
    "Violation",
    "Finding",
    "WIKILINK_RE",
    "split_wikilink",
    "strip_html_comments",
    "mask_code_spans",
    "code_span_wikilink",
    "link_scan_text",
    "split_frontmatter",
    "parse_frontmatter",
    "load_page",
    "load_page_text",
    "page_title",
    "page_type",
    "DIR_TO_TYPE",
    "VALID_TYPES",
    "link_stem",
    "fold_stem",
    "link_fold_stem",
    "is_link",
    "is_wiki_file",
    "iter_wiki_md",
    "linked_page_stems",
    "iter_pages",
    "page_stem_groups",
    "page_stem_index",
    "alias_index",
    "link_target_stems",
    "link_resolution_index",
    "resolve_owner",
    "MAX_PAGE_ARG",
    "validate_page_arg",
    "index_md_links",
    "index_sync_state",
    "FINDING_CAUSAL_ORDER",
    "TOPOLOGY_FINDING_KINDS",
    "order_findings",
    "report_dict",
    "report_json",
]

# config 页（非 content）：仅 wiki/ 顶层的这三个文件；子目录里的同名文件不算 config。
# SCHEMA.md 在根、不在 wiki/ 下，天然不被扫。排除出 frontmatter/断链/graph/lint。
_CONFIG_PAGES = frozenset({"index.md", "log.md", "overview.md"})

# 规范页型分类法：wiki/ 一级目录 → frontmatter `type`。`health` 的页型↔目录一致性体检
# （docs/P3.10）取此归口；`VALID_TYPES` 是合法 type 集（`check` 可改引为零-behavior-change 一行）。
# 注意：这只是 health/check 所需的最小公共常量，**不**是「目录↔type↔index 分区」三元的大一统归口
# （决策P3.10-3）——reindex 的目录↔分区映射仍各管各的。
DIR_TO_TYPE = {
    "sources": "source",
    "entities": "entity",
    "concepts": "concept",
    "syntheses": "synthesis",
}
VALID_TYPES = frozenset(DIR_TO_TYPE.values())

# 非贪婪提取 [[…]]；目标里不含 ] 或换行（`\r` 与 `\n` 都排除：CRLF / 裸 CR 文本里
# 只排 `\n` 会让引用跨行粘连，见 _MD_LINK_RE 同款处理）。
WIKILINK_RE = re.compile(r"\[\[([^\[\]\r\n]+?)\]\]")
# index.md 用 markdown 链接 [文字](路径)（见 conventions §index.md），与 [[wikilink]] 分立。
# 链接文字段不含 ]/换行；目标段允许**成对**圆括号（文件名含 `(抚顺)` 之类），到第一个**非配对**
# `)` 收尾。目标拆为「非括号字符 | 单层成对 `(…)`」的序列——`(` 必起一对、不再当普通字符，故无
# 惰性嵌套量词的歧义/回溯，且畸形链接（未配对 `(` 后跟孤立 `)`）只会整体不匹配、不会截出错目标。
# 注意：[[X]] 无 `](` 结构，天然不被误吃。
_MD_LINK_RE = re.compile(r"\[[^\]\r\n]*\]\(((?:[^()\r\n]|\([^()\r\n]*\))*)\)")

# HTML 注释，**只认独占整行的那种**：`<!--` 前只允许空白且须在行首，`-->` 后只允许空白且须到行尾；
# 中间可跨行（DOTALL）。两处收窄各挡一类漏报，都是评审实测出来的：
#
# 1. **行锚定**挡「行内标记冒充注释」。裸 `<!--.*?-->` 会让正文/行内 code 里的字面 `<!--`（写文档
#    讲注释写法时很常见）与后文任意一个 `-->` 配对，把中间的真链接整段抹掉——`check` 于是对真断链
#    退 0，写门禁静默漏报。行锚定后，行中间的标记永远不构成注释开头。
# 2. **回火** `(?!<!--|-->)` 挡「未闭合的 `<!--` 跨段吞并」。非贪婪只保证止于**第一个** `-->`，不保证
#    那个 `-->` 属于同一段注释；init 模板自带四段注释，任何一个忘了闭合的 `<!--` 都能找到配对，
#    把中间的真登记行/真断链吞掉。回火让「中间还夹着另一个 `<!--`」的匹配整体失败，于是未闭合的那段
#    原样保留、后一段真注释各归各的。
#
# 代价（有意接受）：行尾的行内注释 `正文 <!-- 备注 -->` 不再被识别，其中的链接照常参与扫描。宁可
# 多报，不可少报——门禁的漏报会让坏库一路绿灯，而误报只是吵。
#
# 行锚定**不用** `^`/`$`+MULTILINE，而用「前后不是非换行符」的环视：MULTILINE 的 `^`/`$` 只认 `\n`，
# 于是 CRLF 文本里 `-->` 与 `\n` 之间隔着 `\r`、`$` 匹配不上，整行注释**当场不再被识别**。自
# `rawio.read_text_verbatim` 上线，`reindex`/`remove` 喂进来的就是原始 CRLF / 裸 CR，这条不再是假设。
# 环视写法对 LF / CRLF / 裸 CR 一视同仁（LF 文本下与旧式逐字等价）。
# 说清边界、别夸大：`--prune` 今天**不会**因此删掉 CRLF 库的注释行——那一层由 `reindex.
# _comment_touched_lines`（宽松口径、凡沾注释标记的行一律不删）兜着。本处修的是**严格口径自己**
# 不能因行尾而失灵：`strip_html_comments` 是 `check`/`graph`/`index_md_links`/Web 渲染共用的公共
# 原语，让它对 CRLF 静默换一套含义，是给下一个消费方埋雷。
_HTML_COMMENT_RE = re.compile(
    r"(?<![^\r\n])[ \t]*<!--(?:(?!<!--|-->).)*?-->[ \t]*(?![^\r\n])",
    re.DOTALL,
)

# `str.splitlines` 认的**全部**行分隔符。抹注释时逐字保留它们（而不是统一补 `\n`），行边界才与原文
# 一一对应——见 strip_html_comments 的「等长空白」一节。
_LINEBREAK_CHARS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


# 抹白用：一次 C 级 `re.sub` 顶掉逐字符 genexp+join（实测占 `link_scan_text` 近三成耗时），
# 语义逐字等价——补集里正是 `_LINEBREAK_CHARS`，故行分隔符照旧逐字留下。
_NON_LINEBREAK_RE = re.compile("[^" + re.escape("".join(sorted(_LINEBREAK_CHARS))) + "]")

# **markdown 的**行分隔符只有 `\r\n` / `\r` / `\n`（python-markdown 的 normalize_whitespace 把前两者
# 归一成 `\n`，其余一概当普通字符）。围栏扫描必须按**这一套**切行：`str.splitlines` 还认
# `\v \f \x1c \x1d \x1e \x85 \u2028 \u2029`，拿它切，会在渲染器眼里的**一行中间**凭空切出围栏开/闭栏，
# 把那一行里的真链接抹掉——评审实测 `"a\u2028```\u2028[[A]]\u2028```"` 渲染器成链、扫描器抹掉，
# 正是**漏报**。这些字符在 PDF→markdown（P5.2 `convert`）产出的页里并不罕见，不是理论风险。
# （`_LINEBREAK_CHARS` 仍是"抹白时要逐字保留的字符"，那是**保长度/行数**的事，与切行是两回事。）
_MD_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|[\r\n])")
_MD_EOL = "\r\n"
# `str.splitlines` 比 markdown 多认的那几个——只用来判断能否走 `splitlines` 快路，见 `_split_md_lines`。
_FAKE_EOL_RE = re.compile("[" + re.escape("".join(sorted(_LINEBREAK_CHARS - set(_MD_EOL)))) + "]")


def _split_md_lines(text: str) -> list[str]:
    """按 markdown 口径切行、**保留行尾**（`"".join(_split_md_lines(t)) == t` 恒成立）。见 `_MD_LINE_RE`。

    绝大多数页一个"伪行分隔符"也没有，此时 `str.splitlines(keepends=True)` 与本口径**逐字等价**且
    快得多（C 实现，正则 findall 比不了）——先一次 C 级扫描筛掉，只给真含这些字符的页走慢路。
    """
    if _FAKE_EOL_RE.search(text) is None:
        return text.splitlines(keepends=True)
    lines = _MD_LINE_RE.findall(text)
    consumed = sum(map(len, lines))
    if consumed < len(text):
        lines.append(text[consumed:])  # 末行无行尾
    return lines


def _blank_run(text: str) -> str:
    """把一段文本抹成**等长空白**：行分隔符逐字留下，其余字符一律换成空格。

    注释豁免（`strip_html_comments`）与代码豁免（`mask_code_spans`）共用这一条"抹"的定义——
    两处各写一份，迟早会有一处忘了保行分隔符，把长度/行数三保悄悄破掉。
    """
    return _NON_LINEBREAK_RE.sub(" ", text)


def _blank_comment(match: re.Match[str]) -> str:
    return _blank_run(match.group(0))


def strip_html_comments(text: str) -> str:
    """把**独占整行的** HTML 注释抹成等长空白——链接扫描与 Web 渲染的**共同**注释口径。

    注释里的 `[[…]]` / `[文字](路径)` 是**示例或被注释掉的内容**，不该产生断链违规、图谱边、
    index 悬空判定。init 模板的 index.md 就带四行
    `<!-- ingest 自动追加：- [<名称>](entities/<Name>.md) … -->` 提示——不抹注释时，全新库
    `health` 立刻报 4 条 `index_dangling`，而 `reindex --prune` 会把这四行提示**直接删掉**。

    **只认独占整行的注释**（行锚定 + 回火，理由见 `_HTML_COMMENT_RE` 上方）。这条收窄同时挡掉了
    另一类坑：行内注释若被识别，`[[Foo<!--旧名-->]]` 抹成 `[[Foo    ]]` 后会被下游的 `.strip()`
    重新粘成有效引用 `[[Foo]]`——空格并不是可靠的 token 边界，因为**消费方自己会 strip**。行锚定后
    这种紧贴内缘的注释根本不被识别，原样进扫描、照旧判断链，不会把断链伪装成通过。

    **抹成等长空白、而不是删空**：删空会把注释两侧字符粘起来（`[名]<!--注-->(entities/X.md)` 粘成
    合法 markdown 链接）。行分隔符**逐字保留**（不是统一补 `\\n`）：裸 `\\r` 断行的文本里补出的 `\\n`
    会与前一个 `\\r` 合成**一个** CRLF 边界、行数凭空少一，而 `reindex --prune`/`remove` 靠"抹注释后
    的第 i 行"与"原文第 i 行"逐位对齐剪枝。（那两条路径经 `rawio.read_text_verbatim` 读盘，喂进来的
    就是原始 CRLF / 裸 CR，**不再**有 `Path.read_text` 替本函数归一这回事。）

    于是本函数是**长度、行数、列偏移三保**的：输出与输入逐字符一一对应。

    **未闭合的 `<!--` 原样保留、不吃到文末，也不与后一段注释的 `-->` 配对**：那样会把后文真实链接
    静默吞掉，把"漏报断链"伪装成"通过"——门禁宁可多报也不能少报。
    """
    return _HTML_COMMENT_RE.sub(_blank_comment, text)


# 围栏代码块的**开栏**：行首（列 0，不许前导空白）连续 ≥3 个反引号或波浪号 + **渲染器认得的**
# info string。**只认缩进 0**，理由见 `mask_code_spans` 的「缩进」一节——不是懒，是渲染器在缩进
# 1–3 上不自洽。
#
# info string **不是随便写什么都算代码**（评审修复，实测）：python-markdown 的 `FENCED_BLOCK_RE`
# 只认 `{attrs}` 或 `.?lang`（`[\w#.+-]*`，可再带 `hl_lines="…"`）。于是 `~~~text/plain`、
# `~~~py(3)`、`~~~lang:py`、`~~~json 示例` 在**渲染器眼里根本不是代码块**，其中的 `[[X]]` 照常
# 成链；旧的 `[^\r\n]*` 把它们当代码抹掉 → **漏报**，断链能静默上线。故此处照着渲染器收窄。
# （反引号那一族即使 info 非法也大多被「跨行行内 code」兜住、渲染不出链接，但那是巧合不是契约；
#  两族一律按渲染器口径，多报的那点噪音换的是"绝不漏报"。）
# **Tab 与半角空格一视同仁**（评审修复，实测漏报）：渲染器的 `normalize_whitespace`(30) 先于
# `fenced_code`(25) 跑，把 Tab 展成空格，故 ```` ```\t ```` 在它眼里是**合法开栏**。只认 `[ ]` 时扫描器
# 认不出这个开栏，于是把它的**闭栏**当成下一个开栏——奇偶整体错位一格，随后一整段正文被当代码抹掉。
# 这不是"多报"，是**漏报**：实测 ```` "```\t\nx\n```\n\n见 [[不存在的页]]\n\n```\ny\n```" ```` 里的真断链
# 被 `check` 静默吃掉、退 0。闭栏那侧本就用 `.strip(" \t")` 认 Tab，此处补齐对称。
_FENCE_OPEN_RE = re.compile(
    r"^(`{3,}|~{3,})[ \t]*"
    r"(?:\{[^\r\n]*\}"
    r"|\.?[\w#.+\-]*[ \t]*(?:hl_lines=(?:\"[^\"\r\n]*\"|'[^'\r\n]*')[ \t]*)?)$"
)


def _mask_fenced_blocks(lines: list[str]) -> list[str]:
    """把**闭合的**围栏代码块（含开闭栏两行）抹成等长空白。开闭栏须逐字对称，否则当作未闭合。

    收/返**行列表**而非整串：调用方 `mask_code_spans` 随后还要逐行处理，切一次就够
    （旧版 join 完再 `splitlines` 一遍，白切一趟）。
    """
    out = list(lines)
    dead: set[str] = set()  # 已知"此后再无闭栏"的标记，见下方剪枝
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN_RE.match(lines[i].rstrip(_MD_EOL))
        if m is None or m.group(1) in dead:
            i += 1
            continue
        marker = m.group(1)
        # 闭栏 = 与开栏**逐字相同**的标记（同字符、同长度、同在列 0），其后**只允许半角空格/Tab**。
        # 这里**不能用裸 `.strip()`**（评审修复）：它连 NBSP、全角空格 U+3000 都吃，而渲染器要的是
        # `[ ]*$`（Tab 已被 normalize_whitespace 展开成空格）。中文库里闭栏后顺手打个全角空格再常见
        # 不过——旧口径当它闭合、把整块抹掉，渲染器却当普通正文照样成链，正是**漏报**。
        close = None
        for j in range(i + 1, len(lines)):
            tail = lines[j].rstrip(_MD_EOL)
            # 「其后只允许空格」自带「挡更长的同字符栏」：``` 开栏遇 ````` 时余下 `` 非空白 → 不闭合。
            if tail.startswith(marker) and tail[len(marker) :].strip(" \t") == "":
                close = j
                break
        if close is None:
            # 未闭合 → **不抹**，整段原样参与扫描（宁可多报，不可漏报）。
            # 同时记下这个标记：闭栏只往后找，第 i 行之后都没有，第 j>i 行之后更不会有——
            # 没这条剪枝，一页里几个落单的围栏样式行就能把整趟扫描拖成 O(行数²)。
            dead.add(marker)
            i += 1
            continue
        for k in range(i, close + 1):
            out[k] = _blank_run(lines[k])
        i = close + 1
    return out


def code_span_wikilink(content: str) -> str | None:
    """行内 code 的整段内容恰好是一条 `[[…]]` 时返回内部 raw，否则 `None`。

    **渲染器的 code 兜底（`web/render._CodePathLinkTreeprocessor`）与扫描器的"不抹"例外
    （`_mask_inline_code`）共用这一条判据**——两处各写一份，改了一处忘了另一处就立刻造出漂移：
    页面上是链接、`check` 却不校验它，断链能静默上线。
    """
    match = WIKILINK_RE.fullmatch(content.strip())
    return match.group(1) if match is not None else None


def _mask_inline_code(line: str) -> tuple[str, bool]:
    """把一行里**成对**反引号 run 之间的内容抹成等长空白。

    返回 `(抹后的行, 是否留下了配不上对的 run)`。第二个值供调用方按**块**止损，见下。

    **例外**：整段内容恰好是一条 `[[…]]` 的行内 code 不抹——渲染器对这种形状**有意**兜底成链接
    （`code_span_wikilink`——渲染器的 code 兜底与此处**同一条**判据）。若把它一并抹掉，
    就造出反向漂移：页面上是链接、`check` 却不校验它，断链能静默上线。

    **反斜杠转义的反引号不是定界符**（评审修复，实测）：渲染器的 `BACKTICK_RE` 带 `(?<!\\\\)`，
    故 `` 转义 \\`[[Foo]]\\` 后 `` 里的 `[[Foo]]` **照常成链**；旧版把那两个反引号当一对 code
    定界符、把中间抹掉，正是**漏报**。按**奇偶**判定（`\\`` 是字面反引号；`\\\\`` 里的 `\\\\` 先被
    吃成一个 `\\`、反引号照常开 code），与渲染器逐字对齐。

    **未配对的 run → 本行余下不再抹、并告知调用方**：渲染器的配对是按**块**从左到右做的，一个
    悬着的 run 会把其后所有配对整体错位一格。继续按行各配各的，就会抹掉渲染器明明成链的
    `[[…]]`（实测 `"a ` b\\nc ` d [[Foo]] ` e"` 即是）。宁可多报。
    """
    out: list[str] = []
    cursor = 0
    n = len(line)
    while cursor < n:
        start = line.find("`", cursor)
        if start < 0:
            out.append(line[cursor:])
            return "".join(out), False
        out.append(line[cursor:start])  # run 之前的普通文本原样带过（漏了它就会吞字）。
        backslashes = 0
        while start - 1 - backslashes >= 0 and line[start - 1 - backslashes] == "\\":
            backslashes += 1
        if backslashes % 2 == 1:  # `\`` 是**字面**反引号，跳过它继续扫（同渲染器）
            out.append("`")
            cursor = start + 1
            continue
        run_end = start
        while run_end < n and line[run_end] == "`":
            run_end += 1
        delim = line[start:run_end]
        # 找**长度完全相同**的收尾 run（前后都不能再紧邻反引号，否则那是更长的 run）。
        close = -1
        probe = run_end
        while probe < n:
            hit = line.find(delim, probe)
            if hit < 0:
                break
            after = hit + len(delim)
            if line[hit - 1] != "`" and (after >= n or line[after] != "`"):  # hit>0 恒成立
                close = hit
                break
            probe = hit + len(delim)
        if close < 0:
            out.append(line[start:])  # 未配对 run：本行余下原样，并让调用方停掉本块后续的抹。
            return "".join(out), True
        content = line[run_end:close]
        keep = code_span_wikilink(content) is not None
        out.append(delim + (content if keep else _blank_run(content)) + delim)
        cursor = close + len(delim)
    return "".join(out), False


# `[[` 前有**奇数**个反斜杠 → 被转义，不是引用（`\[[X]]` 渲染器不成链、`\\[[X]]` 成链，已实测）。
_ESCAPED_LINK_RE = re.compile(r"(?<!\\)((?:\\\\)*\\)\[\[")


def _mask_escaped_links(text: str) -> str:
    """把被反斜杠转义的 `[[` 抹成等长空白——**与"代码"无关**，故不塞进 `mask_code_spans`。

    （放在那里会让 `mask_code_spans` 这个名字说谎：单独调它的人会莫名其妙地拿到转义语义，
    而单独调 `strip_html_comments` 的人拿不到。转义属于扫描面预处理，归口 `link_scan_text`。）
    """
    return _ESCAPED_LINK_RE.sub(lambda m: m.group(1) + "  ", text)


def mask_code_spans(text: str) -> str:
    """把**代码里的** `[[…]]` 从链接扫描面上抹掉——等长空白，与 `strip_html_comments` 同契约。

    围栏块 / 行内 code 里的 `[[…]]` 是**代码示例**，渲染后不成链接，不该产生断链违规、图谱边、
    `lint.missing_entity`（进而喂进 `heal` 的 LLM 写路径）。`web/render.py` 的注释早写明了这条语义
    （「围栏内本就不成链，扫描器也不该把代码示例算作引用」），但扫描器一直没兑现：`df[["a","b"]]`、
    flint 规格里的 `[[1,2]]`、KaTeX 的 `x_{[[i]]}` 都会被扫成幽灵引用。

    **本函数与 `strip_html_comments` 一样是长度、行数、列偏移三保的**：输出与输入逐字符一一对应。

    ## 缩进：只认列 0 的围栏（有意收窄）

    渲染器（python-markdown）对缩进 1–3 的围栏**行为不自洽**——实测 `   ```yaml` 当代码、
    `   ``` `（无 info string）不当代码。既然无法对齐，就取**只认列 0**：缩进围栏一律当普通正文
    继续扫描。代价是缩进在列表项里的围栏仍可能扫出幽灵引用（多报），这是有意接受的残余。

    ## 长度：开闭栏逐字对称才算闭合

    CommonMark 说闭栏 ≥ 开栏即可，python-markdown 不是（实测 ```` ``` ```` 开、`````` ````` `````` 闭**不**闭合）。
    两边不一致的地方一律取**更严**的那档：闭栏必须与开栏同字符、同长度。任何不对称都当作未闭合。
    闭栏之后**只允许半角空格/Tab**（不是任意空白）：全角空格 / NBSP 渲染器不认，详见
    `_mask_fenced_blocks`。

    ## info string：只认渲染器认的那几种

    `~~~text/plain` / `~~~py(3)` / `~~~json 示例` 在渲染器眼里**不是代码块**（它的 lang 只收
    `[\\w#.+-]*`），其中的 `[[X]]` 照常成链。故开栏正则跟着收窄，详见 `_FENCE_OPEN_RE` 上方。

    ## 未闭合：原样保留，不吃到文末

    同 `strip_html_comments` 对未闭合 `<!--` 的处置。让一个落单的围栏吞掉后文全部链接，是把漏报
    伪装成通过——门禁宁可多报也不能少报。（渲染器同样不认未闭合围栏，此处顺带对齐。）

    ## 行与空行：一律按 **markdown 的**口径，不按 Python 的

    切行只认 `\r\n` / `\r` / `\n`（`_split_md_lines`），空行只认「全是半角空格/Tab」。两处都**不能**
    图省事用 `str.splitlines` / 裸 `.strip()`：前者多认 `\v \f \x85 \u2028 …`，会在渲染器眼里的一行
    中间切出围栏；后者把 NBSP / 全角空格行当空行，会提前重置下面的悬空 run 状态。两者都是**漏报**
    （评审实测），不是多报。

    ## 不做缩进代码块（有意）

    四空格 / Tab 缩进块**不抹**。列表项的缩进续行与嵌套项在渲染器里是**正常成链**的（实测），
    而裸 `^(?: {4}|\t)` 分不开二者——抹了就是把真链接静默吞掉。多报只是吵，漏报会让坏库一路绿灯。

    ## 行内 code 逐行抹、但**一遇悬空 run 就停到块尾**

    跨行的行内 code span 不识别（渲染器识别）。这**不是**天然的"宁可多报"——渲染器按**块**从左到右
    配对，一个悬着的 run 会把其后所有配对整体错位一格，逐行各配各的反而会抹掉渲染器明明成链的
    `[[…]]`（评审实测 `"a ` b\\nc ` d [[Foo]] ` e"`）。故一旦某行留下配不上对的 run，**本块余下
    各行一律不抹**（空行 = 块边界，状态在此重置）。代价是那种块里的真代码示例仍会多报，有意接受。
    """
    lines = _mask_fenced_blocks(_split_md_lines(text))
    out: list[str] = []
    dangling = False  # 本块内是否已出现配不上对的反引号 run
    for line in lines:
        eol_at = len(line.rstrip(_MD_EOL))
        body = line[:eol_at]
        # 空行 = 块边界（渲染器的行内配对按块做），状态重置。**判据只认半角空格/Tab**
        # （评审修复，实测漏报）：裸 `.strip()` 连 NBSP、全角空格 U+3000 都当空白，而渲染器的
        # `(?<=\n) +\n` 只抹**半角空格**行——中文库里一行只打了个全角空格再常见不过，旧判据在那里
        # 提前重置 dangling、把渲染器明明成链的 `[[…]]` 当行内 code 抹掉（实测
        # `"a ` b\n\u3000\nc `x=[[A]]` d"` 渲染成链、扫描器抹掉）。Tab 已被 normalize_whitespace 展成空格。
        if not body.strip(" \t"):
            dangling = False
            out.append(line)
            continue
        if dangling:
            out.append(line)
            continue
        masked, dangling = _mask_inline_code(body)
        out.append(masked + line[eol_at:])
    return "".join(out)


def link_scan_text(text: str) -> str:
    """`[[…]]` 扫描的**单一预处理归口**：先抹整行 HTML 注释，再抹代码里的引用。

    `check` / `graph` / IM 可点引用三处共用本函数——**不要各写一份**，否则「答案里算引用」与
    「check 里算断链」两处会漂移（`im/reply.extract_wikilinks` 的 docstring 早写明了这条纪律）。

    顺序不可换：注释在前（整行注释里可能注掉一整段围栏），代码在后；转义豁免最后一道，
    它与前两者正交（`_mask_escaped_links`）。
    """
    return _mask_escaped_links(mask_code_spans(strip_html_comments(text)))


@dataclass(frozen=True)
class Violation:
    """单条违规（`check` 用）。`page` 是相对知识库根的 posix 路径（如 `wiki/entities/Foo.md`）。"""

    page: str
    kind: str
    detail: str


@dataclass(frozen=True)
class Finding:
    """单条审计建议（`health`/`lint` 用）；字段形状同 `Violation`，但语义是**建议**而非门禁违规。

    跨页聚合的全局 finding（如 `lint.missing_entity`）`page` 留空串，消费侧据此识别。

    `suggestion`（P3.11）：可选的「疑似已有页」相对路径，由 `lint` 对断链 target 做确定性
    token-overlap 算得（零 LLM）。默认 None；`report_dict` 序列化时丢弃为 None 的可选键，故不附
    建议的 finding 其 JSON 与未引入本字段前**字节一致**（决策P3.11-5）。
    """

    page: str
    kind: str
    detail: str
    suggestion: str | None = None


def split_frontmatter(text: str) -> tuple[str | None, str]:
    """切出 frontmatter 块与正文（与档无关的纯文本切分）。

    返回 `(block, body)`：`block` 是两条 `---` 之间的原文（不含分隔线），无合法块时为 None，
    此时 `body` 为全文（断链/正文校验仍在全文上跑）。
    """
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1 :])
    # 起始有 --- 但无闭合 → 视作无合法 frontmatter。
    return None, text


def _has_yaml_alias(block: str, loader: type) -> bool:
    """块的事件流里是否有别名节点（`*name`）。调用方已成功 load 过同一块，故这里不会抛新错。"""
    return any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(block, Loader=loader))


def _load_yaml_mapping(
    block: str, *, loader: type = _SafeLoader
) -> tuple[dict | None, str | None]:
    """解析 frontmatter 块为映射，两档共用以杜绝口径分叉。

    返回 `(meta, error)`：成功 `(dict, None)`；YAML 报错 `(None, 错误消息)`；
    解析出非映射 `(None, '…不是键值映射')`。严格档据 `error` 报 violation，容错档忽略之。

    `loader` 默认 `_SafeLoader`（libyaml 优先，仅 C 加速、解析**值**与纯 Python 等价）——供**容错档**
    （`load_page`→graph/health/lint 热路）提速；它丢弃 `error` 文本，故两 loader 的报错文本差异无影响。
    **严格档**（`check`，经 `parse_frontmatter`）显式传 `yaml.SafeLoader`：libyaml 与纯 Python loader 的
    `str(exc)` 文本不同（C 不含源码片段+^ 标记、个别 problem 措辞亦异），而该文本会进 `check` 的
    `frontmatter.unparsable` detail；锁定纯 Python loader 使 `check` 报错文本与宿主是否装 libyaml 无关、
    跨环境字节一致（且与本次提速前的 `safe_load` 行为逐字相同）。

    **拒 YAML 别名（`*name`）**：loader 解析别名只共享引用、当场不展开，但下游一序列化就逐层展开——
    几百字节的嵌套别名（「别名炸弹」）经 Web `/api/page`、`/api/raw/file` 回传 `meta` 时会膨胀成几十 MB
    JSON、撑爆进程内存；`raw/` 预览解析的还是第三方原文。约定里的 frontmatter 从不需要锚点/别名，故
    一律按无法解析处理（严格档报 `frontmatter.unparsable`，容错档得 `None`）。只在块里出现 `*` 时才多走
    一遍事件流，热路无额外开销。
    """
    try:
        meta = yaml.load(block, Loader=loader)
        if "*" in block and _has_yaml_alias(block, loader):
            return None, "frontmatter 无法解析：不支持 YAML 别名（*name），请把被引用的值直接写出"
    except yaml.YAMLError as exc:
        return None, f"frontmatter 无法解析：{exc}"
    if not isinstance(meta, dict):
        return None, "frontmatter 不是键值映射"
    return meta, None


def parse_frontmatter(block: str | None) -> tuple[dict | None, Violation | None]:
    """**严格档**解析 frontmatter 块（`check` 专用）。

    返回 `(meta, fatal)`：成功时 `(dict, None)`；块缺失/无法解析/非映射时 `(None, 违规)`。
    `page` 由调用方补到违规上——这里只关心解析本身。坏数据**硬报**，不吞错。
    """
    if block is None:
        return None, Violation("", "frontmatter.block_missing", "缺 frontmatter（--- 块）")
    # 严格档锁定纯 Python SafeLoader：报错文本进 check 的 unparsable detail，须与宿主 libyaml 无关（见
    # _load_yaml_mapping 文档）。容错档不传 loader，照用默认 _SafeLoader（libyaml 提速、丢弃报错文本）。
    meta, error = _load_yaml_mapping(block, loader=yaml.SafeLoader)
    if error is not None:
        return None, Violation("", "frontmatter.unparsable", error)
    return meta, None


def load_page_text(text: str) -> tuple[dict | None, str]:
    """**容错档**：从**已读入的页面文本**解析 `(meta, body)`，**绝不抛**（决策P3-8）。

    与 `load_page` 同口径，但不读盘——供已持有文本/字节的调用方（如 heal 的写集快照，避免对
    同一文件二次 I/O）复用同一套解析，杜绝口径分叉。
    """
    block, body = split_frontmatter(text)
    if block is None:
        return None, body
    meta, _error = _load_yaml_mapping(block)  # 坏 meta → None，错误消息丢弃（不报错）。
    return meta, body


def load_page(path: Path) -> tuple[dict | None, str]:
    """**容错档**读取一张页面（`health`/`lint`/`graph` 专用）。

    返回 `(meta, body)`：frontmatter 缺块 / 无法解析 / 非映射时 `meta=None`、**绝不抛**
    （决策P3-8）。frontmatter 正确性的报错单一归口 `check`，审计命令不复制这套校验。

    非 UTF-8 字节用 `errors="replace"` 兜底（坏字符→`�`），兑现"绝不抛"承诺：否则一张
    GBK/Latin-1 页面会让 health/lint/graph 乃至 Web 浏览整体崩在 `UnicodeDecodeError`。
    严格档 `check` 自有读取（不走本函数），编码硬错仍可由其暴露。
    """
    return load_page_text(path.read_text(encoding="utf-8", errors="replace"))


def page_title(meta: dict | None, stem: str) -> str:
    """容错取 title：无合法 meta / title 非非空字符串时回退 stem（决策P3-8）。

    与 `page_type` 一起是 `graph` 节点标签 / Web 页面清单**共用**的 frontmatter 展示取值器
    （单一归口，杜绝两处口径漂移）。**不**校验合法性——那是 `check` 的职责。
    """
    if isinstance(meta, dict):
        title = meta.get("title")
        if isinstance(title, str) and title.strip():
            return title
    return stem


def page_type(meta: dict | None) -> str:
    """容错取 type：无合法 meta / type 非字符串时回退 `'unknown'`（决策P3-8）。只作展示标签。"""
    if isinstance(meta, dict):
        type_ = meta.get("type")
        if isinstance(type_, str) and type_:
            return type_
    return "unknown"


# `[[目标|别名]]` 的别名分隔符：`|` 或表格里转义写的 `\|`。GFM 表格把未转义的 `|` 当列分隔，表格行里
# 带别名的链接只能写成 `[[目标\|别名]]`；不认转义的话 `\` 会留在目标尾部（`GA-T 7201\`），转义就断链、
# 不转义就破表。只认**第一个**分隔符前紧贴的一个 `\`；目标内部的 `\` 照旧按路径分隔符处理（见 link_stem）。
_LINK_PIPE_RE = re.compile(r"\\?\|")


def split_wikilink(raw: str) -> tuple[str, str | None]:
    """`[[raw]]` 拆成 (目标（含 `#锚点`，未 strip）, 别名或 None)。认表格转义 `[[目标\\|别名]]`。

    全仓解析 `|别名` 的唯一归口：check / graph / Web / IM / quotes / conflicts / repair links 都经这里，
    免得一处认转义、一处把 `\\` 当目标的一部分。
    """
    parts = _LINK_PIPE_RE.split(raw, maxsplit=1)
    return (parts[0], parts[1]) if len(parts) == 2 else (raw, None)


def link_stem(target: str) -> str:
    """把 `[[…]]` 目标归一为解析键：剥 `|别名`（含表格转义 `\\|`）、`#锚点` 与可选 `.md` 后缀，取末段并小写。"""
    target = split_wikilink(target)[0].split("#", 1)[0].strip()
    target = target.replace("\\", "/").rsplit("/", 1)[-1]
    if target.lower().endswith(".md"):
        target = target[:-3]
    return target.lower()


def fold_stem(stem: str) -> str:
    """把已归一的 stem **进一步**折叠掉常见等价变体（NFKC → casefold → `_`→`-`）。（P3.8）

    解析期非破坏「消变体」的单一归口（决策P3.8-1 最小折叠集）：

    - **NFKC**：折全角/半角、兼容字符、组合记号（`Café`(NFD) → `café`(NFC) 同形）；
    - **casefold**（非 `.lower()`）：Unicode 大小写折叠更全；纯 ASCII/CJK 与 `.lower()` 一致、无回归；
    - **`_`→`-`**：kebab-case 为主、`_` 是最常见同义变体——**仅此一条**字符替换，不折重复 `-`、
      不剥首尾 `-`（过激会误并真实独立名）。

    **绝不替换 `link_stem`**：fold 永远叠在 `link_stem` 之上（见 `link_fold_stem`），`link_stem`
    自身语义不动——否则 `foo_bar` 当场被改写成 `foo-bar`、丢「raw 精确优先」、波及全体 `link_stem`
    消费者（`alias_index`/check/graph/heal/Web，决策P3.8-2）。
    """
    return unicodedata.normalize("NFKC", stem).casefold().replace("_", "-")


def link_fold_stem(raw: str) -> str:
    """`[[raw]]` 的折叠键 = `fold_stem(link_stem(raw))`（fold 叠在 link_stem 之上，决策P3.8-2）。"""
    return fold_stem(link_stem(raw))


def is_link(path: Path) -> bool:
    """`path` 自身是符号链接或 Windows 目录联接（`is_symlink()` 认不出后者）。不存在、读不了 → False。"""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    junction = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    return stat.S_ISLNK(st.st_mode) or (junction is not None and getattr(st, "st_reparse_tag", 0) == junction)


def is_wiki_file(wiki: Path, path: Path) -> bool:
    """`path` 是 `wiki/` 里的普通文件，且它和 `wiki/` 之下的各级目录都不是链接。

    `wiki/` 里的链接一律不当页面，指向库内的也不例外：跟着链接读，会把知识库以外的文件当成页面交给检索、
    IM 和 MCP 的使用者。按文件名直接取页的地方用这个判断，不要只用 `is_file()`；`check` 会报出这些链接。
    """
    if is_link(path) or not path.is_file():
        return False
    return not any(is_link(wiki / d) for d in path.relative_to(wiki).parents if d.name)


def iter_wiki_md(wiki: Path, sub: str = "") -> Iterator[Path]:
    """按稳定排序遍历 `wiki/<sub>` 下所有 `*.md` 普通文件（含 config 页），跳过链接（见 `is_wiki_file`）。"""
    linked: dict[Path, bool] = {wiki: False}  # 目录 → 它或它的上级（`wiki/` 以下）是不是链接；每个目录只查一次

    def under_link(d: Path) -> bool:
        if d not in linked:
            linked[d] = is_link(d) or under_link(d.parent)
        return linked[d]

    base = wiki / sub if sub else wiki
    if under_link(base):
        return
    for path in sorted(base.rglob("*.md")):
        if not under_link(path.parent) and not is_link(path) and path.is_file():
            yield path


def linked_page_stems(wiki: Path) -> frozenset[str]:
    """`wiki/` 里因链接而不当页面的页名（`fold_stem` 折叠后）：页面自身是链接，或直接位于链接目录里。

    这些页读不到，但并不缺失：heal 若照断链去建页，写入会经链接盖掉它指向的文件。只取文件名，不读内容。
    """
    out: set[str] = set()
    for cur, dirs, files in os.walk(wiki):
        linked = [d for d in dirs if is_link(Path(cur, d))]
        dirs[:] = [d for d in dirs if d not in linked]
        names = [n for n in files if is_link(Path(cur, n))]
        for d in linked:
            if d.startswith("."):
                continue
            try:
                names += os.listdir(Path(cur, d))
            except OSError:  # 悬空链接、无权限
                continue
        out.update(fold_stem(n[:-3].lower()) for n in names if n.endswith(".md"))
    return frozenset(out)


def iter_pages(wiki: Path) -> Iterator[Path]:
    """按稳定排序遍历 `wiki/` 下所有**非 config** 的 `*.md` 页面（供 check/health/lint/graph 复用）。"""
    for path in iter_wiki_md(wiki):
        if path.parent == wiki and path.name in _CONFIG_PAGES:
            continue
        yield path


def page_stem_groups(wiki: Path) -> dict[str, list[str]]:
    """`wiki/` 下**所有**页面（**含 config**）按 stem(小写) 分组 → 相对知识库根的 posix 路径列表（按路径排序）。

    `page_stem_index` 与 `health.duplicate_stem`（P3.13）的**共同底座**：前者取每组第一个作解析目标，
    后者报每组其余的页。两边同出一处，「解析到谁」与「报谁按名不可达」不会各算一套、口径漂移。
    """
    root = wiki.parent
    groups: dict[str, list[str]] = {}
    for path in iter_wiki_md(wiki):
        groups.setdefault(path.stem.lower(), []).append(path.relative_to(root).as_posix())
    return groups


def page_stem_index(wiki: Path) -> dict[str, str]:
    """`wiki/` 下**所有**页面（**含 config**）的 stem(小写) → 相对知识库根的 posix 路径。

    `[[wikilink]]` 解析的**单一归口**：`_base_resolution_index`（→ `link_resolution_index` 解析表 +
    `resolve_owner`，check/graph/heal/Web 共用）由它派生，避免各扫一遍、解析口径漂移（决策P3-6：config
    页不被校验/不建节点，但**可作合法链接目标**）。stem 全库唯一是按名解析的固有前提；万一
    重名，按排序取第一个，保持确定性——其余同名页按名不可达，由 `health.duplicate_stem` 报出（P3.13）。
    """
    return {stem: paths[0] for stem, paths in page_stem_groups(wiki).items()}


def alias_index(
    wiki: Path, *, loaded: list[tuple[Path, dict | None]] | None = None
) -> dict[str, str]:
    """content 页 frontmatter `aliases` → 拥有页 stem(小写)。**零 LLM。**（P3.1，决策P3.1-1/2/3）

    别名进入 `[[wikilink]]` 解析命名空间（与 stem 同口径、大小写不敏感）：`[[别名]]` 解析到声明页，
    消假断链、补 CJK 同义召回（见 docs/P3.1-别名解析.md）。

    - **仅 content 页**：只扫 `iter_pages`（config 页不声明别名）。
    - **容错档**：用 `load_page` 读取，坏/缺 frontmatter 跳过、**绝不抛**（与 health/lint/graph 一致）。
    - **归一**：别名经 `link_stem` 归一后入键，与 `[[…]]` 查找口径**完全对称**（决策P3.1-3）。
    - **幂等**：同名别名按 `iter_pages` 稳定排序**先到先得**（`setdefault`）；真冲突（撞 stem / 撞另一
      别名）由 `check` 报错（决策P3.1-4），此处不裁决，只保证确定性。
    - **复用已加载**：`loaded` 给 `(path, meta)` 对（调用方**已 `load_page`** 的结果，如 `build_graph`
      的节点循环按 `iter_pages` 序产出的 `meta`）时直接复用、**不再 `iter_pages`+`load_page` 重解析整库**
      （消 `build_graph` 双解析；与 `index_sync_state` 的 `pages` 透传同款）。缺省 `None` 则内部
      `iter_pages`+`load_page` 一次（原行为）。须与 `iter_pages` 同序、同 `load_page` 口径以保确定性。
    """
    out: dict[str, str] = {}
    items = (
        loaded
        if loaded is not None
        else ((path, load_page(path)[0]) for path in iter_pages(wiki))
    )
    for path, meta in items:
        if not isinstance(meta, dict):
            continue
        raw_aliases = meta.get("aliases")
        if not isinstance(raw_aliases, list):
            continue
        owner = path.stem.lower()
        for item in raw_aliases:
            if not isinstance(item, str):
                continue
            key = link_stem(item)
            if key:
                out.setdefault(key, owner)
    return out


def link_target_stems(wiki: Path) -> frozenset[str]:
    """`[[wikilink]]` 解析键集（**仅兼容用途**）= `link_resolution_index` 的键集。（P3.8 退化）

    自 P3.8 起，断链判定一律走 `resolve_owner`（精确 + fold 兜底两段探针）；本集**断不可再当断链
    判据**——`link_stem(raw) in 此集` 会漏掉所有 fold 兜底命中（如 `[[multi_head_attention]]` 命中
    `multi-head-attention.md`），退回误断链。保留它只为仍需「键集」的旧调用方（无内部调用）。
    """
    return frozenset(link_resolution_index(wiki))


def _base_resolution_index(
    wiki: Path, *, loaded: list[tuple[Path, dict | None]] | None = None
) -> dict[str, str]:
    """解析键(stem | 别名, 小写) → 拥有页相对库根 posix 路径（P3.1 基底，决策P3.1-6）。

    在 `page_stem_index`（stem→path）之上叠加 别名→拥有页 path；**页面 stem 优先于别名**——撞名时
    别名不遮蔽真实页（且该撞名已由 `check` 报 `aliases.collides_stem`）。指向别名拥有页缺失者跳过。
    P3.8 把它从 `link_resolution_index` 抽出作基底：fold variant 叠加层在其上派生（见下）。

    `loaded` 透传给 `alias_index` 复用已 `load_page` 的 `(path, meta)`、免整库重解析（`page_stem_index`
    只 rglob 取 stem、不读 YAML，不在复用之列）。
    """
    stem_to_path = page_stem_index(wiki)
    resolved = dict(stem_to_path)
    for alias, owner in alias_index(wiki, loaded=loaded).items():
        if alias in resolved:
            continue  # 页面 stem 优先；撞名由 check 报错
        path = stem_to_path.get(owner)
        if path is not None:
            resolved[alias] = path
    return resolved


def link_resolution_index(
    wiki: Path, *, loaded: list[tuple[Path, dict | None]] | None = None
) -> dict[str, str]:
    """解析表：键(精确 stem|别名 ∪ **安全 fold variant**) → 拥有页相对库根 posix 路径。（P3.8，决策P3.8-3）

    `check`(owner 是否 None) / `graph`(owner→节点) / `heal`(写后回执判 still_broken) / `Web`(owner→
    路径) **全复用**此一张表 + `resolve_owner`，杜绝各写一套 owner 逻辑、口径漂移。

    `loaded` 透传给底层 `alias_index`：`build_graph` 把节点循环已 `load_page` 的 `(path, meta)` 传进来，
    避免「建节点解析一遍 + 建解析表又解析一遍」的整库 frontmatter 双解析（缺省 None = 原行为，
    check/heal/Web 等既有调用方不受影响）。

    在 `_base_resolution_index`（精确 stem/别名）之上**只叠加无冲突的 fold variant**（决策P3.8-4 机械规则）：
    对每个 base 键算 `fold_stem`，**当且仅当**「该 fold 键不在 base 键集」**且**「该 fold 键的 fold group
    拥有者恰 1 个」才生成 variant 键 → 拥有者路径。

    - variant 键与 base 键**天然不相交**（`fk not in base` 门），故整表每键唯一 owner、无须区分
      「raw 命中 vs fold 命中」。
    - `foo_bar.md` + `foo-bar.md` 同存：两者 base 键各在表中、fold 键 `foo-bar` 已是 base 键 → 不新增
      → 两页各由精确键解析、零串台（**撞则不折叠**自动成立，无需额外检测，决策P3.8-6）。
    - fold group ≥2 拥有者（真撞名）→ 丢弃该 variant、不影响 base 键解析（歧义 fold 形保持断链、不猜）。
    """
    base = _base_resolution_index(wiki, loaded=loaded)
    groups: dict[str, set[str]] = defaultdict(set)
    for key, owner in base.items():
        fk = fold_stem(key)
        if fk not in base:  # fk 撞任意已有精确键 → 不新增（精确优先、撞则不折叠，自动成立）
            groups[fk].add(owner)
    for fk, owners in groups.items():
        if len(owners) == 1:  # fold group **唯一拥有者**才生成 variant；≥2 → 撞名，丢弃
            base[fk] = next(iter(owners))
    return base


def resolve_owner(raw: str, idx: Mapping[str, str]) -> str | None:
    """`[[raw]]` → 拥有页相对库根 posix 路径；皆不中 → None。（P3.8 单一 owner 归口，决策P3.8-2/3）

    两段探针：**raw 精确（`link_stem`）优先**、**fold（`link_fold_stem`）兜底**——绝不把 fold 塞进
    `link_stem`（会丢精确优先、波及全体 `link_stem` 消费者）。`idx` 取 `link_resolution_index(wiki)`。
    """
    k = link_stem(raw)
    if k in idx:
        return idx[k]  # raw stem / 别名 精确命中（优先）
    fk = link_fold_stem(raw)
    if fk in idx:
        return idx[fk]  # fold variant 兜底
    return None


# 按名开页的参数长度上限：页面名不可能更长。**这是全仓唯一的一份语义口径**（★ 决策P4.22-18）——
# P4.22 时住在 `im/pageview.py`，P4.24 下沉到这里（决策P4.24-15），供 IM `/page` 与 MCP
# `read_page(name=…)` 共用；`im/pageview` 原名转出。
# 手打与点击共用同一次 `validate_page_arg` 调用，适配器那侧只留一个信封级的卫生上界
# （见 `adapters/feishu.MAX_CALLBACK_COMMAND`），量的是整条命令串、与"参数多长算合法"无关。
# 两处各量一次的下场是：页面名落在 194–200 字符时**手打能开、点按钮被丢**。
MAX_PAGE_ARG = 200


def validate_page_arg(arg: str) -> str | None:
    """按名开页参数的**唯一**语义校验器（IM `/page` 与 MCP `read_page(name=…)` 共用）。

    返回归一后的名字；不合法 → `None`。

    **输入一律不可信**（决策P4.22-8，P4.11 信任边界的同款口径）：参数有两个来源——用户手打、
    卡片回调回传——**两者走同一条校验**，绝不因为"回调是我们自己发出去的卡片回来的"就开后门。
    回传串经飞书服务端往返，是**外部输入**。
    """
    name = arg.strip()
    if not name or len(name) > MAX_PAGE_ARG:
        return None
    if any(ch < " " or ch == "\x7f" for ch in name):
        # 控制字符与换行：页面名里出现它们只可能是构造出来的。
        return None
    return name


# 第三档拓扑优化建议（结构 nice-to-have，非坏数据）：lint 新增拓扑类型只在这里登记一处，
# 下面的因果排序与 Web 体检（P4.34）的「结构提示」分组共用，免两份清单分叉。
TOPOLOGY_FINDING_KINDS: tuple[str, ...] = (
    "lint.hub_node",
    "lint.thin_intercommunity_link",
    "lint.isolated_community",
    "lint.bridge_edge",
    "lint.cut_vertex",
)

# finding 因果排序（gbrain 反向评审 §3「doctor-cause-rank」借形状；纯展示层、零 LLM、确定性）。
# `health`/`lint` 默认平铺输出 findings，让人/Agent 可能先去手修**症状**而非**根因**。这里按
# 「根因/数据完整性 → 内容质量 → 拓扑优化」三档给每个 kind 一个稳定 rank，输出时据此重排——
# **不改 finding 集合、不改退出码**（仍 riding `EXIT_LINT_FINDINGS`），只改顺序。
#
# 唯一**机械因果**对是 `lint.missing_entity → lint.broken_link`：缺失实体是同一未解析目标被 ≥N 页
# 引用的聚合，建页即消解它聚合的那几条 broken_link（决策P3.2-1 同源），故因排在果前。其余为
# 「先修对的那个」的优先序（数据完整性 > 内容/组织 > 拓扑 nice-to-have），非机械因果。
# 注：gbrain 例「index_missing → orphan/broken」跨 health/lint 两条命令、无法在单份报告里合并，
# 故只在**各命令报告内**排序、并守住命令内那对真因果。
FINDING_CAUSAL_ORDER: tuple[str, ...] = (
    # 第一档 · 根因 / 数据完整性（修之即消解下游症状）
    "lint.missing_entity",  # 根因：建页即消解其聚合的多条 broken_link（机械因果）
    "lint.broken_link",  # 断链（missing_entity 之果 + 零散单引）
    "health.duplicate_stem",  # 同 stem 多页：除解析目标外按名不可达（P3.13）
    "health.index_missing_page",  # 磁盘有页未入 index（结构未接好）
    "health.index_dangling",  # index 悬挂链接
    "health.raw_walk_incomplete",  # raw/ 没遍历全（无原文判定因此整批压下）
    "health.source_without_raw",  # source 页无原文（来源链断在 wiki 层）
    "lint.orphan",  # 无入链（待接入）
    # 第二档 · 内容 / 组织质量
    "health.stub_page",
    "health.type_dir_mismatch",
    "health.uncharted_page",
    "health.overview_large",
    # 第三档 · 拓扑优化建议（结构 nice-to-have，非坏数据）
    *TOPOLOGY_FINDING_KINDS,
)
_FINDING_RANK = {kind: i for i, kind in enumerate(FINDING_CAUSAL_ORDER)}
# 未登记 kind 的兜底 rank：排在所有已登记 kind 之后（恒大于任一已登记 rank）。
_FINDING_RANK_FALLBACK = len(FINDING_CAUSAL_ORDER)


def order_findings(findings: list[Finding]) -> list[Finding]:
    """按因果/优先级对 findings 做**纯展示层稳定重排**：上游因排在下游果之前（gbrain §3 借形状）。

    零-LLM、确定性；**不改 finding 集合、不改退出码**——只改输出顺序。`sorted` 稳定，故各 kind
    内既有的确定性次序（如 broken_link 的 `(source,target)` 升序）原样保留；未登记的 kind 取末档
    rank、稳定地排在已登记 kind 之后。新返回列表，不就地改入参。
    """
    return sorted(findings, key=lambda f: _FINDING_RANK.get(f.kind, _FINDING_RANK_FALLBACK))


def report_dict(*, ok: bool, pages_checked: int, items_key: str, items: list) -> dict:
    """`check`/`health`/`lint` 报告信封的**产-dict 单一归口**（稳定契约 `{ok, pages_checked, <items_key>}`）。

    `report_json` 在此之上做序列化；MCP 宿主的 `health`/`lint` 工具**直接拿这份 dict**喂结构化输出
    （决策P4.10-10），不再 `json.loads(format_report(...))` 绕字符串往返。`items` 是 `Violation`/
    `Finding` 同形 dataclass 列表；`items_key` 为 `"violations"`（check）或 `"findings"`（health/lint）。

    **丢弃值为 `None` 的可选键**（P3.11，决策P3.11-5）：`Finding.suggestion` 不附建议时为 None，
    剔除后该 finding 的 JSON 与未引入 `suggestion` 字段前**字节一致**；`Violation` 三字段恒非 None、
    不受影响（故 check 序列化不变）。
    """
    return {
        "ok": ok,
        "pages_checked": pages_checked,
        items_key: [
            {k: v for k, v in asdict(i).items() if v is not None} for i in items
        ],
    }


def report_json(*, ok: bool, pages_checked: int, items_key: str, items: list) -> str:
    """`check`/`health`/`lint` 共用的机器可读报告信封（稳定契约 `{ok, pages_checked, <items_key>}`）。

    单一归口，杜绝三命令的 JSON schema 漂移。底层 dict 经 `report_dict` 产出（MCP 工具共用同一份），
    本函数只负责序列化：`ensure_ascii=False, indent=2`、**无尾随换行**（与 P2 行为一致；MCP 拆分须
    原样保留这套参数，否则破 CLI/Web JSON 字节契约，决策P4.10-10）。
    """
    return json.dumps(
        report_dict(ok=ok, pages_checked=pages_checked, items_key=items_key, items=items),
        ensure_ascii=False,
        indent=2,
    )


def index_md_links(text: str) -> set[str]:
    """解析 `index.md` 正文的 **markdown 链接**目标集合（相对 `wiki/` 的 posix 路径）。

    只取本地页面链接：剥 `#锚点`、`./` 前缀与首尾空白；跳过外链（`http(s)://`/`mailto:` 等）
    与纯锚点。返回去重的目标集合，供 health 的 index↔磁盘双向同步比对（§4.2）。
    解析的是 `[文字](路径)`，**不是** `[[wikilink]]`（index 用前者，见 conventions §index.md）。
    **先抹闭合 HTML 注释**：模板的 `<!-- ingest 自动追加：- [<名称>](entities/<Name>.md) … -->`
    是格式提示、不是收录项（见 `strip_html_comments`）。
    """
    targets: set[str] = set()
    for raw in _MD_LINK_RE.findall(strip_html_comments(text)):
        # 先归一反斜杠为 posix，再剥前缀——否则 `.\foo` 会漏掉 ./ 检测、错成 `/foo`。
        target = raw.split("#", 1)[0].strip().replace("\\", "/")
        if not target:
            continue  # 纯锚点链接（如 [x](#节)），非页面引用。
        if "://" in target or target.startswith("mailto:"):
            continue  # 外链，不参与 index↔磁盘同步。
        if target.startswith("./"):
            target = target[2:]
        targets.add(target)
    return targets


def _target_within_wiki(target: str) -> bool:
    """index 链接目标是否安全落在 `wiki/` 内（拒绝绝对路径与 `..` 越界）。

    与 `check` 的 sources 防越界一致：否则 `../outside.md` / `/tmp/x.md` 会让 `(wiki/target)`
    解析到库外、若该文件恰好存在则误判 index 链接"有对应文件"、漏报悬空。
    """
    if target.startswith("/"):
        return False
    norm = posixpath.normpath(target)
    return norm != ".." and not norm.startswith("../")


def index_sync_state(
    wiki: Path, pages: list[Path] | None = None
) -> tuple[list[Path], list[str]]:
    """index ↔ 磁盘双向存在性同步的**单一归口**（P3 §4.2 / P3.4 §2，决策P3.4-4）。**零 LLM。**

    `health`（包成 `Finding` 报告）与 `reindex`（拿来登记/剪枝）共用此判定，杜绝"检测与修复
    口径漂移"。**只做存在性，不校验分区/type 匹配。**返回 `(missing, dangling)`：

    - `missing`：`pages` 里 rel 路径不在 `index_md_links` 的内容页（绝对 `Path`，输入序）；
    - `dangling`：`index.md` 链接里**越界**或**磁盘无对应文件**的目标（相对 `wiki/` 字符串，`sorted`）。

    `pages` 可传入调用方**已遍历**的内容页列表（`iter_pages` 结果），避免重复 walk，且让 `health`
    的 missing 判定与其桩页检查用**同一份**快照（消 TOCTOU 漂移）；缺省则内部 `iter_pages` 一次。
    """
    wiki = Path(wiki)
    if pages is None:
        pages = list(iter_pages(wiki))
    index_path = wiki / "index.md"
    # index.md 是链接时当作没有：悬空目标会经 health / MCP 报出去，不能取自库外文件。
    index_text = index_path.read_text(encoding="utf-8") if is_wiki_file(wiki, index_path) else ""
    linked = index_md_links(index_text)  # index 收录的目标集合（相对 wiki/）。

    missing = [
        path for path in pages if path.relative_to(wiki).as_posix() not in linked
    ]
    dangling = [
        target
        for target in sorted(linked)
        # 越界/绝对路径目标视作悬空（不让 is_file 跟随 .. 命中库外文件而漏报）。
        if not _target_within_wiki(target) or not is_wiki_file(wiki, wiki / target)
    ]
    return missing, dangling
