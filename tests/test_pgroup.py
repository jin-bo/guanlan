"""P4.33 §4.6 进程组探测与 runtime 子进程回调（`guanlan/pgroup.py`、`stopscope.SpawnHook`）。

用真实的 `sleep` 子进程组模拟残留 Agent；只在 POSIX 上跑。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from guanlan import pgroup, runtime, stopscope

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="进程组探测只在 POSIX 上实现")

SLEEPER = [sys.executable, "-c", "import time; time.sleep(30)"]
# 替身 Agent 主进程：在本组里派生一个后台 sleep（不占输出管道）、打印它的 pid 后自行退出
LEAVES_CHILD = (
    "import subprocess, sys\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],"
    " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "print(p.pid)\n"
)


def _group():
    return subprocess.Popen(SLEEPER, start_new_session=True)


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def test_probe_live_and_gone_group():
    proc = _group()
    try:
        assert pgroup.probe(proc.pid) == pgroup.ALIVE
    finally:
        _kill_group(proc.pid)
        proc.wait()
    assert pgroup.wait_gone(proc.pid, timeout=2)
    assert pgroup.probe(proc.pid) == pgroup.GONE


@pytest.mark.parametrize("bad", [0, 1, -5, True])
def test_probe_refuses_special_ids(bad):
    assert pgroup.probe(bad) == pgroup.UNKNOWN


def test_probe_recorded_table():
    proc = _group()
    try:
        assert pgroup.probe_recorded(None) == pgroup.GONE
        assert pgroup.probe_recorded("spawning") == pgroup.UNKNOWN
        assert pgroup.probe_recorded("12x") == pgroup.UNKNOWN
        assert pgroup.probe_recorded(proc.pid, time.strftime("%Y-%m-%d %H:%M:%S")) == pgroup.ALIVE
        if pgroup.boot_time() is not None:
            # 任务开始于本次开机之前：组号一定属于别的进程了
            assert pgroup.probe_recorded(proc.pid, "2000-01-01 00:00:00") == pgroup.GONE
    finally:
        _kill_group(proc.pid)
        proc.wait()


class Recorder:
    def __init__(self, *, refuse: bool = False) -> None:
        self.events: list[tuple] = []
        self.refuse = refuse

    def spawning(self) -> None:
        self.events.append(("spawning",))
        if self.refuse:
            raise stopscope.ResidualProcessError(None, "已阻止")

    def spawned(self, pgid: int) -> None:
        self.events.append(("spawned", pgid))

    def exited(self, pgid):
        gone = pgid is None or pgroup.wait_gone(pgid, timeout=0.5)
        self.events.append(("exited", pgid, gone))
        return gone


def _run(code: str) -> subprocess.CompletedProcess:
    return runtime._run_in_new_session(
        [sys.executable, "-c", code], input="", capture_output=True, text=True, start_new_session=True
    )


def test_hook_records_clean_exit():
    rec = Recorder()
    with stopscope.spawn_scope(rec):
        out = _run("print('ok')")
    assert out.stdout.strip() == "ok"
    (s,), (_, pgid), (_, pgid2, gone) = rec.events
    assert s == "spawning" and pgid == pgid2 and gone


def test_hook_detects_leftover_group_member():
    """主进程退出、同组后台进程还在：不算结束，抛 ResidualProcessError（决策 D11）。"""
    rec = Recorder()
    with stopscope.spawn_scope(rec), pytest.raises(stopscope.ResidualProcessError) as ei:
        _run(LEAVES_CHILD)
    pgid = ei.value.pgid
    try:
        assert rec.events[-1] == ("exited", pgid, False)
        assert pgroup.probe(pgid) == pgroup.ALIVE
    finally:
        _kill_group(pgid)
    assert pgroup.wait_gone(pgid, timeout=2)


def test_hook_refusal_starts_no_process(tmp_path):
    marker = tmp_path / "ran"
    rec = Recorder(refuse=True)
    with stopscope.spawn_scope(rec), pytest.raises(stopscope.ResidualProcessError):
        _run(f"open({str(marker)!r}, 'w').close()")
    assert rec.events == [("spawning",)] and not marker.exists()


def test_hook_spawn_failure_clears_record():
    rec = Recorder()
    with stopscope.spawn_scope(rec), pytest.raises(OSError):
        runtime._run_in_new_session(["/nonexistent/agentao"], input="", capture_output=True, text=True)
    assert rec.events == [("spawning",), ("exited", None, True)]


def test_no_hook_unchanged():
    assert stopscope.current_hook() is None
    assert _run("print(1)").stdout.strip() == "1"


def test_reap_own_zombies_only_as_pid1(monkeypatch):
    """容器里 `guanlan web` 是 PID 1 时，被整组结束的孙进程过继给它、成了没人收的僵尸：探测前先收掉，组才判得出已退出。
    不是 PID 1 时不收（孤儿归 init 管）。"""
    proc = subprocess.Popen(SLEEPER, start_new_session=True)
    os.killpg(proc.pid, signal.SIGKILL)
    time.sleep(0.2)  # 已退出、未收尸：本测试进程的僵尸子进程
    assert pgroup.probe(proc.pid) == pgroup.ALIVE  # 僵尸照样算组员（Linux 成功、macOS 报 EPERM）
    monkeypatch.setattr(pgroup.os, "getpid", lambda: 1)
    assert pgroup.probe(proc.pid) == pgroup.GONE
    proc.wait()  # 已被收过：ECHILD 由 subprocess 吞掉
