"""`check` 的非阻断警告 `conflicts.malformed`：冲突节里不合约定格式的条目（`guanlan conflicts` 读不到）。"""

import json
import re
from pathlib import Path

import pytest
from conftest import make_runner, write_page

from guanlan.check import CONFLICT_MALFORMED, check_entrypoint, run_check
from guanlan.conflicts import malformed_reason, parse_entry
from guanlan.gate import check_baseline, enforce, run_guarded_write_result, snapshot_raw

GOOD = "- 甲说一（[[a]]）— open · 待核 · 缺发文年份"
BAD = "- 乙说二（[[a]]）— open · 缺发文年份"  # 实测：漏写「· 待核 ·」


def _src(kb: Path) -> None:
    write_page(kb, "wiki/sources/a.md", type="source", sources='["a"]')


def _section(*items: str, head: str = "正文。\n\n") -> str:
    return head + "## ⚠️ 资料冲突与待核\n\n" + "\n".join(items) + "\n"


def test_check_warns_but_stays_ok(kb: Path, capsys):
    _src(kb)
    write_page(kb, "wiki/concepts/c.md", body=_section(GOOD, BAD))
    result = run_check(kb / "wiki")
    assert result.ok and not result.violations
    assert [(w.kind, w.page) for w in result.warnings] == [(CONFLICT_MALFORMED, "wiki/concepts/c.md")]
    assert "乙说二" in result.warnings[0].detail and result.warnings[0].detail.startswith("第 ")
    assert check_entrypoint(kb, json_output=False) == 0
    out = capsys.readouterr().out
    assert "✓ check 通过" in out and "1 条警告" in out and CONFLICT_MALFORMED in out
    assert check_entrypoint(kb, json_output=True) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and data["warnings"][0]["kind"] == CONFLICT_MALFORMED


def test_check_json_unchanged_without_warnings(kb: Path, capsys):
    _src(kb)
    write_page(kb, "wiki/concepts/c.md", body=_section(GOOD))
    assert check_entrypoint(kb, json_output=True) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"ok", "pages_checked", "violations"}


def test_gate_reports_only_new_malformed_entries(kb: Path):
    _src(kb)
    """写前已有的错格式条目不算本次的；页内上方插入内容让行号变了也不算（基线剥行号）。"""
    page = "wiki/concepts/c.md"
    write_page(kb, page, body=_section(BAD))
    baseline = check_baseline(kb)
    raw = snapshot_raw(kb)
    write_page(kb, page, body=_section(BAD, head="正文。\n\n新增一段。\n\n又一段。\n\n"))
    gate = enforce(kb, raw, baseline=baseline)
    assert gate.ok and not [w for w in gate.warnings if w.kind == CONFLICT_MALFORMED]
    write_page(kb, page, body=_section(BAD, "- 丙说三（[[a]]）— open"))
    gate = enforce(kb, raw, baseline=baseline)
    assert gate.ok  # 不阻断
    new = [w.detail for w in gate.warnings if w.kind == CONFLICT_MALFORMED]
    assert len(new) == 1 and "丙说三" in new[0]


def test_gate_prints_new_malformed_entries(kb: Path, capsys):
    _src(kb)
    from guanlan.gate import run_guarded_write

    def act(root: Path) -> None:
        write_page(root, "wiki/concepts/c.md", body=_section(BAD))

    assert run_guarded_write(kb, "PROMPT", runner=make_runner(act)) == 0
    out = "".join(capsys.readouterr())
    assert "本次新写入 1 条冲突条目格式不对" in out and "乙说二" in out


def test_repair_round_also_lists_new_malformed_entries(kb: Path):
    _src(kb)
    """有阻断违规触发自愈时，新写错格式的冲突条目搭便车进同一份修复清单；单独不触发自愈。"""
    calls = iter(range(10))

    def act(root: Path) -> None:
        if next(calls) == 0:
            write_page(root, "wiki/concepts/c.md", sources='["不存在"]', body=_section(BAD))
        else:
            write_page(root, "wiki/concepts/c.md", body=_section(GOOD))

    runner = make_runner(act)
    result = run_guarded_write_result(kb, "PROMPT", runner=runner)
    assert result.exit_code == 0 and len(runner.calls) == 2
    repair = runner.calls[1]["prompt"]
    assert "sources.unresolved" in repair and CONFLICT_MALFORMED in repair and "乙说二" in repair

    only_malformed = make_runner(lambda root: write_page(root, "wiki/concepts/d.md", body=_section(BAD)))
    assert run_guarded_write_result(kb, "PROMPT", runner=only_malformed).exit_code == 0
    assert len(only_malformed.calls) == 1


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("- 甲（[[a]]）— open · 待核。", "类型「待核」后面有多余的标点"),
        ("- 甲（[[a]]）— open · 缺口 · 附录未入库", "「缺口」不是类型"),
        ("- 甲（[[a]]）— open", "状态后没有类型"),
        ("- 甲（[[a]]）— 部分闭合 · 待核 · 缺附录 B", "没有状态"),
        ("- 甲（[[a]]）— resolved（2026-01-05）· 已对照原件", "状态的位置或写法不对"),
        ("- 甲（`open` · 口径）— 两处单位不同", "状态的位置或写法不对"),
        ("- 甲（[[a]]），结论未定。", "没有状态"),
    ],
)
def test_malformed_reason_names_the_fault(entry: str, expected: str):
    assert parse_entry(entry) is None
    assert expected in malformed_reason(entry)


def test_malformed_reason_clips_long_note():
    reason = malformed_reason("- 甲（[[a]]）— open · " + "很长的备注" * 40)
    assert "…」不是类型" in reason and len(reason) < 150


def test_conventions_examples_match_parser():
    """conventions 的错误/正确对照表须与解析器一致：左列读不到，右列读得到。"""
    doc = Path(__file__).parent.parent / "skills/guanlan-wiki/references/conventions.md"
    text = doc.read_text(encoding="utf-8")
    table = text.split("  | 错误 | 正确 |\n  |---|---|\n", 1)[1].split("\n\n", 1)[0].split("\n- ", 1)[0]
    rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in table.splitlines()]
    assert len(rows) >= 6
    for wrong, right in rows:
        wrong = re.sub(r"（没有状态）$", "", wrong).strip("`")
        assert parse_entry(f"- 甲（[[a]]）{wrong}") is None, wrong
        assert parse_entry(f"- 甲（[[a]]）{right.strip('`')}") is not None, right
