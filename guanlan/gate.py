"""确定性门禁（P2，见 docs/P2-最小闭环.md §5.1 / §5.3）。**零 LLM。**

两部分：

1. **`raw/` 快照** —— 调用 Agentao **前**取 before、**后**取 after，任意增/删/改/重命名都判违规
   （按相对 posix 路径建键的内容 SHA256，决策4——不受 mtime 漂移/伪造影响）。
2. **组合门禁** —— `enforce` 先判 `raw/` 完整性（更严重），再跑 `guanlan check`。

写入口（ingest、query --backfill）的收尾统一走 `enforce_write_result`：agent 失败仍兜底
`raw/` 完整性（agent 可能先改 raw 再失败），不漏判硬约束。
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import re
import stat
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from .check import CONFLICT_MALFORMED, SOURCES_HINT_RE, Violation, run_check
from .errors import (
    EXIT_AGENT_ERROR,
    EXIT_CHECK_FAILED,
    EXIT_OK,
    EXIT_RAW_MUTATED,
)
from .fmrepair import repair_unparsable_pages
from .pages import iter_pages, load_page
from .rawio import atomic_write_bytes  # 门禁回滚原字节：原子换名，回滚本身也不留半写
from .runtime import _LLM_API_ERROR_MARKER, AgentRunner, AgentRunResult, run_agent_task

# 写入口门禁失败后的有界自愈轮数（决策7，见 docs/P2-最小闭环.md §10）。
# 仅对**新引入的阻断性**违规（frontmatter/sources）自愈——把违规回喂**新一轮** agent 就地修
# （每轮是独立的 `agentao run` 子进程、不续接首轮会话，故自愈轮也付冷启动成本）；
# `raw_mutated`（完整性破坏）与 `agent_error`（运行时失败）不自愈，直接判死。
MAX_REPAIR_ATTEMPTS = 2

# **正文骤缩告警阈值（P2.1 决策P2.1-3，见 docs/P2.1-摄入写入纪律.md §3.2）。**
# 比 llm_wiki 的 0.7 更宽松以压噪——只抓「腰斩级」骤缩（after < 0.5×before），且 before 正文须达
# SHRINK_FLOOR 才判（桩页→桩页的微缩不触发）。常数具名便于按真实库调。
SHRINK_RATIO = 0.5
SHRINK_FLOOR = 200  # 字符

# **断链 = 警告，不阻断写入（决策8，见 docs/P2-最小闭环.md §10）。**
# Karpathy wiki 模式建库期，正文常先出现 `[[X]]` 而 X 的页面尚未建——这些前向引用会随后续
# 资料的加入**自我消除**。故 `wikilink.broken` 在写门禁里只作警告：既不阻断 ingest、也不喂自愈
# （否则会逼 agent 提前建桩页或删链接，反而破坏自然增长）。其余 kind 仍阻断。
# 注：独立 `guanlan check` 仍把断链当违规全量报告（按需审计用），与写门禁的执行策略分工不同。
_WARNING_KINDS = frozenset({"wikilink.broken"})
# `conflicts.malformed` 文案开头的行号（`check.conflict_warnings`），`_vkey` 剥掉。
_LINE_PREFIX_RE = re.compile(r"^第 \d+ 行：")

# 自愈轮的薄 prompt：只修门禁列出的**阻断性**违规（frontmatter/sources），不碰断链、不新增内容、不动 raw/。
REPAIR_PROMPT = (
    "上一轮写入后，确定性门禁发现以下**必须修复**的问题，请**只修复这些**，"
    "不要新增内容、不要改动 `raw/`、不要处理断链（断链会随后续资料自然消除，无需现在补页）：\n{violations}\n"
    "逐条修正：frontmatter 必须是合法 YAML（字符串值一律用**单引号**包裹，"
    "值内出现单引号时翻倍为 `''`，**切勿在双引号里再套双引号**）、"
    "必备键 `title/type/tags/sources/last_updated` 齐全且类型正确；"
    "`sources` 列的每个 slug 必须对应存在的 `wiki/sources/<slug>.md`；"
    "若有 `aliases`，须为非空字符串列表、全局唯一、且不与任何页面名（stem）同名；"
    "若门禁指出某**既有页丢失了原有 `sources` slug**（`sources.dropped`），"
    "请把该 slug **并回**（union 并集、不是覆盖）该页 frontmatter `sources`——ingest 只增不减来源；"
    "若你本次确实重写了该页，把旧来源补齐即可，不要动正文。"
    "`conflicts.malformed` 是冲突节里格式不对的条目：按 conventions〈冲突与待核标记〉的固定格式改写该条，"
    "状态后用 ` · ` 接类型与备注（单边写 `— open · 待核 · <缺口>`），不改条目内容。"
    "**不要运行 shell 命令或 `guanlan check`；读写文件只用内置文件工具。** "
    "修完用一句话说明改了什么。"
)


def _render_violations(violations: list[Violation]) -> str:
    """把违规渲染成回喂 agent 的逐行清单（与 report_outcome 同格式）。

    `sources.unresolved` 去掉「可直接摘除」提示（取 `_vkey` 的详情）：自愈只回喂**本次新引入**的违规，
    这时失效项多半是 agent 刚写的笔误 slug 或漏建的摘要页，提示会诱导它把来源摘掉了事、静默丢出处。"""
    return "\n".join(f"- [{v.kind}] {v.page}: {_vkey(v)[2]}" for v in violations)


def _vkey(v: Violation) -> tuple[str, str, str]:
    """违规的稳定身份键，用于增量门禁的基线 diff（区分'已存在'与'本次新引入'）。

    `sources.unresolved` 去掉「可直接摘除」提示：提示随同页有效来源的增减而变（先撤回、后补源时，
    ingest 补上新来源就会让旧的失效项文案变样），不去掉会把既有违规误判为本次新引入而阻断。"""
    detail = v.detail
    if v.kind == "sources.unresolved":
        detail = SOURCES_HINT_RE.sub("", detail)
    elif v.kind == CONFLICT_MALFORMED:
        detail = _LINE_PREFIX_RE.sub("", detail)  # 行号随页内上方增删而变，不算身份
    return (v.page, v.kind, detail)


def partition_violations(
    violations: list[Violation],
) -> tuple[list[Violation], list[Violation]]:
    """按严重度切分：`(blocking, warnings)`。`_WARNING_KINDS`（断链）归警告，其余阻断。"""
    blocking = [v for v in violations if v.kind not in _WARNING_KINDS]
    warnings = [v for v in violations if v.kind in _WARNING_KINDS]
    return blocking, warnings


def check_baseline(root: Path) -> frozenset[tuple[str, str, str]]:
    """写操作**前**的违规基线（身份键集合）。增量门禁只追究不在此集合里的新违规。

    含阻断性违规与 `check` 的非阻断警告（`conflicts.malformed`）：后者只用来让写后只报**本次新引入**的
    警告，不参与阻断判定（`enforce` 只拿阻断性违规比基线）。"""
    result = run_check(Path(root) / "wiki")
    blocking, _ = partition_violations(result.violations)
    return frozenset(_vkey(v) for v in [*blocking, *result.warnings])


@dataclass(frozen=True)
class RawChange:
    """一处 `raw/` 改动。`kind` ∈ {added, removed, modified}；重命名 = 一删一增。"""

    kind: str
    path: str  # 相对 raw/ 的 posix 路径


def snapshot_raw(root: Path) -> dict[str, str]:
    """递归遍历 `root/raw/`，返回 {相对posix路径: 指纹}。

    - 符号链接 → **不跟随**，按 lstat/链接目标建指纹（最先判定）。否则 `is_file()` 会跟随到
      目标、只记目标内容：把 symlink 改指向别处、或换成同字节真文件，`raw/` 条目其实变了却
      漏判，绕过不可变门禁。
    - 普通文件 → 内容 sha256（捕获增/删/改/重命名）。
    - 目录 → 以 `<相对路径>/` 为键、`<dir>` 为值（捕获**空**目录的增删——只记文件会漏掉
      像 `raw/processed/` 这类无文件的标记目录，绕过 `raw/` 不可变硬约束）。
    - 其余条目（fifo、socket、设备节点等，`is_file`/`is_dir` 均 False）→ 同样按 lstat 建指纹。

    另含一个根标记键 `.`：区分"`raw/` 是存在的目录" vs "被删/被换成文件或符号链接"——否则
    **空** `raw/` 被删除前后都 diff 为 `{}`，删 `raw/` 也能蒙混过门禁。`raw/` 不存在 → 无根标记
    （空 dict），故"空目录存在"(`{".": "<raw-dir>"}`) 与"已删除"(`{}`)可区分。

    **唯一忽略项：名为 `.DS_Store` 的普通文件**（任意层级）。macOS Finder 浏览目录就会建/改它，
    与 Agent 无关；记进快照会让「入库期间在 Finder 里看了一眼 `raw/`」被判成 `raw_mutated`。只认
    **普通文件**——同名的符号链接、目录或其它条目照常记指纹，不能借这个名字藏写入。

    `raw/` 本身、或其下的**任一目录符号链接**指向目录时（`_resolve_raw_target` 支持的配置），
    既记链接指纹（捕获改指），又**跟随descend 进去递归内容**——否则经 `raw/link/...` 的写入会
    全程不可见、绕过门禁。`rglob` 不会下降进符号链接目录，故这里手写遍历并带环保护。
    """
    raw = Path(root) / "raw"
    out: dict[str, str] = {}
    if raw.is_symlink():
        out["."] = _special_fingerprint(raw)  # 记链接本身；指向目录则下面继续遍历内容
    elif not raw.exists():
        return out  # raw/ 不存在 → 无根标记
    elif not raw.is_dir():
        out["."] = _special_fingerprint(raw)  # 被换成文件等
        return out
    else:
        out["."] = "<raw-dir>"

    if not raw.is_dir():
        return out  # 指向非目录的坏符号链接 → 无内容可遍历
    try:
        seen = {raw.resolve()}
    except OSError:
        seen = set()
    _walk_raw(raw, raw, out, seen)
    return out


def _walk_raw(
    current: Path, base: Path, out: dict[str, str], seen: set[Path]
) -> None:
    """递归遍历 `current`，把条目以相对 `base` 的 posix 路径记进 `out`。

    跟随**指向目录**的符号链接（经它的写入也要被门禁捕获），用已访问真实路径集 `seen` 防环。
    """
    try:
        entries = sorted(current.iterdir())
    except OSError:
        return
    for entry in entries:
        rel = entry.relative_to(base).as_posix()
        if _is_finder_metadata(entry):
            continue
        if entry.is_symlink():
            out[rel] = _special_fingerprint(entry)  # 记链接本身（捕获改指/换文件）
            if entry.is_dir():  # 指向目录 → 跟随，捕获经它的写入
                _descend(entry, base, out, seen)
        elif entry.is_file():
            out[rel] = hashlib.sha256(entry.read_bytes()).hexdigest()
        elif entry.is_dir():
            out[rel + "/"] = "<dir>"
            _descend(entry, base, out, seen)
        else:
            out[rel] = _special_fingerprint(entry)


def _is_finder_metadata(entry: Path) -> bool:
    """macOS Finder 的 `.DS_Store`：仅当它是**普通文件**（非符号链接、非目录）时才算，见 `snapshot_raw`。"""
    if entry.name != ".DS_Store":
        return False
    try:
        return stat.S_ISREG(entry.lstat().st_mode)
    except OSError:
        return False


def _descend(entry: Path, base: Path, out: dict[str, str], seen: set[Path]) -> None:
    """带环保护地下降进目录 `entry`（真实路径去重）。"""
    try:
        real = entry.resolve()
    except OSError:
        return
    if real in seen:
        return
    seen.add(real)
    _walk_raw(entry, base, out, seen)


def _special_fingerprint(path: Path) -> str:
    """非文件/非目录条目的稳定指纹（不跟随符号链接）。"""
    try:
        info = path.lstat()
    except OSError:
        return "<gone>"
    if stat.S_ISLNK(info.st_mode):
        try:
            return f"<symlink:{os.readlink(path)}>"
        except OSError:
            return "<symlink:?>"
    return f"<special:{stat.S_IFMT(info.st_mode)}>"


def diff_raw(before: dict[str, str], after: dict[str, str]) -> list[RawChange]:
    """比对前后快照。增/删/改/重命名都体现为条目；任意非空即违规。"""
    changes: list[RawChange] = []
    for rel in sorted(before.keys() - after.keys()):
        changes.append(RawChange("removed", rel))
    for rel in sorted(after.keys() - before.keys()):
        changes.append(RawChange("added", rel))
    for rel in sorted(before.keys() & after.keys()):
        if before[rel] != after[rel]:
            changes.append(RawChange("modified", rel))
    return changes


@dataclass(frozen=True)
class PageMetaFingerprint:
    """写操作前/后单页的轻量指纹，仅供源不回退/骤缩比对（P2.1，决策P2.1-7/11）。

    **不参与 `raw/` 完整性**（那是 `snapshot_raw` 的事）。比 heal 的 `_snapshot_wiki` 更轻：只取
    `sources` 集 + `body` 长度，不存正文/frontmatter 全文。
    """

    sources: frozenset[str] | None  # 可信解析的 slug 集；frontmatter 坏/缺、或 sources 缺/类型非法 → None
    body_len: int  # split_frontmatter 后正文字符数（总可算，body.shrank 用）


def _trusted_sources(meta: dict | None) -> frozenset[str] | None:
    """从容错解析的 `meta` 取**可信** `sources` 集，否则 None（决策P2.1-11，去重 check）。

    `meta=None`（坏/缺 frontmatter 块）、无 `sources` 键、或 `sources` 非字符串列表 → **None**。
    这三类「不可信」恰好都已是 `check` 的阻断违规（unparsable / missing_key / bad_type），记 None
    让 `_check_source_regression` 跳过该页 dropped 检测，frontmatter 错误单独留给 check、不重复记账。
    合法字符串列表（**含空 `[]`**）→ `frozenset(slug)`（空 `[]` 是可信的 `frozenset()`，非 None）。
    """
    if not isinstance(meta, dict):
        return None
    sources = meta.get("sources")
    if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
        return None
    return frozenset(sources)


def snapshot_page_meta(root: Path) -> dict[str, PageMetaFingerprint]:
    """写操作前/后的每页指纹（`{wiki/... posix 路径: PageMetaFingerprint}`）。**绝不抛**（决策P3-8）。

    - 只扫 content 页：复用 `pages.iter_pages`（排除 index/log/overview，与 check/graph 同口径）。
    - 容错解析：复用 `pages.load_page`。`body_len` 总可算（坏块时 split_frontmatter 把全文当 body）；
      `sources` 仅在可信时记 frozenset，否则 None（见 `_trusted_sources`）。
    - `wiki/` 缺失（agent 删/改名）→ 返回空 dict；该硬错误由 `raw/`/check 兜底，本快照不另判。
    """
    wiki = Path(root) / "wiki"
    out: dict[str, PageMetaFingerprint] = {}
    if not wiki.is_dir():
        return out
    for path in iter_pages(wiki):
        meta, body = load_page(path)
        rel = path.relative_to(Path(root)).as_posix()
        out[rel] = PageMetaFingerprint(sources=_trusted_sources(meta), body_len=len(body))
    return out


def _check_source_regression(
    before: dict[str, PageMetaFingerprint], after: dict[str, PageMetaFingerprint]
) -> tuple[list[Violation], list[Violation]]:
    """对 before∩after（写前写后**都在**的页）逐页比对，返回 `(blocking, warnings)`（P2.1）。

    - blocking（`sources.dropped`，决策P2.1-2/11）：仅当 `before.sources` 与 `after.sources` **都非
      None**（两侧均可信解析）才比；`before.sources - after.sources` 非空 → 每丢一 slug 一条。任一侧
      None → 跳过（after 坏 frontmatter 已被 check 阻断；before 已坏则无可信基线）。空 `[]` 是可信的
      `frozenset()`：`[a,b]`→`[]` 仍判 a、b 两条 dropped（真回退，区别于 None-跳过）。
    - warning（`body.shrank`，决策P2.1-3）：`before.body_len >= SHRINK_FLOOR and after.body_len <
      SHRINK_RATIO * before.body_len` → 一条（与 sources 可信度**无关**，body_len 总可算）。

    输出按 (page, slug) 稳定排序，确定可重建。**只比 before∩after**：新页/删页都不在此判（决策P2.1-8）。
    """
    blocking: list[Violation] = []
    warnings: list[Violation] = []
    for page in sorted(before.keys() & after.keys()):
        b, a = before[page], after[page]
        if b.sources is not None and a.sources is not None:
            for slug in sorted(b.sources - a.sources):
                blocking.append(
                    Violation(
                        page,
                        "sources.dropped",
                        f"既有页丢失原有来源 {slug!r}（ingest 只增不减来源，须并回）",
                    )
                )
        if b.body_len >= SHRINK_FLOOR and a.body_len < SHRINK_RATIO * b.body_len:
            warnings.append(
                Violation(
                    page,
                    "body.shrank",
                    f"正文从 {b.body_len} 字骤缩到 {a.body_len} 字（疑似覆盖重写，自查是否误删旧内容）",
                )
            )
    return blocking, warnings


@dataclass
class GateResult:
    """门禁结论。`kind`: None=通过 / "raw_mutated" / "check_failed" / "agent_error"。

    `warnings` 携带非阻断告警（断链 `wikilink.broken` + P2.1 正文骤缩 `body.shrank`），
    通过/失败都可能非空，仅供报告、不影响退出码。
    """

    ok: bool
    kind: str | None = None
    raw_changes: list[RawChange] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)
    warnings: list[Violation] = field(default_factory=list)
    agent_error_type: str | None = None

    # 构造器（注：字段名占用了 `ok`，故工厂方法用 passed/… 命名，见 P2 §5.3）。
    @classmethod
    def passed(cls, warnings: list[Violation] | None = None) -> GateResult:
        return cls(ok=True, kind=None, warnings=warnings or [])

    @classmethod
    def raw_mutated(cls, changes: list[RawChange]) -> GateResult:
        return cls(ok=False, kind="raw_mutated", raw_changes=changes)

    @classmethod
    def check_failed(
        cls, violations: list[Violation], warnings: list[Violation] | None = None
    ) -> GateResult:
        return cls(ok=False, kind="check_failed", violations=violations, warnings=warnings or [])

    @classmethod
    def agent_error(cls, error_type: str | None) -> GateResult:
        return cls(ok=False, kind="agent_error", agent_error_type=error_type)

    @property
    def exit_code(self) -> int:
        return {
            None: EXIT_OK,
            "raw_mutated": EXIT_RAW_MUTATED,
            "check_failed": EXIT_CHECK_FAILED,
            "agent_error": EXIT_AGENT_ERROR,
        }[self.kind]


def enforce(
    root: Path,
    snapshot_before: dict[str, str],
    *,
    page_before: dict[str, PageMetaFingerprint] | None = None,
    baseline: frozenset[tuple[str, str, str]] = frozenset(),
) -> GateResult:
    """完整门禁：先判 `raw/` 完整性（更严重），再跑 `guanlan check`。

    断链（`_WARNING_KINDS`）只作警告、不阻断（决策8）；其余 kind 为阻断性。
    `baseline` 给出写操作前**已存在**的阻断性违规（决策7 的增量门禁）——只追究不在基线里的
    **新引入**违规，历史欠债不连累本次写入。默认空基线 = 全量阻断（独立 `enforce` 调用语义不变）。

    `page_before`（P2.1，决策P2.1-10）：写前的每页指纹快照。**缺省 None → 逐字节保持原行为**（独立
    `enforce`、heal 不传则源不回退/骤缩检测完全不参与）；非 None 时额外比对既有页**源不回退**
    （`sources.dropped`，阻断、进增量门禁 → 自愈）与**正文骤缩**（`body.shrank`，警告非阻断）。
    `sources.dropped` 非 `run_check` 产物，必不在 `baseline` 里，故增量过滤永不误压制它（决策P2.1-2）。
    """
    raw_changes = diff_raw(snapshot_before, snapshot_raw(root))
    if raw_changes:
        return GateResult.raw_mutated(raw_changes)
    check = run_check(Path(root) / "wiki")
    blocking, warnings = partition_violations(check.violations)
    # check 的非阻断警告（冲突条目格式）只报本次新引入的：历史欠债每次 ingest 都列一遍只是噪音。
    warnings = warnings + [w for w in check.warnings if _vkey(w) not in baseline]
    if page_before is not None:  # P2.1：源不回退（阻断）+ 正文骤缩（警告）
        dropped, shrank = _check_source_regression(page_before, snapshot_page_meta(root))
        blocking = blocking + dropped
        warnings = warnings + shrank
    new_blocking = [v for v in blocking if _vkey(v) not in baseline]
    if new_blocking:
        return GateResult.check_failed(new_blocking, warnings=warnings)
    return GateResult.passed(warnings=warnings)


def enforce_write_result(
    root: Path,
    snapshot_before: dict[str, str],
    run_result: AgentRunResult,
    *,
    page_before: dict[str, PageMetaFingerprint] | None = None,
    baseline: frozenset[tuple[str, str, str]] = frozenset(),
) -> GateResult:
    """写入口（ingest、query --backfill）收尾的统一裁决。

    - `run_result.ok` 为 False：agent 失败，**仍兜底 `raw/` 完整性**——变了 → raw_mutated，
      否则 → agent_error（不跑 check：半成品 wiki/ 无意义）。
    - `run_result.ok` 为 True：走完整 `enforce`（先 raw 后 check，断链作警告、阻断性增量判定）。

    `page_before`（P2.1，缺省 None）仅透传给**成功路径**的 `enforce`——agent 失败路径不跑 check、
    不算源回退（半成品 wiki 无意义，`gate.py` 失败语义不动，决策P2.1-10）。
    """
    if not run_result.ok:
        raw_changes = diff_raw(snapshot_before, snapshot_raw(root))
        if raw_changes:
            return GateResult.raw_mutated(raw_changes)
        return GateResult.agent_error(run_result.error_type)
    return enforce(root, snapshot_before, page_before=page_before, baseline=baseline)


@dataclass(frozen=True)
class GuardedWriteResult:
    """写门禁编排的结构化结果（决策P3.2-13）。

    `gate` 是最终门禁结论、`run_result` 是**待展示**的那一轮（成功取首轮、失败/报错取末轮）。
    `exit_code` / `final_text` 是便捷视图——让消费侧（heal）既能出干净 `--json`、又能自渲染人读
    报告，而无需从 stdout 反解。`run_guarded_write` 仅在此基础上加一次 `report_outcome` 打印。
    """

    gate: GateResult
    run_result: AgentRunResult
    # 度量（只读旁路，不参与裁决）：本次**所有** Agent 执行（首次 + 自愈）与编排总墙钟。
    runs: tuple[AgentRunResult, ...] = ()
    elapsed_s: float = 0.0

    @property
    def exit_code(self) -> int:
        return self.gate.exit_code

    @property
    def final_text(self) -> str:
        return self.run_result.final_text or ""


def run_guarded_write_result(
    root: Path,
    prompt: str,
    *,
    model: str | None = None,
    thinking: str | None = None,
    runner: AgentRunner | None = None,
    max_repair: int = MAX_REPAIR_ATTEMPTS,
    page_guard: bool = False,
) -> GuardedWriteResult:
    """写入口的统一编排核心，**不向 stdout 打印门禁报告**（决策P3.2-13）。

    快照 `raw/` → Agentao(`workspace-write`) → `enforce_write_result` → **确定性 frontmatter 引号修复**
    （仅 `page_guard` 路径）→ 有界自愈 → 结构化结果。门禁、修复、自愈、退出码全在此收口；是否打印
    交给调用方（`run_guarded_write` 薄壳打印，heal 自渲染）。进度行 `↻ …`/`✓ 确定性修正 …` 均走
    **stderr**（属编排核心、不污染 `--json` 的 stdout）。

    **确定性 frontmatter 引号修复（仅 page_guard 路径）**：首轮门禁若因 `frontmatter.unparsable`
    （字符串值引号写坏）失败，先零-LLM 修引号、重判一次，把这条最高频自愈轮省掉（见 `fmrepair.py`、
    docs/ingest-frontmatter-自愈消除.md）。page_guard=False 的 heal 跳过（保其逐字节不变契约）。

    **增量门禁（决策7/8）**：写操作**前**先取 `raw/` 快照与阻断性违规基线 `baseline`；门禁只追究
    **本次新引入**的阻断性违规（frontmatter/sources），历史断链/欠债不连累本次。断链全程作警告。

    **有界自愈（决策7）**：首轮门禁若 `check_failed`（即出现**新的阻断性**违规），把这些违规
    回喂新一轮 agent（独立子进程、不续接会话）就地修，最多 `max_repair` 轮。`raw_mutated`/`agent_error` 不自愈（完整性/运行时
    问题该硬失败）。成功后展示**首轮**的实质摘要（自愈轮只动元数据）；失败/报错展示最后一轮的结果。

    **`page_guard`（P2.1，默认 False，决策P2.1-10）**：核心**默认关** → heal（直调本核心）逐字节
    不变；薄壳 `run_guarded_write` 默认开 → ingest/backfill 自动守护。为真时写前多取一份**每页指纹**
    `page_before`，**写前取一次、贯穿所有自愈轮**（自愈本身不该再丢源），透传给 `enforce` 比对
    既有页源不回退（阻断→自愈）与正文骤缩（警告非阻断）。
    """
    started = time.monotonic()
    before = snapshot_raw(root)
    page_before = snapshot_page_meta(root) if page_guard else None  # P2.1：仅守护时取写前每页指纹
    baseline = check_baseline(root)  # 写前已存在的阻断性违规：增量门禁的基线
    first_result = run_agent_task(
        prompt,
        working_directory=root,
        permission_mode="workspace-write",
        model=model,
        thinking=thinking,
        runner=runner,
    )
    last_result = first_result
    runs = [first_result]
    gate = enforce_write_result(
        root, before, first_result, page_before=page_before, baseline=baseline
    )

    # 确定性 frontmatter 引号修复：写门禁最高频的自愈触发器是 `frontmatter.unparsable`
    # （字符串值引号写坏），这一类零-LLM 可修。先确定性修引号落盘，再用**真门禁重判**裁定——
    # 验收判据就是 `enforce_write_result` 本身（含 run_check + 源不回退 + raw 完整性），故决不会漏掉
    # 任何门禁校验；仍有新阻断违规的修复页**一律回滚**（只接受真省下自愈轮的修复，决不留半成品写），
    # 修不动/回滚的残留照样进下面的有界自愈（零回退）。**仅 page_guard 路径**（ingest/backfill/audit）
    # 启用：page_guard=False 的 heal 直调本核心、契约是「逐字节不变 + 越界写审计」，跳过修复保其行为不变。
    if page_guard and gate.kind == "check_failed":
        written = repair_unparsable_pages(root, gate.violations)
        if written:
            probe = enforce_write_result(
                root, before, first_result, page_before=page_before, baseline=baseline
            )
            stuck = {rel for rel in written if any(v.page == rel for v in probe.violations)}
            for rel in stuck:
                atomic_write_bytes(Path(root) / rel, written[rel])  # 仍阻断 → 原子回滚到原字节，最差=现状
            kept = [rel for rel in sorted(written) if rel not in stuck]
            if kept:
                print(
                    f"✓ 确定性修正 {len(kept)} 页 frontmatter 引号（免去自愈轮）",
                    file=sys.stderr,
                )
            # probe 反映回滚前状态；有回滚须重判得终态，无回滚 probe 即终态（省一次门禁扫描）。
            gate = (
                enforce_write_result(
                    root, before, first_result, page_before=page_before, baseline=baseline
                )
                if stuck
                else probe
            )

    attempt = 0
    while gate.kind == "check_failed" and attempt < max_repair:
        attempt += 1
        print(
            f"↻ 门禁未过（{len(gate.violations)} 条新阻断性违规），自动修复第 {attempt}/{max_repair} 轮…",
            file=sys.stderr,
        )
        # 本次新写错格式的冲突条目搭自愈轮的便车一起修（单独不触发自愈：它不阻断）。
        conflict_fixes = [w for w in gate.warnings if w.kind == CONFLICT_MALFORMED]
        last_result = run_agent_task(
            REPAIR_PROMPT.format(violations=_render_violations([*gate.violations, *conflict_fixes])),
            working_directory=root,
            permission_mode="workspace-write",
            model=model,
            thinking=thinking,  # 自愈轮沿用同一档位：用户选的是这次写入的档位，不是首轮的
            runner=runner,
        )
        runs.append(last_result)
        gate = enforce_write_result(
            root, before, last_result, page_before=page_before, baseline=baseline
        )

    # 成功时优先展示首轮摘要（实质内容）；失败/报错时展示最后一轮（错误来源）。
    return GuardedWriteResult(
        gate=gate,
        run_result=first_result if gate.ok else last_result,
        runs=tuple(runs),
        elapsed_s=time.monotonic() - started,
    )


def run_guarded_write(
    root: Path,
    prompt: str,
    *,
    model: str | None = None,
    thinking: str | None = None,
    runner: AgentRunner | None = None,
    max_repair: int = MAX_REPAIR_ATTEMPTS,
    page_guard: bool = True,
) -> int:
    """写入口（ingest、query --backfill）：调编排核心 → `report_outcome` 打印 → 退出码。

    薄壳，行为/输出与重构前**逐字节一致**（ingest 路径不回归）；结构化消费走 `run_guarded_write_result`。

    `page_guard`（P2.1，**默认 True**，决策P2.1-10）：薄壳默认开 → 其唯一两个调用方
    `ingest`/`query --backfill` 自动获得「既有页源不回退 + 正文骤缩」守护，**call site 不改**。
    """
    result = run_guarded_write_result(
        root,
        prompt,
        model=model,
        thinking=thinking,
        runner=runner,
        max_repair=max_repair,
        page_guard=page_guard,
    )
    report_outcome(result.gate, result.run_result)
    stats = format_run_stats(result)
    if stats:
        print(stats, file=sys.stderr)
    return result.exit_code


def _usage_int(mapping: dict, key: str) -> int:
    """信封计数字段归一：正 int 照取，缺失/负数/bool/字符串等一律记 0。

    与 agentao 的 `llm._usage.positive_int` 同口径，但**有意不 import**：观澜经子进程 JSON 信封与
    agentao 对话（P2 §4），不依赖其私有模块；信封字段本身就是这条契约的边界。
    """
    value = mapping.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def format_run_stats(result: GuardedWriteResult) -> str | None:
    """把本次写入的 Agent 用量汇成一行人读度量（走 stderr，不污染 stdout），无数据时返回 None。

    数据取自 `agentao run --format json` 信封现成的 `usage` / `tool_calls`（`AgentRunResult.raw`），
    累加首轮与全部自愈轮——自愈轮是独立子进程、各付一次冷启动，单列轮数便于看自愈拖了多少。
    **只有 token 合计 > 0 才输出**：fake runner / 子进程起不来（`raw=None`）没有信封；而 agentao 在
    出首个 token 前就失败（鉴权错、取消等）时信封里的 `usage` 照样在、只是全零——两种都不报，
    绝不打一行全零。某几轮没有可用用量时如实注明，免得把缺数据的那轮读成「零成本」。
    `tool_calls` 是工具调用次数，**不等于**模型请求次数。
    不记 prompt、原文或模型密钥，只有计数与耗时（见 docs/backlog/notes/ingest-performance-research.md）。
    """
    envelopes = [r.raw if isinstance(r.raw, dict) else {} for r in result.runs]
    usages = [e["usage"] if isinstance(e.get("usage"), dict) else {} for e in envelopes]
    per_run = [
        (_usage_int(u, "prompt_tokens"), _usage_int(u, "completion_tokens")) for u in usages
    ]
    prompt = sum(p for p, _ in per_run)
    completion = sum(c for _, c in per_run)
    if prompt + completion == 0:
        return None
    cache_read = sum(_usage_int(u, "cache_read_tokens") for u in usages)
    cache_write = sum(_usage_int(u, "cache_creation_tokens") for u in usages)
    # agentao 0.5.15 起 `usage.reasoning_tokens`：是 completion 的一部分（不是另加），旧版无此字段则不显示。
    reasoning = sum(_usage_int(u, "reasoning_tokens") for u in usages)
    tool_calls = sum(_usage_int(e, "tool_calls") for e in envelopes)
    missing = sum(1 for p, c in per_run if p + c == 0)
    minutes, seconds = divmod(int(round(result.elapsed_s)), 60)
    elapsed = f"{minutes}m{seconds:02d}s" if minutes else f"{seconds}s"
    repairs = len(result.runs) - 1
    # 计的是 Agent **执行**（每次一个 `agentao run` 子进程，总数含自愈），不是执行内部的模型迭代——
    # 一次执行内部可能有几十次迭代，信封不带迭代数，故不列，免得把「1 次」读成「1 轮对话」。
    notes = [f"其中自愈 {repairs} 次"] if repairs else []
    if missing:
        notes.append(f"{missing} 次无用量数据")
    rounds = f"Agent 执行 {len(result.runs)} 次" + (f"（{'，'.join(notes)}）" if notes else "")
    cache = "".join(
        [f"，缓存命中 {cache_read:,}" if cache_read else "",
         f"，缓存写入 {cache_write:,}" if cache_write else ""]
    )
    return (
        f"ℹ 用量：耗时 {elapsed} · {rounds} · 输入 {prompt:,} tokens{cache}"
        f" · 输出 {completion:,} tokens{f'（含推理 {reasoning:,}）' if reasoning else ''}"
        f" · 工具调用 {tool_calls}"
    )

_BRIEF_MAX_CHARS = 300
_agent_errors: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("guanlan_agent_errors", default=None)


def agent_error_brief(run_result: AgentRunResult, error_type: str | None = None) -> str:
    """Agentao 失败的一行说明（`类型：原因`），给任务清单这类只放得下一行的地方；全文仍由 `report_agent_error` 打印。

    LLM 报错标记前可能有半截回答，从标记处取；traceback 的结论在最后一行。"""
    et = error_type or run_result.error_type or "runtime_error"
    text = (run_result.final_text or "").strip()
    at = text.rfind(_LLM_API_ERROR_MARKER)
    if at >= 0:
        text = text[at:]
    elif "Traceback (most recent call last)" in text:
        text = text.splitlines()[-1]
    text = " ".join(text.split())
    if len(text) > _BRIEF_MAX_CHARS:
        text = text[:_BRIEF_MAX_CHARS] + "…"
    return f"{et}：{text}" if text else et


@contextlib.contextmanager
def collect_agent_errors() -> Iterator[list[str]]:
    """收集块内（同一线程）经 `report_agent_error` 报出的失败说明。

    写入口只返回退出码；一键入库要在任务里写明原因（#321），从这个唯一的报错出口取，不改各入口的返回值。"""
    errors: list[str] = []
    token = _agent_errors.set(errors)
    try:
        yield errors
    finally:
        _agent_errors.reset(token)


