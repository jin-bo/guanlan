"""Agentao 接缝契约测试（P4.23 §5 第 4 步，见 docs/P4.23-Agentao0.5.3接入.md）。

**本文件与其它 Web 用例的根本区别：这里的 agent 是真的。** `tests/test_web.py` 把
`build_from_environment` 猴补成 `_FakeAgent`——那对验宿主逻辑很好用，但它**验不出上游签名
变了**：替身永远符合我们记忆中的旧签名。0.5.0 那批破坏性改动（删 `agentao.harness` /
`agentao.session`、删旧 callback 构造参数、构造器第五参后强制关键字、sessions API 强制
`project_root`）在一个全替身的测试库里可以一条都测不出来。

所以这里走**真实工厂**：真 `build_from_environment` → 真 `Agentao`，只把 LLM 端点指向一个
不存在的本地地址。构造期不发任何请求，故离线、无网可跑；要跑一轮时才猴补 `agent.chat`
（= `arun` 包的那层，也是 agentao 自己的测试用的接缝）。

覆盖面按调研 §5 第 4 步列举：构造与关闭、注入面（filesystem / transport / extra_tools /
bg_store）、只读与可写双姿态、取消、持久化恢复、以及 §3.2 的推理数据清理与 §2.1 的子 Agent
工具继承。
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from guanlan.init import run_init
from guanlan.search import CorpusCache


@pytest.fixture
def real_kb(tmp_path: Path, monkeypatch) -> Path:
    """一个真知识库 + 一份**指向死地址**的 LLM 配置。

    构造 `LLMClient` 不发请求，故 base_url 无需可达；用 127.0.0.1:1 而非真地址，是为了万一
    将来哪条路径真去连，它会立刻 ECONNREFUSED 而不是把用例变成一次真实 API 调用。
    """
    kb = tmp_path / "kb"
    run_init(kb)
    monkeypatch.setenv("LLM_PROVIDER", "OPENAI")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-contract-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("OPENAI_MODEL", "contract-test-model")
    # `.env` 若存在会被 `safe_load_dotenv` 读进来盖掉上面几项（dev 机器上常有）——用例必须
    # 只认自己设的环境，否则本地绿、CI 红（或更糟：本地真去连某个网关）。
    monkeypatch.setattr("guanlan.web.chat.ensure_skill_available", lambda _kb: None)
    return kb


@pytest.fixture
def real_conv(real_kb: Path):
    """经**观澜自己的构造路径**建一个真 Conversation（不猴补 factory）。"""
    from guanlan.web.conversation import Conversation

    conv = Conversation(
        "contract-cid", real_kb, None, persist=False, search_cache=CorpusCache()
    )
    try:
        yield conv
    finally:
        conv.close()


# ── 构造与关闭 ────────────────────────────────────────────────────────────────


def test_real_factory_builds_a_real_agent(real_conv) -> None:
    """真 `build_from_environment` 能在观澜的参数下构造出真 `Agentao`，且能干净关闭。"""
    agent = real_conv.agent
    assert type(agent).__module__.startswith("agentao.")
    assert type(agent).__name__ == "Agentao"
    assert agent.get_current_model() == "contract-test-model"


def test_injected_seams_reach_the_agent(real_conv) -> None:
    """构造期注入的三样东西都真的落到了 agent 上（层① / token 流 / 召回工具）。"""
    agent = real_conv.agent
    # 层①：PolicyFileSystem 必须是 agent 实际在用的那一个，否则 immutable 判定形同虚设。
    assert type(agent.filesystem).__name__ == "PolicyFileSystem"
    assert agent.filesystem is real_conv._policy_fs
    # P5.1：召回工具进了真注册表（`extra_tools` 这条路还在）。
    assert agent.tools.get("guanlan_search") is not None


def test_last_turn_surface_exists_and_starts_empty(real_conv) -> None:
    """P4.23 §3.1 依赖的公开面：`agent.last_turn`，未跑轮时为 None。"""
    agent = real_conv.agent
    assert hasattr(agent, "last_turn")
    assert agent.last_turn is None


def test_turn_outcome_fields_we_rely_on_still_exist() -> None:
    """`TurnOutcome` 上我们读的每个字段都还在，且 `is_answer` 仍是那条公开公式。

    宿主自己算 `is_answer` 而不读属性（防 Mock），故这里**反过来**验两者一致：一旦上游改了
    公式而我们没跟，这条会红。
    """
    from agentao.runtime.outcome import TurnOutcome

    ok = TurnOutcome(text="答", status="ok", incomplete_reason=None, tool_count=0)
    bad = TurnOutcome(
        text="", status="error", incomplete_reason="llm_error", tool_count=0, error="x"
    )
    assert ok.is_answer is True and bad.is_answer is False
    for field in ("text", "status", "incomplete_reason", "tool_count", "error"):
        assert hasattr(ok, field)
    # 0.5.x 的诊断位：存在、默认 False、且**不**影响 is_answer（上游明确的口径）。
    missing = TurnOutcome(
        text="答", status="ok", incomplete_reason=None, tool_count=0,
        finish_reason_missing=True,
    )
    assert missing.finish_reason_missing is True and missing.is_answer is True


# ── 姿态（只读 / 可写）───────────────────────────────────────────────────────


def test_starts_in_constructed_posture(real_conv) -> None:
    """开局姿态经 `build_from_environment(permission_mode=)` 交给 factory（0.5.12 起）——
    构造完两点都已落位，观澜不再补翻。少一点就是「看着只读、其实能写」。"""
    agent = real_conv.agent
    assert agent.permission_engine.active_mode.value == "read-only"
    assert agent.tool_runner.readonly_mode is True


def test_both_posture_points_still_flip(real_conv) -> None:
    """姿态是**两点**设置（engine 预设 + `tool_runner.readonly_mode`）——少一点就没真切换。
    运行期经 `set_permission_mode` 一次翻齐，并发 PERMISSION_MODE_CHANGED。"""
    from agentao.transport import EventType

    agent = real_conv.agent
    seen: list = []
    unsubscribe = agent.transport.subscribe(seen.append)
    try:
        real_conv._apply_mode("workspace-write")
        assert agent.permission_engine.active_mode.value == "workspace-write"
        assert agent.tool_runner.readonly_mode is False
        real_conv._apply_mode("read-only")
        assert agent.permission_engine.active_mode.value == "read-only"
        assert agent.tool_runner.readonly_mode is True
    finally:
        unsubscribe()
    changes = [e.data for e in seen if e.type == EventType.PERMISSION_MODE_CHANGED]
    assert [(c["previous"], c["current"]) for c in changes] == [
        ("read-only", "workspace-write"), ("workspace-write", "read-only"),
    ]


def test_compaction_events_reach_host_listener(real_conv) -> None:
    """Web 的压缩进度帧靠 `transport.subscribe` 旁听：真 agent 的 `agent.transport` 必须就是
    观澜构造的那只（没被换、没被包成不转发的东西），且事件名与载荷键仍是我们读的那几个。"""
    from agentao.transport import AgentEvent, EventType

    got: list = []
    real_conv._emit = lambda kind, data: got.append((kind, data))
    try:
        real_conv.agent.transport.emit(AgentEvent(EventType.COMPACTION_STARTED, {
            "trigger": "auto", "kind": "full", "reason": "compression_threshold",
        }))
        real_conv.agent.transport.emit(AgentEvent(EventType.COMPACTION_SETTLED, {
            "kind": "full", "status": "failed", "pre_msgs": 3, "post_msgs": 3, "duration_ms": 10,
        }))
        # 毫秒级的 microcompact 不发 started，也不上线结果行（只报 full）。
        real_conv.agent.transport.emit(AgentEvent(EventType.COMPACTION_SETTLED, {
            "kind": "microcompact", "status": "success", "pre_msgs": 3, "post_msgs": 3, "duration_ms": 1,
        }))
    finally:
        real_conv._emit = None
    assert got == [
        ("compaction", {"phase": "started"}),
        ("compaction", {"phase": "settled", "status": "failed", "pre_msgs": 3, "post_msgs": 3, "duration_ms": 10}),
    ]


def _drive_one_llm_call(real_conv, monkeypatch, *, stream_reasoning: bool) -> list:
    """经**真实调用路径**（真 `agent.chat` → 真 `run_llm_call` → 真 transport → 观澜旁听口）跑一轮，
    只把最底层的 `chat_stream` 换掉；返回观澜发出的 (kind, data) 帧。

    fake 的签名**逐个写出**上游传入的关键字、不收 `**kw`：上游把 `on_reasoning_chunk` 改名时，
    这里立刻 TypeError；写成 `**kw` 会把改名吞掉、用例假绿（同 `arun` 那条的教训）。
    响应形状照 agentao 自己 `tests/test_reasoning_stream.py` 构造 `chat_stream` 返回值的方式。
    """
    from types import SimpleNamespace

    def fake_chat_stream(
        messages,
        tools=None,
        max_tokens=None,
        on_text_chunk=None,
        cancellation_token=None,
        *,
        cache_boundary=None,
        on_retry=None,
        on_reasoning_chunk=None,
    ):
        if stream_reasoning:
            on_reasoning_chunk("先想")
        on_text_chunk("答")
        message = SimpleNamespace(
            role="assistant", content="答", tool_calls=None, reasoning_content="先想"
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=message)], usage=None
        )

    monkeypatch.setattr(real_conv.agent.llm, "chat_stream", fake_chat_stream)
    got: list = []
    real_conv._emit = lambda kind, data: got.append((kind, data))
    try:
        real_conv.agent.chat("问")
    finally:
        real_conv._emit = None
    return [(k, d) for k, d in got if k in ("thinking", "token")]


def test_streamed_reasoning_reaches_host_as_thinking_frame(real_conv, monkeypatch) -> None:
    """P4.25 流式路径：模型端经 `on_reasoning_chunk` 给推理 → 观澜 `thinking{text}` 帧，先于正文。"""
    frames = _drive_one_llm_call(real_conv, monkeypatch, stream_reasoning=True)
    assert frames == [("thinking", {"text": "先想"}), ("token", "答")]


def test_whole_reasoning_fallback_arrives_after_the_text(real_conv, monkeypatch) -> None:
    """P4.25 整段回退：模型端从不调 `on_reasoning_chunk` → 上游在 `chat_stream()` 返回后读
    `reasoning_content` 补发一次，**晚于正文**。这正是前端不得以首 token 判「想完了」的依据（决策P4.25-3）。"""
    frames = _drive_one_llm_call(real_conv, monkeypatch, stream_reasoning=False)
    assert frames == [("token", "答"), ("thinking", {"text": "先想"})]


def test_unknown_mode_is_rejected(real_conv) -> None:
    """Web **只**认 read-only / workspace-write：full-access / plan 也在 agentao 的枚举里，
    但绝不许出现在 Web（决策P4.5-1），故拦在观澜这一层、转 422。"""
    from agentao.permissions import PermissionMode

    assert {m.value for m in PermissionMode} >= {"read-only", "workspace-write"}
    with pytest.raises(ValueError):
        real_conv._apply_mode("full-access")


def test_static_fallback_agrees_with_real_is_read_only(real_conv) -> None:
    """`/tools` 的静态兜底表（无 `is_read_only` 元数据时才用）必须与真工具元数据同口径。

    0.5.4 起上游只读放行 `todo_write` / `activate_skill`，而兜底表曾把 `todo_write` 列为写工具——
    真 agent 下兜底不触发、测不出漂移，故逐个拿真工具核对。
    """
    from guanlan.web.chat_support import _READ_TOOL_NAMES, _WRITE_TOOL_NAMES

    for tool in real_conv.agent.tools.list_tools():
        if tool.name in _WRITE_TOOL_NAMES:
            assert tool.is_read_only is False, tool.name
        elif tool.name in _READ_TOOL_NAMES:
            assert tool.is_read_only is True, tool.name


# ── 工具注册面（goal 循环依赖它）──────────────────────────────────────────────


def test_add_tool_replace_and_remove_tool(real_conv) -> None:
    """P4.16 的 goal 循环靠 `add_tool(..., replace=True)` / `remove_tool` 做 loop 作用域注入。"""
    from agentao.cli.goal_state import GoalState
    from agentao.tools.goal import UpdateGoalTool

    agent = real_conv.agent
    goal = GoalState(objective="x")
    agent.add_tool(UpdateGoalTool(goal, lambda: None), replace=True)
    assert agent.tools.get("update_goal") is not None
    agent.add_tool(UpdateGoalTool(goal, lambda: None), replace=True)  # 幂等替换，不得抛
    assert agent.remove_tool("update_goal") is True
    assert agent.remove_tool("update_goal") is False


def test_goal_primitives_still_importable() -> None:
    """P4.16 复用的 agentao goal 原语（`GoalState` / `parse_duration` / 状态枚举）仍在原处。"""
    from agentao.cli.duration import parse_duration
    from agentao.cli.goal_state import GoalState, GoalStatus, budget_summary

    g = GoalState(objective="x", max_turns=2)
    assert g.is_active and g.status is GoalStatus.ACTIVE
    g.mark_blocked()
    assert not g.is_active
    assert parse_duration("90s") == 90
    assert isinstance(budget_summary(g), str)


# ── 取消 ─────────────────────────────────────────────────────────────────────


def test_arun_forwards_cancellation_token_and_images(real_conv, monkeypatch) -> None:
    """`arun` 仍是 `chat` 的 async 包装，且把取消令牌与 images 原样转下去。

    猴补的是 `chat`（agentao 自己的测试用的同一接缝），`arun` 本身是真的——这样验的是
    "包装层的签名与转发语义"，而不是我们自己写的假货。
    """
    import asyncio

    seen: dict = {}

    def fake_chat(user_message, max_iterations=100, cancellation_token=None, images=None):
        # 位置参数照抄真 `chat` 的签名：`arun` 是按位置转发的，写成 `**kw` 会假绿。
        seen.update(
            msg=user_message,
            max_iterations=max_iterations,
            cancellation_token=cancellation_token,
            images=images,
        )
        return "答案"

    monkeypatch.setattr(real_conv.agent, "chat", fake_chat)
    from agentao.cancellation import CancellationToken

    token = CancellationToken()
    out = asyncio.run(
        real_conv.agent.arun("问", cancellation_token=token, images=[{"data": "x"}])
    )
    assert out == "答案"
    assert seen["msg"] == "问"
    assert seen["cancellation_token"] is token
    assert seen["images"] == [{"data": "x"}]
    # 纯文本轮必须传 None（观澜 `turn()` 传的是 `images or None`，与 chat() 契约一致）。
    seen.clear()
    asyncio.run(real_conv.agent.arun("问", cancellation_token=token, images=None))
    assert seen["images"] is None


def test_cancelled_error_type_is_where_we_catch_it() -> None:
    """Web/IM 到处 `except AgentCancelledError`——它必须还在 `agentao.cancellation`。"""
    from agentao.cancellation import AgentCancelledError, CancellationToken

    token = CancellationToken()
    assert token.is_cancelled is False
    token.cancel("user-stop")
    assert token.is_cancelled is True and token.reason == "user-stop"
    assert issubclass(AgentCancelledError, Exception)


def test_stopped_turn_surfaces_as_agent_cancelled_error(real_conv, monkeypatch) -> None:
    """**真** `arun` 在停止时并不抛：`run_turn` 把 `AgentCancelledError` 吞成 `[Cancelled: …]`
    + `last_turn.status == "cancelled"` 返回。宿主的停止路径（Web stopped 帧、IM 停机静默、goal
    暂停）全按"抛 AgentCancelledError"写成，故 `turn()` 必须把它还原回来，且**不**记成 incomplete。

    猴补的是 `_chat_inner`（`run_turn` 包的那层），这样 `run_turn` 的异常映射与 `last_turn` 落值
    都是真的——替身 agent 天然"会抛"，正是它把这个缺口藏了起来。
    """
    import asyncio

    from agentao.cancellation import AgentCancelledError

    def inner(msg, max_iterations, token, images=None):
        token.cancel("user-stop")
        raise AgentCancelledError("user-stop")

    monkeypatch.setattr(real_conv.agent, "_chat_inner", inner)
    meta: dict = {}
    with pytest.raises(AgentCancelledError):
        asyncio.run(real_conv.turn("问", lambda _k, _d: None, meta))
    assert real_conv.agent.last_turn.status == "cancelled"  # 上游确实是"返回"而非"抛"
    assert "incomplete" not in meta  # 停止不是"没答出来"


# ── 持久化与恢复 ──────────────────────────────────────────────────────────────


def test_session_roundtrip_requires_project_root(real_kb: Path, real_conv) -> None:
    """0.5.x 的 sessions API **强制** `project_root`；存→列→读→删一圈都走真实现。"""
    from agentao.embedding import (
        delete_session,
        list_sessions,
        load_session,
        save_session,
    )

    messages = [
        {"role": "user", "content": "问"},
        {"role": "assistant", "content": "答"},
    ]
    save_session(
        messages, "contract-test-model", session_id="sess-1", project_root=real_kb
    )
    listed = list_sessions(real_kb)
    assert any(s.get("session_id") == "sess-1" for s in listed)
    loaded, model, _skills = load_session("sess-1", project_root=real_kb)
    assert [m["content"] for m in loaded] == ["问", "答"]
    assert model == "contract-test-model"
    # `project_root` 是关键字**必填**（0.5.x 强制）：漏了要立刻炸，不能悄悄落到 cwd 上。
    with pytest.raises(TypeError):
        load_session("sess-1")  # type: ignore[call-arg]
    assert delete_session("sess-1", real_kb) is True


def test_purge_clears_every_wire_carrier(real_kb: Path) -> None:
    """P4.23 §3.2 契约：清理必须覆盖 `WIRE_CARRIER_KEYS` 的**每一项**。

    这条是**防漏报**用的（漏清理是沉默的：正向用例全绿，只有真换模型时才炸）。上游新增一种
    wire 只需往那个元组加一项——若哪天我们改成自己抄字段清单，这条会立刻红。
    """
    from agentao.llm._stream_response import WIRE_CARRIER_KEYS

    from guanlan.web.chat_support import purge_model_specific

    assert WIRE_CARRIER_KEYS, "上游把载体键元组清空了？先看它改了什么"
    msg = {
        "role": "assistant",
        "content": "正文要留下",
        "reasoning_content": "该清",
        **{k: ["该清"] for k in WIRE_CARRIER_KEYS},
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "thought_signature": "该清",
                "function": {"name": "f", "arguments": "{}", "thought_signature": "该清"},
            }
        ],
    }
    removed = purge_model_specific([msg])
    # reasoning_content + 每个载体键 + 两级 thought_signature
    assert removed == 1 + len(WIRE_CARRIER_KEYS) + 2
    assert "reasoning_content" not in msg
    for key in WIRE_CARRIER_KEYS:
        assert key not in msg, f"载体键 {key} 没被清掉"
    assert "thought_signature" not in msg["tool_calls"][0]
    assert "thought_signature" not in msg["tool_calls"][0]["function"]
    # 普通正文与工具调用配对必须原样保留——清过头比不清更难查。
    assert msg["content"] == "正文要留下"
    assert msg["tool_calls"][0]["id"] == "call-1"
    assert msg["tool_calls"][0]["function"]["name"] == "f"


def test_restore_purges_before_handing_history_to_the_agent(real_kb: Path, monkeypatch) -> None:
    """恢复路径真的清了：盘上带推理数据的历史，恢复出来的 `agent.messages` 是干净的。

    观澜恢复**有意不回放盘上的 model**、一律绑当前进程模型，所以"换模型恢复"是常态——这正是
    必须清的原因（见 `purge_model_specific` 的 docstring）。
    """
    from agentao.embedding import save_session
    from agentao.llm._stream_response import WIRE_CARRIER_KEYS

    from guanlan.skill import SKILL_NAME
    from guanlan.web.conversation_store import ConversationStore

    dirty = [
        {"role": "user", "content": "问"},
        {
            "role": "assistant",
            "content": "答",
            "reasoning_content": "旧模型的推理",
            **{k: ["旧模型铸的"] for k in WIRE_CARRIER_KEYS},
        },
    ]
    cid = "11111111-2222-4333-8444-555555555555"  # 须是规范 uuid，否则 store 不认
    # `active_skills` 必须带 SKILL_NAME：restore 的闸②只认属于 Web 只读会话的条目
    # （决策P4.2-6/7），否则这份快照会被当成 agentao CLI 落的、直接 404。
    save_session(
        dirty, "别的模型", [SKILL_NAME], session_id=cid, project_root=real_kb
    )

    store = ConversationStore(real_kb, None, search_cache=CorpusCache())
    conv = None
    try:
        conv = store.restore(cid)  # `get` 只看内存；冷会话走 restore（就是清理发生的那条路）
        assert conv is not None, "会话没被恢复出来"
        assistant = [m for m in conv.agent.messages if m.get("role") == "assistant"][0]
        assert assistant["content"] == "答"  # 正文没被清过头
        assert "reasoning_content" not in assistant
        for key in WIRE_CARRIER_KEYS:
            assert key not in assistant, f"恢复后仍残留 {key}：换模型时会被 provider 拒掉"
    finally:
        if conv is not None:
            conv.close()


# ── 子 Agent（§2.1 / §3.4）────────────────────────────────────────────────────
#
# 这三条**必须用带 `.agentao/agents/*.md` 的知识库**跑：标准库里 `guanlan init` 不生成它，
# 没有 agent 定义就不会建 AgentToolWrapper，两条路径全都跑不到——绿了也说明不了任何事。


@pytest.fixture
def kb_with_agent(real_kb: Path) -> Path:
    """在真知识库里放一份项目级 agent 定义。"""
    agents = real_kb / ".agentao" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "reviewer.md").write_text(
        "---\nname: reviewer\ndescription: 复核页面\n---\n你是复核者。\n", encoding="utf-8"
    )
    return real_kb


def test_bg_store_none_disables_background_but_not_the_subagent(kb_with_agent: Path) -> None:
    """`bg_store=None` **只关后台面**，前台子 Agent 照常注册（P4.23 §3.4 的核心事实）。

    这条用例存在的理由是一次真实的误判：先前以为传 `bg_store=None` 就等于"观澜不用子
    Agent"，于是认为 `guanlan_search` 的工具继承问题会自动消失。实际上 agent 工具照常注册、
    前台可用——下面这条 `agent_reviewer is not None` 就是那个误判的反例。
    """
    from guanlan.web.conversation import Conversation

    conv = Conversation("cid-sub", kb_with_agent, None, persist=False,
                        search_cache=CorpusCache())
    try:
        agent = conv.agent
        assert agent.bg_store is None
        assert len(agent.agent_manager.definitions) == 1  # 定义确实被发现了
        tool = agent.tools.get("agent_reviewer")
        assert tool is not None, "前台子 Agent 工具应当照常注册"
        # 后台面确实关了：参数 schema 里没有 run_in_background，也没有配套的查询工具。
        assert "run_in_background" not in (tool.parameters.get("properties") or {})
        with pytest.raises(KeyError):
            agent.tools.get("check_background_agent")
    finally:
        conv.close()


def test_guanlan_search_declares_itself_copyable_to_subagents(real_kb: Path) -> None:
    """§2.1：0.4.24 起不声明就不进子 Agent，且声明**必须是 property**（方法会被判为未声明）。"""
    from guanlan.web.chat_support import make_guanlan_search_tool

    tool = make_guanlan_search_tool(CorpusCache(), wiki=real_kb / "wiki")
    declared = tool.copies_to_subagents
    assert declared is True
    # 绑定方法恒真 → 上游把"可调用"专门判为**未声明**。写成方法会静默失效，故在此钉死。
    assert not callable(declared)


def test_subagent_copy_satisfies_the_runtime_checks(real_kb: Path) -> None:
    """副本要过上游那三关：不是同一实例、名字不变、可浅拷贝（且共享 cache 是安全的）。"""
    from agentao.agents.tools._wrapper import _copy_declared_host_tool

    from guanlan.web.chat_support import make_guanlan_search_tool

    cache = CorpusCache()
    tool = make_guanlan_search_tool(cache, wiki=real_kb / "wiki")

    plain = copy.copy(tool)
    assert plain is not tool and plain.name == tool.name
    assert plain._search_cache is cache  # 浅拷贝共享 cache——正是我们要的，且 cache 自带锁

    # 直接走上游那个决定"给不给子 Agent"的函数：它返回 None 就是没给。
    copied = _copy_declared_host_tool(tool, tool.name, "reviewer")
    assert copied is not None, "上游判定不给子 Agent——声明没生效"
    assert copied is not tool and copied.name == tool.name


def test_an_undeclared_host_tool_is_still_left_out(real_kb: Path) -> None:
    """对照组：没声明的宿主工具**确实**进不去——证明上面那条不是恒真。

    缺这条，`test_subagent_copy_satisfies_the_runtime_checks` 就可能在"上游根本没在看声明"
    的情况下照样绿（漏报）。
    """
    from agentao.agents.tools._wrapper import _copy_declared_host_tool
    from agentao.tools.base import Tool

    from guanlan.web.chat_support import make_guanlan_search_tool

    tool = make_guanlan_search_tool(CorpusCache(), wiki=real_kb / "wiki")

    # 同一个工具类、只把声明回落到 `Tool` 基类的默认（False）——走的是上游"未声明、静默不给"
    # 那条路。**不能**用一个没有该属性的裸类：那会走"读声明抛 AttributeError"的另一条拒绝路径，
    # 照样返回 None，对照组就不是在对照"声明"本身了。
    undeclared_cls = type(
        "_Undeclared", (type(tool),), {"copies_to_subagents": Tool.copies_to_subagents}
    )
    undeclared = undeclared_cls()
    assert undeclared.copies_to_subagents is False
    assert _copy_declared_host_tool(undeclared, tool.name, "reviewer") is None


# ── P4.26 子 Agent 进展帧（docs/P4.26-Web子Agent进展跟踪.md §5）────────────────────
#
# 这几条都走**观澜自己的构造路径**（真 Conversation、真 transport 旁听口、真 wrapper），只把子 Agent
# 的 `chat()` 或最底层的 `chat_stream` 换掉。前提是 agentao 0.5.17 的 `child_task_id`（#578）。


def _capture_subagent(conv) -> tuple[list, list]:
    """装两路记录：观澜发出的 `subagent` 帧，与 transport 上的原始子 Agent 事件（看上游真给了什么）。"""
    from agentao.transport import EventType

    frames: list = []
    raw: list = []
    conv._emit = lambda kind, data: frames.append(data) if kind == "subagent" else None
    watched = {EventType.AGENT_START, EventType.AGENT_END, EventType.TOOL_START}
    conv.agent.transport.subscribe(
        lambda e: raw.append((e.type.value, dict(e.data or {}))) if e.type in watched else None
    )
    return frames, raw


def _patch_child_chat(monkeypatch, *, last_turn=None, raises: BaseException | None = None) -> None:
    """子 Agent 的 `chat()`：经它自己的 transport 发一次工具开始（走上游真转发器），再按参数收尾。"""
    from agentao.agent import Agentao
    from agentao.transport import AgentEvent, EventType

    def chat(self, *args, **kwargs):
        self.transport.emit(AgentEvent(EventType.TURN_START))
        self.transport.emit(AgentEvent(EventType.TOOL_START, {"tool": "read_file", "call_id": "c1", "args": {}}))
        if raises is not None:
            raise raises
        self._last_turn_outcome = last_turn
        return "子答"

    monkeypatch.setattr(Agentao, "chat", chat)


@pytest.fixture
def conv_with_agent(kb_with_agent: Path):
    from guanlan.web.conversation import Conversation

    conv = Conversation("cid-p426", kb_with_agent, None, persist=False, search_cache=CorpusCache())
    try:
        yield conv
    finally:
        conv._emit = None
        conv.close()


@pytest.mark.parametrize("outcome, state", [
    ("ok", "completed"), ("raise", "failed"), ("incomplete", "failed"), ("cancel", "cancelled"),
])
def test_subagent_run_projects_to_one_id_and_whitelisted_frames(
    conv_with_agent, monkeypatch, outcome, state,
) -> None:
    """成功 / 抛异常 / 未完成 / 取消各一次：开始与结束恰好各一次、带同一个 `child_task_id`，子工具帧也带它；
    `state` 落在三值词表；未完成路径上游 `error` 是说明原文（钉住「`error` 不可当类型用」，决策P4.26-4）。"""
    from agentao.cancellation import AgentCancelledError
    from agentao.outcome import TurnOutcome

    kw: dict = {}
    if outcome == "raise":
        kw["raises"] = RuntimeError("boom")
    elif outcome == "cancel":
        kw["raises"] = AgentCancelledError("user-cancel")
    elif outcome == "incomplete":
        kw["last_turn"] = TurnOutcome(text="", status="ok", incomplete_reason="max_iterations", tool_count=1)
    _patch_child_chat(monkeypatch, **kw)
    frames, raw = _capture_subagent(conv_with_agent)
    wrapper = conv_with_agent.agent.tools.get("agent_reviewer")

    if "raises" in kw:
        with pytest.raises(type(kw["raises"])):
            wrapper.execute(task="复核")
    else:
        wrapper.execute(task="复核")

    assert [f["phase"] for f in frames] == ["start", "tool", "end"]
    assert len({f["id"] for f in frames}) == 1 and frames[0]["id"]
    assert frames[0]["agent"] == "reviewer" and isinstance(frames[0]["max_turns"], int)
    assert frames[1]["turn"] == 1 and frames[1]["max_turns"] == frames[0]["max_turns"]  # 标签 n/max 与 max_turns 一致
    assert frames[1]["tool"] == "read_file"
    assert frames[2]["state"] == state
    # 上游真给的载荷：我们依赖的键都在；丢弃的 task / error 确实存在（不是因为上游没给才「没上线」）。
    start = next(d for k, d in raw if k == "agent_start")
    end = next(d for k, d in raw if k == "agent_end")
    assert {"agent", "max_turns", "task", "child_task_id"} <= set(start)
    assert {"agent", "state", "error", "child_task_id"} <= set(end)
    assert sum(1 for k, _ in raw if k == "agent_end") == 1
    if outcome == "incomplete":
        assert isinstance(end["error"], str) and " " in end["error"]  # 说明原文，不是异常类名
    if outcome == "raise":
        assert end["error"] == "RuntimeError"


def test_two_runs_of_one_subagent_get_different_ids(conv_with_agent, monkeypatch) -> None:
    """连续两次运行同一子 Agent，ID 不同——前端按 ID 配对的前提（P4.26 §2.2）。"""
    _patch_child_chat(monkeypatch)
    frames, _ = _capture_subagent(conv_with_agent)
    wrapper = conv_with_agent.agent.tools.get("agent_reviewer")
    wrapper.execute(task="一")
    wrapper.execute(task="二")
    starts = [f["id"] for f in frames if f["phase"] == "start"]
    assert len(starts) == 2 and starts[0] != starts[1]


def test_parent_tool_start_carries_no_child_task_id(conv_with_agent, monkeypatch) -> None:
    """全链路（真父 `chat` → 真执行器 → 真 wrapper → 真子 Agent → 真转发器，只换 `chat_stream`）：
    父 Agent 自己调 `agent_reviewer` 的 TOOL_START **不带** `child_task_id`、不出帧；子 Agent 的工具带、出帧。
    这是「看带不带 ID 判是否子 Agent 事件」的前提（P4.26 §2.1）。"""
    from types import SimpleNamespace

    from agentao.llm.client import LLMClient

    def call(name, args):
        return SimpleNamespace(id=f"call_{name}", type="function",
                               function=SimpleNamespace(name=name, arguments=args))

    script = [
        [call("agent_reviewer", '{"task": "复核 index"}')],  # 父：派子 Agent
        [call("read_file", '{"file_path": "wiki/index.md"}')],  # 子：读一页
        None,  # 子：答
        None,  # 父：答
    ]

    def fake_chat_stream(
        self,
        messages,
        tools=None,
        max_tokens=None,
        on_text_chunk=None,
        cancellation_token=None,
        *,
        cache_boundary=None,
        on_retry=None,
        on_reasoning_chunk=None,
    ):
        tool_calls = script.pop(0)
        content = None if tool_calls else "答"
        if content:
            on_text_chunk(content)
        message = SimpleNamespace(role="assistant", content=content, tool_calls=tool_calls,
                                  reasoning_content=None)
        finish = "tool_calls" if tool_calls else "stop"
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish, message=message)], usage=None)

    monkeypatch.setattr(LLMClient, "chat_stream", fake_chat_stream)
    frames, raw = _capture_subagent(conv_with_agent)
    conv_with_agent.agent.chat("问")

    assert script == [], "脚本没走完：链路没按预期展开"
    tool_starts = [d for k, d in raw if k == "tool_start"]
    parent_own = [d for d in tool_starts if d.get("tool") == "agent_reviewer"]
    assert parent_own and all("child_task_id" not in d for d in parent_own)
    child = [d for d in tool_starts if "child_task_id" in d]
    assert child and child[0]["tool"].endswith(" read_file")
    assert [f["phase"] for f in frames] == ["start", "tool", "end"]
    assert frames[1]["tool"] == "read_file" and frames[2]["state"] == "completed"
    assert {f["id"] for f in frames} == {child[0]["child_task_id"]}


def test_skill_loaded_note_is_a_whole_reminder_user_message(real_kb, monkeypatch) -> None:
    """0.5.18（上游 #552）：激活技能的正文以一条 user 消息入史，**整条**包在 <system-reminder> 里。

    Web 恢复会话时据「剥掉提醒后为空 ⇒ 不是用户说的话」不计轮次、不取标题、回放跳过
    （`chat_support._message_text`）。上游若改成不整条包裹，这条先红，免得每个会话恢复后轮次悄悄多 1。
    """
    from types import SimpleNamespace

    from agentao.llm.client import LLMClient

    from guanlan.skill import SKILL_NAME
    from guanlan.web.chat_support import _message_text
    from guanlan.web.conversation import Conversation

    def fake_chat_stream(self, messages, tools=None, max_tokens=None, on_text_chunk=None,
                         cancellation_token=None, *, cache_boundary=None, on_retry=None,
                         on_reasoning_chunk=None):
        on_text_chunk("答")
        message = SimpleNamespace(role="assistant", content="答", tool_calls=None, reasoning_content=None)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=message)], usage=None)

    monkeypatch.setattr(LLMClient, "chat_stream", fake_chat_stream)
    # 技能须真能被发现，激活才会入史：不靠本机 ~/.agentao 是否装过（CI 上没有），走库内 `<wd>/skills/`。
    import shutil

    shutil.copytree(Path(__file__).resolve().parent.parent / "skills" / SKILL_NAME,
                    real_kb / "skills" / SKILL_NAME)
    conv = Conversation("cid-note", real_kb, None, persist=False, search_cache=CorpusCache())
    try:
        conv.agent.chat("第一问")
        conv.agent.chat("第二问")
        users = [m.get("content") for m in conv.agent.messages if m.get("role") == "user"]
    finally:
        conv.close()
    notes = [c for c in users if isinstance(c, str) and "Skill loaded:" in c]
    assert notes, "0.5.18 起该有一条 Skill loaded 入史；没有说明上游又改了入史方式"
    assert all(_message_text(c) == "" for c in notes)
    assert [t for c in users if (t := _message_text(c))] == ["第一问", "第二问"]


# ── 内部依赖面（§3.3：收敛前先钉死现状）──────────────────────────────────────


def test_private_agentao_imports_we_depend_on_still_resolve() -> None:
    """几处**私有**依赖：都带 docstring 说明理由，但上游改名时必须立刻有人知道。"""
    from agentao._env import safe_load_dotenv  # noqa: F401  runtime.drop_poisoned_api_keys
    from agentao.llm._stream_response import WIRE_CARRIER_KEYS  # noqa: F401
    from agentao.runtime.model import purge_thinking_artifacts  # noqa: F401
    from agentao.cli.run import _parse_spec_text  # noqa: F401  runtime.run_spec_text 的契约用例


def test_stdin_run_spec_reaches_agentao_verbatim() -> None:
    """`runtime.run_spec_text` 喂给 `agentao run` 的 stdin spec，经**上游自己的**解析与模板渲染后逐字不变。

    观澜不再走 `--prompt`（ingest 名录会超 Linux argv 单串上限）。上游若改了 spec 解析器（换 YAML 库、
    对无参数 spec 也做 Jinja 渲染、收紧字段），这里第一个红。
    """
    from agentao.cli.run import _parse_spec_text
    from agentao.cli.run_template import render_spec

    from guanlan.runtime import run_spec_text

    prompt = "中文 😀 {{ x }} {% if %} \x85 \u2028 \x9f \ufeff 引号\" 换行\n" + "名录" * 1000
    spec = render_spec(_parse_spec_text(run_spec_text(prompt), source="<stdin>"), {})
    assert spec.prompt == prompt


def test_stdin_run_spec_instructions_reach_agentao_verbatim() -> None:
    """P5.5：spec 的 `instructions` 经上游解析后逐字不变，且仍是 agentao 送进 `project_instructions` 的字段。"""
    import inspect

    from agentao.cli import run as run_mod
    from agentao.cli.run import _parse_spec_text
    from agentao.cli.run_template import render_spec

    from guanlan.runtime import run_spec_text

    ins = "# 库规约 {{ x }} 😀 \x85\n## 提问者画像\n画像正文"
    spec = render_spec(_parse_spec_text(run_spec_text("q", ins), source="<stdin>"), {})
    assert spec.instructions == ins
    # 上游若不再把 instructions 接到 project_instructions，画像会悄悄不进系统提示。
    assert 'factory_kwargs["project_instructions"] = spec.instructions' in inspect.getsource(run_mod)


def test_load_project_instructions_is_public_and_falls_back(tmp_path) -> None:
    """P5.5 用 agentao 导出的 `load_project_instructions` 拼项目指令：AGENTAO.md 优先、AGENTS.md 回退、去 frontmatter。"""
    from agentao.prompts import load_project_instructions

    assert load_project_instructions(tmp_path) is None
    (tmp_path / "AGENTS.md").write_text("agents", encoding="utf-8")
    assert load_project_instructions(tmp_path).strip() == "agents"
    (tmp_path / "AGENTAO.md").write_text("---\nx: 1\n---\nagentao", encoding="utf-8")
    assert load_project_instructions(tmp_path).strip() == "agentao"


def test_transport_callbacks_reach_the_conversation(real_conv, monkeypatch) -> None:
    """正文 token、确认、提问三类回调都经公开的 `SdkTransport(...)` 接到会话；提问的结构化提示不丢。"""
    from agentao.transport import AgentEvent, EventType

    frames: list = []
    asked: list = []

    def fake_interaction(kind, event, envelope):
        asked.append((kind, event, envelope))
        return "answered", "乙"

    monkeypatch.setattr(real_conv, "_run_interaction", fake_interaction)
    real_conv._emit = lambda kind, data: frames.append((kind, data))
    transport = real_conv.agent.transport
    try:
        transport.emit(AgentEvent(EventType.LLM_TEXT, {"chunk": "正文"}))
        answer = transport.ask_user(
            "选哪个", header="标题", options=["甲", "乙"], multiple=True, allow_custom=False
        )
    finally:
        real_conv._emit = None
    assert [f for f in frames if f[0] == "token"] == [("token", "正文")]
    assert answer == "乙"
    kind, event, env = asked[0]
    assert (kind, event) == ("ask", "ask_request")
    assert (env["question"], env["header"], env["options"], env["multiple"], env["allow_custom"]) == (
        "选哪个", "标题", ["甲", "乙"], True, False,
    )
    assert transport._confirm_tool == real_conv._confirm_tool_cb


def test_context_usage_has_the_fields_the_web_shows(real_conv) -> None:
    """`/context` `/status` 直接转发 `get_context_usage()`：前端读的键都在，待办计入 tail。"""
    empty = real_conv.info()["context"]
    assert empty["estimated_tokens"] == 0
    assert set(empty["token_breakdown"].values()) == {0}

    real_conv.agent.messages.append({"role": "user", "content": "你好"})
    # tail 是否已有内容取决于本机装没装技能（CI 没装），故比较加待办前后的差，不断言初值。
    tail_before = real_conv.info()["context"]["token_breakdown"]["tail"]
    real_conv.agent.todo_tool.execute(todos=[{"content": "核对来源", "status": "pending"}])
    usage = real_conv.info()["context"]
    assert usage["max_tokens"] > 0 and usage["usage_percent"] >= 0
    bd = usage["token_breakdown"]
    assert bd["system"] > 0 and bd["messages"] > 0 and bd["tail"] > tail_before and bd["tools"] > 0
    assert bd["total"] == bd["system"] + bd["messages"] + bd["tail"] + bd["tools"]


def test_filesystem_protocol_is_publicly_exported() -> None:
    """§3.3 计划把 `FileSystem` 类型改从公开的 `host.protocols` 取——先确认它真在那儿。"""
    from agentao.capabilities.filesystem import FileSystem as PrivateFS
    from agentao.host.protocols import FileSystem as PublicFS

    assert PublicFS is PrivateFS  # 同一个对象：换 import 路径是零风险的纯收敛


def test_api_format_env_knob_is_read_by_the_factory() -> None:
    """§4：原生协议靠 `{PROVIDER}_API_FORMAT` 选，观澜不必自己实现协议适配。"""
    from agentao.llm._api_format import DEFAULT_API_FORMAT, resolve_api_format

    assert DEFAULT_API_FORMAT == "openai-completions"  # 不设就还是老协议
    assert resolve_api_format("openai-responses") == "openai-responses"
    assert resolve_api_format("anthropic-messages") == "anthropic-messages"
    assert resolve_api_format(None) == DEFAULT_API_FORMAT


def test_python_floor_unchanged() -> None:
    """0.5.x 没有抬 Python 下限——观澜仍声明 >=3.10，别跟着漂。"""
    import sys

    assert sys.version_info >= (3, 10)
    root = Path(__file__).resolve().parent.parent
    assert 'requires-python = ">=3.10"' in (root / "pyproject.toml").read_text("utf-8")


# ── 远端技能的受闸确认（P4.24 附录 B，agentao 0.5.10）──────────────────────────────
#
# 上游约定：runner 在 `gated(note)` 里**同一线程同步**调 `transport.confirm_tool`，宿主据
# `gate_note()` 认出这是一次「只能现在问人、不得由常设授权代答、答复不授予本次之外任何东西」的确认。
# 以下用例走真 compat transport（`real_conv.agent.transport`），只模拟 runner 那层 `gated()`。


def _confirm_in_thread(transport, note):
    """在**新线程**里模拟 runner：`gated(note)` 内调 `confirm_tool`。gate_note 是线程局部的，
    故 gated 必须与 confirm_tool 在同一线程——与 tool_runner 的真实调用形状一致。"""
    import threading

    from agentao.transport.confirmation import gated

    out: dict = {}

    def run():
        with gated(note):
            out["result"] = transport.confirm_tool("activate_skill", "desc", {"name": "x"})

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, out


def test_gate_note_primitive_is_thread_local() -> None:
    from agentao.transport import gate_note
    from agentao.transport.confirmation import gated

    assert gate_note() is None
    with gated("note-1"):
        assert gate_note() == "note-1"
    assert gate_note() is None


def test_auto_mode_still_waives_ungated_confirmations(real_conv) -> None:
    """对照组：非受闸确认在 auto 下照旧静默放行（P4.15 行为不变）。"""
    real_conv._confirm_mode = "auto"
    th, out = _confirm_in_thread(real_conv.agent.transport, None)
    th.join(5)
    assert out["result"] is True


def test_gated_confirmation_is_denied_at_once_without_a_confirm_ui(real_conv) -> None:
    """IM（confirm_ui=False）：受闸确认无人可答——即便会话在 auto 也**立即**拒，不等超时。"""
    real_conv._confirm_mode = "auto"
    real_conv._confirm_ui = False
    th, out = _confirm_in_thread(real_conv.agent.transport, "consent to remote skill")
    th.join(5)
    assert not th.is_alive() and out["result"] is False


def _capture_request(real_conv):
    import threading

    seen: dict = {}
    got = threading.Event()

    def emit(kind, data):
        if kind == "confirm_request":
            seen.update(data)
            got.set()

    real_conv._emit = emit
    real_conv._confirm_timeout = 5
    return seen, got


def test_gated_confirmation_asks_even_in_auto_mode(real_conv) -> None:
    """auto 捷径对受闸确认不生效：必弹，且帧里带 gated + 说明（前端据它不出「本会话起自动放行」）。"""
    real_conv._confirm_mode = "auto"
    seen, got = _capture_request(real_conv)
    th, out = _confirm_in_thread(real_conv.agent.transport, "consent to remote skill")
    assert got.wait(5), "受闸确认在 auto 模式下被静默放行了"
    assert seen["gated"] is True and seen["gate_note"] == "consent to remote skill"
    assert real_conv.resolve_confirm(seen["interaction_id"], "deny")
    th.join(5)
    assert out["result"] is False


@pytest.mark.parametrize("gated_note, mode_after", [("consent", "ask"), (None, "auto")])
def test_allow_session_only_flips_mode_for_ungated_confirmations(
    real_conv, gated_note, mode_after
) -> None:
    """受闸确认上的 allow_session 只放行**这一次**、confirm_mode 不变（后端闸，不靠前端藏按钮）；
    非受闸确认上照旧翻 auto（对照组）。"""
    real_conv._confirm_mode = "ask"
    seen, got = _capture_request(real_conv)
    th, out = _confirm_in_thread(real_conv.agent.transport, gated_note)
    assert got.wait(5)
    assert real_conv.resolve_confirm(seen["interaction_id"], "allow_session")
    th.join(5)
    assert out["result"] is True
    assert real_conv.confirm_mode == mode_after


def test_new_mcp_resource_and_skill_tools_are_read_only() -> None:
    """0.5.10 新增的四个工具只在某个 server 声明 resources/skills 时才注册，`real_conv` 里没有它们，
    故 `test_static_fallback_agrees_with_real_is_read_only` 覆盖不到——这里直接按类核对。"""
    from agentao.mcp.resource_tools import (
        ListMcpResourcesTool,
        ListMcpResourceTemplatesTool,
        ReadMcpResourceTool,
    )
    from agentao.mcp.skill_tools import ReadSkillFileTool

    from guanlan.web.chat_support import _READ_TOOL_NAMES

    tools = [
        ListMcpResourcesTool(None),
        ListMcpResourceTemplatesTool(None),
        ReadMcpResourceTool(None),
        ReadSkillFileTool(None),
    ]
    for tool in tools:
        assert tool.is_read_only is True, tool.name
        assert tool.name in _READ_TOOL_NAMES, tool.name


# ── P4.29 /model：真 agentao 上的跨 provider 切换 ─────────────────────────────────


def test_model_switch_reconfigures_real_llm_client(real_conv, monkeypatch) -> None:
    """`Conversation.set_model` 走真 `set_provider`：model / 端点 / wire 都换到目标 provider 块，
    并发 MODEL_CHANGED（payload 不含 key）。假 agent 测不到上游签名与重配语义的漂移。"""
    from agentao.transport import EventType

    monkeypatch.setenv("ALPHA_API_KEY", "sk-contract-alpha")
    monkeypatch.setenv("ALPHA_BASE_URL", "http://127.0.0.1:2/v1")
    monkeypatch.setenv("ALPHA_API_FORMAT", "anthropic-messages")
    monkeypatch.delenv("OPENAI_API_FORMAT", raising=False)  # 不吃开发机环境里的 wire 设置
    agent = real_conv.agent
    seen: list = []
    unsubscribe = agent.transport.subscribe(seen.append)
    try:
        real_conv._apply_mode("workspace-write")
        out = real_conv.set_model("alpha/alpha-model-1")
    finally:
        unsubscribe()
    assert out == {"provider": "alpha", "model": "alpha-model-1"}
    assert agent.get_current_model() == "alpha-model-1"
    assert str(agent.llm.base_url).rstrip("/") == "http://127.0.0.1:2/v1"
    assert agent.llm.api_format == "anthropic-messages"
    changes = [e.data for e in seen if e.type == EventType.MODEL_CHANGED]
    assert changes and changes[-1]["new_model"] == "alpha-model-1"
    assert "sk-contract-alpha" not in repr(changes)

    # 切回原 provider 块：未设 _API_FORMAT = 默认 wire（不是沿用 anthropic），端点也随之换回。
    real_conv.set_model("openai/contract-test-model")
    assert agent.llm.api_format == "openai-completions"
    assert str(agent.llm.base_url).rstrip("/") == "http://127.0.0.1:1"

    # 仅给 provider：取该块的 `{P}_MODEL`。
    monkeypatch.setenv("ALPHA_MODEL", "alpha-default")
    assert real_conv.set_model("alpha") == {"provider": "alpha", "model": "alpha-default"}
    assert agent.get_current_model() == "alpha-default"
    assert agent.llm.api_format == "anthropic-messages"


def test_model_switch_refused_on_read_only_real_conv(real_conv) -> None:
    before = real_conv.agent.get_current_model()
    with pytest.raises(PermissionError):
        real_conv.set_model("openai/other")
    assert real_conv.agent.get_current_model() == before


def test_web_fetch_fallback_seams_exist():
    """P4.31 网址导入在 403 后复用 agentao web_fetch 的后备（决策P4.31-14）：这三个私有接缝变了要第一时间知道。"""
    import inspect

    import agentao.tools.web as web

    mode, retired = web._read_fallback_setting()
    assert isinstance(mode, str)
    sig = inspect.signature(web._render_with_playwright)
    assert "allow_networks" in sig.parameters and inspect.iscoroutinefunction(web._render_with_playwright)
    assert inspect.iscoroutinefunction(web._fetch_via_jina)
    # 地址与主机名检查复用 agentao 的 url_policy（同一口径，§3）
    import ipaddress

    from agentao.security import url_policy

    assert url_policy._is_disallowed(ipaddress.ip_address("169.254.169.254"), ())
    assert "metadata.google.internal" in url_policy._LOCAL_HOSTNAMES
    assert ".internal" in url_policy._LOCAL_HOST_SUFFIXES


def test_guanlan_parses_web_fetch_settings_like_agentao(monkeypatch, tmp_path):
    """网址导入按 agentao 的规则自己解析这两个配置（为了能读 `<库>/.env`）：与 agentao 的解析逐项对照。"""
    import agentao.tools.web as web
    from agentao.security.url_policy import read_allow_cidrs_setting

    from guanlan import fetch

    monkeypatch.chdir(tmp_path)
    for raw in ["", "none", "playwright", "JINA", " jina ", "deepseek", " DeepSeek ", "crawl4ai", "bogus"]:
        monkeypatch.setenv("AGENTAO_WEB_FETCH_FALLBACK", raw)
        mode, _ = web._read_fallback_setting()
        assert fetch.fallback_mode(None) == mode, raw
    for raw in ["", "198.18.0.0/15", "10.0.0.0/8, 192.168.1.5", "10.0.0.0/8\tbad 172.16.0.0/12", "::1/128"]:
        monkeypatch.setenv("AGENTAO_WEB_FETCH_ALLOW_CIDRS", raw)
        assert tuple(fetch.allow_networks(None)) == tuple(dict.fromkeys(read_allow_cidrs_setting())), raw


def test_deepseek_fetch_fallback_seam():
    """网址导入的 deepseek 后备（决策P4.31-14，agentao 0.5.22）用到的私有接缝：函数签名、URL 上限、官方 base URL 判定。"""
    import inspect

    import agentao.tools.web as web

    assert list(inspect.signature(web._fetch_via_deepseek).parameters) == ["url", "api_key"]
    assert inspect.iscoroutinefunction(web._fetch_via_deepseek)
    assert web._DEEPSEEK_FETCH_MAX_URL_CHARS == 8192
    assert web._is_official_deepseek_base_url("https://api.deepseek.com")
    assert web._is_official_deepseek_base_url("https://api.deepseek.com/v1")
    for bad in (None, "", "http://api.deepseek.com", "https://gateway.example.com/deepseek", "https://u:p@api.deepseek.com"):
        assert not web._is_official_deepseek_base_url(bad), bad


# ───────── P5.5.2 Web 问答画像：运行期改 `agent.project_instructions` 下一轮即生效（决策W6）─────────


def test_profile_toggle_changes_the_next_turns_system_message(real_kb: Path, tmp_path_factory, monkeypatch) -> None:
    """`/profile off|on` 只改 `agent.project_instructions`。这条锁住它依赖的上游行为：**真实**多轮里，
    改属性后下一轮**实际发出的** system 消息随之变化。只调 `_build_system_prompt()` 不够——上游已有按
    脏标记跳过重建的逻辑，若扩展到跨轮，直接调函数仍会绿、开关却静默失效。
    """
    from types import SimpleNamespace

    from guanlan.web.conversation import Conversation
    from guanlan.web.profile import ProfileSource

    prof = tmp_path_factory.mktemp("outside") / "USER.md"
    prof.write_text("## 回答方式\n画像标记词-甲乙丙", encoding="utf-8")
    conv = Conversation(
        "profile-cid", real_kb, None, persist=False, profile=ProfileSource(prof)
    )
    systems: list[str] = []

    def fake_chat_stream(
        messages,
        tools=None,
        max_tokens=None,
        on_text_chunk=None,
        cancellation_token=None,
        *,
        cache_boundary=None,
        on_retry=None,
        on_reasoning_chunk=None,
    ):
        systems.append(next(m["content"] for m in messages if m["role"] == "system"))
        on_text_chunk("答")
        message = SimpleNamespace(role="assistant", content="答", tool_calls=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=message)], usage=None
        )

    try:
        monkeypatch.setattr(conv.agent.llm, "chat_stream", fake_chat_stream)
        conv.agent.chat("第一问")
        conv.set_profile_enabled(False)
        conv.agent.chat("第二问")
        conv.set_profile_enabled(True)
        conv.agent.chat("第三问")
    finally:
        conv.close()

    assert len(systems) == 3
    project_text = (real_kb / "AGENTAO.md").read_text(encoding="utf-8")
    first_line = next(ln for ln in project_text.splitlines() if ln.strip() and not ln.startswith("---"))
    assert "画像标记词-甲乙丙" in systems[0] and "=== Project Instructions ===" in systems[0]
    assert "画像标记词-甲乙丙" not in systems[1]
    assert first_line in systems[1]  # 关掉画像后库规约仍在（base = agentao 自己的读法）
    assert "画像标记词-甲乙丙" in systems[2]


def test_model_switch_keeps_profile(real_kb: Path, tmp_path_factory) -> None:
    """P5.5.2 §4：`/model` 走 agentao 的 `set_provider`，不得丢掉经 `project_instructions` 注入的画像。"""
    from guanlan.web.conversation import Conversation
    from guanlan.web.profile import ProfileSource

    prof = tmp_path_factory.mktemp("outside") / "USER.md"
    prof.write_text("画像标记词-丁", encoding="utf-8")
    conv = Conversation(
        "model-cid", real_kb, None, persist=False, mode="workspace-write", profile=ProfileSource(prof)
    )
    try:
        before = conv.agent.project_instructions
        assert "画像标记词-丁" in before
        conv.set_model("openai/another-model")
        assert conv.agent.get_current_model() == "another-model"
        assert conv.agent.project_instructions == before
        assert "画像标记词-丁" in conv.agent._build_system_prompt()
    finally:
        conv.close()


# ── P4.37 后台子 Agent（`--background-agents`）────────────────────────────────
#
# 同样必须用带 agent 定义的库。离线死端点：子 Agent 的模型请求会立刻 ECONNREFUSED，所以这里只钉
# 构造期接线、确认被拒、取消与计数这几条宿主依赖的契约；子 Agent 真写文件的路径靠实机验收（§5.4）。


@pytest.fixture
def bg_conv(kb_with_agent: Path):
    from guanlan.web.conversation import Conversation

    conv = Conversation("cid-bg", kb_with_agent, None, persist=False, mode="workspace-write",
                        search_cache=CorpusCache(), background_agents=2)
    try:
        yield conv
    finally:
        conv.close()


def test_background_agents_opens_the_background_surface(bg_conv) -> None:
    """开时：`agent_*` 带 `run_in_background`，查询/取消工具已注册，store 就是宿主建的那一个。"""
    agent = bg_conv.agent
    assert agent.bg_store is bg_conv._bg_store
    assert agent.bg_store.max_concurrent == 2
    tool = agent.tools.get("agent_reviewer")
    assert "run_in_background" in (tool.parameters.get("properties") or {})
    assert agent.tools.get("check_background_agent") is not None
    assert agent.tools.get("cancel_background_agent") is not None


def test_background_child_inherits_host_filesystem_and_refuses_confirmation(bg_conv) -> None:
    """后台子 Agent 的写经宿主 PolicyFileSystem（不可变判定、写日志都在）；需确认的调用一律拒绝、不回调宿主。"""
    tool = bg_conv.agent.tools.get("agent_reviewer")
    assert tool._filesystem is bg_conv._policy_fs
    assert tool._bg_store is bg_conv._bg_store
    transport = tool._child_transport(True, 10)  # suppress_output=True 即后台子 Agent 的 transport
    assert transport.confirm_tool("write_file", "", {}) is False


def test_background_launch_counts_then_cancel_settles(bg_conv) -> None:
    """真启动一个后台任务：计数为 1；宿主逐个 cancel 后转入终态、计数归零（屏障依赖的契约）。"""
    store = bg_conv._bg_store
    tool = bg_conv.agent.tools.get("agent_reviewer")
    msg = tool.execute(task="复核一页", run_in_background=True)
    assert "started" in msg
    (rec,) = store.list_current()
    assert store.count_in_flight() == 1
    # P4.37 §3.1：relay 开着；后台启动的 spawned 事件（带 parent_task_id = 任务 ID）已经把子会话登记进来，
    # 之后子 Agent 的工具事件才能按会话归到这个任务名下。
    assert bg_conv.agent._relay_subagent_events is True
    assert rec["id"] in bg_conv._bg_child_sessions.values()
    bg_conv._cancel_background()
    done = store.wait_until_settled(rec["id"], timeout=20)
    assert done is not None and done["status"] in ("cancelled", "failed")
    assert store.count_in_flight() == 0


# ── 项目信任门（agentao ≥0.5.27，见 guanlan/kbtrust.py）──────────────────────────────


def test_kb_trust_names_the_kb_as_a_trusted_root(tmp_path: Path) -> None:
    """观澜依赖的三件事：`resolve_project_root(explicit=True)` 原样用库目录（不按 `.git` 往上找）、
    `decide(mode="trusted")` 不读写信任记录即判信任、`session_env` 叠库的 `.env` 而不写 `os.environ`。"""
    import os

    from guanlan.kbtrust import kb_session_env, kb_trust

    (tmp_path / ".git").mkdir()
    kb = tmp_path / "kbs" / "demo"
    kb.mkdir(parents=True)
    (kb / ".env").write_text("GUANLAN_CONTRACT_PROBE=kb\n", encoding="utf-8")
    decision = kb_trust(kb)
    assert decision.trusted
    assert Path(decision.project_root) == kb.resolve()
    assert kb_session_env(kb)["GUANLAN_CONTRACT_PROBE"] == "kb"
    assert "GUANLAN_CONTRACT_PROBE" not in os.environ


def test_web_session_is_built_with_the_kb_trusted(real_conv, real_kb: Path) -> None:
    """Web 会话把库当作本会话信任的项目建：否则库的 skills/、.agentao/mcp.json 被扣下。"""
    decision = real_conv.agent.project_trust
    assert decision.trusted
    assert Path(decision.project_root) == real_kb.resolve()


def test_agentao_run_still_accepts_trust_project() -> None:
    """`agentao run --trust-project`：观澜给每次子进程都带上（见 runtime.run_agentao）。"""
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-m", "agentao", "run", "--help"], capture_output=True, text=True, timeout=60
    )
    assert "--trust-project" in out.stdout


# ── 长期记忆一律关闭（agentao ≥0.6.1）─────────────────────────────────────────────


@pytest.fixture
def user_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """在临时 HOME 里放一份用户级记忆，返回其中的探针文字。"""
    home = tmp_path / "home"
    (home / ".agentao" / "memory").mkdir(parents=True)
    probe = "GUANLAN-MEMORY-PROBE"
    (home / ".agentao" / "memory" / "user.md").write_text(f"- {probe}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return probe


def test_web_session_has_no_long_term_memory(user_memory: str, real_conv) -> None:
    """Web / IM 会话不带长期记忆：用户级记忆文件存在也不进系统提示。"""
    assert real_conv.agent.memory_files is None
    assert user_memory not in real_conv.agent._build_system_prompt()


def test_agentao_run_sends_no_long_term_memory(user_memory: str, real_kb: Path, monkeypatch) -> None:
    """观澜的默认 runner 起真 `agentao run`，抓它发给模型的请求：不含用户级记忆，也没有记忆说明。"""
    import http.server
    import os
    import sys
    import threading

    from guanlan.runtime import run_agent_task

    # 用跑测试的这个环境里的 agentao：没激活 venv 时它不在 PATH 上。
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])

    bodies: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            bodies.append(self.rfile.read(int(self.headers["content-length"])).decode("utf-8"))
            self.send_response(400)  # 不重试的错误：抓到请求即可
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *_args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setattr("guanlan.skill.ensure_skill_available", lambda _kb: None)
    try:
        run_agent_task("hi", working_directory=real_kb, skills=())
    finally:
        server.shutdown()
        server.server_close()
    assert bodies, "agentao run 没有发出模型请求"
    assert all(user_memory not in b and "Long-term Memory" not in b for b in bodies)


# ── 压缩后的请求（agentao ≥0.6.3，#293）──────────────────────────────────────────


def test_session_survives_compaction_on_a_leading_system_only_server(real_kb: Path, monkeypatch) -> None:
    """压缩后只有首条消息是 `system`：只接受首条 `system` 的服务不再回 400，会话能接着问。"""
    import asyncio
    import http.server
    import json
    import threading

    from guanlan.web.conversation import Conversation

    requests: list[list[dict]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            requests.append(body["messages"])
            if any(m["role"] == "system" for m in body["messages"][1:]):
                self._send(400, "application/json", json.dumps(
                    {"error": {"message": "System message must be at the beginning.", "code": 400}}
                ))
            elif body.get("stream"):
                chunk = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
                parts = [({"role": "assistant", "content": "答复"}, None), ({}, "stop")]
                self._send(200, "text/event-stream", "".join(
                    "data: " + json.dumps({**chunk, "choices": [{"index": 0, "delta": d, "finish_reason": f}]}) + "\n\n"
                    for d, f in parts
                ) + "data: [DONE]\n\n")
            else:
                message = {"role": "assistant", "content": "摘要"}
                self._send(200, "application/json", json.dumps({
                    "id": "x", "object": "chat.completion", "created": 1, "model": "m",
                    "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                }))

        def _send(self, status: int, ctype: str, text: str) -> None:
            data = text.encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    conv = Conversation("compact-cid", real_kb, None, persist=False, search_cache=CorpusCache())
    try:
        conv.agent.context_manager.max_tokens = 60_000
        for i in range(40):
            conv.agent.messages += [
                {"role": "user", "content": f"第 {i} 段 " + "知识库资料正文。" * 300},
                {"role": "assistant", "content": f"已读第 {i} 段"},
            ]

        async def ask_twice() -> list[tuple[str, dict]]:
            out = []
            for q in ("问一", "问二"):
                meta: dict = {}
                out.append((await conv.turn(q, lambda _k, _d: None, meta), meta))
            return out

        turns = asyncio.run(ask_twice())
    finally:
        conv.close()
        server.shutdown()
        server.server_close()

    # 先确认真的压缩过，否则下面的断言是空的。
    assert "[Conversation Summary]" in json.dumps(requests[-1], ensure_ascii=False)
    for answer, meta in turns:
        assert answer == "答复"
        assert "incomplete" not in meta


# ---------------------------------------------------------------- 超长行：read_file 截断、search_file_content 整行返回


def test_search_returns_the_whole_line_that_read_file_clips(tmp_path: Path) -> None:
    """入库提示与 SKILL.md 教模型用 `search_file_content` 读全超长行；上游若也给它加上每行上限，这条办法就失效了。"""
    from agentao.tools.file_ops import ReadFileTool
    from agentao.tools.search import SearchTextTool

    from guanlan.catalog import READ_FILE_MAX_LINE_CHARS

    line = "独有开头" + "字" * 30_000 + "行尾标记"
    (tmp_path / "长.md").write_text(f"前\n{line}\n后\n", encoding="utf-8")
    clipped = ReadFileTool().execute(file_path=str(tmp_path / "长.md"))
    assert "行尾标记" not in clipped
    assert f"[+{len(line) - READ_FILE_MAX_LINE_CHARS} chars]" in clipped
    found = SearchTextTool().execute(pattern="独有开头", directory=str(tmp_path), file_pattern="长.md")
    assert line in found
