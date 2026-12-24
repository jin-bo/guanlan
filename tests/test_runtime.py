"""P2 runtime 测试：RunResult 信封解析 + agentao 不在 PATH 的兜底 + 空 API key 撞空清洗
+ 信封编码契约（issue #50）（不打真实 LLM）。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import guanlan
from guanlan.runtime import (
    AgentRunResult,
    _parse_envelope,
    drop_poisoned_api_keys,
    envelope_child_env,
    poisoned_api_key_names,
    run_agent_task,
    run_spec_text,
    scrubbed_environ,
)


def test_parse_envelope_ok():
    r = _parse_envelope(0, '{"status": "ok", "final_text": "答案"}', "")
    assert r.ok and r.final_text == "答案" and r.error_type is None


def test_parse_envelope_error_type():
    r = _parse_envelope(
        3, '{"status": "error", "error": {"type": "permission_required"}}', ""
    )
    assert not r.ok and r.error_type == "permission_required"


def test_parse_envelope_nonzero_without_error_block():
    r = _parse_envelope(1, '{"status": "ok", "final_text": "x"}', "")
    assert not r.ok and r.error_type == "runtime_error"


def test_parse_envelope_unparsable_stdout():
    r = _parse_envelope(0, "not json", "boom")
    assert not r.ok and r.error_type == "runtime_error" and "boom" in r.final_text


def test_parse_envelope_falls_back_to_error_message():
    """final_text 缺失时用 error.message 作诊断（如 invalid_spec / permission_denied）。"""
    r = _parse_envelope(
        3,
        '{"status": "error", "error": {"type": "invalid_spec", "message": "skill not found"}}',
        "",
    )
    assert not r.ok and r.error_type == "invalid_spec"
    assert "skill not found" in r.final_text


def test_status_ok_but_llm_api_error_is_failure():
    """status=ok + 退出码 0，但 final_text 含 `[LLM API error:]` → 仍判失败（不当成功 no-op）。"""
    r = _parse_envelope(
        0, '{"status": "ok", "final_text": "[LLM API error: 401 unauthorized]"}', ""
    )
    assert not r.ok
    assert r.error_type == "runtime_error"
    assert "LLM API error" in r.final_text


def test_parse_envelope_none_stdout_is_runtime_error():
    """Windows GBK：reader 线程解码猝死 → `proc.stdout is None` → 必须归一为 runtime_error，
    而不是 `json.loads(None)` 的裸 TypeError 把真因盖掉（issue #50）。"""
    r = _parse_envelope(0, None, None)
    assert not r.ok and r.error_type == "runtime_error"
    assert "stdout" in r.final_text  # 有可读诊断，不是空串
    assert r.raw is None


def test_parse_envelope_none_stdout_keeps_stderr_diagnostic():
    """stdout 读失败但 stderr 有料时，优先展示 stderr——原始编码错误才不被兜底文案顶掉。"""
    r = _parse_envelope(1, None, "UnicodeDecodeError: 'gbk' codec can't decode byte 0x8a")
    assert not r.ok and r.error_type == "runtime_error"
    assert "0x8a" in r.final_text


def test_missing_agentao_executable_is_runtime_error(tmp_path: Path, monkeypatch):
    """agentao 不在 PATH → subprocess 抛 OSError → 归一为 runtime_error，不抛 traceback。"""

    def boom(*args, **kwargs):
        raise FileNotFoundError("agentao")

    monkeypatch.setattr(subprocess, "run", boom)

    # skills=() 时不触发 skill 兜底；直接走到 subprocess.run 的 OSError 分支。
    r = run_agent_task("q", working_directory=tmp_path, skills=())
    assert not r.ok
    assert r.error_type == "runtime_error"
    assert "PATH" in r.final_text


# ───────── 空 API key 撞空清洗（gbrain v0.42.58 反向评审 §2，探针 gbrain #1249）─────────


