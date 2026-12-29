"""Agentao 集成——**唯一** LLM 步骤的落点（P2，见 docs/P2-最小闭环.md §4）。

P2 经 `agentao run` 子进程驱动（不在进程内嵌入 `Agentao(...)`，那留待 P4）。
wrapper 以工作目录 = 知识库根调用：

    agentao run --format json --skill guanlan-wiki \
                --permission-mode <read-only|workspace-write> \
                --interaction-policy reject \
                [--model M] [--max-iterations N] [--thinking LEVEL]

prompt 不走命令行，经 **stdin 的 run spec**（`{"prompt": …}`，可选 `instructions`）交给子进程，见 `run_spec_text`。
stdout 是 `RunResult` JSON 信封；字段名是 `error.type`（非 `error.kind`）。信封的编码是
**协议的一部分、固定 UTF-8**，父子两端都显式钉死、不随 locale 变（issue #50，见 `envelope_child_env`）。
`runner` 可注入以便测试——fake runner 模拟"写 wiki + 返回摘要"，不起子进程、不打真实 LLM。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import stopscope
from .paths import count_files_modified_since

# 心跳节拍（秒）——**单一真相源**：CLI 子进程心跳（本模块）/ Web chat SSE（app.py）/ Web 作业心跳
# （jobs.py）共用同一节拍，后两者各以本值起本模块别名（保留独立名便于测试各自 monkeypatch）。
# 子进程运行期每隔这么久在 stderr 同一行原地刷新「仍在运行」（\r 覆盖，仅交互式终端）。
HEARTBEAT_INTERVAL_S = 15.0


@dataclass
class AgentRunResult:
    ok: bool
    final_text: str
    error_type: str | None = None  # 取自信封 error.type 或退出码归一
    raw: dict | None = None  # 原始 RunResult，便于排错


# 测试注入点：签名与 run_agent_task 的内部调用一致（关键字参数）。
AgentRunner = Callable[..., AgentRunResult]

# agentao 把 LLM 调用失败包装成这个标记串塞进 agent 输出（status 仍可能为 ok）。
_LLM_API_ERROR_MARKER = "[LLM API error:"


def run_agent_task(
    prompt: str,
    *,
    working_directory: Path,
    permission_mode: str = "workspace-write",
    skills: tuple[str, ...] = ("guanlan-wiki",),
    model: str | None = None,
    max_iterations: int = 200,
    thinking: str | None = None,
    instructions: str | None = None,
    read_paths: Sequence[Path] | None = None,
    runner: AgentRunner | None = None,
) -> AgentRunResult:
    """跑一段 prompt、拿结构化结果。`runner is None` 时用默认子进程 runner。

    `thinking`：推理档位，原样透传 `agentao run --thinking`（agentao ≥0.5.15）；可选值由模型端决定，
    观澜不维护档位表。**未指定时不向 runner 传这个关键字**——既有调用的 runner 入参逐字不变。

    `instructions`：进 run spec 的 `instructions`，agentao 把它当 `project_instructions` 渲染在系统提示
    最前的「Project Instructions」段，并**顶替** `AGENTAO.md` 的读盘——调用方须自己带上项目指令
    （P5.5 画像见 `query.build_profile_instructions`）。未指定时同样不传这个关键字。

    `read_paths`：文件工具的可读范围（agentao ≥0.6.4，只能配 `read-only`）。`None` 不限制、也不传这个
    关键字；空序列表示什么都不能读。更旧的 agentao 会拒绝运行，不会退回不限制。
    """
    runner = runner or _subprocess_runner
    extra: dict = {"thinking": thinking} if thinking else {}
    if instructions:
        extra["instructions"] = instructions
    if read_paths is not None:  # 空序列有含义，不能按真假判断
        extra["read_paths"] = read_paths
    return runner(
        prompt,
        working_directory=working_directory,
        permission_mode=permission_mode,
        skills=skills,
        model=model,
        max_iterations=max_iterations,
        **extra,
    )


@contextmanager
def _progress_heartbeat(working_directory: Path):
    """Agentao 子进程运行期间，每 `HEARTBEAT_INTERVAL_S` 秒在 stderr 同一行原地刷新（\r 覆盖）存活提示。

    **仅当 stderr 是交互式终端时启用**——管道 / 重定向 / CI / `--json` 消费者一律静默，
    既不污染日志、也保证非交互行为逐字节不变（默认子进程 runner 之外的注入 runner 走不到这）。
    心跳顺带数 `wiki/` 下「自子进程启动后被写过」的文件数，让「还活着」带上真实进展含义：
    长跑的 ingest 不再看着像卡死（决策：A+ 心跳方案，不动子进程协议与快照门禁）。
    """
    if not sys.stderr.isatty():
        yield
        return
    start = time.monotonic()
    start_wall = time.time()  # 用墙钟比对文件 mtime（monotonic 不可比 mtime）
    wiki_dir = working_directory / "wiki"
    stop = threading.Event()
    printed = False  # 是否打过至少一拍——决定收尾要不要补一个换行收束滚动行
    width = 0  # 上一拍行宽（字符数）：用空格补齐覆盖更短一拍的残留，不依赖 ANSI

    def _beat() -> None:
        # wait(interval) 命中超时返回 False → 打一拍；stop.set() 后返回 True → 退出，无忙等。
        nonlocal printed, width
        while not stop.wait(HEARTBEAT_INTERVAL_S):
            line = f"  ⏳ 仍在运行 {int(time.monotonic() - start)}s"
            changed = count_files_modified_since(wiki_dir, start_wall)
            if changed:  # 0 时省略后缀：读路径（query）永远 0、ingest 首拍前也 0
                line += f" · wiki/ 已变动 {changed} 个文件"
            # count_files_modified_since 的 os.walk 可能跑过 join 的 1s 超时；停止信号已在本拍
            # 计算期间到达就丢弃这拍——否则会把无换行的滚动行打到收尾换行之后、与结果摘要撞行。
            if stop.is_set():
                return
            # \r 刷回行首原地覆盖上一拍（同一行滚动计时，不逐行刷屏）；行尾用空格补到上一拍宽度，
            # 盖掉更短一拍（如文件数位数变少）的残留——不走 ANSI \033[K，dumb 终端也不漏转义串。
            print(f"\r{line}{' ' * max(0, width - len(line))}", end="", file=sys.stderr, flush=True)
            width = len(line)
            printed = True

    thread = threading.Thread(target=_beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1.0)
        if printed:  # 收束滚动行：补一个换行，让后续结果从干净的新行开始
            print(file=sys.stderr, flush=True)


# ───────── 空 API key 撞空清洗（源自 gbrain v0.42.58 反向评审 §2，探针 gbrain #1249）─────────

_POISON_SUFFIX = "_API_KEY"


def _is_poisoned_key(name: str, value: str) -> bool:
    """`*_API_KEY` 且值为空 / 纯空白 → 毒值。空 key 永不承载语义，留着只会盖住真值。"""
    return name.endswith(_POISON_SUFFIX) and not value.strip()


def poisoned_api_key_names(env: dict[str, str] | None = None) -> list[str]:
    """列出环境里的毒空 `*_API_KEY` 变量名（不返回任何值——守「wrapper 不持 API key」）。"""
    items = os.environ if env is None else env
    return sorted(k for k, v in items.items() if _is_poisoned_key(k, v))


def scrubbed_environ(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """`os.environ` 的副本，剔除毒空 `*_API_KEY`——喂给 `agentao run` 子进程用。

    **为什么需要**：Claude Code 会给子进程注入 `ANTHROPIC_API_KEY=''` 以掐断子进程的 LLM 调用。
    agentao 侧两处叠加把这个空串变成硬失败：① `embedding/factory.py` 收 key 只判 `is not None`
    （空串照收进 `api_key`，与它自己 docstring 声称的「空/纯空白视作未设」相矛盾）；②
    `_env.py:safe_load_dotenv` 用 `os.environ.setdefault`（no-override），故 `.env` 里的**真** key
    盖不进已被注入空串的变量。于是「provider=Anthropic + 从 Claude Code 会话里跑 guanlan」时，
    `.env` 明明有真 key 却报无 key/空 key（gbrain #1249 同款，本仓 issue 面已实测成立）。

    剔掉毒空值后，agentao 自己的 `safe_load_dotenv` 就能把 `.env` 里的真 key 正常 `setdefault` 进去
    ——**修复靠的是让 agentao 恢复正常发现，不是我们去读 key**。

    **硬约束**：只删空串、**绝不注入或读取任何真 key**（守「脚本零 LLM、wrapper 不持 API key」不变量
    ——删一个毒空值 ≠ 持钥）。与本接缝不继承父进程 stdin（prompt 经 `input=` 自管管道）同类：都是「喂给子进程前的环境清洗」。
    """
    items = os.environ if base is None else base
    return {k: v for k, v in items.items() if not _is_poisoned_key(k, v)}


# ───────── 信封编码契约（issue #50：Windows GBK locale 下解码 agentao 输出失败）─────────

ENVELOPE_ENCODING = "utf-8"
# 管道解码用**非严格**档，理由见 `envelope_child_env` 末段——这不是「怕出错就 replace」的懒惰档，
# 是 Windows 上唯一可控的档：strict 的 UnicodeDecodeError 死在 subprocess 自己的 reader 线程里。
ENVELOPE_ERRORS = "replace"


def envelope_child_env(working_directory: Path | None = None) -> dict[str, str]:
    """喂给 `agentao run` 的环境：`scrubbed_environ()` 之上再**显式钉死子进程 std 流编码为 UTF-8**。

    **为什么需要**（issue #50）：`--format json` 的 stdout 信封是**机器协议**，两端必须约定同一个
    编码；此前两端都没约定，各自跟 locale 走，于是只在「父子 locale 恰好一致」时侥幸成立：

    | 环境 | 子端（agentao）实际编码 | 父端（`text=True`）解码 | 结果 |
    |---|---|---|---|
    | Windows + CP936 | **UTF-8**（agentao `_ensure_utf8()` 只在 win32 强制） | GBK（locale） | ❌ 失配 |
    | POSIX + UTF-8 locale | UTF-8 | UTF-8 | ✅ CI 只覆盖这一格 |
    | POSIX + `LANG=zh_CN.GBK` | GBK（locale） | GBK（locale） | ✅ matched-locale 侥幸 |

    失配那格有**两种**表现，崩溃反而是少数派：中文信封的 UTF-8 字节按 GBK 解，约 1/3 撞上非法序列
    （报告里那条 `UnicodeDecodeError`），另约 2/3 **静默解成乱码且 `json.loads` 照样成功**——
    JSON 骨架全是 ASCII、撑得住，死的只有中文正文。于是 `query` 会以退出码 0 交付一段乱码答案。

    **为什么必须两端一起钉**：只钉父端 `encoding="utf-8"` 会修好 Windows 那格、却打断 POSIX
    matched-locale 那格（子端仍按 GBK 发、父端强解 UTF-8 → 乱码）。这个坑 `convert.py` 已经踩过
    一次并回退，见 docs/backlog/notes/gbrain-v0.42.53-反向审计-guanlan缺陷.md §1.③/§2.4b：
    「须两端协同」。本接缝比 convert 那条好办——对端是 agentao 而非裸 `print` 的 skill 脚本，
    一个环境变量就钉得住。

    **为什么是 `PYTHONIOENCODING` 而不是 `PYTHONUTF8=1`**：后者连 fsencoding（argv/文件名口径）
    一起改，会波及 agentao 对磁盘上非 UTF-8 文件名的读写，血溅面远大于这条协议缝；
    `PYTHONIOENCODING` 只动 std 流，正是要的粒度。用户手工设的 `PYTHONIOENCODING=cp936` 会被
    **覆盖**（非 setdefault）：这条缝是机器协议、不是给人看的控制台，编码不可协商。
    （agentao 侧 `_ensure_utf8()` 用的正是 `setdefault`，故显式传入与它不冲突、且在 POSIX 上补上了
    它主动跳过的那一半。）

    **为什么父端还要 `errors="replace"`**：钉死两端后管道里本该只有合法 UTF-8，`replace` 兜的是
    第三方混入的杂散字节（子进程链上的原生崩溃信息等）。**strict 在 Windows 上不可救**——
    `capture_output` 在 Windows 走 `_readerthread`，解码异常死在 subprocess 内部线程里，父进程
    `try/except` 够不着，只会再次拿到 `proc.stdout is None`（issue #50 报告的 traceback 即此形态）。
    所以「保持 strict、捕获 `UnicodeDecodeError`」这条路在 Windows 上根本走不通。

    给了 `working_directory`（知识库根）时，底子是该库的会话环境（`kbtrust.kb_session_env`：进程环境之上
    叠 `<库>/.env` 与 `~/.env`）。agentao ≥0.5.27 不再从 cwd 往上找 `.env`、未信任项目的 `.env` 也不加载，
    而子进程的 `--trust-project` 按 agentao 自己的规则定项目根（库嵌在别的 git 仓库里时是仓库根），
    故在父进程按观澜的口径（项目根 = 知识库）算好再传，模型 key 的来源与升级前一致。
    """
    base = None
    if working_directory is not None:
        from .kbtrust import kb_session_env

        base = kb_session_env(working_directory)
    env = scrubbed_environ(base)
    env["PYTHONIOENCODING"] = ENVELOPE_ENCODING
    return env


def drop_poisoned_api_keys() -> list[str]:
    """就地从 `os.environ` 摘掉毒空 `*_API_KEY`，返回被摘的变量名（供日志/测试）。

    进程内嵌入路径（Web 聊天的 `chat.build_from_environment`）用这支：它直接吃我们自己的
    `os.environ`，没有子进程边界可以换 env。**摘除时机必须早于** `build_from_environment`
    ——后者在**调用期**才 `safe_load_dotenv()`，故先摘掉空串，真 key 才 setdefault 得进来。
    幂等；只删空值故无需恢复（毒值本身无意义）。理由与边界见 `scrubbed_environ`。
    """
    dropped = poisoned_api_key_names()
    for name in dropped:
        os.environ.pop(name, None)
    return dropped


# PyYAML（agentao 用 `yaml.safe_load` 解析 spec）不收、或会改写的字符：C0/C1 控制符（json 已转义 C0）、
# YAML 1.1 视作换行而在双引号标量里折成空格的 NEL/LS/PS、BOM、非字符 U+FFFE/FFFF、孤立代理。
_YAML_UNSAFE_RE = re.compile("[\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff\ud800-\udfff]")


def run_spec_text(
    prompt: str, instructions: str | None = None, read_paths: Sequence[Path] | None = None
) -> str:
    r"""把 prompt 编成喂给 `agentao run` stdin 的 run spec 文本（JSON，可被 `yaml.safe_load` 原样读回）。

    **为什么不用 `--prompt`**：prompt 会带上整库名录（ingest），千页级库达数十万字节；Linux 单个
    argv 串上限 128 KiB（`MAX_ARG_STRLEN`），超了 `exec` 直接 E2BIG。stdin 无此上限，也不进 `ps`。

    **为什么手工转义**：agentao 用 PyYAML 解析 spec。`ensure_ascii=True` 会把 BMP 外字符（emoji 等）
    写成代理对 `\ud83d\ude00`，PyYAML 不会合并、读回成两个孤立代理；`ensure_ascii=False` 则原样写出
    C1 控制符（PyYAML 拒收）与 NEL/LS/PS（PyYAML 在双引号标量里折成空格）。故按 UTF-8 原样写，只把
    `_YAML_UNSAFE_RE` 命中的字符转成 `\uXXXX`——这些都在 BMP 内、PyYAML 读回不走样；孤立代理无法
    编码进 UTF-8 管道，同样转义。spec 不声明 `parameters`，agentao 不做 Jinja 渲染，`{{ }}` 原样保留。

    `instructions`（P5.5）：非空时一并写进 spec，转义规则相同；为空不写该字段，spec 逐字不变。
    `read_paths`：`None` 不写该字段；空序列写成 `[]`（全部禁止）。
    """
    spec: dict = {"prompt": prompt}
    if instructions:
        spec["instructions"] = instructions
    if read_paths is not None:
        spec["read_paths"] = [str(p) for p in read_paths]
    text = json.dumps(spec, ensure_ascii=False)
    return _YAML_UNSAFE_RE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def _feed_stdin(proc: subprocess.Popen, text: str) -> None:
    """另起线程把 `text` 写进子进程 stdin 并关闭，之后 `communicate` 只管读输出。

    不能交给带超时的 `communicate(input)`：Python 3.13 及以前，第一次超时时还没写完的部分，重试时不会再写，
    子进程等剩余输入、我们等它结束，双方一直等下去。提示词超过管道容量（约 64 KB）且子进程启动慢就会碰到。
    """
    stdin, proc.stdin = proc.stdin, None  # 归写线程所有：communicate / Popen.__exit__ 都不再碰它

    def feed() -> None:
        try:
            with stdin:
                stdin.write(text)
        except (OSError, ValueError):  # 子进程没读完就退出或被停止：与 communicate 一样忽略
            pass

    threading.Thread(target=feed, daemon=True).start()


def _run_in_new_session(cmd: list[str], *, input: str, capture_output: bool, **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` 的新会话版：中断（第二次 Ctrl+C / SIGHUP / SIGTERM 转成的 KeyboardInterrupt）时**整组**杀掉。

    `subprocess.run` 被中断只 kill 直接子进程；子进程在新会话里，agentao 派生的 shell 工具等孙进程
    收不到终端信号，会在父进程退出、库级锁释放之后继续写 wiki/。会话首进程的 pid 即进程组号。

    在 `stopscope.stop_scope` 内（一键入库准备阶段的目录审校，#173）：等待改为每 `POLL_SECONDS` 醒一次，
    停止标志置位即抛 `StopRequested`，同样整组结束子进程。
    """
    pipe = subprocess.PIPE if capture_output else None
    ev = stopscope.current()
    hook = stopscope.current_hook()  # 后台任务（P4.33 §4.6）：起子进程前后把进程组号记进任务信封
    if hook is not None:
        hook.spawning()  # 写入已被阻止 / 记不下 → 抛出，不起子进程
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=pipe, stderr=pipe, **kwargs)
    except BaseException:
        if hook is not None:
            hook.exited(None)  # 没起来：清掉 "spawning"
        raise
    with proc:
        try:
            if hook is not None:
                hook.spawned(proc.pid)  # 会话首进程的 pid 即组号
            if ev is None:
                stdout, stderr = proc.communicate(input)
            else:
                _feed_stdin(proc, input)
                while True:
                    if ev.is_set():
                        raise stopscope.StopRequested
                    try:
                        stdout, stderr = proc.communicate(timeout=stopscope.POLL_SECONDS)
                        break
                    except subprocess.TimeoutExpired:  # 重试不丢已读到的输出
                        pass
        except BaseException:
            stopscope.kill_group(proc)
            if hook is not None:
                # 整组结束后再探测：被 SIGKILL 的组员还要等 init 收尸；探测仍有成员就保留组号、阻止写入（exited 不抛异常）。
                # 原异常照抛（停止 / 中断），由任务收尾按信封里的组号判断。
                hook.exited(proc.pid)
            raise
    # 主进程已退出并收尸。它派生的 shell / 后台进程可能还在（§4.6，决策 D11）：确认整组无成员才算结束。
    if hook is not None and not hook.exited(proc.pid):
        raise stopscope.ResidualProcessError(proc.pid)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _subprocess_runner(
    prompt: str,
    *,
    working_directory: Path,
    permission_mode: str,
    skills: tuple[str, ...],
    model: str | None,
    max_iterations: int,
    thinking: str | None = None,
    instructions: str | None = None,
    read_paths: Sequence[Path] | None = None,
    new_session: bool = False,
) -> AgentRunResult:
    # `new_session=True`（P4.30 `guanlan import`）：子进程放进新会话，终端 Ctrl+C 只送到观澜自己——
    # 第一次 Ctrl+C 表示「本篇入完后暂停」，不能连带打断正在跑的 agentao；第二次 Ctrl+C 在父进程抛
    # KeyboardInterrupt，`_run_in_new_session` 整组 kill 子进程。默认 False，其余命令行为不变。
    # 安装态下用户库的发现路径里没有 guanlan-wiki skill，首次需要时幂等装到全局
    # （best-effort；放在默认 runner 而非 run_agent_task，注入 runner 的测试不碰全局目录）。
    from .skill import SKILL_NAME, ensure_skill_available

    if SKILL_NAME in skills:
        ensure_skill_available(working_directory)

    cmd = [
        "agentao",
        "run",
        "--format",
        "json",
        "--permission-mode",
        permission_mode,
        "--interaction-policy",
        "reject",
        "--max-iterations",
        str(max_iterations),
        # 长期记忆一律关闭（agentao ≥0.6.1）：默认开着时，`~/.agentao/memory/` 的内容会进系统提示、影响入库与
        # 问答，模型还能用写文件工具改写它——在知识库外，写门禁与回滚都管不到。个性化只走画像（P5.5）。
        "--no-memory",
    ]
    # agentao ≥0.5.27 项目信任门：用户用 -C 指定的知识库本次即信任（不写信任记录），
    # 否则知识库的 skills/、.agentao/mcp.json 被扣下（见 kbtrust 模块说明）。
    # 不带路径的 `--trust-project` 信任的是子进程按上找规则定的项目根：库嵌在别的 git 仓库里时那是
    # 外层仓库，用户没指定它，故只在项目根就是库时才带（模型 key 照样由下面的 env 在父进程叠好）。
    from .kbtrust import child_trust_matches_kb

    if child_trust_matches_kb(Path(working_directory)):
        cmd.append("--trust-project")
    for skill in skills:
        cmd += ["--skill", skill]
    if model:
        cmd += ["--model", model]
    if thinking:
        cmd += ["--thinking", thinking]

    # 一键入库准备阶段的目录审校在 stop_scope 内跑（#173）：同样放进新会话，「停止」时才能整组结束。
    # 后台任务（P4.33 §4.6）要记进程组号，也须在新会话里起。
    new_session = new_session or stopscope.current() is not None or stopscope.current_hook() is not None
    try:
        child_env = envelope_child_env(Path(working_directory))
    except (OSError, ValueError) as exc:
        # 知识库或 `~/.env` 读不了（权限、非 UTF-8 编码等）：归一为运行时错误，不抛 traceback、
        # 也不混进下面「agentao 不在 PATH」那条提示。
        return AgentRunResult(
            False,
            f"读不了知识库或用户目录下的 `.env`（{exc}）。确认它可读且是 UTF-8 编码。",
            error_type="runtime_error",
            raw=None,
        )
    try:
        # capture_output 仍把子进程 stdout（JSON 信封）缓冲到结束；心跳是父进程旁路打到 stderr，
        # 二者互不干扰——既保住信封解析，又在交互式终端给出「还活着」的进展信号。
        with _progress_heartbeat(working_directory):
            proc = (_run_in_new_session if new_session else subprocess.run)(
                cmd,
                cwd=str(working_directory),
                capture_output=True,
                text=True,
                # 信封是机器协议：**不跟 locale 走**，父端解码与子端 std 流（下面 env 里的
                # PYTHONIOENCODING）一起钉死 UTF-8；errors 非严格档在 Windows 上是硬需求。
                # 完整理由（含只钉一端为何会回归 POSIX matched-locale）见 `envelope_child_env`。
                encoding=ENVELOPE_ENCODING,
                errors=ENVELOPE_ERRORS,
                # prompt 经 stdin 的 run spec 传入（见 `run_spec_text`）：`input=` 让子进程 stdin 是
                # 我们自己的管道、不继承父进程 stdin——父进程被管道/重定向喂 stdin 时也不会串进来。
                # 编码随上面的 encoding 走 UTF-8，子端 stdin 由 envelope_child_env 的 PYTHONIOENCODING 钉死。
                input=run_spec_text(prompt, instructions, read_paths),
                # 显式传 env（不再裸继承）：剔除毒空 `*_API_KEY`（见 scrubbed_environ）+ 钉死子端
                # std 流编码（见 envelope_child_env），其余逐项照传。
                env=child_env,
                start_new_session=new_session,
                # Windows 上 start_new_session 不生效（控制台 Ctrl+C 会送到同一控制台的全部进程）：
                # 改用新进程组，子进程收不到 CTRL_C_EVENT，「第一次 Ctrl+C = 本篇后暂停」才成立。
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
                    if new_session and sys.platform == "win32"
                    else 0
                ),
            )
    except OSError as exc:
        # agentao 不在 PATH（或无法启动子进程）：归一为运行时错误，遵守退出码契约，
        # 不让 CLI 抛 traceback。常见于只装了 Python 依赖但 scripts 目录未入 PATH。
        return AgentRunResult(
            False,
            f"无法启动 `agentao run`（{exc}）。确认 agentao 已安装且在 PATH 上。",
            error_type="runtime_error",
            raw=None,
        )
    return _parse_envelope(proc.returncode, proc.stdout, proc.stderr)


