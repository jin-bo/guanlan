"""P4.40 外部入库 CLI 契约：任务号、同号再次提交、按号查询 / 续跑 / 放弃、JSON 回执与错误码、重复文件。"""

from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path

import pytest

from guanlan import importreceipt, oneclick
from guanlan.cli import main as cli_main
from guanlan.errors import EXIT_OK, EXIT_USAGE
from guanlan.gc import plan_gc
from guanlan.kblock import acquire
from guanlan.oneclick import iter_tasks, load_task, save_task
from guanlan.provenance import compute_raw_digest, format_digest_value
from guanlan.rawio import raw_slug


class FakeIngest:
    def __init__(self, fail: dict[str, int] | None = None) -> None:
        self.calls: list[str] = []
        self.flash: list[bool] = []
        self.fail = dict(fail or {})

    def __call__(self, raw_rel: str, root: Path, *, flash: bool = False) -> int:
        self.calls.append(raw_rel)
        self.flash.append(flash)
        if raw_rel in self.fail:
            return self.fail[raw_rel]
        stem = raw_slug(Path(raw_rel).stem)
        page = root / "wiki" / "sources" / f"{stem}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        digest = format_digest_value(raw_rel, compute_raw_digest(root / raw_rel))
        depth = "ingest_depth: flash\n" if flash else ""
        page.write_text(
            f"---\ntitle: {stem}\ntype: source\ntags: []\nsources: []\nlast_updated: 2026-12-28\n{depth}"
            f"raw_digest: '{digest}'\n---\n\n摘要\n",
            encoding="utf-8",
        )
        return 0


def _doc(name: str, body: str = "正文") -> str:
    return f"# {name}\n\n{body * 50}。\n"


@pytest.fixture
def batch(tmp_path: Path) -> Path:
    d = tmp_path / "src" / "batch1"
    d.mkdir(parents=True)
    for n in ("a", "b", "c"):
        (d / f"{n}.md").write_text(_doc(n), encoding="utf-8")
    return d


@pytest.fixture
def run(kb: Path, capsys):
    """跑一次 `guanlan import … --json`，返回 (退出码, 回执)；stdout 须恰好是一份 JSON。"""

    def _run(src=None, *, ingest=None, **kw):
        capsys.readouterr()
        kw = {"yes": True, "toc_review": False, "interactive": False, **kw}
        code = oneclick.import_entrypoint(
            kb, src=str(src) if src is not None else None, json_output=True, ingest=ingest or FakeIngest(), **kw
        )
        return code, json.loads(capsys.readouterr().out)

    return _run


# ── 任务号 ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["", "a b", "../x", "a/b", "任务", "-x", "a.b", "x" * 65, "CON", "lpt1", "20261228-101010-ingest-ab12"])
def test_new_id_is_validated(run, batch: Path, kb: Path, bad: str):
    code, out = run(batch, task_id=bad)
    assert code == EXIT_USAGE and out["ok"] is False and out["error_code"] == "invalid_request"
    assert iter_tasks(kb) == []


def test_web_job_id_shape_matches():
    pytest.importorskip("fastapi")
    from guanlan.web.tasks import _ID_RE

    assert _ID_RE.pattern == f"^{importreceipt.WEB_JOB_ID_RE.pattern}$"


def test_finished_task_can_be_queried_by_id(run, batch: Path, kb: Path):
    code, out = run(batch, task_id="abc123")
    assert code == EXIT_OK and out["task_id"] == "abc123" and out["schema_version"] == 1
    assert (kb / "workspace/tasks/abc123.json").is_file()
    assert run(status=True)[1] is None  # 不给任务号：没有未完成任务，仍是 null
    code, again = run(status=True, task_id="ABC123")  # 只差大小写算同一个号
    assert code == EXIT_OK and again["ok"] is True and again["state"] == "done" and again["result"] == "success"


@pytest.mark.parametrize("bad", ["../abc", "a/b", "a\\b", "..", "."])
def test_lookup_rejects_paths(run, bad: str):
    assert run(status=True, task_id=bad)[1]["error_code"] == "invalid_request"