def report_agent_error(
    run_result: AgentRunResult, error_type: str | None = None, *, err: IO[str] | None = None
) -> None:
    """统一渲染"Agentao 运行失败"到 stderr（写入口与只读 query 共用，避免措辞漂移）。"""
    err = err or sys.stderr
    et = error_type or run_result.error_type or "runtime_error"
    errors = _agent_errors.get()
    if errors is not None:
        errors.append(agent_error_brief(run_result, et))
    print(f"✗ Agentao 运行失败（{et}）。", file=err)
    if run_result.final_text:
        print(run_result.final_text, file=err)


def report_outcome(
    gate: GateResult, run_result: AgentRunResult, *, out: IO[str] | None = None
) -> None:
    """打印写入口结论：成功 → 答案 + 门禁通过到 stdout；失败 → 违规项到 stderr。"""
    out = out or sys.stdout
    if gate.ok:
        if run_result.final_text:
            print(run_result.final_text, file=out)
        print("✓ 门禁通过（frontmatter + sources + raw/ 快照）。", file=out)
        _report_warnings(gate.warnings, file=out)
        return

    err = sys.stderr
    if gate.kind == "agent_error":
        report_agent_error(run_result, gate.agent_error_type, err=err)
    elif gate.kind == "raw_mutated":
        print("✗ raw/ 被改动（只读不可变被破坏）：", file=err)
        for change in gate.raw_changes:
            print(f"    [{change.kind}] raw/{change.path}", file=err)
        # **不把归因写死在 agent 头上**：门禁只比对前后两次快照，分不清改动出自本轮 agent 还是
        # 另一个进程。观澜的写协调是**进程级**的（`web/jobs.py` 单写者 + `workers=1`），跨进程无锁
        # （P2 §11 把并发锁明确推后、P4 §4.2 重申）。同时开着 `guanlan web` 或另一个终端在写时，
        # 这条红线会如实报出改动、却把因归错人——故文案里留出这一种可能，别让人去审一个没越界的 agent。
        print(
            "  注：若同时开着 `guanlan web` 或另一个终端在写本库，改动也可能来自那一侧"
            "——门禁只比对前后快照，分不清是谁改的。",
            file=err,
        )
        print("  raw/ 未保留副本，无法自动还原；请人工检查后重跑。", file=err)
    elif gate.kind == "check_failed":
        print(f"✗ 内容校验失败（{len(gate.violations)} 条新阻断性违规）：", file=err)
        for v in gate.violations:  # 只含本次新引入的违规：去掉「可直接摘除」提示（同 _render_violations）
            print(f"    [{v.kind}] {v.page}: {_vkey(v)[2]}", file=err)
        # `wiki.missing` 下那句"改动已留在磁盘"是**字面上的假话**——目录都没了，没有"改动"留在
        # 任何地方，而这句话恰好出现在用户最慌的时刻。故按违规类型分岔：别的 check 失败下它仍成立。
        # 顺带说一句 `raw/` 完好：`enforce` 先判 raw 再跑 check（见其 docstring），能走到
        # `check_failed` 就意味着 raw 快照 diff 为空——生成层没了的时候，这是唯一还能让人松口气的事实。
        if any(v.kind == "wiki.missing" for v in gate.violations):
            print(
                "  wiki/ 已不存在或不是目录，没有改动留在磁盘上。"
                "`raw/` 完好（快照门禁先于本检查核对过），生成层可从源重建。",
                file=err,
            )
        else:
            print("  wiki/ 改动已留在磁盘，供人工修正后重跑。", file=err)
        _report_warnings(gate.warnings, file=err)


