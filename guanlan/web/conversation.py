"""单个嵌入式只读/可写会话 `Conversation`（P4，见 docs/P4-Web宿主.md §4.4 决策P4-8）。

从 `chat.py` 析出。**模块底座**（常量/logger/helper/召回工具工厂）来自 `chat_support`，可被直接
引入、不成环；而测试在 `chat` 模块上猴补的第三方接缝（`build_from_environment`/
`ensure_skill_available`/`run_check`/`save_session`）则在运行期经 `chat.<name>` 取用，使既有
`monkeypatch.setattr(chat, …)` 照旧生效（`from . import chat` 置于文件**末尾**，避开循环导入：
两模块互引时各自所需的顶层名在对方的「末尾导入」触发前均已定义）。
"""

from __future__ import annotations

import asyncio
import contextlib
import queue
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import anyio
from agentao.agents import BackgroundTaskStore
from agentao.cancellation import AgentCancelledError
from agentao.host import CancellationToken

from .defaults import CONFIRM_MODES, DEFAULT_CONFIRM_TIMEOUT, WEB_MODES
from agentao.cli.goal_state import GoalState, GoalStatus, budget_summary
from agentao.transport import AgentEvent, EventType, SdkTransport, gate_note
from agentao.tools.goal import UpdateGoalTool

from ..gate import REPAIR_PROMPT, _render_violations
from ..kbtrust import kb_trust
from ..runtime import drop_poisoned_api_keys
from ..search import CorpusCache
from ..skill import SKILL_NAME
from .chat_support import (
    _UNSET,
    Emit,
    _blocked_in_mode,
    _context_stats,
    _lean_messages,
    _logger,
    _prune_old_snapshots,
    _violation_key,
    ModelSwitchError,
    configured_providers,
    current_provider,
    incomplete_message,
    make_guanlan_search_tool,
    parse_model_spec,
    read_turn_outcome,
    resolve_provider_llm,
)
from .goal_io import (
    clear_goal_sidecar,
    goal_sidecar_path,
    read_goal,
    write_goal_atomic,
)
from .jobs import WriteGate
from .profile import LoadedProfile, ProfileSource, load_for_session
from .policy_fs import (
    AgentaoSnapshot,
    make_policy_fs,
    restore_agentao,
    restore_path,
    snapshot_agentao,
)


# ── P4.16 长任务目标续跑（见 docs/P4.16-Web目标续跑.md）──────────────────────────
#
# 续跑/收尾 prompt **镜像** agentao `input_loop._continuation_prompt`/`_wrap_up_prompt`
# （私有不可 import）+ 加 wiki 语境。两者**只吃 objective 串**（=循环在 `_goal_lock` 内快照出
# 的那份，§4），不接 `g` 对象——杜绝在锁外读 GoalState（评审 Medium #1，§4.1）。


# ── goal 无进展护栏（P4.23 §3.1，镜像上游 `cli/input_loop.py`）────────────────────
#
# 「模型连着好几轮什么都没产出」必须让 goal 停下来，否则 provider 一挂，续跑会在一个死服务上
# 空转到预算耗尽。下面三个常量与上游**逐值对齐**（`_NO_PROGRESS_REASONS` / `_LLM_ERROR_REASON`
# / `_MAX_EMPTY_CONTINUATIONS`），改动前先看上游是否也改了。

#: 判为「本轮没有进展」的 `incomplete_reason`。**注意不是全部未完成原因**：`length_truncated`
#: / `max_iterations` 说明模型确实干了活、只是没干完，不该计入无进展。
_NO_PROGRESS_REASONS = frozenset({"no_output", "reasoning_only", "llm_error"})
_LLM_ERROR_REASON = "llm_error"
#: 连续多少轮无进展就把目标收为 blocked。
_MAX_EMPTY_CONTINUATIONS = 3


def _no_progress_reason(turn_meta: dict) -> str | None:
    """本轮「没有进展」的原因，有进展则 `None`（P4.23 §3.1）。

    输入取 `turn()` 写进 per-turn meta 的 `incomplete`（结构化返回，**不是**异常），故读到
    `None` 的正常情形有两种：真答出来了，或宿主拿不到可信读数（`read_turn_outcome` 降级）。
    两者都按「有进展」处理——降级必须偏向继续跑，而不是把目标误判成 blocked。

    **调过工具算有进展，但 `llm_error` 不吃这条豁免**（上游同款例外，原文在
    `cli/input_loop.py::_no_progress_reason`）：`tool_count` 是按**轮**累计的，只要本轮早先
    成功调过一次工具，后面每轮都会重置连击数——provider 挂掉后 goal 会永远空转下去，而那
    正是这条护栏存在的理由。删这条例外前请先想清楚这一点。
    """
    incomplete = turn_meta.get("incomplete")
    if not isinstance(incomplete, dict):
        return None
    reason = incomplete.get("reason")
    if not (isinstance(reason, str) and reason in _NO_PROGRESS_REASONS):
        return None
    if reason == _LLM_ERROR_REASON:
        return reason
    tool_count = incomplete.get("tool_count", 0)
    if isinstance(tool_count, int) and not isinstance(tool_count, bool) and tool_count > 0:
        return None
    return reason


class ProfileUnavailableError(RuntimeError):
    """`/profile on|off` 时本会话没有可开关的画像（无来源或构造时读取失败，P5.5.2 决策W6）→ 端点 409。"""


class WriteBlockedError(RuntimeError):
    """写入阻止期间（P4.33 §4.6：后台残留 Agent 进程未确认退出）的可写 turn：不进入写锁等待，端点转错误帧。"""


class GoalActiveError(RuntimeError):
    """活动期对 goal 做了须先 pause 的操作（设新 / clear / 替换）。端点转 409（决策P4.16-15/19）。"""


_WRITE_BLOCKED_TURN = "后台残留进程未退出，暂不能写入。请到任务中心确认这些进程已退出后再发送；只读问答不受影响。"


def _continuation_prompt(objective: str) -> str:
    return (
        "Continue working toward this goal:\n\n"
        f"<goal>\n{objective}\n</goal>\n\n"
        "Keep making concrete progress. When the objective is fully achieved, call "
        "the update_goal tool with status='complete'. If you are genuinely blocked "
        "and cannot proceed without the user (missing credentials, an ambiguous "
        "decision that is the user's to make), call update_goal with status='blocked' "
        "and explain what you need. Otherwise keep going — do not stop merely to ask "
        "whether to continue.\n\n"
        "观澜语境：优先用 guanlan_search 召回已有页面、维护 [[wikilink]] 交叉链接、"
        "遵 `## ⚠️ 资料冲突与待核` 约定标注冲突与待核；不要重复等价检索，证据足够即回答。"
    )


def _wrap_up_prompt(objective: str) -> str:
    return (
        "You have reached this goal's time/turn budget. Do not start new substantive "
        "work. Summarize the progress made toward this goal, list the remaining work "
        "or blockers, and give the user a clear next step.\n\n"
        f"<goal>\n{objective}\n</goal>"
    )


class _GoalProxy:
    """喂给 `UpdateGoalTool` 的 lock-aware 代理（§3.1，评审 Medium #4）。

    工具 duck-type 只调 `is_active`/`mark_complete`/`mark_blocked`/`status_label` 四个面——这里把
    每个面都裹进 `_goal_lock`，使 **agent**（executor 线程、arun 期）经工具改 GoalState 与
    **端点/循环**（loop 线程）对同一对象的读写**同锁串行**。否则把裸 `GoalState` 传给工具，
    `_goal_lock` 只串行了端点与循环、没串行 agent 的写，锁形同虚设。
    """

    def __init__(self, goal: GoalState, lock: threading.Lock) -> None:
        self._g = goal
        self._lock = lock

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._g.is_active

    def mark_complete(self) -> bool:
        with self._lock:
            return self._g.mark_complete()

    def mark_blocked(self) -> bool:
        with self._lock:
            return self._g.mark_blocked()

    def status_label(self) -> str:
        with self._lock:
            return self._g.status_label()


# ── P4.26 子 Agent 进展（docs/P4.26-Web子Agent进展跟踪.md §3.1）────────────────────
#
# 上游转发子工具时把名称写成 `[name n/max] tool`；正则与 agentao `cli/display.py::_SUBAGENT_LABEL_RE`
# 同形（上游测试钉住格式）。只用来取轮次与工具名——是否子 Agent 的事件看带不带 `child_task_id`
# （主 Agent 自己的事件从不带，agentao 0.5.17 起）。
_SUBAGENT_LABEL_RE = re.compile(r"^\[[^\[\]]+ (\d+)/(\d+)\] (\S+)$")
_SUBAGENT_TEXT_MAX = 120  # agent / tool 只作显示，截断
_SUBAGENT_ID_MAX = 64  # UUID4 为 36


def _int_or_none(v: object) -> int | None:
    # bool 是 int 的子类，排除——计数不会是 True/False。
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _subagent_frame(event: AgentEvent) -> dict | None:
    """把一个子 Agent transport 事件投影成 `subagent` 帧载荷；不相关或缺 ID → None（无状态，决策P4.26-2）。

    只转白名单字段（决策P4.26-4）：`task`（任务原文）、`args`、`tokens`、`error`（一字段两义：
    异常类名 / 未完成说明原文）一律不上线。计数缺失或非整数即省略，不补 0。
    """
    d = event.data
    if not isinstance(d, dict):
        return None
    cid = d.get("child_task_id")
    if not isinstance(cid, str) or not cid:
        return None
    frame: dict = {"id": cid[:_SUBAGENT_ID_MAX]}
    if event.type == EventType.AGENT_START:
        frame["phase"] = "start"
        frame["agent"] = str(d.get("agent") or "")[:_SUBAGENT_TEXT_MAX]
        max_turns = _int_or_none(d.get("max_turns"))
        if max_turns is not None:
            frame["max_turns"] = max_turns
    elif event.type == EventType.TOOL_START:
        tool = d.get("tool")
        m = _SUBAGENT_LABEL_RE.match(tool) if isinstance(tool, str) else None
        if m is None:
            return None
        frame.update(phase="tool", turn=int(m.group(1)), max_turns=int(m.group(2)),
                     tool=m.group(3)[:_SUBAGENT_TEXT_MAX])
    elif event.type == EventType.AGENT_END:
        frame["phase"] = "end"
        frame["state"] = str(d.get("state") or "")[:_SUBAGENT_TEXT_MAX]
        for key in ("turns", "tool_calls", "duration_ms"):
            v = _int_or_none(d.get(key))
            if v is not None:
                frame[key] = v
    else:
        return None
    return frame


# P4.37 §3.1（A 方案）：任务原文不上线，只认任务首行行首的 `【…】` 标签（由派发方写，如「【第 2 组：A.2】」）。
_BG_LABEL_RE = re.compile(r"^\s*【([^】\n]{1,80})】")
_BG_LABEL_MAX = 40


def _bg_label(task: object) -> str | None:
    """任务摘要（agentao 任务表存前 80 字）行首的 `【…】` 标签，截到 40 字；没有 → None。"""
    if not isinstance(task, str):
        return None
    m = _BG_LABEL_RE.match(task)
    if m is None:
        return None
    label = m.group(1).strip()
    return label[:_BG_LABEL_MAX] or None


def _bg_task_view(rec: dict, prog: dict) -> dict:
    """一条后台任务记录 + 进展 → `bg_agents.tasks[]` 的一项（白名单字段）。"""
    view: dict = {"id": str(rec["id"]), "status": str(rec.get("status") or "")}
    label = _bg_label(rec.get("task"))
    if label is not None:
        view["label"] = label
    tools = _int_or_none(prog.get("tools"))
    if tools is not None:
        view["tools"] = tools
    if prog.get("tool") and view["status"] in ("pending", "running"):  # 结束了就没有「当前工具」
        view["tool"] = str(prog["tool"])
    for key in ("started_at", "finished_at"):
        v = rec.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            view[key] = round(float(v), 3)
    return view


def _check_web_mode(mode: str) -> None:
    """Web 只收 read-only / workspace-write（决策P4.5-1）；agentao 收得下 full-access/plan，
    故必须拦在本层、先于任何 agentao 调用。非法 → ValueError（端点转 422）。"""
    if mode not in WEB_MODES:
        raise ValueError(f"未知姿态：{mode}")


