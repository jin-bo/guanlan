"""pdf-to-markdown skill `convert.py` 的 MinerU 4 引擎就绪等待（#171）。

自动启动 MinerU 后，doclib 服务先起、本地解析引擎（basic/standard/advanced）要再加载模型；此时提交解析会得到
`quality_tier_unavailable` 并被降到 flash。这里用假 `subprocess.run` 驱动脚本，不需要真装 MinerU。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "pdf-to-markdown" / "scripts" / "convert.py"


@pytest.fixture(scope="module")
def conv():
    spec = importlib.util.spec_from_file_location("skill_convert_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _status(*, mode="managed", healthy=False, starting=False, tiers=(), error=None, restarts=0, running=True):
    return {
        "running": running,
        "parse_server": {
            "local": {
                "mode": mode,
                "healthy": healthy,
                "starting": starting,
                "supported_tiers": list(tiers),
                "error_code": error,
                "error_msg": "boom" if error else None,
                "restart_count": restarts,
                "max_restart_attempts": 3,
            }
        },
    }


READY = _status(healthy=True, tiers=("basic", "standard", "advanced"))


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ({"status": "starting", "pid": 1}, "starting"),  # 服务本身还在启动：status 命令只回这个短对象
        ({"running": False}, "starting"),
        (_status(mode="disabled"), "disabled"),  # 默认配置：本地只有 flash，等也没用
        (_status(mode=None), "disabled"),
        (_status(starting=True), "starting"),
        (_status(healthy=True), "starting"),  # 健康但还没报出档位
        (READY, "ready"),
        (_status(error="engine_crash", restarts=1), "starting"),  # 还会重启
        (_status(error="engine_crash", restarts=3), "failed"),  # 重启次数用完
        (_status(error="engine_crash", restarts=3, starting=True), "starting"),
        (_status(mode="self_hosted", error="invalid_api_key"), "failed"),  # key 错，等也没用（#321）
        (_status(mode="self_hosted", error="parse_server_unavailable"), "starting"),  # 可能只是抖动，短暂重试
        (_status(mode="self_hosted", healthy=True, tiers=("standard",)), "ready"),
    ],
)
def test_local_engine_state(conv, status, state):
    assert conv.local_engine_state(status)[0] == state


def test_engine_state_reports_tiers_and_reason(conv):
    assert conv.local_engine_state(READY) == ("ready", ["basic", "standard", "advanced"], "")
    _, _, reason = conv.local_engine_state(_status(error="model_missing"))
    assert reason == "model_missing: boom"


def test_wait_for_engine_polls_until_ready(conv, monkeypatch):
    seq = iter([{"status": "starting"}, _status(starting=True), READY])
    monkeypatch.setattr(conv, "mineru_server_status", lambda: next(seq))
    sleeps: list[float] = []
    state, tiers, _ = conv.wait_for_engine(60, sleep=sleeps.append, clock=lambda: 0.0)
    assert state == "ready" and tiers == ["basic", "standard", "advanced"]
    assert len(sleeps) == 2


def test_wait_for_engine_times_out_with_reason(conv, monkeypatch):
    monkeypatch.setattr(conv, "mineru_server_status", lambda: _status(starting=True))
    now = [0.0]

    def sleep(sec):
        now[0] += 10

    state, _, reason = conv.wait_for_engine(30, sleep=sleep, clock=lambda: now[0])
    assert state == "starting" and "starting" in reason
    assert now[0] == 30


def test_wait_for_engine_stops_at_once_when_disabled(conv, monkeypatch):
    monkeypatch.setattr(conv, "mineru_server_status", lambda: _status(mode="disabled"))
    assert conv.wait_for_engine(60, sleep=lambda s: pytest.fail("不该等"), clock=lambda: 0.0)[0] == "disabled"


def test_mineru_server_status_parses_json_after_notices(conv, monkeypatch):
    out = "notice: something\n" + json.dumps(READY)
    monkeypatch.setattr(conv.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=out))
    assert conv.mineru_server_status() == READY
    monkeypatch.setattr(conv.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="garbage"))
    assert conv.mineru_server_status() == {}


# --------------------------------------------------------------------------- #
# run_mineru_v4 全流程：假 `mineru parse` / `mineru server status`
# --------------------------------------------------------------------------- #


class FakeMineru:
    """按脚本回答 `mineru parse`（parse_results 依次取）和 `mineru server status`（statuses 依次取，取完重复最后一个）。"""

    def __init__(self, parse_results, statuses=()):
        self.parse_results = list(parse_results)
        self.statuses = list(statuses)
        self.calls: list[list[str]] = []

    def run(self, cmd, *a, **k):
        self.calls.append(cmd)
        if cmd[:3] == ["mineru", "server", "status"]:
            if not self.statuses:  # 读不到状态：脚本按「不知道是什么模式」处理
                return SimpleNamespace(returncode=1, stdout="")
            st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return SimpleNamespace(returncode=0, stdout=json.dumps(st))
        assert cmd[:2] == ["mineru", "parse"], cmd
        result = self.parse_results.pop(0)
        if "error" not in result:
            out = Path(cmd[cmd.index("-o") + 1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(result.get("_md", "# 正文\n"), encoding="utf-8")
        return SimpleNamespace(returncode=0 if "error" not in result else 1, stdout=json.dumps(result))

    def parse_tiers(self):
        return [c[c.index("--tier") + 1] if "--tier" in c else None for c in self.calls if c[1] == "parse"]

    def status_calls(self):
        return sum(1 for c in self.calls if c[1] == "server")


def _err(code):
    return {"error": {"code": code, "message": f"{code} msg"}}


def _ok(tier):
    return {"parse": {"status": "done", "tier": tier}}


def _args(**kw):
    base = dict(method=None, lang=None, mineru_backend=None, start=None, end=None, wait=60,
                tier=None, force=False, remote=False, engine_wait=120)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def run(conv, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(conv, "ENGINE_POLL_INTERVAL", 0)
    started: list[list[str]] = []
    monkeypatch.setattr(conv, "run_backend", lambda cmd: started.append(cmd) or 0)
    src = tmp_path / "书.pdf"
    src.write_bytes(b"%PDF-1.4")

    def _run(fake: FakeMineru, **kw):
        monkeypatch.setattr(conv.subprocess, "run", fake.run)
        out = conv.run_mineru_v4(src, tmp_path, _args(**kw))
        return out, capsys.readouterr().err, started

    return _run


def test_auto_start_waits_for_engine_then_parses_at_quality(run):
    fake = FakeMineru(
        [_err("server_not_running"), _ok("standard")],
        statuses=[{"status": "starting"}, _status(starting=True), READY],
    )
    out, log, started = run(fake)
    assert started == [["mineru", "server", "start"]]
    assert fake.parse_tiers() == [None, None]  # 没降到 flash
    assert fake.status_calls() == 3
    assert "engine ready: supported tiers=basic,standard,advanced" in log
    assert "[mineru] tier=standard" in log.splitlines()
    assert out.is_file()


def test_running_server_with_loading_engine_waits_and_retries(run):
    fake = FakeMineru([_err("quality_tier_unavailable"), _ok("standard")], statuses=[_status(starting=True), READY])
    _, log, started = run(fake)
    assert started == []
    assert fake.parse_tiers() == [None, None]
    assert "fallback" not in log


def test_disabled_engine_falls_back_to_flash_with_reason(run):
    fake = FakeMineru([_err("server_not_running"), _err("quality_tier_unavailable"), _ok("flash")],
                      statuses=[_status(mode="disabled")])
    _, log, _ = run(fake)
    assert fake.parse_tiers() == [None, None, "flash"]
    assert "parse_server.local.mode=disabled" in log
    assert "fallback: retrying with --tier flash" in log
    assert "[mineru] tier=flash" in log.splitlines()


def test_engine_timeout_falls_back_to_flash(run, conv, monkeypatch):
    monkeypatch.setattr(conv, "wait_for_engine", lambda timeout, **k: ("starting", [], "local parse engine is starting"))
    fake = FakeMineru([_err("quality_tier_unavailable"), _ok("flash")])
    _, log, _ = run(fake)
    assert fake.parse_tiers() == [None, "flash"]  # 引擎没起来就不重试原档位
    assert "engine not ready (local parse engine is starting)" in log


def test_engine_wait_zero_skips_status_polling(run):
    fake = FakeMineru([_err("quality_tier_unavailable"), _ok("flash")], statuses=[READY])
    _, log, _ = run(fake, engine_wait=0)
    assert "waiting up to" not in log
    assert fake.status_calls() == 1  # 不轮询；只在降到 flash 前看一次是不是自部署模式（#321）
    assert fake.parse_tiers() == [None, "flash"]


def test_explicit_flash_never_waits(run):
    fake = FakeMineru([_err("server_not_running"), _ok("flash")], statuses=[READY])
    run(fake, tier="flash")
    assert fake.status_calls() == 0


def test_explicit_quality_tier_waits_but_never_falls_back(run):
    fake = FakeMineru([_err("quality_tier_unavailable")], statuses=[_status(mode="disabled")])
    with pytest.raises(Exception, match="quality_tier_unavailable"):
        run(fake, tier="standard")
    assert fake.parse_tiers() == ["standard"]


@pytest.mark.parametrize("code", ["doclib_upgrade_required", "invalid_doclib_token"])
def test_pre_upgrade_server_logs_restart_hint_and_never_restarts(run, conv, monkeypatch, capsys, code):
    # MinerU 4.2 起 CLI 与 doclib 服务间要 token；升级前起的 4.0.x 服务仍在跑时被拒。
    # 只提示、判失败（auto 会退到 marker），不替用户重启可能正在为别人解析的服务。
    backend_calls: list[list[str]] = []
    monkeypatch.setattr(conv, "run_backend", lambda cmd: backend_calls.append(cmd) or 0)
    fake = FakeMineru([_err(code)], statuses=[READY])
    with pytest.raises(conv.BackendFailed, match=code):
        run(fake)
    assert backend_calls == []  # 没有 server stop/start
    assert fake.parse_tiers() == [None]  # 不重试、不降 flash
    assert fake.status_calls() == 1  # 不等引擎；只在抛错前看一次是不是自部署模式（#321）
    assert "mineru server stop && mineru server start" in capsys.readouterr().err


def test_other_failures_get_no_restart_hint(run, conv, capsys):
    # 反例：提示只给这两个错误码，别的失败（含显式档位不可用）不能也让用户去重启服务。
    fake = FakeMineru([_err("quality_tier_unavailable")], statuses=[_status(mode="disabled")])
    with pytest.raises(conv.BackendFailed):
        run(fake, tier="standard")
    assert "server stop" not in capsys.readouterr().err


def test_remote_never_waits_for_local_engine(run):
    fake = FakeMineru([_err("server_not_running"), _ok("standard")], statuses=[READY])
    run(fake, remote=True)
    assert fake.status_calls() == 0


def test_status_command_failure_is_not_ready(conv, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("mineru", 30)

    monkeypatch.setattr(conv.subprocess, "run", boom)
    assert conv.local_engine_state(conv.mineru_server_status())[0] == "starting"


def test_mineru_pipes_decode_as_utf8(conv, monkeypatch, tmp_path):
    """MinerU 4 的 std 流固定 UTF-8（与 locale 无关）：skill 读它的 stdout 必须按 UTF-8 解，
    否则 Windows（cp1252 / cp936）上 --json 里的中文产物路径解成乱码，被误判「没有产出」而悄悄降级。"""
    seen: list[dict] = []
    fake = FakeMineru([_ok("standard")], statuses=[READY])

    def run(cmd, *a, **k):
        seen.append(k)
        if cmd[1] == "--version":
            return SimpleNamespace(returncode=0, stdout="MinerU version: 4.0.12\n")
        return fake.run(cmd, *a, **k)

    monkeypatch.setattr(conv.subprocess, "run", run)
    src = tmp_path / "书.pdf"
    src.write_bytes(b"%PDF-1.4")
    conv.run_mineru_v4(src, tmp_path, _args())
    conv.mineru_server_status()
    assert conv.mineru_major_version() == 4
    assert len(seen) == 3
    assert all(k.get("encoding") == "utf-8" and k.get("errors") == "replace" for k in seen), seen
    assert not any(k.get("text") for k in seen)


def test_load_dotenv_reads_utf8_regardless_of_locale(conv, tmp_path):
    p = tmp_path / ".env"
    p.write_bytes("﻿# 中文注释\nKEY=值\n".encode("utf-8"))  # 带 BOM 也认
    assert conv.load_dotenv(p) == {"KEY": "值"}


# --------------------------------------------------------------------------- #
# MinerU 4.0.12：第一次见到的 Office 文档只出第 1 页（页标记却写「page 1 of N」），再问一次走缓存才全
# --------------------------------------------------------------------------- #

P1 = "<!-- page 1 of 2 -->\n\n甲\n"
FULL = P1 + "\n<!-- page 2 of 2 -->\n\n乙\n"


def _ok_md(md, tier="flash"):
    return {"parse": {"status": "done", "tier": tier}, "_md": md}


@pytest.mark.parametrize(
    ("md", "cov"),
    [("无页标记", (0, 0)), (P1, (1, 2)), (FULL, (2, 2)),
     ("<!-- page 3 of 5 -->\n<!-- page 1 of 5 -->", (3, 5))],
)
def test_page_coverage(conv, md, cov):
    assert conv.page_coverage(md) == cov


def _run_doc(conv, monkeypatch, tmp_path, capsys, fake, suffix):
    monkeypatch.setattr(conv.subprocess, "run", fake.run)
    src = tmp_path / f"文档{suffix}"
    src.write_bytes(b"PK")
    out = conv.run_mineru_v4(src, tmp_path, _args())
    return out, capsys.readouterr().err


def test_truncated_office_output_is_asked_again(conv, monkeypatch, tmp_path, capsys):
    fake = FakeMineru([_ok_md(P1), _ok_md(FULL)])
    out, log = _run_doc(conv, monkeypatch, tmp_path, capsys, fake, ".docx")
    assert len(fake.parse_tiers()) == 2
    assert "--force" not in fake.calls[1]  # 第二次靠缓存，不强制重解析
    assert out.read_text(encoding="utf-8") == FULL
    assert "output covers 1 of 2 pages; asking again" in log
    assert "[mineru] tier=flash" in log.splitlines()


def test_still_truncated_after_retry_fails(conv, monkeypatch, tmp_path, capsys):
    fake = FakeMineru([_ok_md(P1), _ok_md(P1)])
    with pytest.raises(conv.BackendFailed, match="still covers only 1 of 2 pages"):
        _run_doc(conv, monkeypatch, tmp_path, capsys, fake, ".pptx")


@pytest.mark.parametrize("md", [FULL, "# 无页标记\n"])
def test_complete_office_output_parsed_once(conv, monkeypatch, tmp_path, capsys, md):
    fake = FakeMineru([_ok_md(md)])
    _run_doc(conv, monkeypatch, tmp_path, capsys, fake, ".docx")
    assert len(fake.parse_tiers()) == 1


def test_pdf_page_markers_not_checked(conv, monkeypatch, tmp_path, capsys):
    """PDF 显式传了 --pages（--start/--end 时只取一段本属正常），不做覆盖检查。"""
    fake = FakeMineru([_ok_md(P1, tier="standard")])
    _run_doc(conv, monkeypatch, tmp_path, capsys, fake, ".pdf")
    assert len(fake.parse_tiers()) == 1


# ── 自部署解析服务（parse_server.local.mode=self_hosted）不可用时不降级（#321）──────────────

SH_DOWN = _status(mode="self_hosted", error="parse_server_unavailable")
SH_BAD_KEY = _status(mode="self_hosted", error="invalid_api_key")
SH_READY = _status(mode="self_hosted", healthy=True, tiers=("standard",))


def test_self_hosted_wait_is_capped(conv, monkeypatch):
    monkeypatch.setattr(conv, "mineru_server_status", lambda: SH_DOWN)
    now = [0.0]
    state, _, reason = conv.wait_for_engine(
        180, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0]
    )
    assert state == "starting" and reason == "parse_server_unavailable: boom"
    assert conv.SELF_HOSTED_WAIT <= now[0] <= conv.SELF_HOSTED_WAIT + conv.ENGINE_POLL_INTERVAL


def test_self_hosted_wait_respects_a_shorter_engine_wait(conv, monkeypatch):
    monkeypatch.setattr(conv, "mineru_server_status", lambda: SH_DOWN)
    now = [0.0]
    conv.wait_for_engine(6, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    assert now[0] <= 6 + conv.ENGINE_POLL_INTERVAL


def test_self_hosted_unreachable_never_falls_back_to_flash(run, conv, monkeypatch):
    monkeypatch.setattr(conv, "SELF_HOSTED_WAIT", 0)
    fake = FakeMineru([_err("quality_tier_unavailable")], statuses=[SH_DOWN])
    with pytest.raises(conv.BackendRequired, match="self-hosted parse service") as exc:
        run(fake)
    assert "service probe: parse_server_unavailable: boom" in str(exc.value)  # 说得出为什么不可用
    assert fake.parse_tiers() == [None]


def test_self_hosted_no_wait_still_never_falls_back(run, conv):
    fake = FakeMineru([_err("quality_tier_unavailable")], statuses=[SH_DOWN])
    with pytest.raises(conv.BackendRequired):
        run(fake, engine_wait=0)
    assert fake.parse_tiers() == [None]


@pytest.mark.parametrize("busy", [{"status": "starting"}, {"error": {"code": "timeout", "message": "x"}}])
def test_self_hosted_mode_is_read_again_when_the_server_is_busy(run, conv, busy):
    # 服务忙时 `mineru server status` 答不出模式：再问，不能当成「不是自部署」而降级
    fake = FakeMineru([_err("quality_tier_unavailable")], statuses=[busy, SH_DOWN, busy, SH_DOWN])
    with pytest.raises(conv.BackendRequired):
        run(fake, engine_wait=0)
    assert fake.parse_tiers() == [None]


BUSY = {"status": "starting"}


def test_confirmed_self_hosted_survives_unreadable_status_after_waiting(run, conv, monkeypatch):
    # 等待期间确认过自部署，之后一直读不到模式：不能推翻，不降到 flash
    monkeypatch.setattr(conv, "SELF_HOSTED_WAIT", 0)
    fake = FakeMineru([_err("quality_tier_unavailable")], statuses=[SH_DOWN, BUSY])
    with pytest.raises(conv.BackendRequired, match="service probe: parse_server_unavailable"):
        run(fake)
    assert fake.parse_tiers() == [None]


def test_confirmed_self_hosted_survives_unreadable_status_in_error_handling(run, conv):
    # 降级检查时确认过，抛错前读不到：仍是最终失败，不交给 marker / pypdf
    fake = FakeMineru([_err("quality_tier_unavailable")], statuses=[SH_DOWN, BUSY])
    with pytest.raises(conv.BackendRequired):
        run(fake, engine_wait=0)
    assert fake.status_calls() == 2


def test_self_hosted_service_recovering_within_a_probe_cycle_is_used(conv, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(conv, "mineru_server_status", lambda: SH_READY if now[0] >= 50 else SH_DOWN)
    state, _, _ = conv.wait_for_engine(
        180, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0]
    )
    assert state == "ready"


def test_unreadable_mode_is_logged_and_bounded(run, conv, capsys):
    fake = FakeMineru([_err("boom")])
    with pytest.raises(conv.BackendFailed):
        run(fake)
    assert fake.status_calls() == conv.MODE_READ_ATTEMPTS
    assert "could not read parse_server.local.mode" in capsys.readouterr().err


def test_self_hosted_bad_key_after_cold_start_fails_at_once(run, conv):
    fake = FakeMineru([_err("server_not_running"), _err("invalid_api_key")], statuses=[SH_BAD_KEY])
    with pytest.raises(conv.BackendRequired, match="invalid_api_key"):
        run(fake)
    assert fake.status_calls() == 2  # 等待时一次就判定，抛错前再确认一次模式


@pytest.mark.parametrize("code", ["invalid_api_key", "parse_server_unavailable", "boom"])
def test_self_hosted_failure_while_parsing_is_final(run, conv, code):
    # 探测健康、提交任务才出错（服务过载等）：不论错误码都不降级
    fake = FakeMineru([_err(code)], statuses=[SH_READY])
    with pytest.raises(conv.BackendRequired, match=code):
        run(fake)


def test_self_hosted_healthy_parses_normally(run):
    fake = FakeMineru([_ok("standard")], statuses=[SH_READY])
    _, log, _ = run(fake)
    assert "[mineru] tier=standard" in log.splitlines()


@pytest.mark.parametrize("kw", [{"tier": "flash"}, {"remote": True}])
def test_self_hosted_does_not_affect_parses_that_do_not_use_it(run, conv, kw):
    fake = FakeMineru([_err("boom")], statuses=[SH_DOWN])
    with pytest.raises(conv.BackendFailed):
        run(fake, **kw)


def test_self_hosted_does_not_affect_office_files(conv, monkeypatch, tmp_path, capsys):
    fake = FakeMineru([_err("boom")], statuses=[SH_DOWN])
    with pytest.raises(conv.BackendFailed):
        _run_doc(conv, monkeypatch, tmp_path, capsys, fake, ".pptx")


def test_managed_failure_still_moves_on(run, conv):
    fake = FakeMineru([_err("boom")], statuses=[READY])
    with pytest.raises(conv.BackendFailed):
        run(fake)


def test_required_backend_failure_stops_the_chain(conv, monkeypatch, tmp_path, capsys):
    def required(*a):
        raise conv.BackendRequired("service down")

    called = []
    monkeypatch.setitem(conv.BACKENDS, "mineru", required)
    monkeypatch.setitem(conv.BACKENDS, "marker", lambda *a: called.append("marker"))
    with pytest.raises(SystemExit) as exc:
        conv._run_backends(["mineru", "marker"], tmp_path / "a.pdf", tmp_path, _args(), {})
    assert exc.value.code == 1 and called == []
    assert "[mineru] failed: service down" in capsys.readouterr().err
