"""断链目标的疑似同义 / 变体聚类（零 LLM，只给提示）。

`heal --dry-run` 物化前用：一个 946 份标准的库 flash 完后 heal 预览列出 806 个缺页，其中混着明显的同一事物
不同写法——「示例部」161 页引用 vs「中华人民共和国示例部」127 页、「…标准化技术委员会」vs「…标准化委员会」vs
「…信息标准化技术委员会」、「前缀表」vs「字段前缀表」vs「示例字段前缀表」。不先统一写法直接 heal，既浪费
token，又会建出重复页。本模块把这类目标按确定性规则连成组，交给人判断；**不改任何文件、不进写门禁、不影响
heal 的 worklist**。

两个目标连边的规则（先做 NFKC + casefold，去掉空白）：

1. **去常见前缀后相同**：「中华人民共和国」「中国」「国家」（`_PREFIXES`）；
2. **头尾包含**：较短者至少 3 字、是较长者的开头或结尾。较短者若是 4 个以上不同目标的头尾（「信息系统」之于
   「甲乙信息系统」「丙丁信息系统」…），它是上位词而不是同义词，这些边整体不连；
3. **编辑距离**：较短者至少 4 字时距离 ≤1；至少 6 字且两者长度不同时距离 ≤2（等长差两字多是并列的兄弟词，
   「戊己信息系统」与「甲乙信息系统」）。

任何一条都要求两者的数字（含「一」…「十」）序列相同：「GA/T 7101」与「GA/T 7102」、「第一部分」与「第二部分」
不是变体。连边后按连通分量成组。

**能力上限**：只看字面，不懂语义——「示例部」与「示例厅」（距离 1，3 字）不连是因为长度门槛，不是因为懂；
反过来，字面相近但确实不同的两个机构（6 字以上、只差两字）会被连上，所以只是提示。缩写与全称（「LLM」与
「大语言模型」）认不出。连通分量会传递：A~B、B~C 即使 A、C 不像也在一组。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Sequence

__all__ = ["VariantGroup", "format_groups", "variant_groups"]

_PREFIXES = ("中华人民共和国", "中国", "国家")
_MIN_AFFIX = 3  # 头尾包含：较短者至少几个字
_HUB_MAX = 3  # 较短者是超过这么多个目标的头尾 → 上位词，不连
_DIGITS_RE = re.compile(r"\d+|[一二三四五六七八九十百千零〇]+")


@dataclass(frozen=True)
class VariantGroup:
    """一组疑似同一事物的断链目标，按引用数降序；`members` 是 (目标, 引用页数)。"""

    members: tuple[tuple[str, int], ...]

    @property
    def total_refs(self) -> int:
        return sum(n for _, n in self.members)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s).casefold())


def _strip_prefix(s: str) -> str:
    for p in _PREFIXES:
        if s.startswith(p) and len(s) > len(p):
            return s[len(p) :]
    return s


def _within(a: str, b: str, k: int) -> bool:
    """编辑距离 ≤ k（带状 DP，超出即停）。"""
    if abs(len(a) - len(b)) > k:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        lo = max(1, i - k)
        hi = min(len(b), i + k)
        if lo > 1:
            cur[lo - 1] = k + 1
        for j in range(lo, hi + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != b[j - 1]))
        if hi < len(b):
            cur[hi + 1 :] = [k + 1] * (len(b) - hi)
        if min(cur[lo - 1 : hi + 1]) > k:
            return False
        prev = cur
    return prev[len(b)] <= k


def _close(a: str, b: str) -> bool:
    short = min(len(a), len(b))
    # 距离 2 只认长度不同的（有增删：「标准化技术委员会」↔「标准化委员会」）。等长差两字多是并列的兄弟词
    # （「戊己信息系统」↔「甲乙信息系统」），不是同一事物的写法。
    if short >= 6 and len(a) != len(b):
        return _within(a, b, 2)
    if short >= 4:
        return _within(a, b, 1)
    return False


def variant_groups(targets: Iterable[tuple[str, int]]) -> list[VariantGroup]:
    """`targets` 是 (断链目标, 引用页数)。返回 ≥2 个成员的组，按组内引用总数降序。"""
    items = list(dict(targets).items())  # 同名去重，后者为准
    norms = [_norm(t) for t, _ in items]
    bases = [_strip_prefix(n) for n in norms]
    digits = [tuple(_DIGITS_RE.findall(n)) for n in norms]
    n = len(items)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[max(ri, rj)] = min(ri, rj)

    affix: dict[int, list[int]] = {}  # 较短者 → 以它为头尾的较长者
    for i in range(n):
        for j in range(i + 1, n):
            if digits[i] != digits[j] or norms[i] == norms[j]:
                if norms[i] == norms[j]:
                    union(i, j)
                continue
            a, b = norms[i], norms[j]
            if bases[i] == bases[j]:
                union(i, j)
                continue
            s, lg, si, li = (a, b, i, j) if len(a) <= len(b) else (b, a, j, i)
            if len(s) >= _MIN_AFFIX and len(lg) > len(s) and (lg.startswith(s) or lg.endswith(s)):
                affix.setdefault(si, []).append(li)
                continue
            if _close(a, b):
                union(i, j)
    for si, longs in affix.items():
        if len(longs) <= _HUB_MAX:
            for li in longs:
                union(si, li)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    out = [
        VariantGroup(tuple(sorted((items[i] for i in idx), key=lambda m: (-m[1], m[0]))))
        for idx in groups.values()
        if len(idx) >= 2
    ]
    out.sort(key=lambda g: (-g.total_refs, g.members[0][0]))
    return out


def format_groups(groups: Sequence[VariantGroup], *, indent: str = "    ") -> list[str]:
    """人读行：`示例部（161）≈ 中华人民共和国示例部（127）`。"""
    return [indent + " ≈ ".join(f"{t}（{c}）" for t, c in g.members) for g in groups]