def test_lookup_accepts_generated_ids_with_dots(run, kb: Path, tmp_path: Path):
    src = tmp_path / "Book..2.md"
    src.write_text(_doc("书"), encoding="utf-8")
    tid = run(src)[1]["task_id"]
    assert ".." in tid and run(status=True, task_id=tid)[1]["state"] == "done"


def test_unknown_and_damaged_tasks(run, batch: Path, kb: Path):
    for mode in ({"status": True}, {"do_resume": True}, {"do_cancel": True}):
        code, out = run(task_id="nope", **mode)
        assert code == EXIT_USAGE and out["error_code"] == "task_not_found"
    f = kb / "workspace/tasks/broken.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("{", encoding="utf-8")
    code, out = run(batch, task_id="broken")  # 坏清单不当空号覆盖
    assert out["error_code"] == "internal" and f.read_text(encoding="utf-8") == "{"


def test_id_is_not_for_dry_run(run, batch: Path):
    assert run(batch, task_id="abc", dry_run=True)[1]["error_code"] == "invalid_request"


def test_by_id_never_touches_another_active_task(run, batch: Path, tmp_path: Path, kb: Path):
    run(batch, task_id="first")
    other = tmp_path / "other.md"
    other.write_text(_doc("另"), encoding="utf-8")
    run(other, task_id="second", ingest=FakeIngest({"raw/other.md": 5}))
    ingest = FakeIngest()
    for mode in ({"do_resume": True}, {"do_cancel": True}):
        code, out = run(task_id="first", ingest=ingest, **mode)
        assert code == EXIT_USAGE and out["error_code"] == "invalid_state"
        assert out["task_id"] == "first" and out["state"] == "done"
    assert ingest.calls == [] and load_task(kb, "second")["state"] == "paused"


# ── 同号再次提交 ─────────────────────────────────────────────────────────────


def test_resubmit_replays_without_running(run, batch: Path, tmp_path: Path, kb: Path):
    run(batch, task_id="t1", ingest=FakeIngest({"raw/b.md": 5}))
    copy = tmp_path / "elsewhere" / "retry"
    shutil.copytree(batch, copy)  # 换目录、内容相同：认得出
    ingest = FakeIngest()
    code, out = run(copy, task_id="t1", ingest=ingest, model="other")  # 换模型不算另一次提交
    assert code == EXIT_OK and out["ok"] is True and out["replayed"] is True
    assert out["state"] == "paused" and out["task_error_code"] == "agent_error" and out["error_code"] is None
    run(do_cancel=True, task_id="t1")
    assert run(copy, task_id="t1", ingest=ingest)[1]["state"] == "cancelled"
    assert ingest.calls == [] and len(iter_tasks(kb)) == 1


def test_resubmit_after_failure_and_success(run, batch: Path, monkeypatch):
    real = oneclick._prepare_steps
    monkeypatch.setattr(oneclick, "_prepare_steps", lambda *a, **k: (_ for _ in ()).throw(OSError("坏了")))
    run(batch, task_id="bad")
    monkeypatch.setattr(oneclick, "_prepare_steps", real)
    ingest = FakeIngest()
    code, out = run(batch, task_id="bad", ingest=ingest)
    assert code == EXIT_OK and out["replayed"] and out["state"] == "failed" and ingest.calls == []
    assert run(batch, task_id="good", ingest=ingest)[1]["result"] == "success"
    n = len(ingest.calls)
    assert run(batch, task_id="good", ingest=ingest)[1]["replayed"] and len(ingest.calls) == n


@pytest.mark.parametrize("change", ["content", "added", "flash", "overwrite", "backend", "toc_review", "no_request"])
def test_different_submission_conflicts(run, batch: Path, kb: Path, change: str):
    run(batch, task_id="t1")
    kw = {}
    if change == "content":
        (batch / "a.md").write_text(_doc("改"), encoding="utf-8")
    elif change == "added":
        (batch / "d.md").write_text(_doc("d"), encoding="utf-8")
    elif change == "no_request":  # 旧任务没有提交记录
        task = load_task(kb, "t1")
        del task["request"]
        save_task(kb, task)
    else:
        kw = {change: {"backend": "python", "toc_review": True}.get(change, True)}
    code, out = run(batch, task_id="t1", **kw)
    assert code == EXIT_USAGE and out["ok"] is False and out["error_code"] == "task_id_conflict"


def test_resubmit_with_missing_input(run, batch: Path):
    run(batch, task_id="t1")
    shutil.rmtree(batch)
    assert run(batch, task_id="t1")[1]["error_code"] == "input_not_found"
    assert run(status=True, task_id="t1")[1]["state"] == "done"


def test_resubmit_after_directory_was_emptied(run, batch: Path):
    run(batch, task_id="t1")
    for f in batch.iterdir():
        f.unlink()
    assert run(batch, task_id="t1")[1]["error_code"] == "input_not_found"


def test_request_ignores_unicode_form_of_names():
    nfc, nfd = [("f.md", "1"), ("\u00e9.md", "2")], [("e\u0301.md", "2"), ("f.md", "1")]  # 各按原名排序
    assert importreceipt.make_request("dir", nfc, {}) == importreceipt.make_request("dir", nfd, {})


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="需要 POSIX 权限且非 root")
def test_unreadable_input_directory(run, batch: Path):
    for d in (batch, batch.parent):
        d.chmod(0)
        try:
            assert run(batch)[1]["error_code"] == "input_not_found"
        finally:
            d.chmod(0o755)