def test_scrubbed_environ_drops_empty_api_keys_only(monkeypatch):
    """只剔除**空/纯空白**的 `*_API_KEY`；真值、其他空变量、同名非 key 变量一律照传。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")  # Claude Code 注入的毒值
    monkeypatch.setenv("OPENAI_API_KEY", "   ")  # 纯空白同样是毒值
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real")  # 真值必须留下
    monkeypatch.setenv("SOME_OTHER_VAR", "")  # 空但不是 API key → 不管
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "")  # 空但不是 `_API_KEY` 后缀 → 不管

    env = scrubbed_environ()
    assert "ANTHROPIC_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert env["DEEPSEEK_API_KEY"] == "sk-real"
    assert env["SOME_OTHER_VAR"] == ""
    assert env["ANTHROPIC_BASE_URL"] == ""
    # 不动 os.environ（子进程路径换的是传给子进程的副本）。
    assert os.environ["ANTHROPIC_API_KEY"] == ""


def test_subprocess_runner_passes_scrubbed_env(tmp_path: Path, monkeypatch):
    """`agentao run` 子进程拿到的 env **不含**毒空 key、但含真 key 与其余变量（不再裸继承）。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real")
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","final_text":"x"}', "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    r = run_agent_task("q", working_directory=tmp_path, skills=())

    assert r.ok
    env = captured["env"]
    assert "ANTHROPIC_API_KEY" not in env  # 毒值没进子进程
    assert env["DEEPSEEK_API_KEY"] == "sk-real"  # 真值照传
    assert env.get("PATH")  # 其余环境完整继承（否则 agentao 都找不到）
    # prompt 经 stdin 的 run spec 传入、不上命令行；子进程 stdin 是我们自己的管道，不继承父进程的。
    assert "--prompt" not in captured["cmd"] and "q" not in captured["cmd"]
    assert captured["input"] == run_spec_text("q")
    assert "stdin" not in captured


def test_subprocess_runner_trusts_the_kb_and_layers_its_dotenv(tmp_path: Path, monkeypatch, _isolated_home):
    """agentao ≥0.5.27：子进程带 `--trust-project`；环境在父进程按观澜口径叠好——进程环境 → `<库>/.env` →
    `~/.env`，no-override。库嵌在别的 git 仓库里也读库自己的 `.env`（项目根 = 库，不按 `.git` 往上找）。"""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".env").write_text("OPENAI_MODEL=from-repo\n", encoding="utf-8")
    kb = repo / "kbs" / "demo"
    kb.mkdir(parents=True)
    (kb / ".env").write_text("OPENAI_API_KEY=sk-kb\nOPENAI_MODEL=from-kb\nDEEPSEEK_API_KEY=sk-kb-ds\n", encoding="utf-8")
    (_isolated_home / ".env").write_text("OPENAI_BASE_URL=http://user.example\nOPENAI_MODEL=from-home\n", encoding="utf-8")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-shell")  # 进程环境优先
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","final_text":"x"}', "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert run_agent_task("q", working_directory=kb, skills=()).ok
    # 库嵌在 git 仓库里：不带路径的 --trust-project 会信任外层仓库，故不带
    assert "--trust-project" not in captured["cmd"]
    env = captured["env"]
    assert env["OPENAI_API_KEY"] == "sk-kb"
    assert env["OPENAI_MODEL"] == "from-kb"  # 库先于 ~/.env，仓库根的 .env 不读
    assert env["OPENAI_BASE_URL"] == "http://user.example"
    assert env["DEEPSEEK_API_KEY"] == "sk-shell"
    assert "OPENAI_API_KEY" not in os.environ  # 只给子进程，不写自己的环境
    standalone = tmp_path / "standalone-kb"
    standalone.mkdir()
    assert run_agent_task("q", working_directory=standalone, skills=()).ok
    assert "--trust-project" in captured["cmd"]  # 项目根就是库：本次信任它
    assert "--no-memory" in captured["cmd"]  # 长期记忆一律关闭，与姿态无关


