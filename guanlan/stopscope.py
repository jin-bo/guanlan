"""可中途停止的长子进程（#173：一键入库准备阶段的「停止」）。

准备阶段（解析 → 整理 → 拆分 → 预检）里耗时的是两个子进程：`pdf-to-markdown` skill 的转换（MinerU 解析扫描版
PDF 可能要几分钟）和目录审校的 `agentao run`。Web 的准备作业在 worker 线程里跑，要停只能由别的线程置一个标志，
再由等子进程的那一处发现并动手。

做法：调用方用 `stop_scope(event)` 包住准备阶段；`convert._run_converter` 与 `runtime._run_in_new_session` 发现
当前有停止标志时，把子进程放进新会话 / 新进程组，等待改为轮询；标志一置位就**整组**结束子进程，抛 `StopRequested`。
没有 `stop_scope` 时（`guanlan convert`、ingest 等）行为不变。

整组杀的范围：skill 脚本、`mineru parse` 客户端、marker、agentao 及其派生的 shell。MinerU 4 的本地 doclib server
由 MinerU 以 `start_new_session=True` 拉起、在它自己的会话里，不受影响；客户端被杀后服务端那次解析照常跑完并进缓存，
下次导入同一文件直接命中。

标志放在 `ContextVar` 里而不是层层传参：转换内核、`run_agent_task` 与注入的 runner 签名都不用改，只有准备阶段
所在的线程看得到它。
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Protocol

__all__ = [
    "POLL_SECONDS",
    "ResidualProcessError",
    "SpawnHook",
    "StopRequested",
    "check",
    "current",
    "current_hook",
    "isolate_kwargs",
    "kill_group",
    "spawn_scope",
    "stop_limited",
    "stop_scope",
    "time_limit",
    "wait",
]

POLL_SECONDS = 0.2  # 轮询间隔：停止在 0.2 秒内生效，空转开销可忽略

_current: ContextVar[threading.Event | None] = ContextVar("guanlan_stop_event", default=None)


class StopRequested(Exception):
    """用户要求停止（Web 准备阶段的「停止」）。不是失败：调用方据此把任务记为已放弃。"""

    def __init__(self, message: str = "准备阶段已按要求停止") -> None:
        super().__init__(message)


class ResidualProcessError(StopRequested):
    """Agentao 主进程已退出，但它的进程组里还有成员（P4.33 §4.6，决策 D11）：可能仍在写库。

    继承 `StopRequested`：与停止走同一条不被中途吞掉的路径，一直传到后台任务的收尾（`TaskStore.guarded`），
    由那里改判「已中断、阻止写入」，**不回滚、不删前像**，也不再起下一个子进程。"""

    def __init__(self, pgid: int | None = None, message: str | None = None) -> None:
        self.pgid = pgid
        super().__init__(
            message
            or f"Agent 主进程已退出，但它的进程组（pgid {pgid}）里还有进程在运行，可能仍在写入；已停止，不再启动新的 Agent。"
        )


class SpawnHook(Protocol):
    """后台任务起 Agentao 子进程前后的回调（P4.33 §4.6）：把进程组号记进任务信封。

    - `spawning()`：起子进程之前。记 `pgid: "spawning"`；记不下或写入已被阻止 → 抛异常，不起子进程。
    - `spawned(pgid)`：`Popen` 返回之后，记真实组号；记不下 → 抛异常，调用方整组结束子进程。
    - `exited(pgid)`：子进程（主进程）已收尸之后，探测整个组。组里已无成员 → 清空 `pgid`、返回 True；
      仍有成员（或判定不了）→ 保留组号、进入写入阻止，返回 False。`pgid=None`：根本没起来，直接清空。
    """

    def spawning(self) -> None: ...

    def spawned(self, pgid: int) -> None: ...

    def exited(self, pgid: int | None) -> bool: ...


_hook: ContextVar[SpawnHook | None] = ContextVar("guanlan_spawn_hook", default=None)


@contextlib.contextmanager
def spawn_scope(hook: SpawnHook | None) -> Iterator[None]:
    """在本线程（及其 `contextvars` 上下文）内登记子进程回调；`hook=None` 时什么也不做。"""
    if hook is None:
        yield
        return
    token = _hook.set(hook)
    try:
        yield
    finally:
        _hook.reset(token)


def current_hook() -> SpawnHook | None:
    return _hook.get()


_limited: set[threading.Event] = set()  # 正在 `time_limit` 内的各处的停止标志
_closing = threading.Event()


@contextlib.contextmanager
def time_limit(seconds: float) -> Iterator[threading.Event]:
    """给本线程里的子进程一个时限：到点置停止标志，子进程整组结束并抛 `StopRequested`。

    产出那个标志，调用方据它分辨「超时」与别的失败。进程正在退出（`stop_limited` 之后）时直接抛
    `StopRequested`，不再起子进程。"""
    event = threading.Event()
    _limited.add(event)  # 先登记再查标志：与 `stop_limited` 交错时至少有一边看得到对方
    if _closing.is_set():
        _limited.discard(event)
        raise StopRequested("服务正在退出")
    timer = threading.Timer(seconds, event.set)
    timer.daemon = True
    timer.start()
    try:
        with stop_scope(event):
            yield event
    finally:
        timer.cancel()
        _limited.discard(event)


def stop_limited(timeout: float) -> None:
    """进程退出前调用：停掉所有 `time_limit` 内的子进程，最多等 `timeout` 秒，此后不再放行新的。

    这些子进程在自己的会话里，发给本进程组的终止信号到不了；计时器又随本进程一起消失，
    不停掉它们就会没有时限地跑下去。"""
    _closing.set()
    for event in list(_limited):
        event.set()
    deadline = time.monotonic() + timeout
    while _limited and time.monotonic() < deadline:
        time.sleep(0.02)


@contextlib.contextmanager
def stop_scope(event: threading.Event | None) -> Iterator[None]:
    """在本线程（及其 `contextvars` 上下文）内登记停止标志；`event=None` 时什么也不做。"""
    if event is None:
        yield
        return
    token = _current.set(event)
    try:
        yield
    finally:
        _current.reset(token)


def current() -> threading.Event | None:
    return _current.get()


def check() -> None:
    """步与步之间调用：标志已置位 → 抛 `StopRequested`。"""
    ev = _current.get()
    if ev is not None and ev.is_set():
        raise StopRequested


def isolate_kwargs() -> dict:
    """`Popen` 参数：子进程自成一组，`kill_group` 才杀得干净、也不误伤本进程。"""
    if sys.platform == "win32":  # pragma: no cover - CI 主跑 POSIX
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
    return {"start_new_session": True}


def kill_group(proc: subprocess.Popen) -> None:
    """结束子进程及其派生的整组进程（子进程须以 `isolate_kwargs()` 启动，会话首进程 pid 即组号）。"""
    try:
        if sys.platform == "win32":  # pragma: no cover - CI 主跑 POSIX
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
        else:
            import signal

            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()
    proc.wait()


def wait(proc: subprocess.Popen) -> int:
    """等子进程结束；当前停止标志置位 → 整组结束它并抛 `StopRequested`。无标志时等同 `proc.wait()`。"""
    ev = _current.get()
    if ev is None:
        return proc.wait()
    while True:
        if ev.is_set():
            kill_group(proc)
            raise StopRequested
        try:
            return proc.wait(timeout=POLL_SECONDS)
        except subprocess.TimeoutExpired:
            continue
