"""P4.30 一键入库：任务清单、①–⑥ 编排、确认、冲突预检、落盘续跑、暂停/继续、库级锁、CLI。"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from guanlan import oneclick
from guanlan.cli import main as cli_main
from guanlan.errors import EXIT_OK, EXIT_USAGE
from guanlan.kblock import KBLockBusy, acquire, read_holder
from guanlan.oneclick import (
    OneClickError,
    active_task,
    cancel,
    confirm,
    load_task,
    prepare,
    recover_stale,
    resume,
    save_task,
)
from guanlan.provenance import compute_raw_digest, format_digest_value
from guanlan.rawio import raw_slug


def _para(n: int, tag: str = "文") -> str:
    sent = (tag * 49) + "。"
    k, r = divmod(n, 50)
    return sent * k + tag * r


def _book(chapters: int = 3, size: int = 15_000, image: str | None = None) -> str:
    out = ["# 示例书", ""]
    for i in range(1, chapters + 1):
        out += [f"## 第{i}章 题{i}", ""]
        if image and i == 2:
            out += [f"![图]({image})", ""]
        left = size
        while left > 0:
            out += [_para(min(2_000, left)), ""]
            left -= 2_000
    return "\n".join(out)


@pytest.fixture
def book(tmp_path: Path) -> Path:
    p = tmp_path / "src" / "示例书.md"
    p.parent.mkdir()
    p.write_text(_book(), encoding="utf-8")
    return p


class FakeIngest:
    """假 ingest：记调用、建 source 页并 stamp raw_digest（与真 ingest 成功后的盘面一致）。"""

    def __init__(self, fail: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.fail = set(fail or ())

    def __call__(self, raw_rel: str, root: Path) -> int:
        self.calls.append(raw_rel)
        if raw_rel in self.fail:
            return 5
        stem = raw_slug(Path(raw_rel).stem)
        page = root / "wiki" / "sources" / f"{stem}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        digest = format_digest_value(raw_rel, compute_raw_digest(root / raw_rel))
        page.write_text(
            f"---\ntitle: {stem}\ntype: source\ntags: []\nsources: []\nlast_updated: 2026-11-10\n"
            f"raw_digest: '{digest}'\n---\n\n摘要\n",
            encoding="utf-8",
        )
        return 0


def _prepare(kb: Path, src: Path, **kw) -> dict:
    with acquire(kb, "test"):
        return prepare(kb, src, origin_kind="cli", **kw)


def _confirm(kb: Path, task: dict, ingest, **kw):
    with acquire(kb, "test"):
        return confirm(kb, task["task_id"], ingest=ingest, **kw)


def _resume(kb: Path, task: dict, ingest, **kw):
    with acquire(kb, "test"):
        recover_stale(kb)
        return resume(kb, task["task_id"], ingest=ingest, **kw)


# ── ①–④ 与确认 ───────────────────────────────────────────────────────────────


def test_prepare_stops_at_confirm_without_touching_raw(kb: Path, book: Path):
    task = _prepare(kb, book)
    assert task["state"] == "awaiting_confirm"
    assert list((kb / "raw").iterdir()) == []
    parsed = kb / "workspace" / "parsed"
    assert (parsed / "示例书.origin.md").is_file()
    assert (parsed / "示例书.md").is_file()
    assert (parsed / "示例书" / "示例书-目录.md").is_file()
    assert len(task["items"]) == 3
    assert task["items"][0]["raw"] == "raw/示例书/示例书-01-第1章-题1.md"
    assert load_task(kb, task["task_id"])["state"] == "awaiting_confirm"
    assert task["precheck"]["status"] == "ok"
    assert task["estimate_seconds"] == 3 * oneclick.DEFAULT_ITEM_SECONDS
    # 确认前两种模式都估好（P5.6）：Web 勾选快速收录时据此切换，CLI 摘要也列出
    assert task["estimate_flash_seconds"] == 3 * oneclick.FLASH_DEFAULT_ITEM_SECONDS
    assert any("若选快速收录" in line for line in oneclick.summary_lines(task))


def test_confirm_lands_and_ingests_in_order(kb: Path, book: Path):
    task = _prepare(kb, book)
    ingest = FakeIngest()
    code, task = _confirm(kb, task, ingest)
    assert code == EXIT_OK
    assert task["state"] == "done"
    assert ingest.calls == [it["raw"] for it in task["items"]]
    for it in task["items"]:
        assert it["land"] == "written" and it["state"] == "done"
        text = (kb / it["raw"]).read_text(encoding="utf-8")
        assert "split:" in text and "origin:" in text
    assert not (kb / "raw" / "示例书.md").exists()  # 拆后不落整本
    assert not (kb / "raw" / "示例书" / "示例书-目录.md").exists()  # 目录索引只留 parsed/
    assert task["links_before"] is not None and task["links_after"] is not None
    log = (kb / task["log"]).read_text(encoding="utf-8")
    assert "[3/3] 入库" in log and "完成" in log


def test_small_document_lands_unsplit(kb: Path, tmp_path: Path):
    src = tmp_path / "短文.md"
    src.write_text("# 短文\n\n" + _para(2_000) + "\n", encoding="utf-8")
    task = _prepare(kb, src)
    assert [it["raw"] for it in task["items"]] == ["raw/短文.md"]
    code, task = _confirm(kb, task, FakeIngest())
    assert code == EXIT_OK and (kb / "raw" / "短文.md").is_file()


def test_confirm_rejected_when_parsed_product_changed(kb: Path, book: Path):
    task = _prepare(kb, book)
    part = kb / "workspace" / task["items"][0]["parsed"]
    part.write_text(part.read_text(encoding="utf-8") + "改动\n", encoding="utf-8")
    with pytest.raises(OneClickError, match="被改动"):
        _confirm(kb, task, FakeIngest())
    assert load_task(kb, task["task_id"])["state"] == "failed"
    assert list((kb / "raw").iterdir()) == []


def test_cancel_keeps_parsed_and_raw_unchanged(kb: Path, book: Path):
    task = _prepare(kb, book)
    cancel(kb, task["task_id"])
    assert load_task(kb, task["task_id"])["state"] == "cancelled"
    assert (kb / "workspace" / "parsed" / "示例书.md").is_file()
    assert list((kb / "raw").iterdir()) == []
    assert active_task(kb) is None


def test_only_one_active_task(kb: Path, book: Path):
    _prepare(kb, book)
    with pytest.raises(OneClickError, match="未完成"):
        _prepare(kb, book)


def test_dry_run_creates_no_task(kb: Path, book: Path):
    task = _prepare(kb, book, dry_run=True)
    assert task["dry_run"] is True
    assert not (kb / "workspace" / "tasks").exists() or not list((kb / "workspace" / "tasks").glob("*.json"))
    assert (kb / "workspace" / "parsed" / "示例书.md").is_file()


# ── 冲突预检（§5） ───────────────────────────────────────────────────────────


def test_unowned_existing_file_is_hard_conflict(kb: Path, book: Path):
    (kb / "raw" / "示例书.md").write_text("手工放入\n", encoding="utf-8")
    task = _prepare(kb, book)
    assert task["precheck"]["status"] == "conflict"
    with pytest.raises(OneClickError, match="不可覆盖"):
        _confirm(kb, task, FakeIngest(), overwrite=True)


def test_slug_collision_detected_in_precheck(kb: Path, book: Path):
    (kb / "raw" / "别处").mkdir()
    (kb / "raw" / "别处" / "示例书-01-第1章-题1.md").write_text("x\n", encoding="utf-8")
    task = _prepare(kb, book)
    assert task["precheck"]["status"] == "conflict"
    assert any("slug" in d for d in task["precheck"]["details"])


def test_same_set_owned_by_old_task_is_overwritable(kb: Path, book: Path):
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    task2 = _prepare(kb, book)
    assert task2["precheck"]["status"] == "overwritable"
    with pytest.raises(OneClickError, match="覆盖"):
        _confirm(kb, task2, FakeIngest())
    code, task2 = _confirm(kb, task2, FakeIngest(), overwrite=True)
    assert code == EXIT_OK and task2["state"] == "done"


def test_hidden_file_in_part_folder_does_not_block_overwrite(kb: Path, book: Path):
    """Finder 的 `.DS_Store` 不是库内容：不能把「可覆盖」变成「冲突」。"""
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    (kb / "raw" / "示例书" / ".DS_Store").write_bytes(b"\0")
    task2 = _prepare(kb, book)
    assert task2["precheck"]["status"] == "overwritable"


def test_visible_unowned_file_in_part_folder_still_conflicts(kb: Path, book: Path):
    """过滤隐藏文件后，可见的非任务文件照样报冲突（防过滤吞掉该报的）。"""
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    (kb / "raw" / "示例书" / "手工笔记.txt").write_text("x\n", encoding="utf-8")
    task2 = _prepare(kb, book)
    assert task2["precheck"]["status"] == "conflict"
    assert any("手工笔记.txt" in d for d in task2["precheck"]["details"])


def test_resume_with_overwrite_unblocks_overwritable_pause(kb: Path, book: Path):
    """暂停后复检发现可覆盖的旧文件：不带 overwrite 继续仍停下，带上才继续（「冲突」不受影响）。"""
    from guanlan.oneclick import resume

    _confirm(kb, _prepare(kb, book), FakeIngest())
    task = _prepare(kb, book)
    assert task["precheck"]["status"] == "overwritable"
    # 模拟「确认时尚无旧文件、落了一份后暂停，复检才发现可覆盖」的盘面
    task.update(state="paused", overwrite=False)
    task["stages"]["confirm"] = "done"
    first = task["items"][0]
    first.update(land="written", sha256=oneclick.sha256_file(kb / first["raw"]), images={})
    oneclick.save_task(kb, task)
    with acquire(kb, "test"):
        code, t = resume(kb, task["task_id"], ingest=FakeIngest())
    assert code != EXIT_OK and t["state"] == "paused"
    with acquire(kb, "test"):
        code, t = resume(kb, task["task_id"], ingest=FakeIngest(), overwrite=True)
    assert code == EXIT_OK and t["state"] == "done"


def test_resume_overwrite_ignored_when_nothing_overwritable(kb: Path, book: Path):
    from guanlan.oneclick import resume

    task = _prepare(kb, book)
    task.update(state="paused", overwrite=False)
    task["stages"]["confirm"] = "done"
    oneclick.save_task(kb, task)
    with acquire(kb, "test"):
        code, t = resume(kb, task["task_id"], ingest=FakeIngest(), overwrite=True)
    assert code == EXIT_OK and t["overwrite"] is False


def test_hand_edited_file_from_old_task_is_conflict_not_overwritable(kb: Path, book: Path):
    """旧任务写下的文件被手工改过：覆盖会悄悄冲掉改动，判冲突。"""
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    edited = kb / task["items"][0]["raw"]
    edited.write_text(edited.read_text(encoding="utf-8") + "\n手工补注。\n", encoding="utf-8")
    task2 = _prepare(kb, book)
    assert task2["precheck"]["status"] == "conflict"
    assert any("被改动" in d for d in task2["precheck"]["details"])


def test_changed_part_count_is_conflict(kb: Path, book: Path, tmp_path: Path):
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    book.write_text(_book(chapters=4), encoding="utf-8")
    task2 = _prepare(kb, book)
    assert task2["precheck"]["status"] == "conflict"


def test_raw_change_after_prepare_invalidates_confirmation(kb: Path, book: Path):
    task = _prepare(kb, book)
    (kb / "raw" / "示例书").mkdir()
    (kb / "raw" / "示例书" / "手工.md").write_text("x\n", encoding="utf-8")
    with pytest.raises(OneClickError, match="变化"):
        _confirm(kb, task, FakeIngest())
    task = load_task(kb, task["task_id"])
    assert task["state"] == "awaiting_confirm"
    assert task["precheck"]["status"] == "conflict"


# ── 失败、暂停、继续 ─────────────────────────────────────────────────────────


def test_failure_pauses_and_resume_retries_that_item(kb: Path, book: Path):
    task = _prepare(kb, book)
    second = task["items"][1]["raw"]
    code, task = _confirm(kb, task, FakeIngest(fail={second}))
    assert code == 5
    assert task["state"] == "paused"
    assert [it["state"] for it in task["items"]] == ["done", "failed", "pending"]
    ingest = FakeIngest()
    code, task = _resume(kb, task, ingest)
    assert code == EXIT_OK and task["state"] == "done"
    assert ingest.calls == [it["raw"] for it in task["items"][1:]]  # 第 1 篇按记录+指纹跳过


def test_user_pause_between_items(kb: Path, book: Path):
    task = _prepare(kb, book)
    ingest = FakeIngest()
    code, task = _confirm(kb, task, ingest, should_pause=lambda: len(ingest.calls) >= 1)
    assert code == EXIT_OK
    assert task["state"] == "paused" and task.get("paused_by_user")
    assert len(ingest.calls) == 1
    code, task = _resume(kb, task, FakeIngest())
    assert task["state"] == "done"


def test_running_item_after_crash_is_reingested_even_if_digest_matches(kb: Path, book: Path):
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    task = load_task(kb, task["task_id"])
    task["state"] = "running"
    task["items"][0]["state"] = "running"
    save_task(kb, task)
    ingest = FakeIngest()
    code, task = _resume(kb, task, ingest)
    assert ingest.calls == [task["items"][0]["raw"]]


def test_raw_modified_stops_resume(kb: Path, book: Path):
    task = _prepare(kb, book)
    code, task = _confirm(kb, task, FakeIngest(fail={"raw/示例书/示例书-02-第2章-题2.md"}))
    (kb / task["items"][2]["raw"]).write_text("被人改了\n", encoding="utf-8")
    code, task = _resume(kb, task, FakeIngest())
    assert code == EXIT_USAGE and task["state"] == "paused"


def test_land_failure_midway_then_resume_without_conflict(kb: Path, book: Path, monkeypatch):
    task = _prepare(kb, book)
    real = oneclick.commit_md_with_images
    n = {"k": 0}

    def flaky(*a, **kw):
        n["k"] += 1
        if n["k"] == 2:
            raise OSError("磁盘满")
        return real(*a, **kw)

    monkeypatch.setattr(oneclick, "commit_md_with_images", flaky)
    with pytest.raises(OSError):
        _confirm(kb, task, FakeIngest())
    task = load_task(kb, task["task_id"])
    assert [it["land"] for it in task["items"]] == ["written", "writing", "pending"]
    monkeypatch.setattr(oneclick, "commit_md_with_images", real)
    task["state"] = "running"  # 进程崩溃后的样子
    save_task(kb, task)
    code, task = _resume(kb, task, FakeIngest())
    assert code == EXIT_OK and task["state"] == "done"


def test_writing_recovery_when_commit_succeeded_but_manifest_not_updated(kb: Path, book: Path):
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    task = load_task(kb, task["task_id"])
    task["items"][1]["land"] = "writing"
    task["items"][1]["state"] = "pending"
    task["stages"]["land"] = "pending"
    task["state"] = "paused"
    save_task(kb, task)
    code, task = _resume(kb, task, FakeIngest())
    assert code == EXIT_OK and task["items"][1]["land"] == "written"


def test_writing_recovery_with_mismatch_stops(kb: Path, book: Path):
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())
    task = load_task(kb, task["task_id"])
    task["items"][1]["land"] = "writing"
    task["stages"]["land"] = "pending"
    task["state"] = "paused"
    save_task(kb, task)
    (kb / task["items"][1]["raw"]).write_text("不符\n", encoding="utf-8")
    code, task = _resume(kb, task, FakeIngest())
    assert code == EXIT_USAGE and "不符" in task["reason"]


def test_recover_stale_marks_preparing_failed_and_running_paused(kb: Path, book: Path):
    task = _prepare(kb, book)
    task["state"] = "preparing"
    save_task(kb, task)
    with acquire(kb, "test"):
        recover_stale(kb)
    assert load_task(kb, task["task_id"])["state"] == "failed"


# ── 图片 ─────────────────────────────────────────────────────────────────────


def test_images_follow_parts_into_raw(kb: Path, tmp_path: Path):
    src_dir = tmp_path / "src"
    (src_dir / "pics").mkdir(parents=True)
    (src_dir / "pics" / "a.png").write_bytes(b"\x89PNG fake")
    src = src_dir / "图书.md"
    src.write_text(_book(image="pics/a.png"), encoding="utf-8")
    task = _prepare(kb, src)
    part2 = kb / "workspace" / task["items"][1]["parsed"]
    assert "](../images/图书/图书-1.png)" in part2.read_text(encoding="utf-8")
    assert task["warnings"] == []
    _confirm(kb, task, FakeIngest())
    stem = Path(task["items"][1]["raw"]).stem
    assert (kb / "raw" / "图书" / "images" / stem / f"{stem}-1.png").is_file()
    assert f"](images/{stem}/{stem}-1.png)" in (kb / task["items"][1]["raw"]).read_text(encoding="utf-8")
    assert not (kb / "raw" / "图书" / "images" / Path(task["items"][0]["raw"]).stem).exists()


def test_missing_image_is_warning_not_failure(kb: Path, tmp_path: Path):
    src = tmp_path / "缺图.md"
    src.write_text(_book(image="nowhere/x.png"), encoding="utf-8")
    task = _prepare(kb, src)
    assert task["warnings"] and "nowhere/x.png" in task["warnings"][0]
    code, task = _confirm(kb, task, FakeIngest())
    assert code == EXIT_OK


# ── 库级锁 ───────────────────────────────────────────────────────────────────


def test_lock_is_exclusive_and_shows_holder(kb: Path):
    lock = acquire(kb, "cli: ingest")
    try:
        with pytest.raises(KBLockBusy) as ei:
            acquire(kb, "web")
        assert "cli: ingest" in str(ei.value)
        assert read_holder(kb)["origin"] == "cli: ingest"
    finally:
        lock.release()
    acquire(kb, "web").release()


def test_lock_released_when_holder_process_exits(kb: Path):
    code = f"from guanlan.kblock import acquire; acquire({str(kb)!r}, 'child'); print('ok')"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "ok"
    acquire(kb, "after").release()


def test_nested_child_of_lock_holder_passes_unrelated_process_refused(kb: Path):
    """持锁写运行里 Agent 在 shell 跑的 guanlan 子命令（继承令牌）放行；没有令牌的无关进程照常被拒。"""
    import os

    from guanlan.kblock import TOKEN_ENV

    code = (
        "from guanlan.kblock import acquire, KBLockBusy\n"
        f"try:\n    lk = acquire({str(kb)!r}, 'child')\n    print('nested' if lk.nested else 'held')\n"
        "except KBLockBusy:\n    print('busy')\n"
    )
    lock = acquire(kb, "cli: ingest")
    try:
        inherit = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        assert inherit.stdout.strip() == "nested"
        env = {k: v for k, v in os.environ.items() if k != TOKEN_ENV}
        stranger = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env)
        assert stranger.stdout.strip() == "busy"
        env[TOKEN_ENV] = "someone-else"
        forged = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env)
        assert forged.stdout.strip() == "busy"
        assert read_holder(kb)["origin"] == "cli: ingest"  # 嵌套放行不改写执行者信息
    finally:
        lock.release()
    # 持有者释放后令牌失效、环境还原：之后起的进程走正常取锁
    assert TOKEN_ENV not in os.environ or os.environ[TOKEN_ENV] != lock.holder["token"]
    after = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert after.stdout.strip() == "held"


def test_token_from_earlier_hold_rejected_on_next_hold(kb: Path):
    """上一次持锁期间派生、活得更久的进程（后台 shell、长驻 MCP server）拿着旧令牌：下一次持锁时不放行。"""
    import os


    code = (
        "from guanlan.kblock import acquire, KBLockBusy\n"
        f"try:\n    acquire({str(kb)!r}, 'child')\n    print('passed')\n"
        "except KBLockBusy:\n    print('busy')\n"
    )
    first = acquire(kb, "web")
    stale_env = dict(os.environ)  # 第一次持锁期间派生的子进程看到的环境
    first.release()
    second = acquire(kb, "web")
    try:
        assert second.holder["token"] != first.holder["token"]
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=stale_env)
        assert out.stdout.strip() == "busy"
    finally:
        second.release()


def test_json_mode_always_prints_one_json_document(kb: Path, capsys):
    """--json：用法错误 / 找不到任务等提前退出也在 stdout 给一份 JSON。"""
    import json as _json

    code = oneclick.import_entrypoint(kb, src=None, do_resume=True, json_output=True, interactive=False)
    assert code == EXIT_USAGE
    out = _json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["exit_code"] == EXIT_USAGE and "没有未完成" in out["error"]


def test_dry_run_only_with_import_file(kb: Path):
    """`--resume --dry-run` / `--cancel --dry-run` 不能悄悄忽略 --dry-run 去真入库 / 真放弃。"""

    def boom(raw_rel: str, root: Path) -> int:  # pragma: no cover - 不应被调用
        raise AssertionError("dry-run 不得触发 ingest")

    for kw in ({"do_resume": True}, {"do_cancel": True}, {"status": True}):
        code = oneclick.import_entrypoint(kb, src=None, dry_run=True, ingest=boom, interactive=False, **kw)
        assert code == EXIT_USAGE


def test_cli_graph_takes_kb_lock_like_web_graph():
    from guanlan.cli import build_parser
    from guanlan.kblock import needs_kb_lock

    assert needs_kb_lock(build_parser().parse_args(["graph"]))
    assert not needs_kb_lock(build_parser().parse_args(["check"]))


def test_release_keeps_token_key_in_environ(kb: Path):
    """释放只换值不删键：多线程宿主里别的线程拷贝 os.environ 时不会撞上键数变化。"""
    import os

    from guanlan.kblock import TOKEN_ENV, reserve_token_slot

    reserve_token_slot()
    keys = len(os.environ)
    lock = acquire(kb, "web")
    assert os.environ[TOKEN_ENV] == lock.holder["token"] and len(os.environ) == keys
    lock.release()
    assert TOKEN_ENV in os.environ and os.environ[TOKEN_ENV] != lock.holder["token"] and len(os.environ) == keys


def test_sample_named_images_does_not_claim_shared_image_root(kb: Path, tmp_path: Path):
    (kb / "raw" / "images" / "别的文档").mkdir(parents=True)
    (kb / "raw" / "images" / "别的文档" / "a.png").write_bytes(b"\x89PNG")
    src = tmp_path / "images.md"
    src.write_text("# 图集\n\n正文。\n", encoding="utf-8")
    task = _prepare(kb, src)
    assert task["sample"] != "images"
    assert task["precheck"]["status"] == "ok"


def test_readonly_lock_file_still_excludes(kb: Path):
    """锁文件对本用户只读（共享库里别人建的）：仍用只读描述符取锁、照样互斥，不静默退化成无锁。"""
    import os

    if os.geteuid() == 0:
        pytest.skip("root 无视文件权限")
    lockfile = kb / ".guanlan.lock"
    lockfile.write_text("", encoding="utf-8")
    lockfile.chmod(0o444)
    try:
        lock = acquire(kb, "cli: ingest")
        try:
            assert lock.held and not lock.nested
            code = f"from guanlan.kblock import acquire, KBLockBusy\ntry:\n    acquire({str(kb)!r}, 'x')\n    print('held')\nexcept KBLockBusy:\n    print('busy')\n"
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
            assert out.stdout.strip() == "busy"
        finally:
            lock.release()
    finally:
        lockfile.chmod(0o644)


def test_import_refused_inside_a_write_run(kb: Path, book: Path):
    """持锁写运行派生的子进程（Agent 的 shell）跑 `guanlan import`：拒绝，不在外层门禁里连续入库多篇。"""
    code = (
        "from guanlan import oneclick\n"
        f"print(oneclick.import_entrypoint({str(kb)!r}, src={str(book)!r}, yes=True, interactive=False))\n"
    )
    lock = acquire(kb, "cli: ingest")
    try:
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    finally:
        lock.release()
    assert out.stdout.strip().splitlines()[-1] == str(EXIT_USAGE)
    assert "嵌套" in out.stderr
    assert active_task(kb) is None


def test_cli_write_commands_refused_while_locked(kb: Path, capsys, monkeypatch):
    called = []
    monkeypatch.setattr("guanlan.cli.run_ingest", lambda *a, **k: called.append(1) or 0)
    lock = acquire(kb, "web: oneclick")
    try:
        (kb / "raw" / "x.md").write_text("x\n", encoding="utf-8")
        assert cli_main(["-C", str(kb), "ingest", "raw/x.md"]) == EXIT_USAGE
        assert "web: oneclick" in capsys.readouterr().err
        assert called == []
        assert cli_main(["-C", str(kb), "reindex", "--dry-run"]) == EXIT_OK  # 只读预览不取锁
        assert cli_main(["-C", str(kb), "import", "--dry-run", str(kb / "raw" / "x.md")]) == EXIT_USAGE
    finally:
        lock.release()
    assert cli_main(["-C", str(kb), "ingest", "raw/x.md"]) == EXIT_OK
    assert called == [1]


def test_cli_import_needs_yes_when_not_interactive(kb: Path, book: Path, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO())  # isatty() → False
    assert cli_main(["-C", str(kb), "import", str(book)]) == EXIT_USAGE
    assert "--yes" in capsys.readouterr().err
    assert not (kb / "workspace" / "parsed").exists()


def test_cli_import_yes_runs_end_to_end_and_status(kb: Path, book: Path, capsys):
    ingest = FakeIngest()
    code = oneclick.import_entrypoint(kb, src=str(book), yes=True, json_output=True, ingest=ingest, interactive=False)
    assert code == EXIT_OK
    cap = capsys.readouterr()
    out = json.loads(cap.out)
    assert out["state"] == "done" and len(out["items"]) == 3
    # 进度行带 [HH:MM:SS]（与 Web 浮层同口径）
    assert re.search(r"^\[\d\d:\d\d:\d\d\] ① 解析 ", cap.err, re.MULTILINE), cap.err
    assert oneclick.import_entrypoint(kb, src=None, status=True, interactive=False) == EXIT_OK
    assert "没有未完成" in capsys.readouterr().out


def test_cli_import_failure_exit_code_and_resume(kb: Path, book: Path, capsys):
    fail = FakeIngest(fail={"raw/示例书/示例书-01-第1章-题1.md"})
    code = oneclick.import_entrypoint(kb, src=str(book), yes=True, ingest=fail, interactive=False)
    assert code == 5
    assert oneclick.import_entrypoint(kb, src=None, status=True, interactive=False) == EXIT_OK
    assert "已暂停" in capsys.readouterr().out
    code = oneclick.import_entrypoint(kb, src=None, do_resume=True, ingest=FakeIngest(), interactive=False)
    assert code == EXIT_OK
    assert active_task(kb) is None


def test_ingest_exception_pauses_instead_of_leaving_running(kb: Path, book: Path):
    task = _prepare(kb, book)

    def boom(raw_rel: str, root: Path) -> int:
        raise RuntimeError("炸了")

    with pytest.raises(RuntimeError):
        _confirm(kb, task, boom)
    task = load_task(kb, task["task_id"])
    assert task["state"] == "paused"
    assert task["items"][0]["state"] == "failed"
    code, task = _resume(kb, task, FakeIngest())
    assert code == EXIT_OK and task["state"] == "done"


def test_cli_resume_confirms_awaiting_task(kb: Path, book: Path, capsys):
    _prepare(kb, book)
    # 非交互且没给 --yes：不开始，任务仍等待确认
    assert oneclick.import_entrypoint(kb, src=None, do_resume=True, ingest=FakeIngest(), interactive=False) == EXIT_USAGE
    assert active_task(kb)["state"] == "awaiting_confirm"
    ingest = FakeIngest()
    code = oneclick.import_entrypoint(kb, src=None, do_resume=True, yes=True, ingest=ingest, interactive=False)
    assert code == EXIT_OK
    assert active_task(kb) is None
    assert len(ingest.calls) == 3


def test_cli_cancel(kb: Path, book: Path):
    _prepare(kb, book)
    assert oneclick.import_entrypoint(kb, src=None, do_cancel=True, interactive=False) == EXIT_OK
    assert active_task(kb) is None


def test_cli_modes_are_exclusive(kb: Path, book: Path):
    assert oneclick.import_entrypoint(kb, src=str(book), status=True, interactive=False) == EXIT_USAGE
    assert oneclick.import_entrypoint(kb, src=None, interactive=False) == EXIT_USAGE


def test_default_ingest_output_goes_to_stderr(kb: Path, monkeypatch, capsys):
    """逐篇 ingest 打在 stdout 的回执转到 stderr：`--json` 时 stdout 只有 JSON（真实运行发现）。"""
    import guanlan.ingest as ingest_mod

    def fake_run_ingest(target, **kw):
        print("摄入完成：一段 Agent 摘要")
        return 0

    monkeypatch.setattr(ingest_mod, "run_ingest", fake_run_ingest)
    run = oneclick._default_ingest(None, None)
    assert run("raw/x.md", kb) == 0
    out = capsys.readouterr()
    assert out.out == "" and "摄入完成" in out.err


def test_holder_info_cleared_on_release(kb: Path):
    lock = acquire(kb, "cli: heal")
    assert read_holder(kb)["origin"] == "cli: heal"
    lock.release()
    assert read_holder(kb) is None


def test_split_long_line_hard_cuts_oversized_middle_sentence():
    from guanlan.splitdoc import PART_MAX, _split_long_line

    line = "短句。" + "长" * (PART_MAX + 10_000) + "。" + "收尾。"
    pieces = _split_long_line(line, "\n")
    assert "".join(pieces) == line + "\n"
    assert all(len(p.rstrip("\n")) <= PART_MAX for p in pieces)


# ── #175 目录审校接入 ─────────────────────────────────────────────────────────


def _toc_book_md(tmp_path: Path) -> Path:
    from tests.test_tocnorm import _book as toc_book

    p = tmp_path / "src2" / "汇编.md"
    p.parent.mkdir()
    p.write_text(toc_book(4_000), encoding="utf-8")
    return p


def test_prepare_with_reviewer_writes_toc_json(kb: Path, tmp_path: Path):
    src = _toc_book_md(tmp_path)
    called = []

    def reviewer(region: str, draft: list[dict]) -> list[dict]:
        called.append(len(draft))
        return draft  # 原样认可规则草稿

    task = _prepare(kb, src, toc_reviewer=reviewer)
    assert called and called[0] == 12
    assert task["normalized"]["toc_source"] == "llm" and task["normalized"]["toc_applied"] is True
    data = json.loads((kb / "workspace" / "parsed" / f"{task['sample']}.toc.json").read_text(encoding="utf-8"))
    assert data["toc_source"] == "llm" and len(data["entries"]) == 12 and all(e["matched"] for e in data["entries"])


def test_cli_dry_run_reviews_toc_and_no_toc_review_skips(kb: Path, tmp_path: Path):
    """--dry-run 也送审（预演与正式运行一致）；--no-toc-review 不送审。"""
    src = _toc_book_md(tmp_path)
    calls = []

    def reviewer(region: str, draft: list[dict]) -> list[dict]:
        calls.append(1)
        return draft

    toc_json = kb / "workspace" / "parsed" / "汇编.toc.json"
    assert oneclick.import_entrypoint(kb, src=str(src), dry_run=True, toc_reviewer=reviewer, interactive=False) == EXIT_OK
    assert calls == [1] and json.loads(toc_json.read_text(encoding="utf-8"))["toc_source"] == "llm"

    def boom(region: str, draft: list[dict]) -> list[dict]:  # pragma: no cover - 不应被调用
        raise AssertionError("不应送审")

    code = oneclick.import_entrypoint(
        kb, src=str(src), dry_run=True, toc_review=False, toc_reviewer=boom, interactive=False
    )
    assert code == EXIT_OK
    assert json.loads(toc_json.read_text(encoding="utf-8"))["toc_source"] == "rules"


# ── 入库进度（progress_info：CLI 与 Web 共用）────────────────────────────────


def _stamp(seconds_ago: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - seconds_ago))


def _ptask(task_id="t-prog", state="running", items=None) -> dict:
    return {"task_id": task_id, "state": state, "created": _stamp(1000), "items": items or []}


def test_progress_info_weights_eta_by_chars(kb: Path):
    task = _ptask(items=[
        {"raw": "raw/a/a-1.md", "chars": 1000, "state": "done", "seconds": 100},
        {"raw": "raw/a/a-2.md", "chars": 2000, "state": "running", "started": _stamp(30)},
        {"raw": "raw/a/a-3.md", "chars": 3000, "state": "pending"},
    ])
    pi = oneclick.progress_info(kb, task)
    assert (pi["total"], pi["done"], pi["remaining"]) == (3, 1, 2)
    assert pi["current"]["index"] == 2 and pi["current"]["raw"] == "raw/a/a-2.md"
    assert 29 <= pi["current"]["elapsed_seconds"] <= 33
    # 0.1 秒/字：当前篇 200−30 + 下一篇 300
    assert 466 <= pi["eta_seconds"] <= 471
    assert 129 <= pi["elapsed_seconds"] <= 133  # 已入完的 100 + 当前已用 30，不含暂停
    assert pi["eta_basis"] == "task"


def test_progress_info_overrun_current_counts_zero(kb: Path):
    task = _ptask(items=[
        {"raw": "r1", "chars": 1000, "state": "done", "seconds": 10},
        {"raw": "r2", "chars": 1000, "state": "running", "started": _stamp(500)},  # 估 10 秒，已跑 500
        {"raw": "r3", "chars": 1000, "state": "pending"},
    ])
    assert oneclick.progress_info(kb, task)["eta_seconds"] == 10  # 不倒扣下一篇


def test_progress_info_falls_back_to_history_then_default(kb: Path):
    task = _ptask(items=[{"raw": "r1", "chars": 500, "state": "pending"}, {"raw": "r2", "chars": 1500, "state": "pending"}])
    pi = oneclick.progress_info(kb, task)
    assert pi["eta_basis"] == "default" and pi["eta_seconds"] == 2 * oneclick.DEFAULT_ITEM_SECONDS
    assert pi["default_item_seconds"] == oneclick.DEFAULT_ITEM_SECONDS  # 前端「按每篇 N 估」
    flash = oneclick.progress_info(kb, {**task, "ingest_mode": oneclick.FLASH_MODE})
    assert flash["default_item_seconds"] == oneclick.FLASH_DEFAULT_ITEM_SECONDS
    assert flash["eta_seconds"] == 2 * oneclick.FLASH_DEFAULT_ITEM_SECONDS
    oneclick.save_task(kb, _ptask("t-old", "done", [{"raw": "x", "chars": 1000, "state": "done", "seconds": 50}]))
    pi = oneclick.progress_info(kb, task)
    assert pi["eta_basis"] == "history" and pi["eta_seconds"] == 100  # 0.05 秒/字 × 2000 字
    assert "default_item_seconds" not in pi
    assert pi["current"] is None


def test_progress_info_paused_has_no_current(kb: Path):
    task = _ptask(state="paused", items=[{"raw": "r1", "chars": 10, "state": "running", "started": _stamp(5)}])
    assert oneclick.progress_info(kb, task)["current"] is None


def test_cli_logs_show_current_part_counts_and_eta(kb: Path, book: Path, capsys):
    oneclick.import_entrypoint(kb, src=str(book), yes=True, json_output=True, ingest=FakeIngest(), interactive=False)
    err = capsys.readouterr().err
    assert re.search(r"\[1/3\] 入库 \S+（\d+ 字；已完成 0 篇、剩 3 篇", err), err
    assert re.search(r"进度 1/3 篇 · 本次已用 .+ · 预计剩余约 .+（2 篇）", err), err


def test_bad_html_extract_rejected_before_reading_file(kb, tmp_path, monkeypatch):
    src = tmp_path / "x.pdf"
    src.write_bytes(b"%PDF")
    monkeypatch.setattr(oneclick, "sha256_file", lambda p: (_ for _ in ()).throw(AssertionError("不该先读文件")))
    with acquire(kb, "test"), pytest.raises(OneClickError, match="html_extract"):
        prepare(kb, src, origin_kind="cli", html_extract="bad")


def test_url_imported_markdown_does_not_collect_local_images(kb: Path):
    """网址下载来的 .md：相对图片指原站，不能把 uploads/ 里碰巧同名的本地图片搬进来（P4.31 代码评审）。"""
    import hashlib

    uploads = kb / "workspace" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    src = uploads / "readme.md"
    src.write_text("# 说明\n\n![](shot.png)\n\n" + "正文。" * 100 + "\n", encoding="utf-8")
    rec = {
        "url": "https://e.org/readme.md",
        "final_url": "https://e.org/readme.md",
        "sha256": hashlib.sha256(src.read_bytes()).hexdigest(),
        "fetched_at": "2026-11-11T00:00:00+08:00",
    }
    (uploads / ".readme.md.source.json").write_text(json.dumps(rec), encoding="utf-8")
    with acquire(kb, "test"):
        task = prepare(kb, src, origin_kind="cli", dry_run=True)
    parsed = kb / "workspace" / "parsed"
    assert not list(parsed.rglob("*.png")), task
    text = (parsed / f"{task['sample']}.md").read_text(encoding="utf-8")
    assert "[图](https://e.org/shot.png)" in text and "![" not in text  # 按原网址补全成普通链接（P4.31 §4.4 同口径）


def test_url_markdown_image_variants_all_become_links():
    """与 ⑤ 收图用同一套图片语法：单引号标题、跨行说明、尖括号地址都要改成链接，`data:` 不动。"""
    from guanlan.oneclick import _md_images_to_links

    text = "![a](x.png 'T') ![多\n行](<y.png>) ![d](data:image/png;base64,AA)"
    out = _md_images_to_links(text, "https://e.org/docs/r.md")
    assert "](https://e.org/docs/x.png)" in out and "](https://e.org/docs/y.png)" in out
    assert "![d](data:image/png;base64,AA)" in out and out.count("![") == 1


def test_url_markdown_angle_destinations_with_spaces_resolve_whole():
    """尖括号地址可含空格（CommonMark）：整段补全、写回仍放进 `<…>`，不在第一个空格处截断成错地址。"""
    from guanlan.oneclick import _md_images_to_links

    base = "https://e.org/d/r.md"
    assert _md_images_to_links("![a](<img/x y.png>)", base) == "[图：a](<https://e.org/d/img/x y.png>)"
    assert _md_images_to_links("[a](<rel path.md>)", base) == "[a](<https://e.org/d/rel path.md>)"
    assert _md_images_to_links("[![l](a.png)](<my g.md>)", base) == "[图：l](<https://e.org/d/my g.md>)"
    assert _md_images_to_links("[x]: <rel.png>", base) == "[x]: <https://e.org/d/rel.png>"


def test_url_markdown_existing_private_use_chars_survive_code_stash():
    """原文自带私用区字符（图标字体）时，代码占位符不能与之混淆：不抛 IndexError、原文逐字保留。"""
    from guanlan.oneclick import _md_images_to_links

    text = "5 `code` [a](b.md)"
    assert _md_images_to_links(text, "https://e.org/d/r.md") == "5 `code` [a](https://e.org/d/b.md)"


def test_url_markdown_linked_image_does_not_nest_links():
    """README 徽章 `[![CI](badge.svg)](actions)`：只留外层链接，不改出 `[[图：CI](…)](…)` 嵌套链接。"""
    from guanlan.oneclick import _md_images_to_links

    out = _md_images_to_links("[![CI](badge.svg)](https://ci.example/run)", "https://e.org/r/README.md")
    assert out == "[图：CI](https://ci.example/run)"


def test_url_markdown_image_with_text_inside_link_does_not_nest():
    """链接文字里图后还有字（`[![logo](a.png) 文档](guide.md)`）：同样不嵌套，外层相对地址照常补全。"""
    from guanlan.oneclick import _md_images_to_links

    base = "https://e.org/r/README.md"
    assert _md_images_to_links("[![logo](a.png) 文档](guide.md)", base) == "[图：logo 文档](https://e.org/r/guide.md)"
    out = _md_images_to_links("[![logo][l] 文档](guide.md)\n\n[l]: a.png\n", base)
    assert out.startswith("[图：logo 文档](https://e.org/r/guide.md)")


def test_url_markdown_reference_images_become_links():
    """引用式图片 `![说明][ref]`（README 徽章常见）同样改成链接：否则预览照样去第三方取图；外层带链接的不嵌套。"""
    from guanlan.oneclick import _md_images_to_links

    text = "[![CI][badge]][ci] ![logo][l] ![x][]\n\n[badge]: https://img.example/b.svg\n"
    out = _md_images_to_links(text, "https://e.org/r/README.md")
    assert "![" not in out
    assert out.startswith("[图：CI][ci] [图：logo][l] [图：x][x]")


def test_url_markdown_reference_definitions_resolved():
    """引用式定义 `[ref]: 相对地址` 按原网址补全：`![x][l]` 改成链接后，相对定义会指向库里不存在的文件。"""
    from guanlan.oneclick import _md_images_to_links

    text = "![logo][l]\n\n[l]: img/logo.png\n[s]: https://x.example/a\n[t]: #top\n"
    out = _md_images_to_links(text, "https://e.org/r/README.md")
    assert "[l]: https://e.org/r/img/logo.png" in out
    assert "[s]: https://x.example/a" in out and "[t]: #top" in out


def test_url_markdown_footnotes_and_code_not_rewritten():
    """脚注定义 `[^1]: 文字` 不是地址；代码里的链接与引用定义是示例文字：都不按原网址补全。"""
    from guanlan.oneclick import _md_images_to_links

    text = "a[^1] `[c](c.md)`\n\n[^1]: See the docs.\n\n```md\n[y](b.md)\n[r]: rel.md\n```\n[w](w.md)\n"
    out = _md_images_to_links(text, "https://e.org/r/README.md")
    assert "[^1]: See the docs." in out
    assert "`[c](c.md)`" in out and "[y](b.md)\n[r]: rel.md" in out
    assert "[w](https://e.org/r/w.md)" in out


def test_url_markdown_shortcut_reference_image_becomes_link():
    """简写引用式图片 `![logo]` 同样改成链接；外层带链接的 `[![CI]](…)` 只留说明文字，不嵌套。"""
    from guanlan.oneclick import _md_images_to_links

    text = "![logo] [![CI]](https://ci.example/run)\n\n[logo]: img/logo.png\n[ci]: img/ci.svg\n"
    out = _md_images_to_links(text, "https://e.org/r/README.md")
    assert "![" not in out
    assert out.startswith("[图：logo][logo] [图：CI](https://ci.example/run)")


def test_url_markdown_undefined_shortcut_is_plain_text():
    """没有引用定义的 `![x]` 只是正文（CommonMark），不能改写（如 `What a result![1]`）。"""
    from guanlan.oneclick import _md_images_to_links

    text = "What a result![1] wow\n"
    assert _md_images_to_links(text, "https://e.org/r/README.md") == text


def test_url_markdown_longer_closing_fence_and_data_image_link():
    """收尾围栏比开头长也算关上，后面的相对链接照样补全；外层链接里是 data: 图时外层地址也补全。"""
    from guanlan.oneclick import _md_images_to_links

    base = "https://e.org/r/README.md"
    out = _md_images_to_links("````\n[a](b)\n`````\n[c](d)\n", base)
    assert "[a](b)" in out and "[c](https://e.org/r/d)" in out
    out = _md_images_to_links("[![x](data:image/png;base64,AA)](rel/page)", base)
    assert out == "[![x](data:image/png;base64,AA)](https://e.org/r/rel/page)"


def _html_prepare(kb: Path, tmp_path: Path, monkeypatch, markdown: str, suffix: str = ".html"):
    from guanlan.imageio import ConvertResult

    src = tmp_path / f"page{suffix}"
    src.write_text("<html><body>x</body></html>", encoding="utf-8")
    monkeypatch.setattr(oneclick, "convert_to_markdown", lambda *a, **k: ConvertResult(markdown=markdown, backend="pandoc"))
    with acquire(kb, "test"):
        return prepare(kb, src, origin_kind="cli")


def test_html_empty_shell_refused(kb: Path, tmp_path: Path, monkeypatch):
    """靠 JS 渲染的空壳页（P4.31 §4.6）：只剩提示语、导航和网址，准备阶段就挡下，不进 raw/。"""
    shell = (
        "# 示例应用\n\n请开启 JavaScript 以继续。You need to enable JavaScript to run this app.\n\n"
        "[首页](https://example.com/) [关于](https://example.com/about) ![](https://example.com/logo.png)\n\n"
        + "https://example.com/very/long/path/" * 50
        + "\n"
    )
    with pytest.raises(OneClickError, match="空壳页"):
        _html_prepare(kb, tmp_path, monkeypatch, shell)
    assert not list((kb / "raw").rglob("*.md"))


def test_html_short_but_real_page_passes(kb: Path, tmp_path: Path, monkeypatch):
    """刚过阈值的正文不能被误拦：数字要数对（汉字、字母一个算一个），漏报是沉默的。"""
    body = "通" * 180 + " " + " ".join(["word"] * 5)  # 180 + 5×4 = 200
    assert oneclick.body_chars(body) == oneclick.MIN_HTML_BODY_CHARS
    task = _html_prepare(kb, tmp_path, monkeypatch, f"# 短通知\n\n{body}\n", suffix=".htm")
    assert task["state"] == "awaiting_confirm"


def test_empty_shell_check_only_for_html(kb: Path, tmp_path: Path, monkeypatch):
    """短 PDF / DOCX 不按网页空壳判（扫描件另有提示）。"""
    task = _html_prepare(kb, tmp_path, monkeypatch, "# 一页\n\n很短的正文。\n", suffix=".docx")
    assert task["state"] == "awaiting_confirm"


def test_body_chars_ignores_frontmatter_urls_and_markup():
    md = "---\ntitle: 很长很长的标题\norigin: https://a.example/x\n---\n## 标题\n\n**正文** [链接](https://b.example/long) <https://c.example/>\n"
    assert oneclick.body_chars(md) == 6  # 标题 正文 链接


def test_short_english_notice_not_mistaken_for_shell():
    """英文按字母数，不按词折算：80 来词的正常英文通知不能被判空壳（代码评审发现）。"""
    notice = "# Notice\n\n" + "The office will be closed on Friday for maintenance work. " * 8
    assert oneclick.body_chars(notice) >= oneclick.MIN_HTML_BODY_CHARS
    assert oneclick.body_chars("You need to enable JavaScript to run this app.") < oneclick.MIN_HTML_BODY_CHARS


def test_body_chars_ignores_leftover_html_tags():
    """pandoc 留下的原始 HTML（合并单元格表格等）只数单元格里的字，不数标签名和属性（代码评审发现）。"""
    cells = "".join(f'<td colspan="2" class="cell">{c}</td>' for c in "一二三四五六七八九十" * 2)
    assert oneclick.body_chars(f"<table><tr>{cells}</tr></table>\n<!-- 注释里的很多字不算 -->") == 20


def test_url_markdown_relative_links_resolved():
    """网址下载来的 Markdown：普通相对链接按原网址补全（与网页同口径）；锚点、外链、wikilink 不动。"""
    out = oneclick._md_images_to_links(
        "[文档](docs/x.md) [锚](#a) [外](https://o.org/) [[页面]]", "https://h.org/r/README.md"
    )
    assert out == "[文档](https://h.org/r/docs/x.md) [锚](#a) [外](https://o.org/) [[页面]]"


@pytest.mark.parametrize("via", ["jina", "deepseek"])
def test_jina_fetched_markdown_shell_refused(kb: Path, via: str):
    """403 后经第三方（jina / deepseek）代取的网页落成 .md，同样做空壳判断（代码评审发现）；普通下载的 .md 不判。"""
    import hashlib

    uploads = kb / "workspace" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    src = uploads / "page.md"
    src.write_text("# 应用\n\n请开启 JavaScript 以继续。\n", encoding="utf-8")
    rec = {
        "url": "https://e.org/p/1",
        "final_url": "https://e.org/p/1",
        "sha256": hashlib.sha256(src.read_bytes()).hexdigest(),
        "fetched_at": "2026-11-12T00:00:00+00:00",
        "fetched_via": via,
    }
    (uploads / ".page.md.source.json").write_text(json.dumps(rec), encoding="utf-8")
    with acquire(kb, "test"), pytest.raises(OneClickError, match="空壳页"):
        prepare(kb, src, origin_kind="cli")
    rec.pop("fetched_via")
    (uploads / ".page.md.source.json").write_text(json.dumps(rec), encoding="utf-8")
    with acquire(kb, "test"):
        assert prepare(kb, src, origin_kind="cli")["state"] == "awaiting_confirm"


def test_url_markdown_code_and_anchor_untouched():
    """Rust 的 `vec![1, 2]` 在代码里不能被当成引用式图片改坏；链接包着的图指向锚点时不补成外链（代码评审发现）。"""
    md = "```rust\nlet v = vec![1, 2];\n```\nuse `vec![0; n]` and [![logo](a.png)](#top)"
    out = oneclick._md_images_to_links(md, "https://h.org/r/README.md")
    assert "let v = vec![1, 2];" in out and "`vec![0; n]`" in out
    assert out.endswith("[图：logo](#top)")


# ── P5.2.2 §5-4：残留的 MinerU 图片引用在任务日志里单独提示（CLI 与 Web 共用这份日志）──────────
def _pdf_prepare(kb: Path, tmp_path: Path, monkeypatch, doc_refs: int) -> str:
    from guanlan.imageio import ConvertResult

    src = tmp_path / "扫描件.pdf"
    src.write_bytes(b"%PDF-1.4 fake")
    md = "# 一份文件\n\n" + "正文。" * 50 + "\n\n![Image block](doc:060dfdd/tier:standard/page:3/block:7)\n"
    monkeypatch.setattr(
        oneclick, "convert_to_markdown",
        lambda *a, **k: ConvertResult(markdown=md, backend="mineru", doc_refs=doc_refs),
    )
    with acquire(kb, "test"):
        task = prepare(kb, src, origin_kind="cli")
    return oneclick._log_file(kb, task["task_id"]).read_text(encoding="utf-8")


def test_task_log_reports_unexported_mineru_images(kb: Path, tmp_path: Path, monkeypatch):
    log = _pdf_prepare(kb, tmp_path, monkeypatch, doc_refs=1)
    assert "有 1 处 MinerU 图片引用未能导出（doc:），可用原文件重新转换。" in log


def test_task_log_silent_without_leftover_refs(kb: Path, tmp_path: Path, monkeypatch):
    assert "MinerU 图片引用" not in _pdf_prepare(kb, tmp_path, monkeypatch, doc_refs=0)


def test_task_log_md_import_points_to_source_document(kb: Path, tmp_path: Path):
    """直接导入的 .md 带 doc: 引用：没有「原文件」可重转，提示改为找生成它的源文档。"""
    src = tmp_path / "旧产物.md"
    src.write_text(
        "# 旧产物\n\n" + "正文。" * 50 + "\n\n![Image block](doc:060dfdd/tier:standard/page:3/block:7)\n",
        encoding="utf-8",
    )
    with acquire(kb, "test"):
        task = prepare(kb, src, origin_kind="cli")
    log = oneclick._log_file(kb, task["task_id"]).read_text(encoding="utf-8")
    assert "有 1 处 MinerU 图片引用（doc:）无法显示。如有生成此 Markdown 的源文档，请重新转换源文档后再导入。" in log
    assert "可用原文件重新转换" not in log


# ── P5.6 第二期：import --flash ─────────────────────────────────────────────────


class FlashAwareIngest(FakeIngest):
    """记下每篇是否按快速收录调用。"""

    def __init__(self, fail: set[str] | None = None) -> None:
        super().__init__(fail)
        self.flash: list[bool] = []

    def __call__(self, raw_rel: str, root: Path, *, flash: bool = False) -> int:
        self.flash.append(flash)
        return super().__call__(raw_rel, root)


def test_flash_mode_is_fixed_at_confirm_and_kept_on_resume(kb: Path, book: Path):
    task = _prepare(kb, book)
    second = task["items"][1]["raw"]
    first = FlashAwareIngest(fail={second})
    code, task = _confirm(kb, task, first, flash=True)
    assert code == 5 and task["state"] == "paused"
    assert task["ingest_mode"] == "flash"
    assert load_task(kb, task["task_id"])["ingest_mode"] == "flash"
    assert first.flash == [True, True]
    assert task["estimate_seconds"] == 3 * oneclick.FLASH_DEFAULT_ITEM_SECONDS
    assert any("快速收录" in line for line in oneclick.summary_lines(task))
    assert not any("若选快速收录" in line for line in oneclick.summary_lines(task))  # 已是快速收录，不再提议
    again = FlashAwareIngest()
    code, task = _resume(kb, task, again)  # 续跑不传模式：沿用清单
    assert code == EXIT_OK and task["state"] == "done"
    assert again.flash == [True, True]
    log = (kb / task["log"]).read_text(encoding="utf-8")
    assert "快速收录" in log and "guanlan health" in log


def test_full_mode_keeps_two_arg_ingest_contract(kb: Path, book: Path):
    """完整模式不传 `flash` 关键字：旧的两参注入函数照常可用。"""
    task = _prepare(kb, book)
    code, task = _confirm(kb, task, FakeIngest())
    assert code == EXIT_OK and "ingest_mode" not in task
    assert not any("快速收录" in line for line in oneclick.summary_lines(task))


def test_flash_eta_uses_only_flash_history(kb: Path, book: Path):
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest())  # 一次完整模式的历史
    done = load_task(kb, task["task_id"])
    for it in done["items"]:
        it["seconds"] = 900.0
    oneclick.save_task(kb, done)
    assert oneclick._average_item_seconds(kb) == 900.0
    assert oneclick._average_item_seconds(kb, flash=True) == oneclick.FLASH_DEFAULT_ITEM_SECONDS


def test_flash_only_with_import_source(kb: Path):
    for kw in ({"do_resume": True}, {"do_cancel": True}, {"status": True}):
        code = oneclick.import_entrypoint(kb, src=None, flash=True, interactive=False, **kw)
        assert code == EXIT_USAGE


def test_cli_import_flash_flag_reaches_confirm(kb: Path, book: Path):
    ingest = FlashAwareIngest()
    code = oneclick.import_entrypoint(kb, src=str(book), yes=True, flash=True, ingest=ingest, interactive=False, toc_review=False)
    assert code == EXIT_OK
    assert ingest.flash and all(ingest.flash)


# ── 暂停原因写明 Agentao 的具体错误（#321）────────────────────────────────────


@pytest.mark.parametrize("flash", [False, True])
def test_pause_reason_carries_agentao_error(kb: Path, book: Path, flash: bool):
    from guanlan.flash import run_flash_ingest
    from guanlan.ingest import run_ingest
    from guanlan.runtime import AgentRunResult

    def failing(prompt, **kw):
        return AgentRunResult(False, "写到一半\n[LLM API error: 400 context too long]", error_type="llm_error")

    def ingest(raw_rel: str, root: Path, *, flash: bool = False) -> int:
        return (run_flash_ingest if flash else run_ingest)(raw_rel, root=root, runner=failing)

    code, task = _confirm(kb, _prepare(kb, book), ingest, flash=flash)
    assert code == 5 and task["state"] == "paused"
    assert "（退出码 5）：Agentao llm_error：[LLM API error: 400 context too long]。已暂停" in task["reason"]


def test_pause_reason_has_no_doubled_full_stop(kb: Path, book: Path):
    from guanlan.gate import report_agent_error
    from guanlan.runtime import AgentRunResult

    def ingest(raw_rel: str, root: Path) -> int:
        report_agent_error(AgentRunResult(False, "确认 agentao 已安装。"))
        return 5

    _, task = _confirm(kb, _prepare(kb, book), ingest)
    assert "确认 agentao 已安装。已暂停" in task["reason"]


def test_pause_reason_without_agentao_error_is_unchanged(kb: Path, book: Path):
    _, task = _confirm(kb, _prepare(kb, book), lambda raw_rel, root: 3)
    assert "入库失败（退出码 3），已暂停" in task["reason"]


@pytest.mark.parametrize(
    ("text", "brief"),
    [
        ("", "runtime_error"),
        ("第一行\n  第二行", "runtime_error：第一行 第二行"),
        ("Traceback (most recent call last):\n  File x\nValueError: 坏", "runtime_error：ValueError: 坏"),
        ("长" * 500, "runtime_error：" + "长" * 300 + "…"),
    ],
)
def test_agent_error_brief(text, brief):
    from guanlan.gate import agent_error_brief
    from guanlan.runtime import AgentRunResult

    assert agent_error_brief(AgentRunResult(False, text)) == brief


def test_collect_agent_errors_is_scoped(capsys):
    from guanlan.gate import collect_agent_errors, report_agent_error
    from guanlan.runtime import AgentRunResult

    with collect_agent_errors() as errors:
        report_agent_error(AgentRunResult(False, "a"))
    report_agent_error(AgentRunResult(False, "b"))
    assert errors == ["runtime_error：a"]


# ── #295 跳过失败篇 ──────────────────────────────────────────────────────────


def test_skip_failed_continues_and_lists_skipped(kb: Path, book: Path):
    task = _prepare(kb, book)
    raws = [it["raw"] for it in task["items"]]
    ingest = FakeIngest(fail={raws[1]})
    _confirm(kb, task, ingest)
    (kb / raws[1]).unlink()  # 跳过的那篇即使 raw 文件没了也不拦后面的
    code, task = _resume(kb, task, ingest, skip_failed=True)
    assert code == EXIT_OK and task["state"] == "done"
    assert [it["state"] for it in task["items"]] == ["done", "skipped", "done"]
    assert ingest.calls == raws
    pi = oneclick.progress_info(kb, task)
    assert (pi["done"], pi["skipped"], pi["remaining"], pi["eta_seconds"]) == (2, 1, 0, 0)
    text = "\n".join(oneclick.summary_lines(task))
    assert "已跳过 1 篇" in text and raws[1] in text and "guanlan check" in text
    assert active_task(kb) is None


def test_skip_is_one_failure_at_a_time_and_persists(kb: Path, book: Path):
    """下一篇再失败照样暂停；之后普通续跑不回头重试已跳过的。"""
    task = _prepare(kb, book)
    raws = [it["raw"] for it in task["items"]]
    ingest = FakeIngest(fail=set(raws[:2]))
    _confirm(kb, task, ingest)
    code, task = _resume(kb, task, ingest, skip_failed=True)
    assert code == 5 and [it["state"] for it in task["items"]] == ["skipped", "failed", "pending"]
    ingest.fail.clear()
    code, task = _resume(kb, task, ingest)
    assert code == EXIT_OK and [it["state"] for it in task["items"]] == ["skipped", "done", "done"]
    assert ingest.calls == [raws[0], raws[1], raws[1], raws[2]]


def test_skip_failed_refused_when_nothing_failed(kb: Path, book: Path):
    task = _prepare(kb, book)
    _confirm(kb, task, FakeIngest(), should_pause=lambda: True)
    with pytest.raises(OneClickError, match="没有入库失败"):
        _resume(kb, task, FakeIngest(), skip_failed=True)
    assert load_task(kb, task["task_id"])["state"] == "paused"


def test_cli_skip_failed(kb: Path, book: Path, capsys):
    run = lambda **kw: oneclick.import_entrypoint(kb, interactive=False, **{"src": None, **kw})  # noqa: E731
    assert run(src=str(book), yes=True, skip_failed=True) == EXIT_USAGE  # 只能与 --resume 同用
    fail = FakeIngest(fail={"raw/示例书/示例书-01-第1章-题1.md"})
    assert run(src=str(book), yes=True, ingest=fail) == 5
    assert "--skip-failed" in capsys.readouterr().out
    assert run(do_resume=True, skip_failed=True, ingest=fail) == EXIT_OK
    assert "已跳过 1 篇" in capsys.readouterr().out