def test_resubmit_while_running_returns_at_once(run, batch: Path, kb: Path):
    """执行中（锁被占）：同号提交立即返回状态，不报 kb_busy；别的提交报 kb_busy。"""
    entered, go = threading.Event(), threading.Event()

    def slow(raw_rel: str, root: Path) -> int:
        entered.set()
        assert go.wait(20)
        return FakeIngest()(raw_rel, root)

    opts = {"backend": "auto", "toc_review": False, "flash": False, "overwrite": False}

    def first() -> None:
        with acquire(kb, "other"):
            task = oneclick.prepare_batch(kb, batch, origin_kind="cli", task_id="t1", options=opts)
            oneclick.confirm(kb, task["task_id"], ingest=slow)

    t = threading.Thread(target=first)
    t.start()
    try:
        assert entered.wait(20)
        code, out = run(batch, task_id="t1")
        assert code == EXIT_OK and out["replayed"] and out["state"] == "running" and "progress" in out
        assert run(batch, task_id="t2")[1]["error_code"] == "kb_busy"
    finally:
        go.set()
        t.join(20)
    assert run(status=True, task_id="t1")[1]["result"] == "success"


def test_same_id_created_while_waiting_for_lock(run, batch: Path, kb: Path, monkeypatch):
    """没取锁时查不到、取到锁后发现同号任务已建：返回它，不再执行。"""
    run(batch, task_id="t1")
    real, seen = oneclick._find_submitted, []
    monkeypatch.setattr(
        oneclick, "_find_submitted", lambda root, tid: seen.append(tid) or (None if len(seen) == 1 else real(root, tid))
    )
    ingest = FakeIngest()
    code, out = run(batch, task_id="t1", ingest=ingest)
    assert code == EXIT_OK and out["replayed"] and ingest.calls == []


# ── 续跑 ─────────────────────────────────────────────────────────────────────