def _report_warnings(warnings: list[Violation], *, file: IO[str]) -> None:
    """把非阻断告警**按 kind 分别**汇成一行（断链 / 正文骤缩并列，决策P2.1-3）。"""
    dangling = [w for w in warnings if w.kind == "wikilink.broken"]
    shrank = [w for w in warnings if w.kind == "body.shrank"]
    malformed = [w for w in warnings if w.kind == CONFLICT_MALFORMED]
    if dangling:
        pages = len({w.page for w in dangling})
        print(
            f"ℹ 另有 {len(dangling)} 处断链（{pages} 页，警告非阻断）：建库期正常，"
            "随后续资料加入会自我消除；如需排查可跑 `guanlan check`。",
            file=file,
        )
    if shrank:
        pages = len({w.page for w in shrank})
        print(
            f"ℹ 另有 {pages} 页正文骤缩（警告非阻断）：疑似覆盖重写而非增补合并，"
            "请自查是否误删旧论断（确属有意精简则忽略）。",
            file=file,
        )
    if malformed:
        print(
            f"ℹ 本次新写入 {len(malformed)} 条冲突条目格式不合约定（警告非阻断，`guanlan conflicts` 读不到）：",
            file=file,
        )
        for w in malformed:
            print(f"    {w.page}: {w.detail}", file=file)