class Conversation:
    """一会话一 `Agentao` 对象 + 一把 `asyncio.Lock`，按需把只读会话落 `.agentao/sessions/`。

    P4.2：`id` 改用 agentao 的稳定 UUID（=每份快照里的 `session_id`），跨重启稳定、可懒恢复；
    `persist` 开时每轮成功后 off-loop 落盘（决策P4.2-2/5）。新建与恢复**共用本 `__init__`** 的
    姿态两点置位 + 激活 `SKILL_NAME`——恢复零漂移；恢复用进程默认姿态（决策P4.5-8 修订了 P4.2-4 的「绝不恢复出可写会话」）。
    """

    def __init__(
        self,
        cid: str,
        kb: Path,
        model: str | None,
        *,
        persist: bool,
        mode: str = "read-only",
        write_gate: WriteGate | None = None,
        search_cache: CorpusCache | None = None,
        confirm_mode: str = "ask",
        confirm_timeout: float = DEFAULT_CONFIRM_TIMEOUT,
        confirm_ui: bool = True,
        clock: Callable[[], float] = time.monotonic,
        mcp_registry: object = _UNSET,
        profile: ProfileSource | None = None,
        background_agents: int | None = None,
        read_uploads: bool = False,
    ) -> None:
        # 先于一切副作用（skill 安装 / transport / policy_fs）拦非法姿态（决策P4.5-1）。
        _check_web_mode(mode)
        self.id = cid
        self._kb = kb
        # P4.21（决策P4.21-60）：外部 MCP registry 的**可选**透传口。默认哨兵 `_UNSET` = 不进
        # `opts`，`build_from_environment` 照旧自己装 `FileBackedMCPRegistry`（Web/reader 两路
        # 与今天逐字节相同）。IM 宿主显式传一个给每个 server 落有限 `timeout.request` 的包装
        # （§4.7），或传 `None` 彻底关掉文件发现——**`None` 是有意义的取值**，故不能拿它当"未给"。
        self._mcp_registry = mcp_registry
        self._search_cache = search_cache  # P5.1：共享的 CorpusCache（None=不注册召回工具，纯读测试）
        # idle 回收用时间戳（决策P4.9-6）：time.monotonic（免墙钟跳变）、可注入（测试决定性）。
        # 每轮起跑 / 控制操作刷新（见 begin_turn / request_stop）；store 在「新建/恢复」锁内据
        # `is_idle` 淘汰久无活动者。
        self._clock = clock
        self.last_active = clock()
        # 撤销/写日志的路径都来自 policy_fs 的 `resolve(strict=False)`（同 kb.resolve() 坐标系）；
        # 对外算相对路径须用**同一 resolved kb**，否则 macOS `/var`→`/private/var` 等 symlink 下
        # `relative_to(未 resolve 的 kb)` 抛 ValueError（写日志键是 resolved、kb 不是）。
        self._kb_resolved = kb.resolve()
        self._model = model  # _save 用（save_session 的 model 参数）；恢复时 = load 出的 model
        self._persist = persist
        self._mode = mode  # 当前会话姿态（P4.5：read-only / workspace-write），/mode 翻转
        # P4.37：后台子 Agent。None = 关（构造期传 `bg_store=None`，与之前逐字相同）；整数 = 同时运行
        # 上限，每会话一个**纯内存** store（`persistence_dir=None`：不写 `.agentao/background_tasks.json`、
        # 无跨会话 recover），`count_in_flight()` 天然只算本会话。收尾屏障见 `_drain_background`。
        self._bg_store: BackgroundTaskStore | None = (
            None
            if background_agents is None
            else BackgroundTaskStore(persistence_dir=None, max_concurrent=background_agents)
        )
        # `bg_agents` 帧（P4.37 §3）：本轮起跑时已有的任务 ID（之前各轮的，已全部结束）不计入本轮显示；
        # 上一帧用于去重，只在内容变化时推。
        self._bg_baseline: set[str] | None = set()  # None = 本轮基线没读到，不推显示帧
        self._bg_last_frame: dict | None = None
        # 后台子 Agent 进展（P4.37 §3.1）：agentao `relay_subagent_events` 把子 Agent 的工具事件转到父
        # host 事件流（带子会话 ID），`spawned` 事件给出「子会话 → 后台任务 ID」。观察者在子 Agent 线程
        # 里跑，只更新下面两张表（锁内、O(1)），显示由轮询读取。
        self._bg_progress_lock = threading.Lock()
        self._bg_child_sessions: dict[str, str] = {}
        self._bg_progress: dict[str, dict] = {}
        self._write_gate = write_gate  # 进程级单写者协调（write_lock + 层③ 计数）；None=纯读测试
        self.lock = asyncio.Lock()  # 同一会话两轮不并发跑同一 agent 对象
        self.title: str | None = None
        self.turns = 0
        self.closed = False  # 删除后置位（锁内读写）；拦下"已接受但尚未起跑"的排队 turn
        self._emit: Emit | None = None  # 当前 turn 的线程安全 emit；transport 固定回调转发到它
        self._cancel_token: CancellationToken | None = None  # 当前在飞 turn 的取消令牌；停止按钮经它打断
        self._inflight = 0  # 在飞轮计数（端点 begin_turn/end_turn 维护）：>0 时 start→装令牌窗口内
        # 到达的停止记为待停、而非当 idle 丢弃（codex 竞态修复）。
        self._stop_requested = False  # 待停标志：有轮起跑但令牌尚未装上时由 request_stop 置位，
        # turn 进锁装令牌后立即兑现。
        # 撤销本轮写（决策P4.5-4/13）：最近一个可写 turn 的写日志 + 一次性 token。
        self._undo_token: str | None = None
        self._undo_journal: dict[Path, tuple[bytes | None, str]] = {}
        # 写后 check 基线缓存（决策P4.5-4 修订，性能）：上次见到的 wiki/ violation 键集 + 拍它时的
        # 写代际。可写 turn 起跑时若代际未变即复用、跳过重拍基线（同会话连续对话省每轮 ~0.36s）；
        # 代际变了（别处 ingest/heal、或本会话上轮改了 violation 集）或首轮 → 重新拍。None = 未拍。
        self._check_baseline: set[tuple] | None = None
        self._check_baseline_gen = -1

        # P4.15（见 docs/P4.15-Web工具确认.md）：Web 工具确认 / ask_user 人在环。`_confirm_mode`
        # 是每会话状态（ask=ASK 逐次弹给人 / auto=静默放行，开局继承进程 --confirm 默认；气泡②或
        # /confirm-mode 翻）。`_pending` 按 interaction_id 键控待应答槽（每项 {kind,queue,envelope}），
        # 由独立 `_pending_lock` 护——**绝不**与 conv.lock/write_lock 混用（否则端点与阻塞在应答上的
        # turn 死锁，§5.2）。这些须在构造 transport（下方）**之前**置位：确认回调被冻进 transport。
        self._confirm_mode = confirm_mode
        self._confirm_timeout = confirm_timeout
        # P4.24 附录 B：宿主有没有人能回答确认。IM 没有确认 UI（`confirm_ui=False`）——受闸确认在那里
        # 无人可问，只能立即拒绝，而不是白等 `confirm_timeout` 再拒（见 `_confirm_tool_cb`）。
        self._confirm_ui = confirm_ui
        self._pending: dict[str, dict] = {}
        self._pending_lock = threading.Lock()

        # P4.16（见 docs/P4.16-Web目标续跑.md）：长任务目标与自动续跑。`_goal` 挂当前会话的
        # GoalState（复用 agentao 状态机，None=无目标）。**两把锁分工**——`_goal_lock` 串行 GoalState
        # 的一切内存读写（run_goal 循环 / `/goal*` 端点 / UpdateGoalTool 代理回调，§3 并发模型），
        # `_goal_io_lock` 串行 sidecar 文件写盘（§10 不变量⑩，杜绝两线程并发写同一文件 + 陈旧覆盖）。
        # executor 线程（工具）与 loop 线程（端点/循环）真并发，故二锁皆正确性所必需。锁序固定
        # `_goal_io_lock → _goal_lock`（仅 `_persist_goal` 碰 IO 锁，其余只碰 `_goal_lock`，无反序→无死锁）。
        # `_in_goal` 标记 run_goal 是否正在驱动本会话（含 wrap-up 轮）——纯 loop-thread 读写、无锁
        # （单事件循环），供断线处理 + 进程级可写 goal 互斥（§5.3/§6）。sidecar **per-conversation**
        # （不用 agentao 单文件），构造期 reload：新建无文件得 None、懒恢复则捡回盘上目标（§10）。
        self._goal_lock = threading.Lock()
        self._goal_io_lock = threading.Lock()
        self._goal_sidecar = goal_sidecar_path(kb, cid)
        self._goal: GoalState | None = read_goal(self._goal_sidecar)
        self._in_goal = False
        # 会话被删后钉死，防 goal 循环轮间迟到的 _persist_goal resurrect 已删 sidecar（评审 pass7）。
        self._goal_deleted = False

        chat.ensure_skill_available(kb)  # 嵌入式同样需保证 skill 可发现（坑②前置）

        # 层①（决策P4.5-2）：构造期注入 PolicyFileSystem wrapper（姿态无关、装一次），包住
        # agent.filesystem，对经该 capability 的结构化写守 immutable 集（raw/ + AGENTAO.md）。
        # 它还在可写 turn 内记 per-turn 写日志（wiki/ + SCHEMA.md），供撤销本轮写（§3）。
        # 只读姿态下它另限制读取范围：Agent 只能读到 wiki/、raw/ 等，读不到 .env、日志和库外文件。
        self._policy_fs = make_policy_fs(kb, read_uploads=read_uploads)
        self._policy_fs.limit_reads(mode == "read-only")

        # transport 在构造期冻结三类回调：token 流式（LLM_TEXT→chunk，事后改属性是死代码）、
        # P4.15a confirm（ASK → 经 SSE 弹给人、阻塞回传布尔）、P4.15b ask_user（模型提问）。
        # ask_user 会按回调签名转发结构化提示（header/options/multiple/allow_custom，§9）。
        transport = SdkTransport(
            on_event=self._on_llm_text,
            confirm_tool=self._confirm_tool_cb,  # P4.15a：ASK → confirm_tool
            ask_user=self._ask_user_cb,  # P4.15b
        )
        # 上下文压缩进度（agentao 0.5.12 起）：`subscribe` 是 SdkTransport 的公开旁听口，与上面
        # 冻进去的 on_event（token 流）并行、互不替换。transport 与 agent 同寿，不必退订。
        transport.subscribe(self._on_agent_event)
        opts: dict = dict(
            working_directory=kb,
            logger=_logger,
            filesystem=self._policy_fs,  # 层①：透传到 agent.filesystem → 绑定每个写工具（C0 已验）
            transport=transport,
            # P4.23 §3.4：关掉**后台**子 Agent 执行面。factory 默认塞一个
            # `BackgroundTaskStore(persistence_dir=wd)`（0.4.17 与 0.5.3 逐字相同、非新增），
            # 而后台子任务能**活过父轮收尾**——那时本轮写日志已 `end_journal()`、写锁已释放，
            # 于是它的写①拿不到撤销 token、②混进下一轮的 per-turn 写日志、③脱离本轮 check
            # 范围（可能压根没有下一轮、下一轮可能只读、或被收进 `before_check` 基线从此静默）。
            # 这三条正面违背「确定性写门禁」这条不变量，故关死，而不是赌"当前没人配 agent 定义"。
            #
            # **只关后台、关不掉子 Agent 本身**：`agents/manager.py::create_agent_tools` 的
            # docstring 写明，传 None 只是让每个 wrapper 去掉 `run_in_background` 参数、不再
            # 追加 `CheckBackgroundAgentTool`——`agent_<name>` 工具照常注册、前台可用。前台子
            # Agent 在父轮内跑完，不越界，故不在本条射程内；它带来的**工具继承**问题另行解决
            # （`guanlan_search` 声明 `copies_to_subagents`，见 chat_support.py）。
            #
            # 显式 `None` 是文档化的关闭姿态：factory 的 `if "bg_store" not in overrides` 只看
            # 键在不在，键在就跳过默认、原样转发 None（与 `mcp_registry=None` 同形）。
            #
            # P4.37（`--background-agents`）改写上面的结论：后台子 Agent 可开，但不许活过本轮——
            # `turn()` 收尾段的屏障在关写日志、释写锁之前等它们全部结束。开时传宿主自建的内存 store。
            bg_store=self._bg_store,
            # 长期记忆一律关闭，与 CLI 子进程的 `--no-memory` 同口径（见 runtime）。agentao 0.6 见到自定义
            # filesystem 本就默认关，这里显式写明，不靠上游的隐式判断。
            memory_dir=None,
        )
        if model is not None:
            # --model 仅在给定时入 overrides：显式 model=None 会盖掉 .env 发现的模型、
            # 触发 agent.py 的 "model required" ValueError（默认不带 --model 的常路就崩）。
            opts["model"] = model
        if self._mcp_registry is not _UNSET:
            # 仅在**显式给出**时入 opts（含显式 `None`）：`build_from_environment` 只在
            # `mcp_registry`/`mcp_manager` 都不在 overrides 里时才自装 FileBacked 发现，
            # 故 `None` 恰是"关掉文件发现"的文档化写法（`embedding/factory.py`）。
            opts["mcp_registry"] = self._mcp_registry

        # P5.1（§3.1/§5）：构造期注入 `guanlan_search` 召回工具——与 transport/filesystem 同在构造期
        # 一处装齐、无「构造后再补挂」时序窗口（决策P5.1-6）。**每会话新建一个实例**（工厂闭包捕获
        # 共享 cache 与固定 `wiki/`），只共享 cache、不共享实例（避免 agentao per-agent 绑定互相覆盖）。
        # 新建与懒恢复**共用本 __init__**，故恢复出的会话也带召回工具，两路零漂移。is_read_only=True
        # 使只读姿态下也不被 DENY——这正是只读 Web 会话首次拥有确定性召回入口（§1.2 死指令的解药）。
        if search_cache is not None:
            opts["extra_tools"] = [
                make_guanlan_search_tool(search_cache, wiki=kb / "wiki")
            ]

        # 进程内嵌入路径没有子进程边界可换 env，故就地摘掉毒空 `*_API_KEY`（gbrain 反向评审 §2）：
        # `build_from_environment` 在**调用期**才 `safe_load_dotenv()`，先摘空串，`.env` 里的真 key
        # 才 setdefault 得进来。只删空值、绝不读写真 key（守「wrapper 不持 API key」）。
        drop_poisoned_api_keys()
        # 开局姿态在构造期交给 factory（agentao 0.5.12 起）：它把姿态落到**从权限文件加载的**
        # engine 上（用户规则保留），两点置位一次做齐、且不发 PERMISSION_MODE_CHANGED——开局是状态、
        # 不是切换。非法姿态已在 __init__ 开头拦下（factory 收得下 full-access，Web 不收，决策P4.5-1）。
        opts["permission_mode"] = mode
        # agentao ≥0.5.27 项目信任门：知识库即本会话信任的项目，项目根就是库目录（见 kbtrust）。
        # 不传则按信任记录办，未信任时库的 skills/、.agentao/mcp.json、.env 都被扣下。
        opts["project_trust"] = kb_trust(kb)
        if self._bg_store is not None:
            # P4.37 §3.1：后台子 Agent 不向父 transport 发事件；开 relay 才拿得到它的工具进展。
            opts["relay_subagent_events"] = True
        # P5.5.2 问答画像（决策W3）：会话构造时按进程定下的来源读一次，作为本会话快照；新建与懒恢复共用
        # 本 __init__，恢复读的是当前文件。读取失败不拒建会话，只记原因供 `/profile` 显示。与姿态无关（W4）。
        # 带画像时传 `project_instructions` 会顶替 agentao 读 AGENTAO.md，故 `with_profile` 里已含项目指令；
        # `base` 留给 `/profile off`（W6），用 agentao 自己的读法，与不带画像时逐字一致。
        self._profile: LoadedProfile = load_for_session(profile, kb)
        self._profile_enabled = True
        self._profile_base: str = ""
        self._profile_with: str | None = None
        if self._profile.text is not None:
            from agentao.prompts import load_project_instructions

            from ..query import build_profile_instructions

            self._profile_base = load_project_instructions(kb) or ""
            self._profile_with = build_profile_instructions(kb, self._profile.text)
            opts["project_instructions"] = self._profile_with
        self.agent = chat.build_from_environment(**opts)
        if self._bg_store is not None:
            self.agent.add_host_event_observer(self._on_host_event)
        # 当前 provider（P4.29 `/model`）：构造期 `.env` 已载入进程环境，此刻读到的就是本会话所用的那个。
        self._provider = current_provider()
        self.agent.skill_manager.activate_skill(
            SKILL_NAME, task_description="观澜 Web 工作会话"
        )

    def _apply_mode(self, mode: str) -> None:
        """运行期切姿态：经 `agent.set_permission_mode` 一次翻齐两点（engine 预设 +
        tool_runner.readonly），并发 PERMISSION_MODE_CHANGED（开了 replay 时有据可查）。

        翻「能不能写」；层① wrapper 的写规则与姿态无关、不动（守「写到哪」，决策P4.5-2/5），只随姿态开关它的
        读取限制：收紧先于切姿态、放开后于切姿态，切换失败时停在较严的一边。
        绝不接受 full-access/plan（决策P4.5-1）：非 WEB_MODES → ValueError，端点转 422——
        agentao 收得下它们，故必须拦在本层、先于调用。
        """
        _check_web_mode(mode)  # 端点转 422；绝不接受 full-access/plan
        read_only = mode == "read-only"
        if read_only:
            self._policy_fs.limit_reads(True)
        self.agent.set_permission_mode(mode)
        self._mode = mode
        self._policy_fs.limit_reads(read_only)

    @property
    def mode(self) -> str:
        """当前会话姿态（read-only / workspace-write）。供端点判「本 turn 是否会写」（评审 P2）。"""
        return self._mode

    def set_mode(self, mode: str) -> str:
        """`/mode` 运行时真切换（只翻两点置位、不重建 agent、不动 wrapper，决策P4.5-5）。

        调用方须持 `self.lock`（与在飞 turn 串行）。返回翻转后的姿态。
        """
        self._apply_mode(mode)
        return self._mode

    @property
    def profile_state(self) -> str:
        """画像状态（决策W5）：none / active / off / failed。"""
        if self._profile.warning is not None:
            return "failed"
        if self._profile_with is None:
            return "none"
        return "active" if self._profile_enabled else "off"

    def profile_info(self) -> dict:
        """`info()["profile"]` 与 `/profile` 端点的返回。**不含画像正文**（决策W5）。"""
        return {
            "state": self.profile_state,
            "path": self._profile.path,
            "warning": self._profile.warning,
        }

    def set_profile_enabled(self, enabled: bool) -> dict:
        """`/profile on|off`（决策W6）：只改 `agent.project_instructions`，不重建 agent、不丢历史。

        agentao 每轮开头按这个属性重建系统提示，下一轮即生效（契约见 test_agentao_contract）。
        调用方须持 `self.lock`（与在飞 turn 串行）。无画像或读取失败 → `ProfileUnavailableError`（端点 409）。
        开关状态只在内存，不落盘：懒恢复的会话回到带画像。
        """
        if self._profile_with is None:
            raise ProfileUnavailableError(
                "本会话没有可开关的画像"
                + (f"：{self._profile.warning}" if self._profile.warning else "。")
                + "修正画像文件后新开会话。"
            )
        self.agent.project_instructions = self._profile_with if enabled else self._profile_base
        self._profile_enabled = enabled
        return self.profile_info()

    def set_model(self, value: str) -> dict:
        """`/model <provider>[/<model>]` 运行时切换模型（P4.29）。**仅 workspace-write 会话**可切。
        只给 provider 时用该 provider 块的默认模型（`{P}_MODEL`，同会话构造期的环境发现口径）。

        调用方须持 `self.lock`（与在飞 turn 串行，切换不会落在一轮中间）。只读会话 → `PermissionError`
        （端点 409）；格式非法 / provider 未配置 → `ModelSwitchError`（端点 422），两者都在动 agent
        **之前**判完，失败时会话保持原 provider/model。切换走 agentao 文档化的 `set_provider`：同时换
        key / 端点 / wire 协议 / model，并由它清理随模型而变的状态（token 编码、观测上限、旧模型的推理
        产物）。只改本会话；恢复冷会话时仍按进程默认模型（`conversation_store` 不回绑盘上 model 的既有口径）。
        """
        if self._mode != "workspace-write":
            raise PermissionError("只有可写会话（workspace-write）可切换模型；先 /mode workspace-write。")
        provider, model = parse_model_spec(value)
        creds = resolve_provider_llm(provider)
        if model is None:  # 仅给 provider → 该 provider 块的默认模型 `{P}_MODEL`
            model = (creds["default_model"] or "").strip()
            if not model:
                raise ModelSwitchError(
                    f"provider {provider} 未设默认模型（环境中缺 {provider}_MODEL）；请写成 {provider.lower()}/<model-name>。"
                )
        self.agent.set_provider(
            api_key=creds["api_key"],
            base_url=creds["base_url"],
            model=model,
            api_format=creds["api_format"],
        )
        self._provider = provider
        # 不改 `self._model`（落盘的 model 元数据）：恢复冷会话一律回到进程默认模型（见上），若这里记成新模型，
        # 重启后冷会话的 /status 会显示一个恢复后并不会用的模型。
        return {"provider": provider.lower(), "model": self.agent.get_current_model()}

    def _on_token(self, chunk: str) -> None:
        """transport 固定回调，**在 arun 的 executor 线程里跑**；lock 串行化同会话各 turn，单槽无竞态。"""
        if self._emit is not None:
            self._emit("token", chunk)

    def _on_llm_text(self, event: AgentEvent) -> None:
        """transport 的 `on_event`：只取正文 token；其余事件由旁听口 `_on_agent_event` 处理。"""
        if event.type == EventType.LLM_TEXT:
            self._on_token(event.data.get("chunk", ""))

    def _on_agent_event(self, event: AgentEvent) -> None:
        """transport 旁听回调（executor 线程）：只转三类事件——上下文压缩起止 → `compaction` 帧，
        模型推理 → `thinking` 帧（P4.25），子 Agent 开始/工具/结束 → `subagent` 帧（P4.26）。

        压缩（一次 LLM 摘要）可长达一分钟，期间无 token，前端只能显示泛泛的「处理中」。
        `started` 只在要调摘要模型的 `full` 压缩时才发；`settled` 报结局（success / failed /
        cancelled；skipped 上游不发）。只转白名单字段：`detail` 可能是错误原文，不上线。

        推理一对一转发、只带 `text`（决策P4.25-1/2）。**不得假定它先于正文**：模型端不流式给推理时，
        上游在 `chat_stream()` 返回后才整段补发，此时本次调用的 token 可能已经发完（P4.25 §2.1）。

        子 Agent 帧按 `child_task_id` 配对、在前端做（`_subagent_frame`）；本处不留任何状态。
        """
        emit = self._emit
        if emit is None:
            return
        if event.type in (EventType.AGENT_START, EventType.TOOL_START, EventType.AGENT_END):
            frame = _subagent_frame(event)
            if frame is not None:
                emit("subagent", frame)
        elif event.type == EventType.THINKING:
            text = event.data.get("text") if isinstance(event.data, dict) else None
            if isinstance(text, str) and text:
                emit("thinking", {"text": text})
        elif event.type == EventType.COMPACTION_STARTED:
            emit("compaction", {"phase": "started"})
        elif event.type == EventType.COMPACTION_SETTLED:
            d = event.data
            # 只报 `full`（唯一会调摘要模型、也唯一先发 started 的一类）：microcompact /
            # minimal_history 毫秒级完成、可能逐轮触发，转成结果行只会刷屏「N → N 条消息」，
            # 还会顺手撤掉前端的「处理中」心跳（与 agentao CLI 只在有 started 时才报同一口径）。
            if not isinstance(d, dict) or d.get("kind") != "full":
                return
            emit(
                "compaction",
                {
                    "phase": "settled",
                    "status": d.get("status"),
                    "pre_msgs": d.get("pre_msgs"),
                    "post_msgs": d.get("post_msgs"),
                    "duration_ms": d.get("duration_ms"),
                },
            )

    # ── P4.15 工具确认 / ask_user 人在环（docs/P4.15-Web工具确认.md §3/§4/§9） ──
    #
    # 下面两个回调被冻进 transport，**在 arun 的 executor 线程里同步阻塞**（与 _on_token 同线程）：
    # 生成 interaction_id → 建 pending 槽 → 经 SSE（thread_safe_emit，call_soon_threadsafe 桥回
    # loop）推请求帧 → 阻塞短轮询等用户经 /confirm·/answer 应答（端点在 loop 线程 put_nowait 到
    # 同一 queue）→ 落定后推 interaction_resolved。超时/停止/断线一律默认拒绝（confirm→False、
    # ask→约定取消串，§4.2/§4.3），杜绝「人走开 → 写锁永占」。

    def _emit_interaction(self, kind: str, data: dict) -> None:
        """经当前 turn 的线程安全 emit 推一帧确认/提问相关 SSE（executor 线程安全）。"""
        emit = self._emit
        if emit is not None:
            emit(kind, data)

    def _wait_interaction(self, q: queue.Queue, deadline: float) -> tuple[str, object]:
        """轮询等应答，同时观测停止令牌与墙钟超时（§4.3）。返回 `(outcome, payload)`：
        `("answered", 应答)` / `("timeout", None)` / `("stopped", None)`。

        粒度 0.2s：对人类应答无感、对取消足够灵敏、CPU 可忽略（一会话至多一个等待线程在转）。
        读 `self._cancel_token`（turn 内安装的活跃轮令牌）——停止按钮/断线 trip 它即下一拍返回拒绝。
        """
        while True:
            token = self._cancel_token
            if token is not None and token.is_cancelled:
                return "stopped", None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None
            try:
                return "answered", q.get(timeout=min(0.2, remaining))
            except queue.Empty:
                continue

    def _run_interaction(
        self, kind: str, request_frame: str, envelope: dict
    ) -> tuple[str, object]:
        """confirm/ask 共用的人在环骨架（§3）：登记 pending → 经 SSE 推 request_frame → 阻塞短
        轮询等应答 → 摘除 pending。返回 `_wait_interaction` 的 `(outcome, payload)`。envelope 已含
        `interaction_id`（调用方据它建好），登记/摘除由 `_pending_lock` 护。"""
        interaction_id = envelope["interaction_id"]
        q: queue.Queue = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[interaction_id] = {"kind": kind, "queue": q, "envelope": envelope}
        self._emit_interaction(request_frame, envelope)
        outcome, payload = self._wait_interaction(
            q, time.monotonic() + self._confirm_timeout
        )
        with self._pending_lock:
            self._pending.pop(interaction_id, None)
        return outcome, payload

    def _confirm_tool_cb(self, tool_name: str, description: str, args: dict) -> bool:
        """transport confirmation_callback，**executor 线程同步阻塞**（§3）。ASK 决策的执行准入。

        `auto` 模式直接放行（不弹、不建 pending，§3 步0）——即气泡②/`--confirm auto`，仍
        workspace-write + 层①②③、`raw/` 仍硬只读（§6）。否则经 SSE 推 `confirm_request`、阻塞等
        用户经 `/confirm` 应答；超时/停止/断线默认拒绝（返回 False → 工具 CANCELLED，§4.2）。

        **受闸确认例外**（P4.24 附录 B，agentao 0.5.10）：远端 MCP 技能的激活、以及加载了远端技能后的
        shell 等，上游要求「现在就问人、不得由常设授权代答、答复也不授予本次之外的任何东西」。runner
        在调本回调期间把说明放进**线程局部**的 `gate_note()`——故必须在**本线程**读、读完记进 pending
        条目（`resolve_confirm` 在 loop 线程，读不到它）。受闸时：`auto` 捷径不生效、必弹；无确认 UI 的
        宿主（IM）立即拒绝；`allow_session` 应答只放行这一次、不翻 `confirm_mode`。
        """
        note = gate_note()  # 线程局部：只在 runner 调本回调的这个线程上有值
        with self._pending_lock:
            if self._confirm_mode == "auto" and note is None:
                return True  # 静默放行（粒度=问/不问，**非** full-access，§6）
        if note is not None and not self._confirm_ui:
            _logger.warning("受闸确认（%s）在无确认界面的宿主上无人可答，已拒绝：%s", tool_name, note)
            return False
        interaction_id = str(uuid.uuid4())
        envelope = {
            "interaction_id": interaction_id,
            "kind": "confirm",
            "tool": tool_name,
            "args": args,  # 原样带上（尤其 run_shell_command 的 command 全文）——人要看清将跑什么
            "description": description,
            "mode": self._mode,
            "deadline_epoch": time.time() + self._confirm_timeout,  # 墙钟，供前端倒计时
            # 受闸确认（P4.24 附录 B）：前端据它不出「本会话起自动放行」并展示说明；`resolve_confirm`
            # 据它不翻 confirm_mode——后端这一层才是闸，前端隐藏按钮只是展示。
            "gated": note is not None,
            "gate_note": note,
        }
        outcome, payload = self._run_interaction("confirm", "confirm_request", envelope)
        if outcome == "answered":
            # 端点已校验 decision ∈ {allow,allow_session,deny} 且翻好 confirm_mode（allow_session）。
            decision = payload if payload in ("allow", "allow_session", "deny") else "deny"
            result = decision in ("allow", "allow_session")
        elif outcome == "timeout":
            decision, result = "timeout", False
        else:  # stopped / 断线
            decision, result = "stopped", False
        self._emit_interaction(
            "interaction_resolved", {"interaction_id": interaction_id, "decision": decision}
        )
        return result

    def _ask_user_cb(
        self,
        question: str,
        *,
        header: str | None = None,
        options: list[str] | None = None,
        multiple: bool = False,
        allow_custom: bool = True,
    ) -> str:
        """transport ask_user 回调（P4.15b，§9）：模型主动提问 → SSE 弹一帧、收回答案串。

        与 confirm 同骨架（executor 阻塞 + 线程桥 + 超时/取消），但返回 **string**、**跨姿态触发**
        （read-only 也问、只占 conv.lock 不持写锁，§4.1 注）、**不受 confirm_mode 影响**（提问非
        工具准入，auto 模式同样弹）。超时/停止返回约定取消串，模型据此自决（未接也不崩）。
        """
        interaction_id = str(uuid.uuid4())
        envelope = {
            "interaction_id": interaction_id,
            "kind": "ask",
            "question": question,
            "header": header,
            "options": list(options) if options else None,  # 呈现提示（前端渲单/多选）
            "multiple": bool(multiple),
            "allow_custom": bool(allow_custom),
            "deadline_epoch": time.time() + self._confirm_timeout,
        }
        outcome, payload = self._run_interaction("ask", "ask_request", envelope)
        if outcome == "answered":
            answer, decision = str(payload), "answered"
        elif outcome == "timeout":
            answer, decision = "[ask_user: timed out, no answer]", "timeout"
        else:
            answer, decision = "[ask_user: cancelled]", "stopped"
        self._emit_interaction(
            "interaction_resolved", {"interaction_id": interaction_id, "decision": decision}
        )
        return answer

    def resolve_confirm(self, interaction_id: str, decision: str) -> bool:
        """端点 `/confirm` 用（**loop 线程、瞬返、绝不取 write_lock/conv.lock**，§5.2）。

        **kind 必须是 confirm**（跨类拒，决策P4.15-12）：否则把 `/answer` 的非空串当 truthy `True`
        放行 shell。`allow_session` 先把本会话 `_confirm_mode` 翻 `auto`（持 `_pending_lock`）**再**
        put 决策串——放行当前工具 + 本会话后续 ASK 静默放行（仍 workspace-write + 层①②③，§6）。
        命中并成功 put → True；id 对不上 / kind 不符 / 已有应答在途 → False（端点转 409）。
        """
        with self._pending_lock:
            entry = self._pending.get(interaction_id)
            if entry is None or entry["kind"] != "confirm":
                return False
            # 受闸确认的 allow_session 只放行当前这一次、不翻模式（P4.24 附录 B：答复不得授予本次之外的
            # 任何东西）。判据取 pending 里登记的 envelope，不信前端——前端隐藏按钮只是展示层。
            if decision == "allow_session" and not entry["envelope"].get("gated"):
                self._confirm_mode = "auto"  # 翻未来模式（§6：松的是「问不问」、非「写到哪」）
            q = entry["queue"]
        try:
            q.put_nowait(decision)
        except queue.Full:
            return False  # 已有应答在途（重复点击）：幂等忽略
        return True

    def resolve_answer(self, interaction_id: str, answer: str) -> bool:
        """端点 `/answer` 用（loop 线程、瞬返）。**kind 必须是 ask**（跨类拒，决策P4.15-12）。"""
        with self._pending_lock:
            entry = self._pending.get(interaction_id)
            if entry is None or entry["kind"] != "ask":
                return False
            q = entry["queue"]
        try:
            q.put_nowait(answer)
        except queue.Full:
            return False
        return True

    def set_confirm_mode(self, mode: str) -> str:
        """`/confirm-mode`：**仅切本会话未来模式**（ask/auto），不碰在飞 pending（§5.2 评审 Medium）。

        与气泡②（`/confirm {allow_session}`=放行当前+翻 auto）不同：本方法无 interaction_id、
        不 put 任何 pending 的 True；当前若正有 pending 仍悬着，须另点允许/拒绝/②才落定。
        """
        if mode not in CONFIRM_MODES:
            raise ValueError(f"未知 confirm_mode：{mode}")
        with self._pending_lock:
            self._confirm_mode = mode
        return mode

    def has_pending(self) -> bool:
        """是否有未决待应答（断线处理据此决定是否 trip 取消令牌，§4.3）。廉价纯读。"""
        with self._pending_lock:
            return bool(self._pending)

    def pending_snapshot(self) -> list[dict]:
        """当前 pending 的完整请求 envelope 列表（供 info() 回放、断线重连重渲染，§5.3）。"""
        with self._pending_lock:
            return [dict(e["envelope"]) for e in self._pending.values()]

    @property
    def confirm_mode(self) -> str:
        """本会话 confirm 姿态（ask/auto）。持 `_pending_lock` 读，与气泡②/`/confirm-mode` 的翻一致。"""
        with self._pending_lock:
            return self._confirm_mode

    def begin_turn(self) -> None:
        """端点在 emit('start') **之前**调：标记本会话有一轮正在起跑（codex 竞态修复）。

        关掉「start 帧已发、`turn` 还没进到装令牌的临界区」那段停止竞态：前端一收到 start 就可能
        POST /stop，那一刻 `_cancel_token` 仍是 None。有了在飞标记，`request_stop` 会把这次停止记为
        待停（而非当 idle 丢弃），待 `turn` 进锁装上令牌即兑现。令牌**仍在锁内**创建/安装，故并发同
        会话时 `_cancel_token` 始终指向持锁的活跃轮、stop 不会误打排队轮（不同于把令牌装在锁外）。"""
        self._inflight += 1
        self.last_active = self._clock()  # 刷新活跃时间戳：本会话有轮起跑，idle 回收顺延（决策P4.9-6）

    def is_idle(self, now: float, ttl: float) -> bool:
        """供 store 在「新建/恢复」锁内判本会话是否可被 idle 回收（决策P4.9-6）。

        **必须无在飞 turn**（`_inflight == 0`）——否则会淘汰正在流式回答的会话；再要久无活动
        （`now - last_active > ttl`）。`now`/`ttl` 由 store 用其注入时钟与 TTL 给出，判定纯读、无副作用。
        """
        return self._inflight == 0 and (now - self.last_active) > ttl

    def end_turn(self) -> None:
        """端点在该轮彻底收尾（含 stopped/error）后调，与 `begin_turn` 配对。"""
        self._inflight -= 1
        # 收尾也刷新活跃时间戳（评审 codex P2）：begin_turn 只在**起跑**打点，若一轮跑得比 IDLE_TTL
        # 还久（长 LLM/工具轮），收尾瞬间 _inflight→0 而 last_active 仍是 30min 前的起跑值，下一个
        # create/restore 会立刻把这个**刚用完**的会话逐掉。故按「最后一次完成活动」重新打点。
        self.last_active = self._clock()
        if self._inflight <= 0:
            self._inflight = 0
            self._stop_requested = False  # 无在飞轮了：清掉未兑现的待停，绝不泄漏到下一轮

    async def turn(
        self,
        msg: str,
        emit: Emit,
        meta_out: dict | None = None,
        images: list[dict[str, str]] | None = None,
    ) -> str:
        """跑一轮：把 token 经 emit 推前端，返回完整答案；`asyncio.Lock` 串行同会话各轮。

        `images`（可选）：图像附件载荷 `[{data, mimeType, _source}, …]`，原样透传 `arun(images=)`
        走视觉通道（agentao 文档化嵌入面）；模型不支持视觉时由 agentao 自动降级为
        `<attachment uri= mimetype=/>` 标签文本重试（宿主不做能力探测）。`_source` = 消息里
        既有标签的 uri，降级后 prompt 前后引用一致。

        可写姿态（workspace-write）下还在收尾把**层②还原 / 写后 check / 撤销可用性**写进 `meta_out`
        （由端点装进 done/error/stopped 帧的可选字段，§7）。`meta_out` 由端点持有 → 无论本轮返回
        还是抛错，端点都读到自己这只 dict，杜绝跨轮读串（决策P4.5-9）。read-only 姿态不写这三样；
        两种姿态都可能写入轮次结论 `incomplete` / `finish_reason_missing`（P4.23，见 `_record_outcome`）。

        **锁序（决策P4.5-6/13，评审 High）**：先持 `self.lock`（本方法 `async with`）、再异步取进程
        `write_lock`——所有会话态写操作（可写 turn 与撤销端点）同序，绝不反序。
        """
        async with self.lock:
            # StreamingResponse 在路由返回**后**才起跑 turn；其间并发 DELETE 可能已拿锁删本会话、
            # close 了 agent。锁内复检 closed，拒绝在已关闭 agent 上跑（端点据异常发 error 事件）。
            guarded = self._mode == "workspace-write" and not self.closed
            before_agentao: AgentaoSnapshot | None = None
            before_check: set[tuple] | None = None
            # 写锁持有标志用**可变容器**、且在 acquire 的线程函数内置位：`run_sync(acquire)` 默认
            # abandon_on_cancel=False——被取消时仍等 acquire 返回（锁已到手）、再在 await 处抛
            # CancelledError，使「await 之后」的赋值永不执行。把置位放进线程函数则不论 CancelledError
            # 落在哪、finally 读到的都是真实持有态，杜绝锁泄漏（评审 BUG 1；当前虽被 shield 兜住、仍兜底）。
            lock_held = [False]
            # P4.37：收尾屏障要用本轮令牌（看停止）与「本轮是否正常返回」（屏障期间被停 → 改抛停止）。
            token: CancellationToken | None = None
            returned = False
            watcher: asyncio.Future | None = None
            cancelled_on_entry = False
            try:
                if self.closed:
                    raise RuntimeError("会话已删除")
                loop = asyncio.get_running_loop()

                def thread_safe_emit(kind: str, data: object) -> None:
                    # _on_token 落在线程池线程，碰 asyncio.Queue 必须 call_soon_threadsafe 桥回 loop
                    # （直接跨线程 put_nowait 会丢 token / 卡流 / 偶发崩）。
                    loop.call_soon_threadsafe(emit, kind, data)

                self._emit = thread_safe_emit
                if guarded:
                    # 层③（决策P4.5-10）：进可写区，宿主写端点这段内一律 423（兜 shell curl 旁路）。
                    if self._write_gate is not None:
                        self._write_gate.enter_writable()
                        # P4.33 §4.6：后台残留进程未确认退出 → 不等写锁，直接以错误帧结束。放在 enter_writable 之后：
                        # finally 无条件 exit_writable，先抛会把别的活跃可写 turn 的计数减掉、让层③ 失效。
                        if self._write_gate.is_write_blocked():
                            raise WriteBlockedError(_WRITE_BLOCKED_TURN)
                        # 单写者写锁（决策P4.5-6）：**异步**取阻塞锁，绝不在事件循环线程直接 acquire
                        # 阻塞（否则 read-only turn / job 轮询 / UI 全卡死）。锁序：已持 self.lock。
                        # 持有标志经 acquire_thunk 在线程函数内置位（见 lock_held 注释），不依赖 await
                        # 之后的赋值——与 /graph、/undo 同一抗取消守法（评审 P1）。
                        # P4.33（决策 D6）：写锁被占（多半是后台任务）时先推一帧等待提示，取得锁后再推一帧
                        # 收起——否则后台 ingest 跑多久，这一轮就无声卡多久。只显示、不改锁序；停止请求仍要
                        # 等取得锁后才兑现（见下方 `_stop_requested`），文案在前端如实说明。
                        # 先非阻塞试一次：取不到才推等待提示再阻塞取（不用「先查 locked() 再取」，两步之间锁可能被抢）。
                        waiting = not await anyio.to_thread.run_sync(
                            self._write_gate.try_acquire_thunk(lock_held)
                        )
                        if waiting:
                            brief = None
                            describe = self._write_gate.describe_writer
                            if describe is not None:
                                # 卸到线程池：running_brief 取 TaskStore 的锁，而 worker 的 on_output 持同一把锁
                                # 写盘 + flush——在事件循环线程上等它会把整个 UI 卡在磁盘 I/O 上。
                                with contextlib.suppress(Exception):
                                    brief = await anyio.to_thread.run_sync(describe)
                            thread_safe_emit("waiting_for_task", {"waiting": True, "task": brief})
                            await anyio.to_thread.run_sync(
                                self._write_gate.acquire_thunk(lock_held)
                            )
                            thread_safe_emit("waiting_for_task", {"waiting": False})
                        # 等写锁期间可能出现了写入阻止（前一个后台任务留下残留进程）：拿到锁也不写。
                        # 本轮什么都还没做：先还锁、清持有标志，收尾段因此跳过可写收尾（同没拿到锁）。
                        if self._write_gate.is_write_blocked():
                            if lock_held[0]:
                                lock_held[0] = False
                                self._write_gate.write_lock.release()
                            raise WriteBlockedError(_WRITE_BLOCKED_TURN)
                    # 层②（决策P4.5-3/c）：只拍 AGENTAO.md 一个文件（近免费）；raw/ 树不扫。
                    before_agentao = snapshot_agentao(self._kb)
                    # check 基线（决策P4.5-4 修订）：收尾只 surface 本轮**新增**的 violations——否则
                    # 库存量问题（数百条断链很常见）每个可写轮整批刷屏、把「本轮搞坏了什么」淹没。
                    # 基线即起跑时的 wiki/ violation 键集；**缓存复用**（性能）：写代际未变即复用上次
                    # 见到的集、跳过重拍（同会话连续对话省每轮 ~0.36s）；代际变了或首轮才真拍。
                    # 拍取失败 → before_check 留 None，收尾退化为全量呈现（绝不让基线毁本轮）。
                    gen = self._write_gate.wiki_generation if self._write_gate else 0
                    if self._check_baseline is not None and self._check_baseline_gen == gen:
                        before_check = self._check_baseline  # 复用：零 check 成本
                    else:
                        try:
                            r = await anyio.to_thread.run_sync(chat.run_check, self._kb / "wiki")
                            before_check = {_violation_key(v) for v in r.violations}
                            self._check_baseline = before_check
                            self._check_baseline_gen = gen
                        except Exception:  # noqa: BLE001 — 基线失败只降级呈现口径，不毁本轮
                            _logger.warning("会话 %s check 基线拍取失败", self.id, exc_info=True)
                    self._policy_fs.begin_journal()  # 开本轮写日志（wiki/ + SCHEMA.md）

                # 每轮一枚取消令牌，**锁内**创建/安装：故 _cancel_token 恒指向持锁的活跃轮，并发同会话
                # 时 stop 只打活跃轮、不误伤排队轮（codex 评审）。停止按钮经 request_stop() 置位它，arun
                # 的 executor 线程读到后自然收尾、把 AgentCancelledError 经 future 抛回——await arun 直到
                # 线程真正结束才返回，故 lock 全程持有、绝无"残线程并发改 agent.messages"的竞态（不同于
                # asyncio 取消）。
                token = CancellationToken()
                self._cancel_token = token
                # 兑现 start→装令牌窗口内到达的待停（begin_turn 已标记在飞、request_stop 记了待停）：
                # 装好令牌后立即 cancel，arun 起步即收到 → 首轮停止不再被静默吞掉（codex 竞态修复）。
                if self._stop_requested:
                    self._stop_requested = False
                    token.cancel("user-stop")
                self.turns += 1
                if self.title is None:
                    self.title = msg.strip()[:50] or "（空）"
                # P4.37 §3：从起跑起每秒看一次本会话的后台任务表，有变化就推 `bg_agents`——后台子 Agent
                # 不向父会话发事件（agentao `suppress_output`），不轮询界面上就看不到派发与进度。
                if self._bg_store is not None:
                    try:
                        self._bg_baseline = {r["id"] for r in self._bg_store.list_current()}
                    except Exception:  # noqa: BLE001 — 只供显示去重，读失败不毁本轮
                        # 沿用旧基线会把上一轮的任务算成本轮「已结束」：宁可本轮不显示，也不显示错数。
                        _logger.debug("会话 %s 读后台任务表失败", self.id, exc_info=True)
                        self._bg_baseline = None
                    self._bg_last_frame = None
                    watcher = asyncio.ensure_future(self._watch_background())
                # arun = chat 的 async 包装（内部 run_in_executor）；传入令牌让停止可控。
                # images 仅本轮有图时传（None 走纯文本路径，与 agentao chat() 契约一致）。
                answer = await self.agent.arun(
                    msg, cancellation_token=token, images=images or None
                )
                # ── 轮次结论（P4.23 §3.1）：`arun` 没抛 ≠ 模型答出来了 ──────────────
                # 未完成一律走**结构化返回**、绝不改成抛异常：一抛就落进 run_goal 的通用
                # except，`empty_streak` 永远攒不到阈值，§3.1"连续无进展才 blocked"直接失效
                # （上游能计数正是因为这些结果正常返回、返回后才读 last_turn）。
                # 读不到可信读数时 `read_turn_outcome` 返回 None → 本段整体跳过 = 旧行为。
                outcome = self._record_outcome(meta_out)
                if self._persist:
                    # **失败轮同样落盘**（P4.23 §3.1 显式取舍，改了旧注释"仅成功轮落盘"——那句
                    # 与实际不符：API 错误文本走的也是这条路）。取"存"而非"不存"，因为占位/错误
                    # 文本**已经在 `agent.messages` 里**：不存会丢掉用户刚发的那条消息，恢复出的
                    # 历史缺一个 user 轮，与内存态漂移；存则历史里留一句 `[LLM API error…]`，这是
                    # live 会话本来就看得见的东西，诚实且无漂移。
                    #
                    # off-loop 不堵事件循环；**落盘自身失败只记日志**（prune / save_session 的任何
                    # 异常）：绝不让它冒泡把已成功的 arun 答案翻成 error（失败不毁答案，同 §4.4
                    # 降级精神）。注意与上面一段区分——那是"这一轮没答出来"，这是"答出来了只是
                    # 没存住"：磁盘满/只读目录绝不该中断一次本来成功的问答，更不该打断 goal 续跑。
                    try:
                        await anyio.to_thread.run_sync(self._save)
                    except Exception:  # noqa: BLE001 — 落盘失败仅记日志，本轮答案照常返回
                        _logger.warning("会话 %s 落盘失败，本轮未持久化", self.id, exc_info=True)
                # ── 停止 ≠ 没答出来：还原成 AgentCancelledError ──────────────────────
                # agentao 的 `runtime/turn.py::run_turn` 把 `AgentCancelledError` **吞成返回值**
                # `[Cancelled: <reason>]` + `last_turn.status == "cancelled"`，`arun` 并不抛。而宿主
                # 各处都按「停止 = AgentCancelledError」写成：Web 的 stopped 帧、IM 停机"一个字也不发"
                # （决策P4.21-54）、goal 的暂停并收尾。不在此还原，停止就会被当成一次普通答完的轮
                # （goal 还会 turns_used+1、吃掉首轮附件）。**落盘之后才抛**：该轮已进 `agent.messages`，
                # 与"失败轮同样落盘"同一取舍，免内存/盘上漂移。读不到可信读数（替身）→ None → 旧行为。
                if outcome is not None and outcome["status"] == "cancelled":
                    raise AgentCancelledError(outcome["error"] or "cancelled")
                returned = True
                return answer
            except asyncio.CancelledError:
                cancelled_on_entry = True  # 收尾屏障据此按停止处理（见下）
                raise
            finally:
                # ── P4.37 收尾屏障：后台子 Agent 不许活过本轮 ─────────────────────────────
                # 放在所有退出路径共用的收尾段（正常返回 / arun 抛错 / 停止），且早于关写日志、释写锁：
                # 子 Agent 的写因此全部落在本轮写日志与库写锁之内，撤销、check、日志归属与前台写一致。
                # 只读轮同样等（一轮的边界在两种姿态下一致）。关开关时 store 为 None，立即返回。
                if watcher is not None:
                    # 只 cancel 不 await：轮询协程只在 sleep 处让出，取消落在那里，不会再推帧。
                    watcher.cancel()
                # asyncio 取消若在 `await arun` 处就已落下（停服 / 断开时取消 pending 轮），屏障看不到
                # 那次 CancelledError：须按停止处理（逐个取消子 Agent），否则只能干等它们自然跑完。
                try:
                    stopped_in_barrier, interrupted = await self._drain_background(
                        token, interrupted=cancelled_on_entry
                    )
                except Exception:  # noqa: BLE001 — 屏障自身出错绝不能跳过下方收尾与释写锁
                    # 两害取轻：不收尾 = 写锁永不释放、整库卡死；收尾 = 仍在跑的子 Agent 可能在锁外写。
                    # 先尽力逐个取消（`_cancel_background` 自身不抛），再照常收尾，并记 error 便于排查。
                    _logger.error("会话 %s 后台子 Agent 收尾屏障失败，已请求取消后照常收尾", self.id, exc_info=True)
                    self._cancel_background()
                    stopped_in_barrier, interrupted = False, cancelled_on_entry
                # ── 可写 turn 收尾（决策P4.5-3/4，评审 High：还原须早于 error SSE / 计数-- / 释锁）──
                if guarded:
                    try:
                        # 没拿到写锁（P4.30：库正被 CLI 写，acquire 抛 KBLockBusy）→ 本轮没跑，不做收尾
                        # （收尾须在写锁内）；计数照常归还。
                        if lock_held[0] or self._write_gate is None:
                            await self._finalize_writable(before_agentao, before_check, meta_out)
                    finally:
                        # 计数-- 与释锁须发生在 finally 内、且在 meta 落定之后（评审 High）。
                        if lock_held[0] and self._write_gate is not None:
                            self._write_gate.write_lock.release()
                        if self._write_gate is not None:
                            self._write_gate.exit_writable()
                # 任何退出路径（closed 早退 / arun 抛 / 正常返回）都清掉 emit 与令牌（一处归口）。
                self._emit = None
                self._cancel_token = None
                # P4.37 §2.4 第 6 步：arun 已正常返回、停止是在屏障期间才到的——收尾（排空、关日志、
                # check、释锁）都做完了，再改走现有停止路径：Web 发 stopped（照带 meta 里的撤销/检查），
                # goal 按暂停处理，不把这一轮当正常完成。arun 本身已 cancelled / 抛错时沿用原异常。
                if interrupted and not cancelled_on_entry:  # 进屏障前已在传播的取消会照常抛出
                    raise asyncio.CancelledError()
                if stopped_in_barrier and returned:
                    raise AgentCancelledError("user-stop")

    # P4.37：屏障与显示参数（类属性，测试可缩短）。屏障复查间隔；停止后多久仍未停完就改提示「正在停止」；
    # 本轮运行期间刷新 `bg_agents` 帧的间隔。
    _BG_POLL_INTERVAL = 0.5
    _BG_STOP_HINT_SECONDS = 30.0
    _BG_WATCH_INTERVAL = 1.0

    def _on_host_event(self, event: object) -> None:
        """host 事件观察者（子 Agent 线程内联调用，须便宜、不抛）：只记后台子 Agent 的工具进展。

        - `subagent_lifecycle` / `spawned` 且带 `parent_task_id`（后台启动才有，= 任务表 ID）：登记
          子会话 → 任务 ID。前台子 Agent 不带它，不登记（它的进展走 P4.26 的 transport 帧）。
        - `tool_lifecycle` 且会话已登记：`started` 计数 +1 并记当前工具名，结束清空当前工具。
        只存工具名与计数，不存参数、摘要、错误原文（同 P4.26 决策4）。
        """
        try:
            kind = getattr(event, "event_type", None)
            if kind == "subagent_lifecycle":
                if getattr(event, "phase", None) != "spawned":
                    return
                tid = getattr(event, "parent_task_id", None)
                sid = getattr(event, "child_session_id", None)
                if isinstance(tid, str) and tid and isinstance(sid, str) and sid:
                    with self._bg_progress_lock:
                        self._bg_child_sessions[sid] = tid
                        self._bg_progress.setdefault(tid, {"tools": 0, "tool": None})
            elif kind == "tool_lifecycle":
                sid = getattr(event, "session_id", None)
                with self._bg_progress_lock:
                    tid = self._bg_child_sessions.get(sid) if isinstance(sid, str) else None
                    if tid is None:
                        return
                    prog = self._bg_progress.setdefault(tid, {"tools": 0, "tool": None})
                    if getattr(event, "phase", None) == "started":
                        prog["tools"] += 1
                        prog["tool"] = str(getattr(event, "tool_name", "") or "")[:_SUBAGENT_TEXT_MAX]
                    else:
                        prog["tool"] = None
        except Exception:  # noqa: BLE001 — 观察者异常会被 agentao 吞掉，这里先自己兜住
            _logger.debug("会话 %s 处理 host 事件失败", self.id, exc_info=True)

    def _bg_frame(self, stopping: bool) -> dict | None:
        """本轮后台任务的 `bg_agents` 帧载荷；本轮还没派过任何后台任务 → None。

        任务原文不上线（P4.26 决策4），只取行首 `【…】` 标签（P4.37 §3.1 A 方案）。"""
        store = self._bg_store
        baseline = self._bg_baseline
        if store is None or baseline is None:
            return None
        recs = [r for r in store.list_current() if r.get("id") not in baseline]
        if not recs:
            return None
        running = sum(1 for r in recs if r.get("status") in ("pending", "running"))
        with self._bg_progress_lock:
            progress = {r["id"]: dict(self._bg_progress.get(r["id"]) or {}) for r in recs}
        return {
            "running": running,
            "finished": len(recs) - running,
            "stopping": stopping and running > 0,
            "tasks": [_bg_task_view(r, progress.get(r["id"]) or {}) for r in recs],
        }

    def _push_bg_frame(self, stopping: bool = False) -> None:
        """内容变了才推一帧 `bg_agents`（轮询与屏障共用，去重状态在 `_bg_last_frame`）。

        显示失败只记日志、绝不外抛：屏障在 `turn()` 的 finally 里调它，一抛就跳过收尾与释写锁。"""
        try:
            frame = self._bg_frame(stopping)
            if frame is None or frame == self._bg_last_frame:
                return
            self._bg_last_frame = frame
            emit = self._emit
            if emit is not None:
                emit("bg_agents", frame)
        except Exception:  # noqa: BLE001 — 显示失败不影响本轮
            _logger.debug("会话 %s 刷新后台子 Agent 显示失败", self.id, exc_info=True)

    async def _watch_background(self) -> None:
        """本轮 `arun` 期间的显示轮询：每 `_BG_WATCH_INTERVAL` 秒看一次任务表。只读、不碰写门禁。"""
        while True:
            self._push_bg_frame()  # 自身吞掉一切显示错误，不外抛
            await asyncio.sleep(self._BG_WATCH_INTERVAL)

    async def _drain_background(
        self, token: CancellationToken | None, *, interrupted: bool = False
    ) -> tuple[bool, bool]:
        """P4.37 收尾屏障：等本会话的后台子 Agent 全部结束；返回 `(屏障期间看到停止, 收尾被 asyncio 取消)`。

        **契约**：`count_in_flight()==0` = 每个后台任务都已结束工具执行、记录进入终态（agentao 先跑完子
        Agent 再 `bg_store.update(status=…)`）。此后的终态事件与子 Agent 关闭不写库，不等。

        - 没有总时限：停止只发出取消请求（逐个 `cancel`，**不**用 `close_owner`——它永久封住本会话的
          后台启动），屏障继续等到计数归零。停止后 `_BG_STOP_HINT_SECONDS` 仍未停完只改提示，不放行：
          放行会让残留写逃过 check，并与其他会话、后台任务并发写库（决策P4.37-4）。
        - asyncio 取消（如停服）按停止处理、继续等完再报给调用方——否则会在子 Agent 仍在写时释写锁。
        - 推 `bg_agents` 帧（与运行期轮询共用 `_push_bg_frame`），内容变化时才推；归零推一帧收起。
        """
        store = self._bg_store
        if store is None:
            return False, False
        if interrupted:
            # asyncio 取消落在 `await arun` 时，executor 线程里的前台 Agent 并没停：不打它的令牌，
            # 它可能在屏障放行（计数归零）之后再派新的后台子 Agent，逃出写锁与本轮写日志。
            self._cancel_turn_token(token)
        if store.count_in_flight() == 0:
            self._push_bg_frame()  # 轮询的最后一帧可能还是「运行中」：补一帧终态，前端据此收起
            return False, interrupted
        stop_at: float | None = None
        while True:
            if stop_at is None and (interrupted or (token is not None and token.is_cancelled)):
                stop_at = time.monotonic()
                if interrupted:
                    self._cancel_turn_token(token)  # 屏障期间才到的 asyncio 取消同理
            if stop_at is not None:
                # 每拍都重发：`cancel` 对已发信号的任务幂等；停止后才登记/装令牌的任务也能被补到。
                self._cancel_background()
            n = store.count_in_flight()
            stopping = stop_at is not None and time.monotonic() - stop_at >= self._BG_STOP_HINT_SECONDS
            self._push_bg_frame(stopping)
            if n == 0:
                return stop_at is not None and not interrupted, interrupted
            try:
                await asyncio.sleep(self._BG_POLL_INTERVAL)
            except asyncio.CancelledError:
                interrupted = True

    @staticmethod
    def _cancel_turn_token(token: CancellationToken | None) -> None:
        """打本轮前台令牌（幂等）；失败只记日志——屏障在 finally 里调它。"""
        if token is None or token.is_cancelled:
            return
        try:
            token.cancel("user-stop")
        except Exception:  # noqa: BLE001
            _logger.warning("取消本轮前台令牌失败", exc_info=True)

    def _cancel_background(self) -> None:
        """逐个取消本会话 pending/running 的后台任务（取消是请求，子 Agent 在下一个安全点停）。"""
        store = self._bg_store
        if store is None:
            return
        try:
            recs = store.list_current()
        except Exception:  # noqa: BLE001 — 屏障在 finally 里调它：一抛就跳过收尾与释写锁；下一拍再试
            _logger.warning("会话 %s 列出后台子 Agent 失败", self.id, exc_info=True)
            return
        for rec in recs:
            if rec.get("status") in ("pending", "running"):
                try:
                    store.cancel(rec["id"])
                except Exception:  # noqa: BLE001 — 单个取消失败不挡其余；屏障仍会等它
                    _logger.warning("会话 %s 取消后台子 Agent %s 失败", self.id, rec.get("id"), exc_info=True)

    def _record_outcome(self, meta_out: dict | None) -> dict | None:
        """把本轮 `agent.last_turn` 的结论写进 `meta_out`，并返回读数（P4.23 §3.1）。

        走 `meta_out` 而不是改 `turn()` 的返回类型：这只 dict 本就由调用方持有、逐轮独立
        （决策P4.5-9），Web 端点把它 `**` 进 done 帧、`run_goal` 把它 `**` 进 turn_done 帧——
        两条路**不改一行**就拿到了结论，也不必动 IM/Web 既有的 `answer: str` 契约。

        写入两个键，**语义互不相干**：

        - `incomplete`：本轮没拿到完整答案。只在 `is_answer` 为假时出现，故"键在 = 失败"，
          调用方一个 `in` 判断即可。
        - `finish_reason_missing`：纯诊断位，只在为真时出现。**绝不**参与失败判定——上游明确
          有些兼容服务从不发 `finish_reason`，当失败会让每一轮都变失败。当前无人 branch 它，
          留在帧里供排障。

        `status == "cancelled"` **不写** `incomplete`：停止不是"没答出来"，`turn()` 据返回的读数
        把它还原成 `AgentCancelledError`、走各宿主既有的停止路径。

        `read_turn_outcome` 返回 `None`（拿不到可信读数）时整体跳过 = 旧行为，见其 docstring。
        """
        outcome = read_turn_outcome(self.agent)
        if outcome is None or meta_out is None or outcome["status"] == "cancelled":
            return outcome
        if outcome["finish_reason_missing"]:
            meta_out["finish_reason_missing"] = True
        if outcome["is_answer"]:
            return outcome
        # 只放 reason / message / tool_count，**不放 status 与 error**：它们在这里是死字段。
        # agentao 只在 `status == "ok"` 时才设 `incomplete_reason`，`error` 只在异常/取消分支赋值
        # （`runtime/turn.py` 的 finally）；而 status="error" 会重抛、"cancelled" 上面已还原成
        # 异常——能走到这一行的未完成轮，status 恒为 "ok"、error 恒为 None。放进帧里只会让人
        # 以为能从 error 里读到失败详情（先前的用例就据此造了一个真实现不会产生的形状）。
        meta_out["incomplete"] = {
            "reason": outcome["incomplete_reason"],
            "message": incomplete_message(outcome["incomplete_reason"]),
            "tool_count": outcome["tool_count"],
        }
        return outcome

    async def _finalize_writable(
        self,
        before_agentao: AgentaoSnapshot | None,
        before_check: set[tuple] | None,
        meta_out: dict | None,
    ) -> None:
        """可写 turn 收尾：层②还原 + 无条件写后 check + 撤销可用性，写进 `meta_out`(决策P4.5-3/4)。

        在 `write_lock` 内跑（权威 `wiki/` 门禁，§5）：① 先把被旁路改的 `AGENTAO.md` 还原（早于
        error SSE）；② 取本轮写日志、登记撤销 token（写日志非空即可用，**独立于 check**）；③ 无条件
        跑 `run_check(wiki)`——既不靠写日志、也不用 mtime/size 指纹（评审 High/Medium），覆盖 shell
        直写；呈现按「本轮新增」口径与起跑基线 `before_check` 做差（决策P4.5-4 修订，见 §3 步骤）。
        任何一步抛错只记日志，绝不连累已成功的答案（同 §4.4 降级精神）。
        """
        # ① 层②：AGENTAO.md 被旁路改/删/换形态 → 还原原字节（先清替身、不顺 symlink 写穿）。
        try:
            mutated = await anyio.to_thread.run_sync(
                restore_agentao, self._kb, before_agentao
            )
        except Exception:  # noqa: BLE001 — 还原失败仅记日志，不毁答案
            _logger.warning("会话 %s AGENTAO.md 还原失败", self.id, exc_info=True)
            mutated = None

        # ② 取本轮写日志 → 撤销可用性（写日志非空驱动、独立于 check，评审 Medium）。
        journal = self._policy_fs.end_journal()
        undo: dict | None = None
        if journal:
            self._undo_journal = journal
            self._undo_token = str(uuid.uuid4())
            undo = {
                "available": True,
                "token": self._undo_token,
                "paths": [p.relative_to(self._kb_resolved).as_posix() for p in journal],
            }
        else:
            self._undo_journal = {}
            self._undo_token = None

        # ③ 无条件写后 check（零 LLM、锁内一致状态；覆盖 shell 直写 wiki/）。**呈现按「本轮新增」
        # 口径**（决策P4.5-4 修订）：与起跑基线（同样锁内拍取）做差——`violations` 只装本轮新增、
        # 库存量进 `total`、本轮消除数进 `resolved`、`ok` = 本轮未新增。否则存量问题（数百条断链
        # 很常见）在每个可写轮整批刷屏，把本轮真正引入的问题彻底淹没。守卫强度不变：check 仍每轮
        # 全量跑、shell 直写引入的新问题照样落进差集。基线缺失（拍取失败）退化为全量呈现。
        check: dict | None = None
        try:
            result = await anyio.to_thread.run_sync(chat.run_check, self._kb / "wiki")
            after = {_violation_key(v) for v in result.violations}
            if before_check is not None:
                new = [v for v in result.violations if _violation_key(v) not in before_check]
                resolved = len(before_check - after)
            else:
                new = list(result.violations)
                resolved = 0
            # 刷新基线缓存为本轮收尾态（下轮起跑代际未变即复用、零重拍）。violation 集变了 →
            # bump 写代际：使**别的**可写会话缓存失效、下轮重拍（本会话已持最新 after，更新自己的 gen）。
            self._check_baseline = after
            if before_check is None or after != before_check:
                if self._write_gate is not None:
                    self._write_gate.bump_wiki_generation()
            self._check_baseline_gen = (
                self._write_gate.wiki_generation if self._write_gate else 0
            )
            check = {
                "ok": not new,  # 本轮口径：未新增即通过；整库现状看 total（==0 才是全绿）
                "total": len(result.violations),
                "resolved": resolved,
                "violations": [
                    # 本轮新增的失效来源多半是刚写错的 slug：去掉「可直接摘除」提示（同 _render_violations）
                    {"page": v.page, "kind": v.kind, "detail": _violation_key(v)[2]} for v in new
                ],
            }
            if new:
                # 「让 Agent 修复」用的下一轮消息：服务端用 gate.REPAIR_PROMPT 格式化（复用 ingest
                # 自愈同一薄 prompt，§3 决策P4.5-4）。只针对**本轮新增**——不驱动 agent 一上来
                # 修几百条存量（那是 heal/lint 的活）。前端把它当下一轮 user 消息发出即驱动修复。
                check["repair_prompt"] = REPAIR_PROMPT.format(
                    violations=_render_violations(new)
                )
        except Exception:  # noqa: BLE001 — check 失败仅记日志，不毁答案
            _logger.warning("会话 %s 写后 check 失败", self.id, exc_info=True)

        if meta_out is not None:
            if check is not None:
                meta_out["check"] = check
            if mutated:
                meta_out["immutable_mutated"] = [mutated]
            if undo is not None:
                meta_out["undo"] = undo

    def can_undo(self, token: str) -> bool:
        """本轮写日志是否可被此 token 撤销（廉价、纯读；端点据此在取 write_lock **前**短路）。

        让陈旧/空 token 不必白白排队取进程级 write_lock（可能卡在在飞 ingest 之后数十秒）再回 409
        （评审 BUG 4）。调用方须持 `self.lock`，使「可撤」判定与随后的 `apply_undo` 之间状态稳定
        （token 仅由同会话另一轮 turn 或 apply_undo 改、二者都要 `self.lock`）。
        """
        return bool(token) and token == self._undo_token and bool(self._undo_journal)

    def apply_undo(self, token: str) -> dict | None:
        """撤销本轮写（决策P4.5-13）：乐观回放最近一个可写 turn 的写日志，返回 `{undone, conflicts}`。

        **假设调用方已持 `self.lock` 与进程 `write_lock`**（端点按 `conversation.lock → write_lock`
        统一锁序取，§5/§7，评审 High——绝不反序）。token 不匹配 / 无可撤销 → `None`（端点转 409）。
        逐文件**乐观校验**当前内容哈希 == 本 turn 写后哈希：相等才还原（写前字节，None=删新建页）、
        否则跳过并计入 `conflicts`（该文件已被后续写改动，决策P4.5-13）。撤销一次性、回放后失效。
        """
        if not self.can_undo(token):
            return None
        from .policy_fs import hash_file  # 局部引入，避免顶部循环面

        undone: list[str] = []
        conflicts: list[str] = []
        for path, (before, after_hash) in self._undo_journal.items():
            rel = path.relative_to(self._kb_resolved).as_posix()
            if hash_file(path) != after_hash:  # 已被后续写改动 → 跳过、记冲突
                conflicts.append(rel)
                continue
            restore_path(path, before)
            undone.append(rel)
        # 一次性：回放后令本 token 失效（不做全局时间旅行，决策P4.5-13）。
        self._undo_token = None
        self._undo_journal = {}
        return {"undone": undone, "conflicts": conflicts}

    def request_stop(self) -> bool:
        """请求打断当前在飞的 turn（停止按钮调）。无在飞 turn → 返回 False。

        `CancellationToken.cancel()` 自身线程安全、幂等，可在事件循环线程直接调；executor 线程随后在
        下个检查点抛 `AgentCancelledError`，arun 经 future 把它抛回 turn（已流出的 token 留在前端气泡）。
        **不** await 收尾——`turn` 内的 `await arun` 会持锁等到线程真正结束。

        三态：① **有**活跃令牌（持锁轮）→ 幂等打断它：未取消则 cancel，已取消则直接返回 True，
        **绝不**落到待停分支（否则重复 stop 会被排队轮误兑现、把下一轮也停掉，codex 评审）；并发时
        活跃令牌即正在流式的持锁轮、非排队轮。② **无**活跃令牌但有轮正在起跑（`begin_turn` 已标记、
        令牌尚未装上）→ 记待停，turn 进锁即兑现（关首轮 start→装令牌窗口的竞态）。③ 无在飞轮（idle）
        → False。待停只在「无任何活跃令牌」时设，故绝不殃及已装令牌的排队/活跃轮。
        """
        self.last_active = self._clock()  # 控制操作也刷新活跃时间戳（决策P4.9-6：每轮问答/控制刷新）
        token = self._cancel_token
        if token is not None:
            # 持锁活跃轮：幂等打断（已 cancel 则什么都不做），不设待停——重复 stop 不外溢到排队轮。
            if not token.is_cancelled:
                token.cancel("user-stop")
            return True
        if self._inflight > 0 and not self.closed:
            self._stop_requested = True  # 令牌尚未装上：记待停，turn 进锁后立即兑现
            return True
        return False

    # ── P4.16 长任务目标续跑（docs/P4.16-Web目标续跑.md §2/§4/§8/§10）────────────────

    def _persist_goal(self) -> None:
        """把当前 GoalState 落 per-conversation sidecar（§10 不变量⑩）。

        被 **loop 线程**（`run_goal`/端点）与 **executor 线程**（`UpdateGoalTool.on_change`）**双路**
        调用，调用方一律**不**持 `_goal_lock`/`_goal_io_lock`。三重纪律：① `_goal_io_lock` 串行整个
        「快照→写盘」（杜绝并发写同一文件，且写序==快照序、无陈旧覆盖）；② 锁内 `to_dict()` 快照后
        即释 `_goal_lock`，**绝不**持它跨 IO；③ 临时文件 `os.replace` 原子替换（reader 永不见半写
        文件）。落盘失败仅记日志、不毁本轮（同 agentao `save_goal` 容错 + §4.4 降级精神）。
        """
        with self._goal_io_lock:
            # 会话已删（`discard_goal_sidecar` 在同一 `_goal_io_lock` 内置 `_goal_deleted` + 删文件）→
            # 绝不重建 sidecar（评审 pass7：goal 循环轮间若与删会话竞态，迟到的 persist 会 resurrect
            # 已删的 goal 数据）。二者经 `_goal_io_lock` 串行，故无 TOCTOU。
            if self._goal_deleted:
                return
            with self._goal_lock:
                if self._goal is None:
                    return
                data = self._goal.to_dict()
            try:
                write_goal_atomic(self._goal_sidecar, data)
            except OSError:
                _logger.warning("会话 %s goal 落盘失败", self.id, exc_info=True)

    def discard_goal_sidecar(self) -> None:
        """删会话时清本会话 goal sidecar 并钉死「已删」（评审 pass7）。经 `_goal_io_lock` 与
        `_persist_goal` 串行——删后任何迟到的 `_persist_goal`（goal 循环轮间）见 `_goal_deleted` 即
        跳过，绝不 resurrect。由 `ConversationStore.delete` 调（live 会话有正在跑的 goal 循环时尤需）。"""
        with self._goal_io_lock:
            self._goal_deleted = True
            clear_goal_sidecar(self._goal_sidecar)

    def in_goal(self) -> bool:
        """`run_goal` 是否正在驱动本会话（含 wrap-up 轮）。纯 loop-thread 读、无锁（单事件循环）。

        供断线处理（§5.3：goal 运行期断线即 `request_stop`）与进程级可写 goal 互斥（§6）。
        """
        return self._in_goal

    def _pause_active_goal(self) -> None:
        """轮间中断/异常时收为 paused 并落盘（§4 不变量⑤/⑥）：active → pause，再 `_persist_goal`
        （自取锁、不在 `_goal_lock` 内做 IO）。供 `run_goal` 的 render-await cancel 与轮内异常分支复用。"""
        with self._goal_lock:
            if self._goal is not None and self._goal.is_active:
                self._goal.pause()
        self._persist_goal()

    def is_busy(self) -> bool:
        """是否有在飞轮（普通 turn 或 goal 驱动）。供 `/goal*` 驱动端点的 in-flight 409 守卫
        （决策P4.16-19）。loop-thread 读。"""
        return self._inflight > 0

    def reserve_goal_run(self) -> None:
        """端点驱动 `/goal/run` 前的**原子预订**（loop 线程，评审 codex P2）：`begin_turn()` **并**
        立刻置 `_in_goal=True`——使进程级 `has_active_writable_goal` 在 `_drive` 真正进 `run_goal`
        **之前**（含 `await` 附件读盘那段窗口）即见本会话占用，杜绝并发可写 goal 抢同一窗口起第二个。
        与 is_busy 检查之间须无 await（端点已保证）。"""
        self.begin_turn()
        self._in_goal = True

    def release_goal_run(self) -> None:
        """预订后、起流前失败（如附件读盘抛错）→ 回滚预订（清 `_in_goal` + `end_turn`）。"""
        self._in_goal = False
        self.end_turn()

    def goal_is_active(self) -> bool:
        """当前是否有 active 目标（持 `_goal_lock` 瞬读）。"""
        with self._goal_lock:
            return self._goal is not None and self._goal.is_active

    def goal_snapshot(self) -> dict | None:
        """当前 GoalState 的 `to_dict()` 快照（持 `_goal_lock`），无目标 → None。喂 `info()`/帧。"""
        with self._goal_lock:
            return self._goal.to_dict() if self._goal is not None else None

    def create_goal(
        self,
        objective: str,
        *,
        time_budget_seconds: int | None,
        max_turns: int | None,
    ) -> GoalState:
        """设新目标（user 面，§2 表）。**active 目标存在 → `GoalActiveError`**（端点转 409，先
        `/goal pause`；决策P4.16-15）：活动期 `self._goal` 不换/删，使 `run_goal` 的 `g` 不悬挂。
        paused/终态目标可直接替换。返回新 GoalState（端点据 `goal_snapshot` 出帧）。"""
        with self._goal_lock:
            if self._goal is not None and self._goal.is_active:
                raise GoalActiveError("已有活跃目标，请先 /goal pause 再设新目标")
            self._goal = GoalState(
                objective=objective,
                time_budget_seconds=time_budget_seconds,
                max_turns=max_turns,
            )
            goal = self._goal
        self._persist_goal()
        return goal

    def pause_goal(self) -> bool:
        """暂停目标（user 面）。锁内 `g.pause()` **+** `request_stop()` 即时打断在飞轮（§8.2，
        决策P4.16-15）：在飞轮被 trip → `run_goal` except 见 `is_active` 已 False → 不重复 pause、
        直接 break；轮间 pause 则下一轮顶部 `if not g.is_active: break` 拦下。返回是否成功暂停。"""
        with self._goal_lock:
            ok = self._goal is not None and self._goal.pause()
        if ok:
            self._persist_goal()
            self.request_stop()  # 即时打断在飞内层轮（线程安全、幂等）
        return ok

    def resume_goal(self) -> bool:
        """恢复 paused/blocked 目标 → active（user 面）；**stranded active**（重启后盘上 active、
        实未被驱动）直接驱动（对齐 agentao `_resume_goal`）。返回是否应驱动续跑（端点据此走 SSE）。"""
        with self._goal_lock:
            if self._goal is None:
                return False
            drive = self._goal.is_active or self._goal.resume()  # active 原样驱动；paused/blocked→active
        if drive:
            self._persist_goal()
        return drive

    def edit_goal(self, objective: str) -> bool:
        """改 objective（保 status + 上限，user 面）。active 期也允许（只改文字、不换对象，下一轮
        `run_goal` 在锁内快照即生效）。返回是否有目标可改。"""
        with self._goal_lock:
            if self._goal is None:
                return False
            self._goal.objective = objective
            self._goal._touch()
        self._persist_goal()
        return True

    def clear_goal(self) -> bool:
        """删目标（user 面）。**active → `GoalActiveError`**（端点转 409，先 pause；决策P4.16-15）。
        非活动则删内存 + sidecar，回普通单轮会话。返回是否清除（False=本无目标）。"""
        with self._goal_lock:
            if self._goal is None:
                return False
            if self._goal.is_active:
                raise GoalActiveError("目标进行中，请先 /goal pause 再 clear")
            self._goal = None
        with self._goal_io_lock:
            clear_goal_sidecar(self._goal_sidecar)
        return True

    def set_budget(
        self,
        *,
        time_budget_seconds: int | None = None,
        max_turns: int | None = None,
        unbounded: bool = False,
        clear: bool = False,
        allow_reactivate: bool = True,
    ) -> tuple[bool, str] | None:
        """改/清 live 目标上限（user 面）。镜像 agentao `_set_budget`/`_post_budget`：limit_reached
        且新上限有余量 → `reactivate_from_limit`（返回 `revived=True`，端点据此驱动续跑）。返回
        `(revived, summary)`；无目标 → None（端点转 404）。

        `allow_reactivate=False`（端点在 `--goal off`/只读部署下传，评审 codex P2）时**只改上限、不
        复活**——否则 disabled 部署会把 limit_reached 复活成 active，而 `/goal/run`·`/goal/resume`
        皆 403、`/goal/clear` 又因 active 409，留下无法收拾的 stranded active 目标。"""
        with self._goal_lock:
            g = self._goal
            if g is None:
                return None
            if clear or unbounded:
                g.time_budget_seconds = None
                g.max_turns = None
            else:
                if time_budget_seconds is not None:
                    g.time_budget_seconds = time_budget_seconds
                if max_turns is not None:
                    g.max_turns = max_turns
            revived = False
            if (
                allow_reactivate
                and g.status is GoalStatus.LIMIT_REACHED
                and not g.budget_tripped()
            ):
                revived = g.reactivate_from_limit()
            else:
                g._touch()
            summary = budget_summary(g)
        self._persist_goal()
        return revived, summary

    def _snapshot_prior_update_goal(self):
        """快照已注册的同名 `update_goal` 工具（若 host 自带），供 finally 还原而非永久摘除（镜像
        agentao `run_goal_continuation`）。guanlan 现不自带，故一般为 None。"""
        registry = getattr(self.agent, "tools", None)
        if registry is None:
            return None
        tools = getattr(registry, "tools", None)
        if isinstance(tools, dict):
            return tools.get("update_goal")
        try:  # 兜底：扫 list_tools 按名
            return next(
                (t for t in registry.list_tools() if getattr(t, "name", None) == "update_goal"),
                None,
            )
        except Exception:  # noqa: BLE001 — 自省失败当无 prior
            return None

    def _restore_or_remove_update_goal(self, prior) -> None:
        """loop 作用域工具收尾（§3）：有 prior 则还原、否则 `remove_tool`。**调用方须保证无 in-flight
        轮**（评审 High：工具仅两轮间增删、执行按 live 注册表解析）——`run_goal` finally 已先排空。
        会话被删（close 后注册表可能已废）时 best-effort 吞错——清理失败不连累收尾（评审 pass7）。"""
        try:
            if prior is not None:
                self.agent.add_tool(prior, replace=True)
            else:
                self.agent.remove_tool("update_goal")
        except Exception:  # noqa: BLE001 — closed agent / 注册表已废：清理 best-effort
            pass

    async def run_goal(
        self,
        emit: Emit,
        *,
        first_images: list[dict[str, str]] | None = None,
        render: "Callable[[str], object] | None" = None,
    ) -> None:
        """host-owned 续跑循环（§4，镜像 agentao `run_goal_continuation`）。

        **复用现有 `turn()` 跑每内层轮**（锁 / 写门禁 / P4.15 确认 / 落盘全继承），且每内层轮照搬
        `_run_turn` 的 `ensure_future + asyncio.shield` 不变量（评审 High #1/#2）。注入 `UpdateGoalTool`
        （loop 作用域，§3）让 agent 自报 complete/blocked。预算**轮前**检、撞顶产**恰好一次** wrap-up
        （wrap-up 只计时间不计轮数，对齐 agentao）。中断（停止/断线）/轮内异常 → `pause()` 再传播。

        `first_images` 仅**首轮**（`turns_used==0`、非 wrap-up）带（决策P4.16-18）；「成功才消费」靠
        `turns_used`（首轮成功 0→1，下轮 None；被中断则仍 0，由 `/goal resume` 重附——前端**同会话
        best-effort** 据 `info.goal.turns_used==0` 重附，页面刷新后丢失，v1）。`render`（可选）
        把每轮答案渲成安全 HTML 进 `turn_done`（复用宿主 `render_markdown`，零流式改造）。
        """
        g = self._goal
        if g is None:
            return
        idx = 0
        empty_streak = 0  # 连续无进展轮数（P4.23 §3.1 护栏），有进展即清零
        turn_task: asyncio.Future | None = None
        prior = None
        # `_in_goal=True` 紧贴 try（其间无可抛点），使 finally **必**清——否则任何早退/异常（g is None
        # 已在上方先判、add_tool 抛、render cancel）都会泄漏 `_in_goal=True`：对可写会话即令进程级
        # `has_active_writable_goal` 永真、所有宿主写端点永久 423，直至重启（评审 #1/#2/#3）。prior 快照
        # 与 add_tool 也移进 try，故其抛错也走 finally 清理（评审 #3）。
        self._in_goal = True
        try:
            prior = self._snapshot_prior_update_goal()
            # 工具收 **_GoalProxy(g, _goal_lock)**：agent 的 mark_* 与端点 pause/budget 同锁串行（§3.1）。
            self.agent.add_tool(
                UpdateGoalTool(_GoalProxy(g, self._goal_lock), self._persist_goal),
                replace=True,
            )
            while True:
                if self.closed:  # 会话被删（delete 已 close agent + discard sidecar）：停循环，绝不
                    break        # 在 closed agent 上起新轮、绝不再 persist resurrect（评审 pass7）
                with self._goal_lock:  # 状态读 + 快照都在锁内（评审 Medium #1：绝不锁外读 g.*）
                    if not g.is_active:
                        break
                    tripped = g.budget_tripped()
                    if tripped:
                        g.mark_limit_reached()
                    objective, turns_used = g.objective, g.turns_used  # ← 快照，prompt/帧只用快照
                if tripped:
                    self._persist_goal()  # 自取 _goal_lock 快照后再写盘（绝不锁内 IO）
                prompt = (
                    _wrap_up_prompt(objective)
                    if tripped
                    else objective
                    if turns_used == 0
                    else _continuation_prompt(objective)
                )
                # 首轮（仅 turns_used==0、非 wrap-up）带附件；后续轮纯文本（对齐 agentao，§4 决策P4.16-18）。
                images = first_images if (turns_used == 0 and not tripped) else None
                emit("turn_start", {"idx": idx, **({"kind": "wrap_up"} if tripped else {})})
                t0 = self._clock()
                turn_meta: dict = {}  # 每内层轮独立 meta（check/undo/immutable），随本轮 turn_done 出帧
                turn_task = asyncio.ensure_future(
                    self.turn(prompt, emit, turn_meta, images=images)
                )
                try:
                    await asyncio.shield(turn_task)  # shield：断线 cancel 不穿透进 turn()/arun（High #1）
                except AgentCancelledError:  # 停止/令牌 trip：inner turn 已收尾、自身 finally 释写锁
                    with self._goal_lock:
                        g.time_used_seconds += self._clock() - t0  # 计入被中断轮真实墙钟（评审 #4）
                        if g.is_active:
                            g.pause()
                    self._persist_goal()
                    emit("turn_done", {"idx": idx, "stopped": True, **turn_meta})
                    break
                except asyncio.CancelledError:  # 客户端断线：cancel 打到 run_goal 的 await（shield 处）
                    with self._goal_lock:
                        g.time_used_seconds += self._clock() - t0  # 计入被中断轮真实墙钟（评审 #4：
                        if g.is_active:                            # 否则反复 stop/resume 让 --for 永不 trip）
                            g.pause()
                    self._persist_goal()  # 同步落盘，保证收为 paused（评审 High #2）
                    # ★ 排空仍在后台的 inner turn，**再**让 finally 动工具注册表（评审 High：tool 增删
                    #   须「无 in-flight 轮」时；`gather` 一并消费 inner 终态异常，免 "Task exception
                    #   never retrieved" 噪声）。
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise  # 流已断，向上传播
                except Exception:  # 轮内真异常（非取消）：P4.23 §3.1 失败轮契约
                    # 与上面两条中断路径**同口径收尾**再传播。原先只有最外层那个 `except
                    # Exception` 接住它，而那条路①不累计本轮耗时②不出 turn_done 帧——于是
                    # 「已写文件、随后 API 失败」时 `_finalize_writable` 明明已生成 check 结果
                    # 和撤销 token，却随 turn_meta 一起被丢掉，用户拿不到撤销入口；本轮真实
                    # 墙钟也一并蒸发，反复 resume 会让 `--for` 预算永不 trip。
                    #
                    # 注意射程：这里接的是**真异常**（传输中断、渲染前的意外等）。"模型没答出来"
                    # 不走这条路——它是结构化返回，见 `turn()` 里 `_record_outcome` 那段。
                    # **会话持久化失败也不走这条路**：`turn()` 自己吞掉并只记日志（磁盘满不该
                    # 中断一次本来成功的问答，更不该打断 goal），那是既有降级契约、本次未改。
                    #
                    # 这里只记账 + 出帧；pause 与落盘交给最外层 `except Exception` 的
                    # `_pause_active_goal()`（它必接住这次 raise），免同一次失败写两遍 sidecar。
                    with self._goal_lock:
                        g.time_used_seconds += self._clock() - t0
                    emit("turn_done", {"idx": idx, "failed": True, **turn_meta})
                    raise
                answer = turn_task.result()
                with self._goal_lock:
                    g.time_used_seconds += self._clock() - t0
                    done = False
                    if not tripped:  # wrap-up 轮只计时间、不计轮数（对齐 agentao）
                        g.turns_used += 1
                        done = g.status in (GoalStatus.COMPLETE, GoalStatus.BLOCKED)
                self._persist_goal()
                frame: dict = {"idx": idx, "answer": answer, **turn_meta}
                if render is not None:
                    try:
                        frame["answer_html"] = await render(answer)
                    except asyncio.CancelledError:  # 断线 cancel 落在轮间 render await（评审 #7/codex P3）：
                        self._pause_active_goal()      # 仍收为 paused（否则留 active-but-undriven，违 §5.3）
                        raise
                    except Exception:  # noqa: BLE001 — 渲染失败降级用纯文本 answer
                        pass
                emit("turn_done", frame)
                if tripped or done:  # 收尾轮跑完即停；agent 标终态即停
                    break
                # ── 无进展护栏（P4.23 §3.1）──────────────────────────────────────
                # **必须排在 `done` 之后**（上游同序）：一轮若既没产出、又调了 update_goal 标了
                # 终态，以 **agent 自陈的终态**为准，不被这条护栏抢先改判成 blocked。
                reason = _no_progress_reason(turn_meta)
                if reason is None:
                    empty_streak = 0
                else:
                    empty_streak += 1
                    if empty_streak >= _MAX_EMPTY_CONTINUATIONS:
                        with self._goal_lock:
                            blocked = g.is_active  # 轮间已被端点 pause 等 → 不是宿主收的，别报 goal_blocked
                            if blocked:
                                g.mark_blocked()
                        if not blocked:
                            break  # 已非 active：下一圈顶部本来也会停，只是不冒领这次 block
                        self._persist_goal()
                        # `blocked_by="host"` 把**宿主设的 block** 与 agent 自陈的 block 分开
                        # （上游同款考量）：前端若照搬"它需要你补充信息"的通用文案，就把一个
                        # 「模型连 %d 轮没出声」误报成模型在等人——而这恰是本护栏要区分的那件事。
                        emit(
                            "goal_blocked",
                            {
                                "idx": idx,
                                "blocked_by": "host",
                                "reason": reason,
                                "streak": empty_streak,
                                "message": incomplete_message(reason),
                            },
                        )
                        _logger.warning(
                            "会话 %s 的目标因连续 %d 轮无进展（%s）被收为 blocked",
                            self.id, empty_streak, reason,
                        )
                        break
                idx += 1
        except Exception:  # 轮内异常 → 暂停 active 目标再抛（对齐 agentao，不让异常搁浅 active 目标）
            self._pause_active_goal()
            raise
        finally:
            self._in_goal = False
            # tool 增删前 inner turn 必 done（评审 High）：CancelledError 路径已在上面 gather 排空；
            # 其余路径 turn_task 在离开 try 前 shield 已 resolve。兜底再判一次，绝不在 inner turn 仍跑
            # 时碰注册表。
            if turn_task is not None and not turn_task.done():
                await asyncio.gather(turn_task, return_exceptions=True)
            self._restore_or_remove_update_goal(prior)  # 还原 prior / remove_tool（loop 作用域，§3）
        with self._goal_lock:  # goal_done 帧字段也在锁内快照（评审 Medium #1）
            final = {"status": g.status_label(), "summary": budget_summary(g)}
        emit("goal_done", final)

    def _save(self) -> None:
        """把本会话当前 `messages` 落 `<kb>/.agentao/sessions/`（每轮新建一份快照，决策P4.2-1/2）。

        **先 best-effort prune 本会话旧快照、再 save**（让它一般只占一份文件、不冲掉别人 10 文件槽）。
        prune-在-前是为不误伤他会话：先删净本会话旧份，`save_session` 写新份时目录不会因「旧+新」
        瞬时顶到 11、触发 `_rotate_sessions` 把别的会话挤出（save-后-prune 在已满 10 时每次更新都会
        误淘汰别人，更糟，回应 codex 轮转评审，§2.1）。prune 失败不阻断 save（见 `_prune_old_snapshots`）。
        无全局锁、不追求「文件数=会话数」硬不变量（§2.1）；会话落 `.agentao/`、不碰 `raw/`，故零写串行。
        """
        active = list(self.agent.skill_manager.get_active_skills().keys())  # 镜像 cli/session.py
        _prune_old_snapshots(self._kb, self.id)
        chat.save_session(
            _lean_messages(self.agent.messages),  # 多模态 base64 不入快照（见 _lean_messages）
            self._model,
            active_skills=active,
            session_id=self.id,
            project_root=self._kb,
        )

    def info(self) -> dict:
        """会话级只读自省（喂 `/status /context /skills /tools /mode`，决策P4.4-2）。

        只读 agentao 文档化自省面（`get_current_model`/`get_context_usage`/
        `skill_manager`/`tools.list_tools`），**不改任何 agent 状态、不试调工具、零 LLM**。
        `get_context_usage` 自取一份 `messages` 快照，并发在飞 turn 追加消息不影响它。
        端点经 `to_thread` 卸载调用（token 估算非廉价）。
        """
        sm = self.agent.skill_manager
        active = sm.get_active_skills()  # name -> {...}
        skills = {
            "active": list(active.keys()),
            "available": [
                {"name": n, "description": sm.get_skill_description(n), "active": n in active}
                for n in sm.list_available_skills()
            ],
        }
        tools = [
            {
                "name": t.name,
                "description": t.description,
                "requires_confirmation": bool(getattr(t, "requires_confirmation", False)),
                "blocked": _blocked_in_mode(t, self._mode),
            }
            for t in sorted(self.agent.tools.list_tools(), key=lambda t: t.name)
        ]
        return {
            "id": self.id,
            "title": self.title,
            "turns": self.turns,
            "live": True,
            "model": self.agent.get_current_model(),
            "provider": self._provider.lower(),  # P4.29：`/model` 显示 provider/model
            "providers": [p.lower() for p in configured_providers()],  # 只有名字，不含任何值
            "mode": self._mode,  # P4.5：报当前会话真实姿态（read-only / workspace-write）
            "profile": self.profile_info(),  # P5.5.2：画像状态（不含正文）
            # P4.15：本会话 confirm 姿态（ask/auto）+ 当前待应答列表（带完整请求 envelope，供断线
            # 重连重渲染并让用户决策，§5.3）。confirm_mode 经气泡②或 /confirm-mode 翻、UI 据它显示
            # 「逐次确认中 / 本会话已自动放行（可恢复）」。
            "confirm_mode": self.confirm_mode,
            "pending": self.pending_snapshot(),
            # P4.16：当前目标快照（None=无目标）。喂 `/goal show` + 断线/重启重渲染横幅与「恢复」按钮
            # （§8.3）；重启后盘上 active 目标显示为「可恢复」、不自动续（决策P4.16-7）。
            "goal": self.goal_snapshot(),
            "messages": len(self.agent.messages),
            # context：headline（messages-only / api）+ system / messages / tail / tools 分项；取不到为 None。
            "context": _context_stats(self.agent),
            "skills": skills,
            "tools": tools,
        }

    def close(self) -> None:
        """释放 agent 资源；进程内会话被丢弃 / 删除时调用（删除端点持本会话锁时调，故 closed
        置位与 turn 的复检串行）。`Agentao.close` 是文档化嵌入面，自身已吞内部错误，这里再裹一层
        只为隔离意外（绝不连累删除请求）。"""
        self.closed = True
        try:
            self.agent.close()
        except Exception:  # noqa: BLE001 — 关闭失败不应连累请求
            pass


# 末尾导入（见模块 docstring）：仅取 `chat` 模块对象、运行期经 `chat.<name>` 取测试可猴补的
# 第三方接缝（build_from_environment / ensure_skill_available / run_check / save_session）。置于
# 类定义之后，使「先 import conversation」与「先 import chat」两种顺序下都不触发半初始化 ImportError。
from . import chat  # noqa: E402