def test_unreadable_kb_dotenv_is_a_clear_runtime_error(tmp_path: Path, monkeypatch):
    """`<库>/.env` 不是 UTF-8（如 Windows 上存成 GBK）：报清楚的运行时错误，不抛 traceback、不起子进程。"""
    (tmp_path / ".env").write_bytes("OPENAI_MODEL=模型\n".encode("gbk"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("不该起子进程"))
    r = run_agent_task("q", working_directory=tmp_path, skills=())
    assert not r.ok and r.error_type == "runtime_error"
    assert ".env" in r.final_text and "UTF-8" in r.final_text


def test_drop_poisoned_api_keys_is_in_place_and_idempotent(monkeypatch):
    """进程内路径：就地摘除、返回被摘名字、重复调用安全（Web 每建会话都会走一次）。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real")

    assert poisoned_api_key_names() == ["ANTHROPIC_API_KEY"]
    assert drop_poisoned_api_keys() == ["ANTHROPIC_API_KEY"]
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-real"  # 真值不受影响
    assert drop_poisoned_api_keys() == []  # 幂等：第二次无可摘


def test_poisoned_names_never_expose_values(monkeypatch):
    """守「wrapper 不持 API key」：清洗 API 只回**变量名**，任何返回值里都不出现真 key 字样。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-must-not-leak")

    assert "sk-must-not-leak" not in str(poisoned_api_key_names())
    assert "sk-must-not-leak" not in str(drop_poisoned_api_keys())


# ───────── 信封编码契约（issue #50：Windows GBK locale 下解码 agentao 输出失败）─────────


def test_subprocess_runner_pins_utf8_on_both_ends(tmp_path: Path, monkeypatch):
    """信封是机器协议：父端解码与子端 std 流**同时**钉 UTF-8，两者缺一不可。

    只钉父端会修好 Windows、却打断 POSIX matched-locale（`LANG=zh_CN.GBK` 下子端仍按 GBK 发）；
    只钉子端则 POSIX 修好、Windows 父端仍按 CP936 解。故这条断言必须成对。
    """
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","final_text":"答案"}', "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    r = run_agent_task("q", working_directory=tmp_path, skills=())

    assert r.ok
    assert captured["encoding"] == "utf-8"  # 父端：不跟 locale 走
    assert captured["env"]["PYTHONIOENCODING"] == "utf-8"  # 子端：同上
    # strict 在 Windows 上不可救——异常死在 subprocess 自己的 reader 线程里，父进程 catch 不到，
    # 只会再次拿到 stdout=None。故 errors 必须是非严格档。
    assert captured["errors"] == "replace"
    # 只钉 std 流：PYTHONUTF8 连 fsencoding（argv/文件名口径）一起改，血溅面过大，刻意不设。
    assert "PYTHONUTF8" not in captured["env"]


def test_envelope_child_env_overrides_user_ioencoding(monkeypatch):
    """用户手设的 `PYTHONIOENCODING=cp936` 会被**覆盖**（非 setdefault）：这条缝是机器协议、
    不是给人看的控制台，编码不可协商。同时毒空 key 清洗照旧生效（两条清洗叠加、互不吃掉）。"""
    monkeypatch.setenv("PYTHONIOENCODING", "cp936")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real")

    env = envelope_child_env()
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert "ANTHROPIC_API_KEY" not in env
    assert env["DEEPSEEK_API_KEY"] == "sk-real"
    assert os.environ["PYTHONIOENCODING"] == "cp936"  # 只换给子进程的副本，不动自己的环境


# 在**非 UTF-8 父端 locale**下真起子进程跑一遍 `run_agent_task` 的驱动脚本。
# 自身 stdout 在该 locale 下就是 ASCII，故结果用默认 `ensure_ascii=True` 转义回传。
_NON_UTF8_DRIVER = r"""
import json, locale, os, sys
from pathlib import Path

sys.path.insert(0, os.environ["GUANLAN_SRC"])
from guanlan.runtime import run_agent_task

r = run_agent_task("q", working_directory=Path(os.environ["GUANLAN_WD"]), skills=())
sys.stdout.write(json.dumps({
    "locale_encoding": locale.getpreferredencoding(False),
    "ok": r.ok,
    "final_text": r.final_text,
}))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only：假 agentao 靠 shebang 可执行")
def test_envelope_round_trips_under_non_utf8_parent_locale(tmp_path: Path):
    """**真管道**回归：父端 locale 非 UTF-8 时，中文信封仍逐字往返（issue #50 的可复现形态）。

    进程内 monkeypatch 造不出这个缺陷——locale 解码档在解释器启动时就定了（同理见 backlog
    §1.③）。故此处真起一个 `LC_ALL=C` + `-X utf8=0` 的解释器（父端 locale 编码 = ASCII，
    与 Windows CP936 同构：**父端 locale 解不动子端发来的 UTF-8**），PATH 上摆一个只吐 UTF-8
    字节的假 agentao。修复前：`text=True` 按 ASCII 解 → `UnicodeDecodeError` 冒出 `subprocess.run`
    （POSIX 形态）→ 驱动非零退出；修复后：父端钉 UTF-8 → 中文原样回来。
    """
    expected = "已摄入《测试文档》，新建 3 页。"
    payload = json.dumps({"status": "ok", "final_text": expected}, ensure_ascii=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agentao"
    # 假 agentao 走 `stdout.buffer` 直发 UTF-8 字节——正是 agentao 真身在钉死编码后的行为，
    # 且脚本源码全 ASCII，不把测试自身的写盘编码也搅进来。
    fake.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write({payload.encode()!r})\n",
        encoding="ascii",
    )
    fake.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["LC_ALL"] = env["LANG"] = "C"
    env["PYTHONCOERCECLOCALE"] = "0"  # 挡掉 PEP 538 把 C locale 强升成 C.UTF-8
    env.pop("PYTHONUTF8", None)  # PEP 540 UTF-8 模式会让整个用例退化成空跑
    env.pop("PYTHONIOENCODING", None)
    env["GUANLAN_SRC"] = str(Path(guanlan.__file__).resolve().parent.parent)
    env["GUANLAN_WD"] = str(tmp_path)

    proc = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", _NON_UTF8_DRIVER],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, f"驱动异常退出：\n{proc.stderr}"
    got = json.loads(proc.stdout)
    if "utf" in got["locale_encoding"].lower():  # 造不出非 UTF-8 父端 → 诚实跳过，不静默空跑
        pytest.skip(f"本环境的父端 locale 仍是 {got['locale_encoding']}，无法复现该缺陷")
    assert got["ok"]
    assert got["final_text"] == expected


# ───────── prompt 经 stdin run spec 传入（ingest 名录可达数十万字节，超 Linux 单个 argv 128 KiB 上限）─────────

# PyYAML 的几处坑各放一个：BMP 外字符（ensure_ascii 会拆成代理对）、C1 控制符（PyYAML 拒收）、
# NEL/LS/PS（双引号标量里被折成空格）、BOM、非字符、孤立代理；再加 Jinja 语法（spec 无参数时不渲染）。
_TRICKY = (
    "中文 😀 𠀀 tab\t 换行\n 回车\r 引号\" 反斜杠\\ {{ x }} {% if %} "
    "\x7f \x85 \x9f \u2028 \u2029 \ufeff \ufffe \uffff \x00 \ud800"
)


@pytest.mark.parametrize(
    "prompt",
    [
        _TRICKY,
        "".join(chr(c) for c in range(0xD800)),  # BMP 代理区之前全部字符
        "".join(chr(c) for c in range(0xE000, 0x10000)),  # 代理区之后到 BMP 末
        "名录行" * 60_000,  # 18 万字、约 54 万字节：远超 argv 单串上限
    ],
)
def test_run_spec_text_round_trips_through_pyyaml(prompt: str):
    """agentao 用 `yaml.safe_load` 读 spec：任何 prompt 都必须逐字读回，且文本可编码进 UTF-8 管道。"""
    import yaml

    text = run_spec_text(prompt)
    text.encode("utf-8")  # 不抛：孤立代理已转义
    assert yaml.safe_load(text) == {"prompt": prompt}


def test_subprocess_runner_passes_thinking_only_when_set(tmp_path: Path, monkeypatch):
    """`--thinking` 原样透传给 agentao run；未指定时命令行逐字不变（不带该旗标）。"""
    seen: list = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","final_text":"x"}', "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    run_agent_task("q", working_directory=tmp_path, skills=(), thinking="low")
    run_agent_task("q", working_directory=tmp_path, skills=())

    with_level, without = seen
    i = with_level.index("--thinking")
    assert with_level[i + 1] == "low"
    assert "--thinking" not in without


def test_run_agent_task_omits_thinking_kwarg_when_unset(tmp_path: Path):
    """未指定档位时不向注入 runner 传 `thinking` 关键字——既有 runner 入参逐字不变。"""
    calls: list = []

    def runner(prompt, **kwargs):
        calls.append(kwargs)
        return AgentRunResult(ok=True, final_text="")

    run_agent_task("q", working_directory=tmp_path, runner=runner)
    run_agent_task("q", working_directory=tmp_path, runner=runner, thinking="high")
    assert "thinking" not in calls[0]
    assert calls[1]["thinking"] == "high"


# --- P5.5：run spec 的 instructions（画像进系统提示的通道）---


def test_run_spec_text_without_instructions_unchanged():
    """不给 instructions：spec 只有 prompt，与旧格式逐字相同。"""
    assert run_spec_text("q") == run_spec_text("q", None) == run_spec_text("q", "") == '{"prompt": "q"}'


@pytest.mark.parametrize("instructions", [_TRICKY, "# 规约\n{{ x }} 😀\n" * 200])
def test_run_spec_text_instructions_round_trip(instructions: str):
    import yaml

    text = run_spec_text("问题", instructions)
    text.encode("utf-8")
    assert yaml.safe_load(text) == {"prompt": "问题", "instructions": instructions}


def test_run_agent_task_passes_instructions_only_when_set(tmp_path: Path):
    seen: list = []

    def runner(prompt, **kw):
        seen.append(kw)
        return AgentRunResult(True, "x")

    run_agent_task("q", working_directory=tmp_path, runner=runner)
    run_agent_task("q", working_directory=tmp_path, instructions="画像", runner=runner)
    assert "instructions" not in seen[0]
    assert seen[1]["instructions"] == "画像"


def test_subprocess_runner_sends_instructions_via_stdin(tmp_path: Path, monkeypatch):
    """instructions 随 stdin spec 进子进程，不上命令行。"""
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","final_text":"x"}', "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert run_agent_task("q", working_directory=tmp_path, skills=(), instructions="画像").ok
    assert captured["input"] == run_spec_text("q", "画像")
    assert "画像" not in " ".join(captured["cmd"])
