"""Agentao 子进程组的探测（P4.33 §4.6，决策 D10/D11）。零 LLM，只读，不发任何会结束进程的信号。

后台任务的 Agentao 子进程跑在独立会话里，会话首进程的 pid 即进程组号（`pgid`）。主进程退出不代表组里
的 shell / 后台进程都已退出，所以判「已退出」要看整个组：POSIX `killpg(pgid, 0)` 抛 `ProcessLookupError`
才算组里没有成员。

判定方向偏保守：误判「存活」只会多拦一会儿写入；误判「已退出」才会造成两个写者。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time

__all__ = ["ALIVE", "GONE", "SPAWNING", "UNKNOWN", "boot_time", "probe", "probe_recorded", "wait_gone"]

GONE = "gone"
ALIVE = "alive"
UNKNOWN = "unknown"
SPAWNING = "spawning"  # 信封里的 pgid 占位：已决定起子进程、真实组号还没记下

WAIT_GONE_S = 2.0  # 主进程退出后等组里其余成员退出（被整组 SIGKILL 的进程要被 init 收尸）的上限
_POLL_S = 0.05


def probe(pgid: int) -> str:
    """此刻进程组 `pgid` 还有没有成员：`gone` / `alive` / `unknown`（平台探测不了）。"""
    if sys.platform == "win32" or not hasattr(os, "killpg"):  # pragma: no cover - CI 主跑 POSIX
        return UNKNOWN
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1:
        return UNKNOWN  # 0 / 1 / 负数是「本组」「全部进程」之类的特殊含义，不能拿来探测
    _reap_group(pgid)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return GONE
    except PermissionError:
        return ALIVE  # 组还在，只是成员属于别的用户（组号已被复用也算存活：宁可多拦）
    except OSError:
        return UNKNOWN
    return ALIVE


def _reap_group(pgid: int) -> None:
    """收掉组里已退出、且是本进程子进程的僵尸（不阻塞）。

    本进程是 PID 1（容器里不带 init 直接跑 `guanlan web`）时，被整组 SIGKILL 的孙进程会过继给本进程；
    没人收尸，它们一直是僵尸，`killpg(pgid, 0)` 对僵尸照样成功——组永远判「存活」、写入阻止解除不了。
    只收 `pgid` 组里的：Agentao 主进程已由 `Popen` 收过，组里不会有本进程别的子进程。

    只在本进程是 PID 1 时做：别处孤儿由 init / launchd 收尸，不需要；而记下的组号若恰被本进程另一个仍在等的子进程组
    复用，替它收尸会让那边 `Popen.wait()` 拿不到真实退出码（ECHILD 被当成 0）。"""
    if os.getpid() != 1:
        return
    waitpid = getattr(os, "waitpid", None)
    wnohang = getattr(os, "WNOHANG", None)
    if waitpid is None or wnohang is None:  # pragma: no cover
        return
    for _ in range(1024):  # 上限：防御性，组里不会有这么多僵尸
        try:
            pid, _status = waitpid(-pgid, wnohang)
        except (ChildProcessError, OSError):
            return  # 组里没有本进程的子进程
        if pid == 0:
            return  # 有子进程但都还在跑


def wait_gone(pgid: int, timeout: float | None = None) -> bool:
    """主进程已退出后，等组里其余成员退出，至多 `timeout` 秒。整组都退出 → True。

    Windows 上探测不了：返回 True，与此前行为一致（运行中的组仍由 `taskkill /T` 结束）；
    启动时对信封里的整数组号则一律判「未知」（见 `probe_recorded`）。"""
    if sys.platform == "win32":  # pragma: no cover
        return True
    deadline = time.monotonic() + (WAIT_GONE_S if timeout is None else timeout)
    while True:
        state = probe(pgid)
        if state == GONE:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def boot_time() -> float | None:
    """本机开机时刻（epoch 秒）；取不到返回 None。用于判「任务开始之后机器重启过」：那样组一定不在了。"""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/stat", encoding="ascii") as fh:
                for line in fh:
                    if line.startswith("btime "):
                        return float(line.split()[1])
        elif sys.platform == "darwin":
            out = subprocess.run(
                ["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=2, check=False
            ).stdout
            m = re.search(r"sec\s*=\s*(\d+)", out)
            if m:
                return float(m.group(1))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _started_epoch(started: object) -> float | None:
    if not isinstance(started, str):
        return None
    try:
        return time.mktime(time.strptime(started, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def probe_recorded(pgid: object, started: object = None) -> str:
    """按信封里记下的 `pgid` 判定（§4.6 探测表）：

    - `None` → 已退出（崩溃时没有子进程在跑）；
    - 整数：开机时刻晚于任务的 `started` → 已退出；否则按 `probe`；
    - `"spawning"`（崩溃落在启动与记录之间）或其它值 → 未知。
    """
    if pgid is None:
        return GONE
    if not isinstance(pgid, int) or isinstance(pgid, bool):
        return UNKNOWN
    began = _started_epoch(started)
    booted = boot_time()
    if began is not None and booted is not None and booted > began:
        return GONE
    return probe(pgid)