def _interrupt_before_confirm(run, src: Path, monkeypatch, **kw) -> None:
    """准备完、确认前进程没了：任务停在等待确认。"""
    with monkeypatch.context() as m:
        m.setattr(oneclick, "confirm", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
        run(src, **kw)


def test_flash_survives_interruption_before_confirm(run, batch: Path, kb: Path, monkeypatch):
    _interrupt_before_confirm(run, batch, monkeypatch, task_id="t1", flash=True)
    assert run(status=True, task_id="t1")[1]["state"] == "awaiting_confirm"
    ingest = FakeIngest()
    code, out = run(do_resume=True, task_id="t1", ingest=ingest)
    assert code == EXIT_OK and out["ingest_mode"] == "flash" and ingest.flash == [True] * 3


def test_old_manifest_without_request_resumes_in_full(run, batch: Path, kb: Path, monkeypatch):
    _interrupt_before_confirm(run, batch, monkeypatch, flash=True)
    (task,) = iter_tasks(kb)
    del task["request"]
    save_task(kb, task)
    ingest = FakeIngest()
    assert run(do_resume=True, ingest=ingest)[0] == EXIT_OK and ingest.flash == [False] * 3


# ── 回执与错误码 ─────────────────────────────────────────────────────────────


def test_partial_result_and_per_doc_errors(run, batch: Path):
    code, out = run(batch, task_id="t1", ingest=FakeIngest({"raw/b.md": 3}))
    assert code == 3 and out["ok"] is True and out["result"] is None
    assert out["task_error_code"] == "check_failed" and out["reason"]
    assert out["counts"] == {"done": 1, "failed": 1, "skipped": 0, "pending": 1, "duplicates": 0}
    assert [(d["state"], d["error_code"]) for d in out["docs"]] == [("done", None), ("failed", "check_failed"), ("pending", None)]
    code, out = run(do_resume=True, skip_failed=True, task_id="t1")
    assert code == EXIT_OK and out["result"] == "partial" and out["task_error_code"] is None
    assert out["docs"][1]["state"] == "skipped" and out["items"][1]["error_code"] == "check_failed" and out["items"][1]["error"]
    assert [it["source_page"] for it in out["items"]] == ["wiki/sources/a.md", None, "wiki/sources/c.md"]


def test_retry_clears_item_error(run, batch: Path):
    run(batch, task_id="t1", ingest=FakeIngest({"raw/b.md": 5}))
    out = run(do_resume=True, task_id="t1")[1]
    assert out["result"] == "success" and all(it["error_code"] is None and it["error"] is None for it in out["items"])


def test_command_error_and_task_error_are_separate(run, batch: Path):
    run(batch, task_id="t1", ingest=FakeIngest({"raw/b.md": 5}))
    out = run(status=True, task_id="t1")[1]
    assert out["ok"] is True and out["error_code"] is None and out["task_error_code"] == "agent_error"
    run(do_cancel=True, task_id="t1")
    code, out = run(do_resume=True, task_id="t1")
    assert code == EXIT_USAGE and out["ok"] is False and out["error_code"] == "invalid_state"
    assert out["task_error_code"] == "agent_error" and out["state"] == "cancelled"


@pytest.mark.parametrize("single", [False, True])
def test_prepare_failure_reports_the_failed_doc(run, batch: Path, monkeypatch, single: bool):
    real = oneclick._prepare_steps

    def steps(root, src, *a, **k):
        if src.name == "b.md":
            raise OSError("解析坏了")
        return real(root, src, *a, **k)

    monkeypatch.setattr(oneclick, "_prepare_steps", steps)
    code, out = run(batch / "b.md" if single else batch, task_id="t1")
    assert code == EXIT_USAGE and out["ok"] is True and out["error_code"] is None
    assert out["state"] == "failed" and out["task_error_code"] == "prepare_failed"
    failed = [d for d in out["docs"] if d["state"] == "failed"]
    assert len(failed) == 1 and "解析坏了" in failed[0]["error"] and failed[0]["upload"].endswith("b.md")
    assert all(d["upload_sha256"] for d in out["docs"])
    assert run(status=True, task_id="t1")[1]["task_error_code"] == "prepare_failed"


def test_unexpected_ingest_exception_still_gives_task_receipt(kb: Path, batch: Path, capsys):
    def boom(raw_rel: str, root: Path) -> int:
        raise RuntimeError("炸了")

    with pytest.raises(RuntimeError):
        oneclick.import_entrypoint(
            kb, src=str(batch), yes=True, json_output=True, ingest=boom, interactive=False, toc_review=False, task_id="t1"
        )
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["state"] == "paused" and out["task_error_code"] == "internal"
    assert "炸了" in out["items"][0]["error"]


def test_abort_before_final_save_is_not_accepted(run, batch: Path, monkeypatch):
    """都入完了、清单还没记完成时被中止：盘上仍是 running，不能回 `ok: true` 让调用方一直等。"""
    real, seen = oneclick._broken_links, []

    def links(root):
        seen.append(1)
        if len(seen) == 2:  # 第二次 = 收尾统计
            raise KeyboardInterrupt
        return real(root)

    monkeypatch.setattr(oneclick, "_broken_links", links)
    out = run(batch, task_id="t1")[1]
    assert out["ok"] is False and out["error_code"] == "interrupted" and out["state"] == "running"
    assert run(status=True, task_id="t1")[1]["state"] == "paused"


def test_task_active_and_input_errors(run, batch: Path, tmp_path: Path, kb: Path):
    assert run(tmp_path / "没有")[1]["error_code"] == "input_not_found"
    (tmp_path / "empty").mkdir()
    assert run(tmp_path / "empty")[1]["error_code"] == "input_rejected"
    assert run(kb)[1]["error_code"] == "input_rejected"
    run(batch, task_id="t1", ingest=FakeIngest({"raw/a.md": 5}))
    code, out = run(batch / "c.md", task_id="t2")
    assert code == EXIT_USAGE and out["error_code"] == "task_active" and out["active_task_id"] == "t1"


def test_conflict_on_submit_is_recorded_on_task(run, batch: Path, kb: Path):
    (kb / "raw" / "a.md").write_text("手工放的", encoding="utf-8")
    code, out = run(batch / "a.md", task_id="t1")
    assert code == EXIT_USAGE and out["ok"] is True
    assert out["state"] == "cancelled" and out["task_error_code"] == "raw_conflict"


def test_overwrite_required_while_awaiting_confirm(run, batch: Path, monkeypatch):
    src = batch / "a.md"
    run(src)
    src.write_text(_doc("a", "新文"), encoding="utf-8")
    out = run(src, task_id="t1")[1]
    assert out["state"] == "cancelled" and out["task_error_code"] == "overwrite_required"
    _interrupt_before_confirm(run, src, monkeypatch, task_id="t2", overwrite=True)
    code, out = run(do_resume=True, task_id="t2")
    assert code == EXIT_USAGE and out["ok"] is False and out["error_code"] == "overwrite_required"
    assert out["state"] == "awaiting_confirm"
    assert run(do_resume=True, task_id="t2", overwrite=True)[1]["result"] == "success"


def test_raw_cleared_before_confirm_is_not_a_conflict(run, batch: Path, kb: Path, monkeypatch):
    """预检后旧文件被移走：raw/ 已没有冲突，不能报 raw_conflict 让人去清理；直接续跑即可。"""
    src = batch / "a.md"
    run(src)
    src.write_text(_doc("a", "新文"), encoding="utf-8")
    real = oneclick.confirm

    def confirm(root, *a, **k):
        (kb / "raw/a.md").unlink()
        return real(root, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(oneclick, "confirm", confirm)
        out = run(src, task_id="t1", overwrite=True)[1]
    assert out["ok"] is False and out["error_code"] == "invalid_state" and out["state"] == "awaiting_confirm"
    assert run(do_resume=True, task_id="t1")[1]["result"] == "success"


def test_stale_running_task_reports_interrupted(run, batch: Path, kb: Path):
    run(batch, task_id="t1", ingest=FakeIngest({"raw/b.md": 5}))
    task = load_task(kb, "t1")
    task["state"] = task["items"][1]["state"] = "running"
    save_task(kb, task)
    out = run(status=True, task_id="t1")[1]
    assert out["state"] == "paused" and out["task_error_code"] == "interrupted"


def test_source_page_never_points_to_a_newer_version(run, batch: Path):
    src = batch / "a.md"
    run(src, task_id="v1")
    src.write_text(_doc("a", "新文"), encoding="utf-8")
    run(src, task_id="v2", overwrite=True)
    assert run(status=True, task_id="v1")[1]["items"][0]["source_page"] is None
    assert run(status=True, task_id="v2")[1]["items"][0]["source_page"] == "wiki/sources/a.md"


def test_old_manifest_without_new_fields_is_readable(run, batch: Path, kb: Path):
    run(batch, task_id="t1", ingest=FakeIngest({"raw/b.md": 5}))
    task = load_task(kb, "t1")
    for key in ("request", "duplicates", "ignored", "task_error_code"):
        task.pop(key, None)
    for it in task["items"]:
        it.pop("error_code", None), it.pop("error", None)
    save_task(kb, task)
    out = run(status=True, task_id="t1")[1]
    assert out["ok"] and out["docs"][1]["state"] == "failed" and out["task_error_code"] is None and out["duplicates"] == []


# ── 重复文件 ─────────────────────────────────────────────────────────────────


def test_single_duplicate_succeeds_without_parsing(run, batch: Path, kb: Path, monkeypatch):
    run(batch)
    with monkeypatch.context() as m:
        m.setattr(oneclick, "_prepare_steps", lambda *a, **k: pytest.fail("不该解析"))
        ingest = FakeIngest()
        code, out = run(batch / "a.md", task_id="dup", ingest=ingest)
        assert code == EXIT_OK and out["state"] == "done" and out["result"] == "success" and ingest.calls == []
        assert out["docs"] == [] and out["items"] == [] and out["counts"]["duplicates"] == 1
        assert out["duplicates"][0]["kind"] == "already_ingested" and out["duplicates"][0]["raw"] == ["raw/a.md"]
        assert run(status=True, task_id="dup")[1]["duplicates"] == out["duplicates"]
    ingest = FakeIngest()
    assert run(batch / "a.md", overwrite=True, ingest=ingest)[0] == EXIT_OK and ingest.calls == ["raw/a.md"]
    (kb / "wiki/sources/a.md").unlink()  # 撤回过的不算已入库
    assert run(batch / "a.md")[1]["task_error_code"] == "overwrite_required"


def test_same_batch_duplicate_points_to_first_copy(run, batch: Path):
    run(batch / "a.md")
    shutil.copy(batch / "a.md", batch / "a2.md")
    shutil.copy(batch / "a.md", batch / "a3.md")
    (batch / "x.txt").write_text("x", encoding="utf-8")
    out = run(batch, task_id="t1")[1]
    assert [(d["name"], d["kind"], d["same_as"], d["raw"]) for d in out["duplicates"]] == [
        ("a.md", "already_ingested", None, ["raw/a.md"]),
        ("a2.md", "same_batch", "a.md", []),
        ("a3.md", "same_batch", "a.md", []),
    ]
    assert out["ignored"] == [{"name": "x.txt", "kind": "unsupported"}]
    assert [Path(d["upload"]).name for d in out["docs"]] == ["b.md", "c.md"]


def test_flash_only_duplicate_is_marked(run, batch: Path):
    run(batch, flash=True)
    out = run(batch / "a.md")[1]
    assert out["result"] == "success" and out["duplicates"][0]["kind"] == "already_flash"


def test_gc_ignores_all_duplicate_task(run, batch: Path, kb: Path, tmp_path: Path):
    run(batch / "a.md")
    renamed = tmp_path / "无关.md"
    shutil.copy(batch / "a.md", renamed)
    assert run(renamed, task_id="dup")[1]["state"] == "done"
    unrelated = kb / "workspace/parsed/无关.md"
    unrelated.write_text("别人的", encoding="utf-8")
    assert "workspace/parsed/无关.md" not in [i.path for i in plan_gc(kb).items]


def test_text_output_for_duplicates_and_cli_wiring(run, batch: Path, kb: Path, capsys):
    run(batch)
    argv = ["-C", str(kb), "import"]
    assert cli_main([*argv, str(batch), "--task-id", "again", "--yes", "--no-toc-review"]) == EXIT_OK
    assert "都已入库" in capsys.readouterr().out
    assert cli_main([*argv, "--status", "--task-id", "again", "--json"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["task_id"] == "again"
