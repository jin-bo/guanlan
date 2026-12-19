"""P4.33 §4.6 残留 Agent 进程组与写入阻止（Web）。用真实的 `sleep` 子进程组模拟残留 Agent，见 §11 T2 末三条。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from test_pgroup import LEAVES_CHILD, SLEEPER
from test_web_tasks import _interrupted_with_preimage, _messy_writes, _put_raw, _wait_task, _write_env

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from guanlan import pgroup, runtime  # noqa: E402
from guanlan.errors import EXIT_USAGE  # noqa: E402
from guanlan.runtime import AgentRunResult  # noqa: E402
from guanlan.web.app import create_app  # noqa: E402
from guanlan.web.jobs import WRITE_BLOCKED_MSG  # noqa: E402
from guanlan.web.tasks import jobs_dir  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="进程组探测只在 POSIX 上实现")


@pytest.fixture(autouse=True)
def _fast_wait(monkeypatch):
    monkeypatch.setattr(pgroup, "WAIT_GONE_S", 0.5)


@pytest.fixture
def group():
    """一个活着的进程组（替身残留 Agent）；用例结束一定结束它。"""
    proc = subprocess.Popen(SLEEPER, start_new_session=True)
    yield proc
    _kill(proc.pid, proc)


def _kill(pgid: int, proc: subprocess.Popen | None = None) -> None:
    """结束进程组。组长是本测试进程的子进程时还要收尸：macOS 上只剩僵尸的组 `killpg(…, 0)` 报 EPERM（判存活）。
    真实的残留进程是孤儿，由 init / launchd 收尸，不受影响。"""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if proc is not None:
        proc.wait()
    pgroup.wait_gone(pgid, timeout=2)


def _env(kb, tid: str) -> dict:
    return json.loads((jobs_dir(kb) / f"{tid}.json").read_text(encoding="utf-8"))


def _set_pgid(kb, tid: str, pgid) -> None:
    path = jobs_dir(kb) / f"{tid}.json"
    env = json.loads(path.read_text(encoding="utf-8"))
    env["pgid"] = pgid
    env["started"] = time.strftime("%Y-%m-%d %H:%M:%S")
    path.write_text(json.dumps(env, ensure_ascii=False), encoding="utf-8")


TID = "20261101-100000-ingest-aaaa"


def test_startup_probe_blocks_writes_until_group_exits(kb, group) -> None:
    _interrupted_with_preimage(kb, TID)
    _messy_writes(kb)
    _set_pgid(kb, TID, group.pid)
    with TestClient(create_app(kb)) as client:
        listing = client.get("/api/tasks").json()
        wb = listing["write_blocked"]
        assert wb and wb["groups"][0]["pgid"] == group.pid and wb["groups"][0]["state"] == "alive"
        row = listing["attention"][0]
        assert row["pgid"] == group.pid and row["pgid_tracked"]
        # 拦：宿主写端点、任务提交、回滚、保留现状
        assert client.post("/api/raw", json={"name": "a.md", "content": "# a\n"}).status_code == 423
        assert client.post("/api/ingest", json={"target": "raw/doc.md"}).status_code == 423
        assert client.post(f"/api/tasks/{TID}/rollback").status_code == 423
        assert client.post(f"/api/tasks/{TID}/abandon").status_code == 423
        assert client.get("/graph").status_code == 423
        # 不拦：浏览、检索、只读报告
        assert client.get("/api/pages").status_code == 200
        assert client.get("/api/search", params={"q": "资料"}).status_code == 200
        # 重新检测：组还在 → 照旧阻止
        assert client.post("/api/tasks/write-block/recheck").json()["write_blocked"]
        _kill(group.pid, group)
        assert client.post("/api/tasks/write-block/recheck").json() == {"write_blocked": None}
        assert client.get("/api/tasks").json()["write_blocked"] is None
        assert _env(kb, TID)["pgid"] is None  # 已确认退出：清空，下次启动不再拦
        assert client.post(f"/api/tasks/{TID}/rollback").status_code == 200
        assert _wait_task(client, TID)["state"] == "cancelled"
    assert not (kb / "wiki" / "concepts" / "New.md").exists()


def test_spawning_is_unknown_and_release_needs_user(kb) -> None:
    _interrupted_with_preimage(kb, TID)
    _set_pgid(kb, TID, "spawning")
    with TestClient(create_app(kb)) as client:
        wb = client.get("/api/tasks").json()["write_blocked"]
        assert wb["groups"][0]["state"] == "unknown"
        assert client.post("/api/tasks/write-block/recheck").json()["write_blocked"]  # 判定不了，重新检测解不开
        assert client.post("/api/tasks/write-block/release").json() == {"write_blocked": None}
        assert client.post(f"/api/tasks/{TID}/abandon").status_code == 200
    assert _env(kb, TID)["pgid"] is None


def test_null_or_missing_pgid_does_not_block(kb) -> None:
    _interrupted_with_preimage(kb, TID)  # 旧任务：信封里没有 pgid 字段
    _write_env(kb, "20261101-100001-ingest-bbbb", state="interrupted", pgid=None)
    with TestClient(create_app(kb)) as client:
        listing = client.get("/api/tasks").json()
        assert listing["write_blocked"] is None
        rows = {r["id"]: r for r in listing["attention"]}
        assert not rows[TID]["pgid_tracked"] and rows["20261101-100001-ingest-bbbb"]["pgid_tracked"]


def test_dead_group_is_cleared_at_startup(kb) -> None:
    proc = subprocess.Popen(SLEEPER, start_new_session=True)
    _kill(proc.pid, proc)
    _interrupted_with_preimage(kb, TID)
    _set_pgid(kb, TID, proc.pid)
    with TestClient(create_app(kb)) as client:
        assert client.get("/api/tasks").json()["write_blocked"] is None
    assert _env(kb, TID)["pgid"] is None


def test_worker_holds_task_jobs_and_fails_plain_jobs(kb, group) -> None:
    _interrupted_with_preimage(kb, TID)
    _set_pgid(kb, TID, group.pid)
    app = create_app(kb)
    ran = threading.Event()
    with TestClient(app) as client:
        tasks, jobs = app.state.tasks, app.state.jobs
        assert tasks.write_blocked()
        # 非任务作业（投喂等）：不执行、立即失败（它们的端点本该已 423，这里兜底不让等待者卡死）
        job = jobs.submit_and_wait("raw_write", lambda emit: ran.set() or 0)
        assert job.exit_code == EXIT_USAGE and WRITE_BLOCKED_MSG in job.output and not ran.is_set()
        # 任务作业：扣住，信封仍是 queued
        tid = tasks.create("ingest", "补录：raw/x.md", {"target": "raw/x.md"})
        jobs.enqueue("ingest", lambda emit: ran.set() or 0, task_id=tid)
        time.sleep(0.3)
        assert client.get(f"/api/tasks/{tid}").json()["state"] == "queued" and not ran.is_set()
        _kill(group.pid, group)
        assert client.post("/api/tasks/write-block/recheck").json()["write_blocked"] is None
        assert _wait_task(client, tid)["state"] == "succeeded" and ran.is_set()


def test_held_task_can_be_cancelled(kb, group) -> None:
    _interrupted_with_preimage(kb, TID)
    _set_pgid(kb, TID, group.pid)
    app = create_app(kb)
    with TestClient(app) as client:
        tid = app.state.tasks.create("ingest", "补录：raw/x.md", {"target": "raw/x.md"})
        app.state.jobs.enqueue("ingest", lambda emit: 0, task_id=tid)
        time.sleep(0.3)
        assert client.post(f"/api/tasks/{tid}/cancel").json()["state"] == "cancelled"


def _agent_runner(code: str, seen: list):
    """替身 runner：真的经 `_run_in_new_session` 起一个子进程（任务作业里由 TaskStore 的回调记组号）。"""

    def runner(prompt, **kwargs):
        root = kwargs["working_directory"]
        _messy_writes(root)
        out = runtime._run_in_new_session(
            [sys.executable, "-c", code], input="", capture_output=True, text=True, start_new_session=True
        )
        seen.append(out.stdout.strip())
        return AgentRunResult(ok=True, final_text="done")

    return runner


def test_clean_agent_exit_clears_pgid(kb) -> None:
    target = _put_raw(kb)
    seen: list = []
    code = "import json, pathlib, sys; print('ok')"
    with TestClient(create_app(kb, runner=_agent_runner(code, seen))) as client:
        tid = client.post("/api/ingest", json={"target": target}).json()["task_id"]
        done = _wait_task(client, tid)
        assert done["state"] == "succeeded", done
        assert client.get("/api/tasks").json()["write_blocked"] is None
    assert seen == ["ok"] and _env(kb, tid)["pgid"] is None


def test_leftover_group_member_interrupts_and_blocks(kb) -> None:
    """主进程退出、同组后台进程还在：pgid 不清空、任务记已中断（前像保留、不回滚）、进入写入阻止；
    结束后台进程后「重新检测」→ 清空、解除，之后可以回滚。"""
    target = _put_raw(kb)
    seen: list = []
    with TestClient(create_app(kb, runner=_agent_runner(LEAVES_CHILD, seen))) as client:
        tid = client.post("/api/ingest", json={"target": target}).json()["task_id"]
        done = _wait_task(client, tid, timeout=10)
        try:
            assert done["state"] == "interrupted" and done["has_preimage"], done
            assert "pgid" in done["error"] and seen == []  # 第一次就抛出：runner 没拿到结果
            pgid = done["pgid"]
            assert isinstance(pgid, int) and pgroup.probe(pgid) == pgroup.ALIVE
            wb = client.get("/api/tasks").json()["write_blocked"]
            assert wb["groups"][0]["pgid"] == pgid and wb["groups"][0]["task_id"] == tid
            assert (kb / "wiki" / "concepts" / "New.md").exists()  # 没回滚
            assert client.post(f"/api/tasks/{tid}/rollback").status_code == 423
        finally:
            if isinstance(done.get("pgid"), int):
                _kill(done["pgid"])
        assert client.post("/api/tasks/write-block/recheck").json()["write_blocked"] is None
        assert _env(kb, tid)["pgid"] is None
        assert client.post(f"/api/tasks/{tid}/rollback").status_code == 200
        assert _wait_task(client, tid)["state"] == "cancelled"
    assert not (kb / "wiki" / "concepts" / "New.md").exists()


def test_next_spawn_refused_while_blocked(kb) -> None:
    """解除前不启动下一子进程：作业里第一次留下残留，第二次（如自愈轮）直接被拒、不起进程。"""
    target = _put_raw(kb)
    calls: list = []

    def runner(prompt, **kwargs):
        for code in (LEAVES_CHILD, "print('second')"):
            try:
                out = runtime._run_in_new_session(
                    [sys.executable, "-c", code], input="", capture_output=True, text=True, start_new_session=True
                )
                calls.append(out.stdout.strip())
            except Exception as exc:  # 模拟调用方吞掉异常、接着跑下一轮
                calls.append(type(exc).__name__)
        return AgentRunResult(ok=True, final_text="done")

    with TestClient(create_app(kb, runner=runner)) as client:
        tid = client.post("/api/ingest", json={"target": target}).json()["task_id"]
        done = _wait_task(client, tid, timeout=10)
        pgid = done.get("pgid")
        try:
            assert calls == ["ResidualProcessError", "ResidualProcessError"]
            assert done["state"] == "interrupted"
        finally:
            if isinstance(pgid, int):
                _kill(pgid)


def test_frontend_wired() -> None:
    from guanlan.web.app import STATIC_DIR

    assert 'id="write-block-banner"' in (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "tasks.js").read_text(encoding="utf-8")
    assert "/api/tasks/write-block/" in js and "data.write_blocked" in js
    assert "task.block.confirm2" in js  # 解除要二次确认


def test_hold_rechecks_after_release_race() -> None:
    """worker 判定「被阻止」之后、扣进表之前恰好解除（resume_held 已清过表）：扣进表后复查，作业放回、照常执行。"""
    from guanlan.web.jobs import JobQueue

    calls = [0]

    def blocked() -> bool:  # 第一次（worker 判定）为真，之后（复查）已解除
        calls[0] += 1
        return calls[0] == 1

    q = JobQueue(write_lock=threading.Lock(), blocked=blocked)
    ran = threading.Event()
    job_id = q.enqueue("ingest", lambda emit: ran.set() or 0, task_id="20261101-100000-ingest-aaaa")
    assert ran.wait(3), "扣住的作业在解除后没被放回"
    q.get_job(job_id).done_event.wait(3)
    assert q.get_job(job_id).exit_code == 0


def test_cancel_racing_hold_is_not_lost() -> None:
    """取消落在「判定被阻止」与「扣进表」之间（cancel_task 找表时作业还不在表里）：扣进表后复查到取消，放回并按取消收尾。"""
    from guanlan.web.jobs import JobQueue

    q: JobQueue | None = None
    tid = "20261101-100000-ingest-aaaa"

    def blocked() -> bool:
        assert q is not None
        q.cancel_task(tid)  # 此刻作业已出队、还没扣进表
        return True

    q = JobQueue(write_lock=threading.Lock(), blocked=blocked)
    ran = threading.Event()
    job_id = q.enqueue("ingest", lambda emit: ran.set() or 0, task_id=tid)
    job = q.get_job(job_id)
    assert job.done_event.wait(3), "被取消的作业一直扣在表里"
    assert job.cancelled and not ran.is_set()


def test_blocking_task_record_cannot_be_deleted(kb, group) -> None:
    """信封里的组号是重启后再探测的唯一依据：阻止未解除前不许删这条记录（没有前像也一样）。"""
    _write_env(kb, TID, state="interrupted")
    _set_pgid(kb, TID, group.pid)
    with TestClient(create_app(kb)) as client:
        r = client.delete(f"/api/tasks/{TID}")
        assert r.status_code == 409 and "进程组" in r.json()["detail"]
        _kill(group.pid, group)
        assert client.post("/api/tasks/write-block/recheck").json()["write_blocked"] is None
        assert client.delete(f"/api/tasks/{TID}").status_code == 200
