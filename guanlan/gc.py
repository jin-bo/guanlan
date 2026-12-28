"""`guanlan gc`：回收 `workspace/` 里已完成任务的中间产物（零 LLM，默认预览、`--yes` 才删）。

一个 946 份资料的库建完后 `workspace/` 占 169 MB（`parsed/` 86 MB + `uploads/` 70 MB），是 `raw/` 与 `wiki/` 之和的
2 倍多。本命令只回收两类**可再生、已无用**的东西：

- **`workspace/parsed/` 里已完成（`done`）一键入库任务的准备产物**：每份原件的 `<样本>.md`、`.origin.md`、
  `.toc.json`、分卷目录 `<样本>/`、解析图 `images/<样本>/`（同 `oneclick._doc_footprint`）。任务完成时这些都已
  落进 `raw/`，任务清单与日志保留（Web 任务卡、`import --status` 照常看）。
- **`workspace/flash/` 里的暂存候选**：快速收录成功会自己删，留下的都是中途失败的残留（下次同篇收录也会先删）。

**不碰**：`uploads/`（用户的原件，删了无从再生）；未完成、失败、放弃的任务的产物（`--resume`、重新导入要用）；
不属于任何任务的 `parsed/` 文件（不知道是谁的，不猜）。同一路径只要还被任何未完成的任务用到就不删。
有读不了的任务清单时不删 `parsed/`（不知道它护着什么）。`--yes` 时取库级锁，与入库、Web 任务互斥。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath

from .errors import EXIT_OK, GuanlanError
from .paths import require_kb_root

__all__ = ["GcItem", "GcPlan", "plan_gc", "apply_gc", "gc_entrypoint", "main"]


@dataclass(frozen=True)
class GcItem:
    path: str  # 相对库根 posix
    bytes: int
    reason: str  # "parsed" | "flash"
    task: str | None = None


@dataclass
class GcPlan:
    items: list[GcItem] = field(default_factory=list)
    kept_active: list[str] = field(default_factory=list)  # 已完成任务的产物，但还被未完成任务用到
    unreadable_tasks: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(i.bytes for i in self.items)


def _size(p: Path) -> int:
    if p.is_symlink() or p.is_file():
        try:
            return p.lstat().st_size
        except OSError:
            return 0
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def _footprint(task: dict) -> set[str]:
    """一个任务在 `workspace/parsed/` 下的产物（相对 parsed/ 的 posix 路径）。"""
    samples = {d.get("sample") for d in task.get("docs") or [] if isinstance(d, dict)}
    if not samples and task.get("kind") != "batch":  # 批量任务的 sample 只是任务名，不对应 parsed/ 路径
        samples = {task.get("sample")}
    out: set[str] = set()
    for s in samples:
        if isinstance(s, str) and s and "/" not in s and s not in (".", ".."):
            out |= {f"{s}.md", f"{s}.origin.md", f"{s}.toc.json", s, f"images/{s}"}
    for it in task.get("items") or []:
        rel = it.get("parsed") if isinstance(it, dict) else None
        if isinstance(rel, str) and rel.startswith("parsed/"):
            out.add(rel[len("parsed/") :])
    # 清单可能被改坏：`..`、`.`、空段、绝对路径一律不认（`a/..` 会让 rmtree 落到 parsed/ 乃至 workspace/）
    return {r for r in out if r and not PurePosixPath(r).is_absolute()
            and all(part not in ("", ".", "..") for part in r.split("/"))}


def _path_key(p: str) -> str:
    # 与 `oneclick._footprint_clash` 同口径：macOS 文件系统不分大小写、NFC/NFD 是同一个文件
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", p).casefold())


def _overlaps(a: str, b: str) -> bool:
    a, b = _path_key(a), _path_key(b)
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _read_tasks(root: Path) -> tuple[list[dict], list[str]]:
    """全部任务清单；读不了的另列（`oneclick.iter_tasks` 会静默跳过它们，这里不能）。"""
    d = root / "workspace" / "tasks"
    tasks: list[dict] = []
    bad: list[str] = []
    if not d.is_dir():
        return tasks, bad
    for path in sorted(d.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            bad.append(path.name)
            continue
        if not isinstance(data, dict) or data.get("task_id") != path.stem:
            bad.append(path.name)
            continue
        tasks.append(data)
    return tasks, bad


def plan_gc(root: Path) -> GcPlan:
    """只读：算出可回收的路径。"""
    plan = GcPlan()
    ws = root / "workspace"
    parsed = ws / "parsed"
    tasks, plan.unreadable_tasks = _read_tasks(root)
    if parsed.is_dir() and not plan.unreadable_tasks:
        parsed_real = parsed.resolve()
        protected: set[str] = set()
        for t in tasks:
            if t.get("state") != "done":
                protected |= _footprint(t)
        seen: set[str] = set()
        for t in tasks:
            # 没有 items 的已完成任务 = 原件全部已入库、什么都没解析（P4.40 §3）：同名产物不是它的
            if t.get("state") != "done" or not t.get("items"):
                continue
            for rel in sorted(_footprint(t)):
                if rel in seen:
                    continue
                seen.add(rel)
                p = parsed / rel
                if not (p.exists() or p.is_symlink()):
                    continue
                if any(_overlaps(rel, q) for q in protected):
                    plan.kept_active.append(f"workspace/parsed/{rel}")
                    continue
                try:  # 越界（`..`、符号链接逃逸）一律不动
                    (p.parent.resolve() / p.name).relative_to(parsed_real)
                except ValueError:
                    continue
                plan.items.append(GcItem(f"workspace/parsed/{rel}", _size(p), "parsed", t.get("task_id")))
        # 父目录已在清单里的，子路径不再单列（分卷 .md 在 <样本>/ 目录里）
        dirs = [i.path for i in plan.items if (root / i.path).is_dir() and not (root / i.path).is_symlink()]
        plan.items = [i for i in plan.items if not any(i.path.startswith(d + "/") for d in dirs)]
    flash = ws / "flash"
    if flash.is_dir():
        for p in sorted(flash.iterdir()):
            if p.suffix == ".md" and (p.is_file() or p.is_symlink()):
                plan.items.append(GcItem(p.relative_to(root).as_posix(), _size(p), "flash"))
    return plan


def apply_gc(root: Path, plan: GcPlan) -> None:
    """按计划删除。目录整棵删（不跟随符号链接），符号链接只删链接本身。"""
    for item in plan.items:
        p = root / item.path
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
        elif p.is_dir():
            shutil.rmtree(p)


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def format_plan(plan: GcPlan, *, applied: bool, json_output: bool) -> str:
    if json_output:
        return json.dumps(
            {
                "ok": True,
                "applied": applied,
                "total_bytes": plan.total_bytes,
                "items": [asdict(i) for i in plan.items],
                "kept_active": plan.kept_active,
                "unreadable_tasks": plan.unreadable_tasks,
            },
            ensure_ascii=False,
            indent=2,
        )
    lines: list[str] = []
    if plan.unreadable_tasks:
        lines.append(
            f"⚠ {len(plan.unreadable_tasks)} 个任务清单读不了（{'、'.join(plan.unreadable_tasks)}），"
            "不知道它们用着哪些准备产物，本次不回收 workspace/parsed/。"
        )
    if not plan.items:
        lines.insert(0, "✓ gc：workspace/ 里没有可回收的中间产物。")
        return "\n".join(lines)
    n_parsed = sum(1 for i in plan.items if i.reason == "parsed")
    n_flash = len(plan.items) - n_parsed
    head = "· gc" + ("" if applied else "（预览，未删除；确认后加 --yes）")
    head += (
        f"：{'已回收' if applied else '可回收'} {_human(plan.total_bytes)}"
        f"——已完成入库任务的准备产物 {n_parsed} 项、快速收录残留候选 {n_flash} 项"
    )
    lines.insert(0, head)
    for i in plan.items:
        lines.append(f"    - {i.path}（{_human(i.bytes)}）")
    if plan.kept_active:
        lines.append(f"  另有 {len(plan.kept_active)} 项仍被未完成的入库任务用到，保留。")
    lines.append("  workspace/uploads/ 是原件，gc 不动；不需要了请自行删除。")
    return "\n".join(lines)


def gc_entrypoint(root_dir: str | Path, *, yes: bool, json_output: bool) -> int:
    """`guanlan gc` 的单一落地：算计划 →（`--yes` 才）删 → 渲染。锁由 CLI 外层按 `needs_kb_lock` 取。"""
    try:
        root = require_kb_root(root_dir, writable=False)
        plan = plan_gc(root)
        if yes and plan.items:
            apply_gc(root, plan)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    print(format_plan(plan, applied=yes, json_output=json_output))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m guanlan.gc",
        description="回收 workspace/ 里已完成任务的中间产物（零 LLM，默认预览）。",
    )
    parser.add_argument("-C", "--dir", default=".", help="知识库根目录（默认当前目录）")
    parser.add_argument("--yes", action="store_true", help="确认删除（不带则只预览）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 契约")
    args = parser.parse_args(argv)
    return gc_entrypoint(args.dir, yes=args.yes, json_output=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
