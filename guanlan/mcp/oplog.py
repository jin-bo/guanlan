"""MCP 服务的运维日志与探活（#300，见 docs/P4.17-MCP远程传输.md §10）。

工具失败时，原因只经 MCP in-band 返回给调用方，运维在服务端什么也看不到。这里补一行日志：时刻、工具、库、
错误分类、耗时。**不记**问题正文、错误原文和凭据——错误原文可能带着页名、路径或模型端回显的内容；要看 `ask`
的细节去 `agentao.log`。

分类 `kind` 是稳定的取值，可以拿来做告警：

| kind | 含义 | 级别 |
|---|---|---|
| `bad_request` | 调用方给错参数、库标识或页名 | INFO |
| `kb_unavailable` | 库目录读不到 | WARNING |
| `agent_failed` | Agentao 没答成，`detail` 是它报的错误类型；找不到命令时为 `agentao_not_found` | WARNING |
| `timeout` | 跨库 `ask` 里这个库超过时限 | WARNING |
| `merge_failed` | 跨库 `ask` 汇总失败，已改为按库分列 | WARNING |
| `all_failed` | 选中的库全部失败（各库另有一行） | WARNING |
| `internal` | 没料到的异常，`detail` 是异常类名 | WARNING |

SDK 自己拒掉的调用（参数类型不对、没有这个工具）到不了这里，不记。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future
from typing import TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

__all__ = ["ToolFault", "log_failure", "observe", "stderr_log", "Readiness", "HEALTHZ_PATH"]

_R = TypeVar("_R")

HEALTHZ_PATH = "/healthz"
PROBE_TIMEOUT_S = 5.0  # 超过就答 503；探测线程可能卡在网络盘上，收不回来，只能不等它
# 卡住的探测过这么久就不再指望它、另起一个：重新挂载后，旧的系统调用未必会返回。间隔逐次翻倍，线程数封顶。
PROBE_RETRY_S = 60.0
PROBE_RETRY_MAX_S = 3600.0
PROBE_MAX_STUCK = 32

_logger = logging.getLogger(__name__)
_TREE = "guanlan.mcp"
# SDK 拒掉 Host / Origin 时把请求头原样写进日志；`/healthz` 免 token 后，谁都能写到这里。
_SDK_SECURITY = TransportSecurityMiddleware.__module__
_SDK_MAX_CHARS = 200
# `detail` 只放错误类型名；形状不对就不原样写，免得外来文本混进日志。
_DETAIL_RE = re.compile(r"[\w.-]{1,64}", re.ASCII)


class ToolFault(ToolError):
    """带错误分类的 `ToolError`；消息照旧返回给调用方，`kind` / `detail` 只进日志。"""

    def __init__(self, message: str, kind: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


def _one_line(text: str) -> str:
    """单库的 `kb_id` 取自目录名，可能带换行等控制字符，不能让它拆出假的日志行。"""
    return "".join(c if c.isprintable() else "?" for c in text)


def log_failure(
    what: str, tool: str, kb_ids: Iterable[str], kind: str, detail: str | None, started: float
) -> None:
    """记一行失败。`started` 取自 `time.monotonic()`；`kb_ids` 只能是已挂载的标识，不能是调用方的原始输入。"""
    if detail is not None and not _DETAIL_RE.fullmatch(detail):
        detail = "other"
    _logger.log(
        logging.INFO if kind == "bad_request" else logging.WARNING,
        "%s tool=%s kb=%s kind=%s%s ms=%d",
        what,
        tool,
        _one_line(",".join(kb_ids)) or "-",
        kind,
        f" detail={detail}" if detail else "",
        (time.monotonic() - started) * 1000,
    )


def log_error(what: str, tool: str, kb_ids: Iterable[str], exc: ToolError, started: float) -> None:
    kind, detail = getattr(exc, "kind", "internal"), getattr(exc, "detail", None)
    log_failure(what, tool, kb_ids, kind, detail, started)


def observe(tool: str, kb_ids: Iterable[str], fn: Callable[[], _R]) -> _R:
    """跑一次工具；失败时记一行，异常照抛。"""
    started = time.monotonic()
    try:
        return fn()
    except ToolError as exc:
        log_error("工具失败", tool, kb_ids, exc, started)
        raise


def _tame(record: logging.LogRecord) -> bool:
    """SDK 的 Host / Origin 告警：去控制字符、截短，免得一个请求写进大段文本或终端转义。"""
    text = _one_line(record.getMessage())
    record.msg, record.args = text[:_SDK_MAX_CHARS] + ("…" if len(text) > _SDK_MAX_CHARS else ""), ()
    return True


@contextlib.contextmanager
def stderr_log() -> Iterator[None]:
    """HTTP 服务期间，把本包的日志逐行写到 stderr（INFO 起）。

    不用 SDK 挂在 root 上的 `RichHandler`：它按 80 列折行，进了 journal 没法按行检索。故同时关掉向上传播，
    免得一条记两遍。SDK 的 Host / Origin 告警也走这里，先过 `_tame`。
    stdio 不装：那时只有 WARNING 起的记录经 root 到 stderr，客户端不会看到启动噪声。
    """
    tree, sdk = logging.getLogger(_TREE), logging.getLogger(_SDK_SECURITY)
    before = tree.level, tree.propagate, sdk.propagate
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    tree.addHandler(handler)
    tree.setLevel(logging.INFO)
    sdk.addHandler(handler)
    sdk.addFilter(_tame)
    tree.propagate = sdk.propagate = False
    try:
        yield
    finally:
        tree.removeHandler(handler)
        sdk.removeHandler(handler)
        sdk.removeFilter(_tame)
        tree.setLevel(before[0])
        tree.propagate, sdk.propagate = before[1:]


class Readiness:
    """`GET /healthz`：全部库可读 → 200 `ok`；任一库读不到、或查得太久 → 503 `unavailable`。

    免 token，故响应里不写是哪个库、什么原因，只在状态变化时记日志。Host / Origin 校验与 `/mcp` 同一套：
    SDK 只在 MCP 端点里做这项校验，自定义路由要自己调。

    探测放在独立线程、各请求共用一次：网络盘卡住时线程收不回来，若每次探活都占一个工作线程，很快会占满工具
    共用的线程池，连正常的库也查不了。卡住的探测隔一阵才另起一个（见 `PROBE_RETRY_S`），重新挂载后不必重启服务。
    """

    def __init__(self, probe: Callable[[Callable[[str], None]], list[str]], security: TransportSecuritySettings) -> None:
        self._probe = probe  # 返回读不到的库；查每个库之前先用入参报出它，卡住时才知道卡在哪个
        self._security = TransportSecurityMiddleware(security)
        self._running: Future[list[str]] | None = None
        self._since = 0.0  # `_running` 的开始时刻
        self._checking: list[str] = []  # `_running` 已开始查的库，末项是正在查的
        self._stuck: list[Future[list[str]]] = []  # 已放弃、线程还没返回的探测
        self._last: tuple[str, ...] = ()

    def _current(self) -> Future[list[str]]:
        """正在跑的那次探测；没有、已跑完、或卡得太久时另起一个。"""
        now = time.monotonic()
        self._stuck = [f for f in self._stuck if not f.done()]
        if self._running is not None and not self._running.done():
            patience = min(PROBE_RETRY_S * 2 ** len(self._stuck), PROBE_RETRY_MAX_S)
            if now - self._since < patience or len(self._stuck) >= PROBE_MAX_STUCK:
                return self._running
            self._stuck.append(self._running)
        self._running, self._since = self._start(), now
        return self._running

    def _start(self) -> Future[list[str]]:
        future: Future[list[str]] = Future()
        self._checking = checking = []

        def run() -> None:
            try:
                bad = self._probe(checking.append)
            except Exception:  # noqa: BLE001 —— 探测出任何错都算不可用
                bad = ["（探测出错）"]
            future.set_result(bad)

        threading.Thread(target=run, name="guanlan-healthz", daemon=True).start()
        return future

    async def __call__(self, request: Request) -> Response:
        if (rejected := await self._security.validate_request(request)) is not None:
            return rejected
        waiter = asyncio.wrap_future(self._current())
        checking = self._checking  # 等待期间可能另起一次探测，先取住这一次的
        done, _ = await asyncio.wait({waiter}, timeout=PROBE_TIMEOUT_S)
        bad = tuple(waiter.result()) if done else (f"{checking[-1] if checking else ''}（超时）",)
        if bad != self._last:
            if bad:
                _logger.warning("探活不可用 kb=%s", _one_line(",".join(bad)))
            else:
                _logger.info("探活恢复正常")
            self._last = bad
        return PlainTextResponse(
            "unavailable" if bad else "ok",
            status_code=503 if bad else 200,
            headers={"Cache-Control": "no-store"},
        )
