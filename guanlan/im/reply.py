"""答案的 IM 形态：markdown 降级 / wikilink 处理 / 长答案切分（P4.21 §6.3/§6.5）。

**长答案契约 = 「不静默截断」，不是「绝不截断」**（决策P4.21-31）：原设计的三条要求
（≤N 片 / 每片 ≤ limit / 绝不截断）对超过 `max_parts × limit` 的答案**数学上不可同时满足**，
必须选边。超限时**末片是显式截断告示**（含剩余字数），故用户**永远看得到"这里被截断了"**。

**告示文案不能说「完整版：<URL>」**（决策P4.21-50）：IM 会话是 `persist=False`，被舍弃的那段
**没有存在任何地方**；`--web-base-url` 也只是站点入口、不是这一次回答的地址。照那种文案，
用户点过去只会看到一个空的新会话——**比不给链接更糟，因为它承诺了一个不存在的东西**。
"""

from __future__ import annotations

import re

from ..pages import WIKILINK_RE, link_scan_text, link_stem, split_wikilink

# 围栏块识别：mermaid（P4.13）/ KaTeX（P4.14）/ flint（P4.20）在 IM 里都无渲染器，沿用那三个
# 半阶段一致的**降级契约：保留源码，绝不静默丢弃**（§6.5）。
# 公开名：飞书适配器的 `post` 分行（§8.4）用的是**同一条**判据，不再各写一份正则（否则两处漂移时
# "围栏块独占一片"与"围栏块独占一 row"会对不上）。
FENCE_LINE = re.compile(r"^\s{0,3}(?:```|~~~)")

TRUNCATION_HINT = "⚠️ 答案还有约 {dropped} 字未发送；请在 Web 端**重新提问**以获取完整回答。"
WEB_ENTRY_HINT = "Web 入口：{url}"
# `/page` 的截断告示（P4.22 §4.2，决策P4.22-12）：**不附 Web 入口**。这里与答案截断的处境
# 不同——那时被舍弃的内容"没有存在任何地方"，而这里内容明明在盘上，但 **Web 宿主没有按名开页
# 的路由**（决策P4.21-76 核实过），给出去的仍是死链。等 Web 补了路由，这一行再改。
PAGE_TRUNCATION_HINT = "⚠️ 本页还有约 {dropped} 字未发送。"


def to_im_markdown(answer: str, *, web_base_url: str | None) -> str:
    """把一份答案转成适合 IM 的 markdown。

    **实际上什么都不做**——这个函数存在的意义是让「不处理」成为一个**显式**的决定，
    而不是某处忘了写。两条被显式选择的"不做"：

    1. **围栏块原样保留**（§6.5）：mermaid / KaTeX / flint 在 IM 里都无渲染器，沿用那三个半阶段
       一致的降级契约——**保留源码，绝不静默丢弃**。
    2. **`[[wikilink]]` 保留原文**（决策P4.21-17，经决策P4.21-76 收紧为**无条件**）：
       原设计留了「显式给了 `--web-base-url` 就转真链接」这条支线，**实现期核实后撤回**——
       Web 宿主**根本没有按页面名打开某一页的路由**（SPA 只认 `?raw=<源文件名>` 与 `?c=<会话 id>`；
       `/api/page?path=` 要的是**相对路径**、且返回 JSON 不是可看的页面）。也就是说，
       任何由页面**名**拼出来的 URL 都是死链。
       **一个 404 比一段可读的 `[[甲实体]]` 更误导**——这正是决策P4.21-50「不承诺一个不存在的
       东西」的同一条判据，只不过那次是截断告示、这次是页内引用。
       `--web-base-url` 仍然有用：它是**站点入口**，出现在截断告示里（§6.3）。

    **不为 IM 通道改 prompt 让模型"答短点"**——那是把判断塞进宿主、破**零业务智能**
    （决策P4.21-16）；要短靠用户选择用 `/search`（决策P4.21-10）。
    """
    del web_base_url  # 仅用于截断告示的站点入口，见上；正文不做任何链接化
    return answer.strip()


def _split_paragraph(chunk: str, limit: int) -> list[str]:
    """把一段超长文本硬切成 ≤ limit 的片（优先在换行处断，其次硬切）。"""
    out: list[str] = []
    rest = chunk
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        piece = rest[:cut].rstrip()
        if piece:  # 断点前只有空白（如 "   \n" 开头）时 `rstrip()` 会得到空串——
            out.append(piece)  # 放进去就会变成一条**空消息**发给平台（多半直接被 API 拒）。
        rest = rest[cut:].lstrip("\n")
    if rest:
        out.append(rest)
    return out


