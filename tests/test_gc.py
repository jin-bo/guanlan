"""`guanlan gc`：回收 workspace/ 里已完成入库任务的准备产物与快速收录残留候选（零 LLM）。"""

import json
from pathlib import Path

from guanlan.cli import build_parser
from guanlan.errors import EXIT_OK
from guanlan.gc import gc_entrypoint, plan_gc
from guanlan.kblock import needs_kb_lock


def _kb(tmp_path: Path) -> Path:
    for name in ("AGENTAO.md", "SCHEMA.md"):
        (tmp_path / name).write_text("# x\n", encoding="utf-8")
    (tmp_path / "raw").mkdir()
    (tmp_path / "wiki").mkdir()
    return tmp_path


def _task(root: Path, task_id: str, state: str, samples: list[str], *, split: str | None = None) -> None:
    d = root / "workspace" / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    items = [{"parsed": f"parsed/{s}.md", "raw": f"{s}.md", "state": "done"} for s in samples]
    if split:
        items = [{"parsed": f"parsed/{split}/{split}-01.md", "raw": f"{split}/{split}-01.md"}]
    task = {
        "task_id": task_id,
        "kind": "batch" if len(samples) > 1 else "file",
        "sample": samples[0] if len(samples) == 1 else "批次",
        "state": state,
        "docs": [{"sample": s} for s in samples],
        "items": items,
    }
    (d / f"{task_id}.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")


def _parsed(root: Path, sample: str, *, split: bool = False) -> None:
    p = root / "workspace" / "parsed"
    p.mkdir(parents=True, exist_ok=True)
    (p / f"{sample}.md").write_text("整理稿" * 10, encoding="utf-8")
    (p / f"{sample}.origin.md").write_text("原稿", encoding="utf-8")
    (p / "images" / sample).mkdir(parents=True)
    (p / "images" / sample / "a.png").write_bytes(b"x" * 100)
    if split:
        (p / sample).mkdir()
        (p / sample / f"{sample}-01.md").write_text("分卷", encoding="utf-8")


def test_gc_preview_then_apply(tmp_path, capsys):
    root = _kb(tmp_path)
    _parsed(root, "甲", split=True)
    _parsed(root, "乙")
    _parsed(root, "孤")  # 不属于任何任务：不动
    _task(root, "t1", "done", ["甲"], split="甲")
    _task(root, "t2", "failed", ["乙"])  # 失败任务的产物 --resume 要用：不动
    (root / "workspace" / "flash").mkdir()
    (root / "workspace" / "flash" / "doc.md").write_text("残留", encoding="utf-8")
    (root / "workspace" / "uploads").mkdir()
    (root / "workspace" / "uploads" / "甲.pdf").write_bytes(b"%PDF")

    paths = sorted(i.path for i in plan_gc(root).items)
    assert paths == [
        "workspace/flash/doc.md",
        "workspace/parsed/images/甲",
        "workspace/parsed/甲",
        "workspace/parsed/甲.md",
        "workspace/parsed/甲.origin.md",
    ]
    assert gc_entrypoint(root, yes=False, json_output=False) == EXIT_OK
    out = capsys.readouterr().out
    assert "预览" in out and "uploads/ 是原件" in out
    assert (root / "workspace" / "parsed" / "甲.md").exists()  # 预览不删

    assert gc_entrypoint(root, yes=True, json_output=True) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["applied"] and data["total_bytes"] > 0
    ws = root / "workspace"
    assert not (ws / "parsed" / "甲.md").exists() and not (ws / "parsed" / "甲").exists()
    assert not (ws / "flash" / "doc.md").exists()
    assert (ws / "parsed" / "乙.md").exists() and (ws / "parsed" / "孤.md").exists()
    assert (ws / "uploads" / "甲.pdf").exists() and (ws / "tasks" / "t1.json").exists()
    assert plan_gc(root).items == []  # 幂等


def test_gc_keeps_paths_still_used_by_active_task(tmp_path):
    """同一份原件先完成、又在一个未完成的任务里重新导入：产物还在用，不删。"""
    root = _kb(tmp_path)
    _parsed(root, "甲")
    _task(root, "t1", "done", ["甲"])
    _task(root, "t2", "awaiting_confirm", ["甲"])
    plan = plan_gc(root)
    assert plan.items == [] and "workspace/parsed/甲.md" in plan.kept_active


def test_gc_refuses_parsed_when_a_task_file_is_unreadable(tmp_path, capsys):
    root = _kb(tmp_path)
    _parsed(root, "甲")
    _task(root, "t1", "done", ["甲"])
    (root / "workspace" / "tasks" / "坏.json").write_text("{", encoding="utf-8")
    plan = plan_gc(root)
    assert plan.items == [] and plan.unreadable_tasks == ["坏.json"]
    gc_entrypoint(root, yes=True, json_output=False)
    assert "本次不回收" in capsys.readouterr().out and (root / "workspace" / "parsed" / "甲.md").exists()


def test_gc_does_not_follow_symlink_out_of_parsed(tmp_path):
    root = _kb(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "keep.md").write_text("库外", encoding="utf-8")
    (root / "workspace" / "parsed").mkdir(parents=True)
    (root / "workspace" / "parsed" / "甲").symlink_to(outside, target_is_directory=True)
    _task(root, "t1", "done", ["甲"])
    gc_entrypoint(root, yes=True, json_output=False)
    assert (outside / "keep.md").exists()


def test_gc_cli_wiring():
    args = build_parser().parse_args(["gc"])
    assert args.command == "gc" and not needs_kb_lock(args)
    assert needs_kb_lock(build_parser().parse_args(["gc", "--yes"]))


def test_gc_rejects_dotdot_parsed_paths(tmp_path):
    """任务清单里 `parsed/a/..`、`parsed/..` 这类路径不能让 gc 删掉整个 parsed/ 或 workspace/。"""
    root = _kb(tmp_path)
    _parsed(root, "甲")
    (root / "workspace" / "uploads").mkdir()
    (root / "workspace" / "uploads" / "x.pdf").write_bytes(b"%PDF")
    d = root / "workspace" / "tasks"
    d.mkdir(parents=True)
    task = {"task_id": "t1", "state": "done", "docs": [],
            "items": [{"parsed": "parsed/甲/.."}, {"parsed": "parsed/.."}, {"parsed": "parsed//x"}]}
    (d / "t1.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    assert plan_gc(root).items == []
    gc_entrypoint(root, yes=True, json_output=False)
    assert (root / "workspace" / "parsed" / "甲.md").exists() and (root / "workspace" / "uploads" / "x.pdf").exists()


def test_gc_protection_ignores_case_and_unicode_form(tmp_path):
    """macOS 上大小写、NFC/NFD 不同的名字是同一个文件：未完成任务护着的产物不能因写法不同被删。"""
    import unicodedata

    root = _kb(tmp_path)
    _parsed(root, "Report")
    _task(root, "t1", "done", ["Report"])
    _task(root, "t2", "running", ["report"])
    assert plan_gc(root).items == []
    nfd = unicodedata.normalize("NFD", "café")
    _task(root, "t3", "done", [nfd])
    _task(root, "t4", "paused", [unicodedata.normalize("NFC", "café")])
    assert not [i for i in plan_gc(root).items if "caf" in i.path]