def _parse_envelope(
    returncode: int, stdout: str | None, stderr: str | None
) -> AgentRunResult:
    """把子进程结果归一为 AgentRunResult。stdout 解析失败 → runtime_error（不可信任为成功）。

    **`str | None` 不是防御性洁癖**：`capture_output` 在 Windows 用 reader 线程收管道，线程里
    抛异常（如解码失败）会让 `proc.stdout` 变成 `None`，`json.loads(None)` 再抛一个 `TypeError`
    把真正的原因盖掉——issue #50 报的就是这条二次异常。此处**只是错误呈现层的兜底**，真修在
    `envelope_child_env` 的两端编码契约；留着它是因为「读不到 stdout」不止编码一种成因。
    """
    stdout_missing = stdout is None  # reader 线程猝死的独有形态，值得单独给一句人话诊断
    stdout = stdout or ""
    stderr = stderr or ""
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, ValueError, TypeError):  # TypeError 双保险（上面已归一非 None）
        fallback = (
            "未能读到 agentao run 的 stdout（子进程输出流读取失败）"
            if stdout_missing
            else "无法解析 agentao run 输出"
        )
        detail = stderr.strip() or stdout.strip() or fallback
        return AgentRunResult(False, detail, error_type="runtime_error", raw=None)
    if not isinstance(data, dict):
        return AgentRunResult(False, stdout.strip(), error_type="runtime_error", raw=None)

    err = data.get("error")
    error_type = err.get("type") if isinstance(err, dict) else None
    final_text = data.get("final_text") or ""
    # 失败信封常把诊断放在 error.message 而非 final_text（如 invalid_spec / permission_denied）：
    # final_text 为空时回退到 error.message，否则真实失败原因会被吞掉、只剩一个类型名。
    if not final_text and isinstance(err, dict):
        final_text = err.get("message") or ""
    ok = returncode == 0 and data.get("status") == "ok"
    # agentao 0.4.8 的 LLM 调用失败可能仍返回 status=ok + 退出码 0，错误只体现在 final_text 的
    # `[LLM API error: …]` 标记里（见 agentao runtime/chat_loop/_runner.py）。据此降级为失败，
    # 否则 ingest 会把"没真正摄入"的 no-op 当成功（既有 wiki 恰好过 check 时尤其危险）。
    if ok and _LLM_API_ERROR_MARKER in final_text:
        ok = False
    if not ok and not error_type:
        error_type = "runtime_error"
    return AgentRunResult(ok=ok, final_text=final_text, error_type=error_type, raw=data)