def split_for(text: str, limit: int, *, max_parts: int) -> tuple[list[str], int]:
    """切分成 ≤ `max_parts` 片、每片 ≤ `limit` 字符。

    返回 `(片列表, 被舍弃的字符数)`。**舍弃 > 0 时调用方必须发显式截断告示**（§6.3）——
    告示**自己占一片**，所以留给正文的是 `max_parts - 1` 片。

    切分优先在**围栏边界**与空行处断开（避免把一个代码块劈成两半后前一半自己不成立）。
    """
    if limit <= 0 or max_parts <= 0:
        raise ValueError("limit 与 max_parts 都必须为正")
    text = text.strip()
    if not text:
        return [], 0
    if len(text) <= limit:
        return [text], 0

    # 先按行聚成不超过 limit 的块；围栏起止行强制成为块边界。
    blocks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    in_fence = False
    for line in text.split("\n"):
        is_fence = bool(FENCE_LINE.match(line))
        add = len(line) + 1
        if cur and not in_fence and (cur_len + add > limit or is_fence):
            blocks.append("\n".join(cur))
            cur, cur_len = [], 0
        cur.append(line)
        cur_len += add
        if is_fence:
            in_fence = not in_fence
            if not in_fence:  # 围栏闭合 → 该块独立成片
                blocks.append("\n".join(cur))
                cur, cur_len = [], 0
    if cur:
        blocks.append("\n".join(cur))

    parts: list[str] = []
    for block in blocks:
        block = block.strip("\n")
        if not block:
            continue
        for piece in _split_paragraph(block, limit) if len(block) > limit else [block]:
            if parts and len(parts[-1]) + 1 + len(piece) <= limit:
                parts[-1] = f"{parts[-1]}\n{piece}"
            else:
                parts.append(piece)

    if len(parts) <= max_parts:
        return parts, 0
    # 告示**自己占一片**，故正文得 `max_parts - 1` 片——但 `max_parts == 1` 时那是 **0 片**，
    # `kept` 成了空列表：正文被整段吞掉，用户只收到一句"还有约 N 字未发送"，而**一个字的答案
    # 都没有**；edit 档更糟，占位消息「🔍 正在查阅知识库…」就此冻成终稿。`_clip` 的注释已经把
    # 这个陷阱写清楚了，但两个调用方仍直接把 `caps.max_parts` 递进来。**正文至少留一片**：
    # 宁可多发一条（一片正文 + 一条告示），也不能把"不静默截断"实现成"静默丢光"。
    body_parts = max(1, max_parts - 1)
    kept = parts[:body_parts]
    dropped = sum(len(p) for p in parts[body_parts:]) + (len(parts) - body_parts - 1)
    return kept, dropped


def truncation_notice(dropped: int, *, web_base_url: str | None) -> str:
    """截断告示（§6.3）。有 `--web-base-url` 时**只**附站点入口、**不**称其为本答案的地址。"""
    lines = [TRUNCATION_HINT.format(dropped=dropped)]
    if web_base_url:
        lines.append(WEB_ENTRY_HINT.format(url=web_base_url.rstrip("/")))
    return "\n".join(lines)


def page_truncation_notice(dropped: int) -> str:
    """`/page` 的截断告示（决策P4.22-12）：**永不附 Web 入口**，理由见 `PAGE_TRUNCATION_HINT`。

    刻意**不**接受 `web_base_url` 参数——不是"传了也忽略"，是**没有那个参数可传**，
    于是"日后有人顺手把站点入口加回来"这件事会先在签名上撞车。
    """
    return PAGE_TRUNCATION_HINT.format(dropped=dropped)


def extract_wikilinks(text: str) -> list[str]:
    """抽出正文里的 `[[引用]]`，按**首次出现**保序去重（P4.22 §6.1）。

    **与 `check` / `graph` 同一条正则、同一道预处理**（`pages.WIKILINK_RE` + `link_scan_text`，
    后者抹掉整行 HTML 注释与代码里的引用），
    不再各写一份——否则"答案里算引用"与"check 里算断链"两处会漂移。

    返回的是**给人看的名字**（剥掉 `|别名` 与 `#锚点`，但**保留原始大小写与间距**）：它既是
    按钮上的字，也是 `/page` 的参数。去重键则用 `link_stem`（小写归一），与解析口径对称——
    故 `[[甲实体]]` 与 `[[甲实体#某节]]` 只出一个按钮。
    """
    out: list[str] = []
    seen: set[str] = set()
    for match in WIKILINK_RE.finditer(link_scan_text(text)):
        raw = match.group(1)
        key = link_stem(raw)
        name = split_wikilink(raw)[0].split("#", 1)[0].strip()
        if not key or not name or key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out
