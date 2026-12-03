"""P2 测试公共夹具：构造最小知识库 + 可编程 fake AgentRunner（不打真实 LLM）。"""

import sys
import time
from pathlib import Path

import pytest

from guanlan.runtime import AgentRunResult

_FM = '---\ntitle: "T"\ntype: {type}\ntags: []\nsources: {sources}\nlast_updated: 2026-06-03\n---\n\n{body}\n'


@pytest.fixture(autouse=True)
def _jobs_home(tmp_path_factory, monkeypatch) -> Path:
    """P4.33 后台任务的前像放在库外（默认 `~/.guanlan/jobs/`）：测试一律改到临时目录，不碰真实家目录。"""
    home = tmp_path_factory.mktemp("jobs-home")
    monkeypatch.setenv("GUANLAN_JOBS_HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch) -> Path:
    """`~` 一律指向空临时目录（P5.5.1 §4）：CLI query 会认 `~/.guanlan/USER.md`，不隔离的话旧用例会读到
    开发机上的真实画像——作者本机挂、CI（没有画像）却一直绿，看不出来。Windows 的 `Path.home()` 读 `USERPROFILE`。
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


_JOB_DRAIN_TIMEOUT_S = 10.0


@pytest.fixture(autouse=True)
def _drain_web_jobs(monkeypatch):
    """用例结束前等本用例建的 Web 作业队列跑空，不让作业的 stdout 还原落到下一个用例里。

    worker 跑作业时用进程级 `redirect_stdout(buf)` 捕获输出（`guanlan/web/jobs.py`），退出时把 stdout
    还原成**进入时**的对象。用例提交作业后不等它跑完就返回、`TestClient` 关闭也不停 daemon worker 时，
    这次还原会落在下一个用例里：它刚装好的 capsys 被换回上一个用例的捕获对象，`readouterr()` 读到空串。
    曾让 CI 上的 `test_zipkb.py` 偶发失败。停放等锁的作业（`_parked`）不算待跑：它由测试自己的锁控制。
    """
    try:
        from guanlan.web import jobs as jobs_mod
    except ImportError:  # 没装 web extra：没有作业队列可等
        yield
        return
    queues: list = []
    real_init = jobs_mod.JobQueue.__init__

    def tracking_init(self, *a, **k):
        real_init(self, *a, **k)
        queues.append(self)

    monkeypatch.setattr(jobs_mod.JobQueue, "__init__", tracking_init)
    yield

    def pending() -> list[str]:
        out = []
        for q in queues:
            parked = {id(item[0]) for item in q._parked.values()}
            out += [f"{j.kind}#{j.id}:{j.state}" for j in list(q._jobs.values()) if j.state != "done" and id(j) not in parked]
        return out

    deadline = time.monotonic() + _JOB_DRAIN_TIMEOUT_S
    while (left := pending()) and time.monotonic() < deadline:
        time.sleep(0.01)
    if left:
        pytest.fail(f"用例结束时仍有 Web 作业未跑完（等了 {_JOB_DRAIN_TIMEOUT_S:.0f} 秒）：{left}。请在用例内等作业结束。")
    if isinstance(sys.stdout, jobs_mod._ObservedIO) or isinstance(sys.stderr, jobs_mod._ObservedIO):
        pytest.fail("用例结束时 stdout/stderr 仍被 Web 作业重定向。")


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    """最小但合法的知识库根（满足 require_kb_root 写入口）。"""
    (tmp_path / "AGENTAO.md").write_text("# AGENTAO\n", encoding="utf-8")
    (tmp_path / "SCHEMA.md").write_text("# SCHEMA\n", encoding="utf-8")
    (tmp_path / "raw").mkdir()
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "index.md").write_text("# 索引\n", encoding="utf-8")
    (wiki / "log.md").write_text("# 时间线\n", encoding="utf-8")
    (wiki / "overview.md").write_text("综述\n", encoding="utf-8")
    return tmp_path


def write_page(root: Path, relpath: str, *, type="concept", sources="[]", body="正文") -> None:
    p = root / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_FM.format(type=type, sources=sources, body=body), encoding="utf-8")


def make_runner(action, *, ok=True, final_text="done", error_type=None):
    """构造 fake runner：调用时先跑 `action(root)` 改磁盘，再返回 AgentRunResult。

    同时把收到的关键字参数记到 `runner.calls`，供断言 permission_mode 等透传。
    """
    calls: list[dict] = []

    def runner(prompt, **kwargs):
        calls.append({"prompt": prompt, **kwargs})
        if action is not None:
            action(kwargs["working_directory"])
        return AgentRunResult(ok=ok, final_text=final_text, error_type=error_type)

    runner.calls = calls
    return runner
