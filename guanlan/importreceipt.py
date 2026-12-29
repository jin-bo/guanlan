"""`guanlan import` 的对外契约（P4.40，见 docs/P4.40-外部入库CLI契约.md）：任务号、提交记录、JSON 回执的派生字段。

只算不写：任务清单仍由 `oneclick.py` 读写，本模块不导入它（避免循环）。回执里的 `result` / `counts` / 逐份状态 /
`source_page` 都由清单与盘面现算，不进清单。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from .errors import EXIT_AGENT_ERROR, EXIT_CHECK_FAILED, EXIT_RAW_MUTATED
from .pages import iter_wiki_md, load_page_text
from .provenance import RAW_DIGEST_KEY, parse_digest_value
from .rawio import same_name_key

__all__ = ["SCHEMA_VERSION", "id_problem", "lookup_problem", "id_key", "make_request", "ingest_error_code", "derive"]

SCHEMA_VERSION = 1

_NEW_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# 与 `web/tasks.py` 的 `_ID_RE` 同形：两种任务同号时 `/api/tasks/{id}` 会找错（一致性由测试钉住）
WEB_JOB_ID_RE = re.compile(r"\d{8}-\d{6}-[a-z]+-[0-9a-f]{4}")
_WINDOWS_RESERVED = frozenset(
    ["con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))]
)

_INGEST_CODES = {
    EXIT_CHECK_FAILED: "check_failed",
    EXIT_RAW_MUTATED: "raw_mutated",
    EXIT_AGENT_ERROR: "agent_error",
}


def id_key(task_id: str) -> str:
    """任务号的比较键：只差大小写（或 NFC / NFD）的在 macOS、Windows 上是同一个清单文件。"""
    return same_name_key(same_name_key(task_id).casefold())


def id_problem(task_id: str) -> str | None:
    """新建任务时指定的任务号不合规 → 说明；合规 → None。"""
    if not _NEW_ID_RE.fullmatch(task_id):
        return "任务号只能用英文字母、数字、`_` 和 `-`，以字母或数字开头，至多 64 个字符。"
    low = task_id.casefold()
    if low in _WINDOWS_RESERVED:
        return f"任务号不能用系统保留名：{task_id}"
    if WEB_JOB_ID_RE.fullmatch(low):
        return f"任务号的写法与 Web 后台任务号相同，请换一个：{task_id}"
    return None


def lookup_problem(task_id: str) -> str | None:
    """查询用的任务号：旧规则生成的号（含中文、连续的点）也要认，只挡会离开任务目录的写法。"""
    if not task_id or task_id in (".", "..") or "/" in task_id or "\\" in task_id:
        return f"任务号不合法：{task_id!r}"
    return None


def make_request(kind: str, files: Iterable[tuple[str, str | None]], options: dict) -> dict:
    """提交记录：同一任务号再次提交时，与清单里的直接比较是否相等。不记路径，换个目录重试也认得出。

    文件按规范化后的名字排序：扫描按原名排序，同名的 NFC / NFD 写法次序可能不同。
    """
    entries = sorted(([same_name_key(name), sha] for name, sha in files), key=lambda e: e[0])
    return {"kind": kind, "files": entries, **options}


def ingest_error_code(exit_code: int) -> str:
    return _INGEST_CODES.get(exit_code, "internal")


def _source_pages(root: Path, items: list[dict]) -> dict[tuple[str, str], str]:
    """(raw 路径, 版本哈希) → 此刻 `raw_digest` 仍指向该版本的唯一 source 页。

    只扫一遍 `wiki/sources/`，不逐篇 `locate_source_page`：整批先落 `raw/` 再逐篇入库，还没入的那些都会退到
    全目录扫描，几十篇就是几十遍。
    """
    wanted = {(it["raw"], it["sha256"]) for it in items if it.get("raw") and it.get("sha256")}
    sources = root / "wiki" / "sources"
    if not wanted or not sources.is_dir():
        return {}
    shas = {sha for _, sha in wanted}
    found: dict[tuple[str, str], list[str]] = {}
    for page in iter_wiki_md(sources.parent, "sources"):
        if page.name.startswith("."):
            continue
        try:
            text = page.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not any(sha in text for sha in shas):  # 先按文本筛，不逐页解析 frontmatter
            continue
        key = parse_digest_value((load_page_text(text)[0] or {}).get(RAW_DIGEST_KEY))
        if key in wanted:
            found.setdefault(key, []).append(page.relative_to(root).as_posix())
    return {key: pages[0] for key, pages in found.items() if len(pages) == 1}  # 两页都认领：不猜


def _doc_view(doc: dict, items: list[dict], failure: tuple[str | None, str | None] | None) -> dict:
    states = [it.get("state") for it in items]
    bad: dict = {}
    if failure is not None:
        state = "failed"
        bad = {"error_code": failure[0], "error": failure[1]}
    elif "failed" in states:
        state = "failed"
    elif states and all(s == "done" for s in states):
        state = "done"
    elif states and all(s in ("done", "skipped") for s in states):
        state = "skipped"
    else:
        state = "pending"
    if not bad and state in ("failed", "skipped"):
        bad = next(it for it in items if it.get("state") == state)
    return {**doc, "state": state, "error_code": bad.get("error_code"), "error": bad.get("error")}


def derive(root: Path, task: dict, docs: list[dict]) -> dict:
    """由清单与盘面算出回执的派生字段。`docs` = `oneclick.doc_entries(task)`。"""
    items = task.get("items", [])
    batch = task.get("kind") == "batch"
    duplicates = task.get("duplicates") or []
    if not batch and duplicates:  # 单份且重复：没有参与导入的原件
        docs = []
    doc_views = []
    for i, d in enumerate(docs):
        its = [it for it in items if it.get("doc") == i] if batch else items
        failure = None
        if d.get("error_code"):
            failure = (d["error_code"], d.get("error"))
        elif not batch and task.get("state") == "failed":
            failure = (task.get("task_error_code"), task.get("reason"))
        doc_views.append(_doc_view(d, its, failure))
    counts = dict.fromkeys(("done", "failed", "skipped", "pending"), 0)
    for it in items:
        state = it.get("state")
        counts[state if state in counts else "pending"] += 1
    counts["duplicates"] = len(duplicates)
    result = None
    if task.get("state") == "done":
        result = "partial" if counts["skipped"] else "success"
    pages = _source_pages(root, items)
    keep = ("raw", "parsed", "chars", "pages", "path", "land", "state", "exit_code", "seconds", "error_code", "error")
    return {
        "result": result,
        "counts": counts,
        "docs": doc_views,
        "items": [
            {
                "doc": it.get("doc", 0),
                **{k: it.get(k) for k in keep},
                "source_page": pages.get((it.get("raw"), it.get("sha256"))),
            }
            for it in items
        ],
        "duplicates": duplicates,
        "ignored": task.get("ignored") or [],
    }
