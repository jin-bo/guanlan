"""P4.30.3 一期 A：含「/」的标准号链接（零 LLM，见 docs/P4.30.3-标准库维护.md §1）。"""

import json
from pathlib import Path

import pytest

from guanlan.check import run_check
from guanlan.cli import build_parser
from guanlan.errors import EXIT_CHECK_FAILED, EXIT_OK
from guanlan.graph import build_graph
from guanlan.heal import compute_worklist
from guanlan.kblock import needs_kb_lock
from guanlan.lint import missing_entities
import guanlan.stdlink as stdlink
from guanlan.stdlink import (
    is_slash_std_link,
    parse_std_ref,
    plan_relink,
    relink_entrypoint,
    std_source_index,
)

FM = "---\ntitle: '{title}'\ntype: {type}\ntags: []\n{aliases}sources: []\nlast_updated: 2026-12-04\n---\n\n{body}\n"


def _kb(tmp_path: Path) -> Path:
    (tmp_path / "AGENTAO.md").write_text("# AGENTAO\n", encoding="utf-8")
    (tmp_path / "SCHEMA.md").write_text("# SCHEMA\n", encoding="utf-8")
    (tmp_path / "raw").mkdir()
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "index.md").write_text("# 索引\n", encoding="utf-8")
    (wiki / "log.md").write_text("# 时间线\n", encoding="utf-8")
    (wiki / "overview.md").write_text("综述\n", encoding="utf-8")
    return tmp_path


def _page(root: Path, rel: str, *, title="T", type="concept", aliases=None, body="正文。") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    al = "aliases: [" + ", ".join(f"'{a}'" for a in aliases) + "]\n" if aliases else ""
    p.write_text(FM.format(title=title, type=type, aliases=al, body=body), encoding="utf-8")
    return p


def _std(root: Path, slug: str, title: str, **kw) -> Path:
    return _page(root, f"wiki/sources/{slug}.md", title=title, type="source", **kw)


# ── 识别 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text,key,year",
    [
        ("GA/T 122", "GA/T 122", None),
        ("GA/T 122—2021", "GA/T 122", "2021"),
        ("GB/T 6682-2008 分析实验室用水", "GB/T 6682", "2008"),
        ("GA/T 2075.3—2023", "GA/T 2075.3", "2023"),
        ("SF/Z JD0107011—2011", "SF/Z JD0107011", "2011"),
        ("GA/T 122—2021法庭科学", "GA/T 122", "2021"),
        ("ＧＢ／Ｔ 27025", "GB/T 27025", None),  # 全角，NFKC 后再认
        ("DB11/T 1234-2020", "DB11/T 1234", "2020"),
        ("T/CAS 123-2020", "T/CAS 123", "2020"),
    ],
)
def test_parse_std_ref(text, key, year):
    ref = parse_std_ref(text)
    assert ref is not None and ref.key == key and ref.year == year


@pytest.mark.parametrize("text", ["GB 2312", "JJF 1059", "扫描电镜/能谱", "sources/foo", "GA/T", "GA/T 122abc", "TCP/IP"])
def test_parse_rejects_non_slash_std(text):
    assert parse_std_ref(text) is None


def test_is_slash_std_link_reads_target_only():
    assert is_slash_std_link("GA/T 122|公安行标")
    assert is_slash_std_link("GA/T 122#5.2")
    # 显示文字里有标准号、目标是正常页名：不是
    assert not is_slash_std_link("GAT-122-2021-x|GA/T 122")
    assert not is_slash_std_link("GB 2312")


def test_std_source_index_uses_title_and_aliases(tmp_path):
    root = _kb(tmp_path)
    _std(root, "GAT-122-2019-a", "GA/T 122—2019 旧版")
    _std(root, "GAT-122-2021-a", "GA/T 122—2021 新版")
    _std(root, "x-std", "某规范", aliases=["GB/T 6682—2008"])
    _std(root, "plain", "没有标准号的资料")
    idx = std_source_index(root / "wiki")
    assert idx["GA/T 122"] == [("2019", "GAT-122-2019-a"), ("2021", "GAT-122-2021-a")]
    assert idx["GB/T 6682"] == [("2008", "x-std")]
    assert len(idx) == 2


# ── check / graph / heal ─────────────────────────────────────────────


def test_check_explains_slash_link(tmp_path):
    root = _kb(tmp_path)
    _page(root, "wiki/concepts/甲.md", body="见 [[GA/T 122]] 与 [[不存在的页]]。")
    details = sorted(v.detail for v in run_check(root / "wiki").violations if v.kind == "wikilink.broken")
    assert any("含「/」" in d and "「t 122」" in d and "[[页名|GA/T 122]]" in d for d in details)
    assert "[[不存在的页]] 无对应页面" in details


def test_heal_and_lint_skip_slash_std_targets(tmp_path):
    root = _kb(tmp_path)
    for name in ("甲", "乙", "丙"):
        _page(root, f"wiki/concepts/{name}.md", body="见 [[GA/T 122]]、[[GB/T 6682]] 与 [[缺失实体]]。")
    wiki = root / "wiki"
    g = build_graph(wiki)
    assert g.slash_std_targets == {"t 122", "t 6682"}
    assert {e.target for e in g.broken} >= {"t 122", "t 6682"}  # 断链照报
    assert [m.target for m in missing_entities(wiki)] == ["缺失实体"]
    assert [w.target for w in compute_worklist(wiki)] == ["缺失实体"]


def test_same_key_from_normal_link_still_missing_entity(tmp_path):
    """同一个键另有正常写法（[[t 122]]）引用时，仍按缺失实体算：只跳过纯由标准号写法产生的键。"""
    root = _kb(tmp_path)
    _page(root, "wiki/concepts/甲.md", body="[[GA/T 122]]")
    _page(root, "wiki/concepts/乙.md", body="[[t 122]]")
    _page(root, "wiki/concepts/丙.md", body="[[t 122]]")
    assert [m.target for m in missing_entities(root / "wiki")] == ["t 122"]


# ── relink ───────────────────────────────────────────────────────────


def _setup(root: Path) -> Path:
    _std(root, "GAT-122-2019-a", "GA/T 122—2019 旧版")
    _std(root, "GAT-122-2021-a", "GA/T 122—2021 新版")
    _std(root, "GBT-6682-2008-a", "GB/T 6682—2008 分析实验室用水")
    body = "\n".join(
        [
            "一行：[[GA/T 122]]、[[GA/T 122—2019|旧版]]、[[GB/T 6682#4.1]]。",
            "库外：[[GA/T 999—2020]]，版本不在库：[[GA/T 122—2008]]。",
            "非标准号：[[扫描电镜/能谱]]。",
            "`见 [[GA/T 122]]` 代码里不动。",
            "<!-- [[GA/T 122]] -->",
            "已能解析的 [[GAT-122-2021-a|GA/T 122]] 不动。",
        ]
    )
    return _page(root, "wiki/concepts/甲.md", body=body)


def test_plan_relink(tmp_path):
    root = _kb(tmp_path)
    _setup(root)
    plan = plan_relink(root / "wiki")
    got = {(e.old, e.new, e.action, e.assumed_latest) for e in plan.edits}
    assert got == {
        ("[[GA/T 122]]", "[[GAT-122-2021-a|GA/T 122]]", "link", True),
        ("[[GA/T 122—2019|旧版]]", "[[GAT-122-2019-a|旧版]]", "link", False),
        ("[[GB/T 6682#4.1]]", "[[GBT-6682-2008-a#4.1|GB/T 6682]]", "link", True),
        ("[[GA/T 999—2020]]", "GA/T 999—2020", "plain", False),
        ("[[GA/T 122—2008]]", "GA/T 122—2008", "plain", False),
    }
    assert [(s.old, s.reason) for s in plan.skipped] == [("[[扫描电镜/能谱]]", "不是标准号，未处理")]
    assert {e.line for e in plan.edits} == {9, 10}  # frontmatter 7 行 + 空行之后


def test_relink_preview_writes_nothing(tmp_path, capsys):
    root = _kb(tmp_path)
    page = _setup(root)
    before = page.read_bytes()
    assert relink_entrypoint(root, yes=False, json_output=False) == EXIT_OK
    assert page.read_bytes() == before
    out = capsys.readouterr().out
    assert "预览" in out and "按库内最新版补" in out


def test_relink_apply(tmp_path, capsys):
    root = _kb(tmp_path)
    page = _setup(root)
    n_before = len(run_check(root / "wiki").violations)
    assert relink_entrypoint(root, yes=True, json_output=True) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["applied"] and len(data["edits"]) == 5
    text = page.read_text(encoding="utf-8")
    assert "一行：[[GAT-122-2021-a|GA/T 122]]、[[GAT-122-2019-a|旧版]]、[[GBT-6682-2008-a#4.1|GB/T 6682]]。" in text
    assert "库外：GA/T 999—2020，版本不在库：GA/T 122—2008。" in text
    assert "`见 [[GA/T 122]]` 代码里不动。" in text and "<!-- [[GA/T 122]] -->" in text
    assert len(run_check(root / "wiki").violations) == n_before - 5
    # 幂等：再跑只剩未处理项
    assert not plan_relink(root / "wiki").edits


def test_relink_ambiguous_left_alone(tmp_path):
    root = _kb(tmp_path)
    _std(root, "GAT-1-2020-part1", "GA/T 1—2020 第 1 部分")
    _std(root, "GAT-1-2020-part2", "GA/T 1—2020 第 2 部分")
    _page(root, "wiki/concepts/甲.md", body="[[GA/T 1—2020]]")
    plan = plan_relink(root / "wiki")
    assert not plan.edits and "同号同年有 2 页" in plan.skipped[0].reason


def test_relink_table_rows_use_escaped_pipe(tmp_path):
    """表格行里改成 `[[页名\\|显示]]`（转义竖线不拆列，`split_wikilink` 认它）；写后真的解析到 source 页。"""
    root = _kb(tmp_path)
    _std(root, "GAT-122-2021-a", "GA/T 122—2021 新版")
    _page(root, "wiki/concepts/甲.md", body="| 标准 | 说明 |\n|---|---|\n| [[GA/T 122]] | [[GA/T 999]] |\n")
    plan = plan_relink(root / "wiki")
    assert [(e.old, e.new) for e in plan.edits] == [
        ("[[GA/T 122]]", "[[GAT-122-2021-a\\|GA/T 122]]"),
        ("[[GA/T 999]]", "GA/T 999"),
    ]
    assert not plan.skipped
    n_before = len(run_check(root / "wiki").violations)
    assert relink_entrypoint(root, yes=True, json_output=True) == EXIT_OK
    assert len(run_check(root / "wiki").violations) == n_before - 2


# ── --all-std：不含「/」的标准号 ─────────────────────────────────────────


@pytest.mark.parametrize(
    "text,key,year",
    [
        ("GA-T 5001 示例规则集", "GA/T 5001", None),
        ("GB-T 6001", "GB/T 6001", None),
        ("GA 3001", "GA 3001", None),
        ("GB 7001—1999", "GB 7001", "1999"),
        ("GB7001", "GB 7001", None),  # 代号紧贴编号不能拆成「GB70 01」
        ("GA-T 4001.3-2016 某某", "GA/T 4001.3", "2016"),
        ("GA/T 122—2021", "GA/T 122", "2021"),  # 与 parse_std_ref 同键
        ("JJF 1059.1", "JJF 1059.1", None),
        ("DB11 9876", "DB11 9876", None),
        ("ISO 9001", "ISO 9001", None),
        ("ISO/IEC 27001:2013", "ISO/IEC 27001", "2013"),
        ("IEC 62443-3-3", "IEC 62443-3-3", None),
        ("ISO/IEC TR 20000-2", "ISO/IEC TR 20000-2", None),
    ],
)
def test_parse_any_std_ref(text, key, year):
    ref = stdlink.parse_any_std_ref(text)
    assert ref is not None and (ref.key, ref.year) == (key, year)


@pytest.mark.parametrize("text", ["PM 2.5", "PS 2", "GA 38", "示例部", "QQ群", "TCP/IP", "IPv6"])
def test_parse_any_std_ref_rejects(text):
    assert stdlink.parse_any_std_ref(text) is None


def test_relink_all_std(tmp_path):
    """默认只修含「/」的；`all_std` 另修短横、无斜杠代号与 ISO，非标准号的普通断链不列。"""
    root = _kb(tmp_path)
    _std(root, "GAT-5001-2011-a", "GA/T 5001—2011 示例规则集")
    _std(root, "GB-7001-1999-a", "GB 7001—1999 示例编码规则")
    _page(
        root,
        "wiki/concepts/甲.md",
        body="[[GA-T 5001 示例规则集]]、[[GB 7001]]、[[GA 3001]]、[[ISO/IEC 27001:2013]]、[[示例部]]、[[GA/T 9]]",
    )
    assert [e.old for e in plan_relink(root / "wiki").edits] == ["[[GA/T 9]]"]
    plan = plan_relink(root / "wiki", all_std=True)
    assert [(e.old, e.new) for e in plan.edits] == [
        ("[[GA-T 5001 示例规则集]]", "[[GAT-5001-2011-a|GA-T 5001 示例规则集]]"),
        ("[[GB 7001]]", "[[GB-7001-1999-a|GB 7001]]"),
        ("[[GA 3001]]", "GA 3001"),
        ("[[ISO/IEC 27001:2013]]", "ISO/IEC 27001:2013"),
        ("[[GA/T 9]]", "GA/T 9"),
    ]
    assert not plan.skipped  # [[示例部]] 是普通缺页，与本命令无关


def test_relink_all_std_cli(tmp_path, capsys):
    root = _kb(tmp_path)
    _page(root, "wiki/concepts/甲.md", body="[[GA 3001]]")
    assert build_parser().parse_args(["repair", "links", "--all-std"]).all_std
    assert relink_entrypoint(root, yes=False, json_output=True, all_std=True) == EXIT_OK
    assert [e["new"] for e in json.loads(capsys.readouterr().out)["edits"]] == ["GA 3001"]


def test_std_source_index_reads_raw_standard_code(tmp_path):
    """title 没以标准号开头（模型改写了标题）的 source 页，按 raw_digest 指向的 raw 的 `standard.code` 认。"""
    root = _kb(tmp_path)
    (root / "raw" / "std").mkdir()
    (root / "raw" / "std" / "x.md").write_text(
        "---\ntitle: 示例服务总线\nstandard:\n  code: GA/T 8001—2017\n---\n\n正文\n", encoding="utf-8"
    )
    p = _std(root, "GAT-8001-2017", "示例服务总线技术要求")
    digest = "raw_digest: 'raw/std/x.md@sha256:" + "0" * 64 + "'"
    text = p.read_text(encoding="utf-8").replace("sources: []", "sources: []\n" + digest)
    p.write_text(text, encoding="utf-8")
    assert std_source_index(root / "wiki") == {"GA/T 8001": [("2017", "GAT-8001-2017")]}


def test_relink_keeps_crlf(tmp_path):
    root = _kb(tmp_path)
    _std(root, "GAT-122-2021-a", "GA/T 122—2021 新版")
    p = root / "wiki/concepts/甲.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"---\r\ntitle: x\r\ntype: concept\r\n---\r\n\r\n[[GA/T 122]]\r\n")
    assert relink_entrypoint(root, yes=True, json_output=True) == EXIT_OK
    assert p.read_bytes() == b"---\r\ntitle: x\r\ntype: concept\r\n---\r\n\r\n[[GAT-122-2021-a|GA/T 122]]\r\n"


def test_relink_rolls_back_when_check_gets_worse(tmp_path, monkeypatch, capsys):
    root = _kb(tmp_path)
    page = _setup(root)
    before = page.read_bytes()
    calls = iter([1, 99])

    class _R:
        def __init__(self, n):
            self.violations = [None] * n

    monkeypatch.setattr("guanlan.check.run_check", lambda wiki: _R(next(calls)))
    assert relink_entrypoint(root, yes=True, json_output=False) == EXIT_CHECK_FAILED
    assert page.read_bytes() == before
    assert "已全部还原" in capsys.readouterr().err


def test_cli_wiring():
    args = build_parser().parse_args(["repair", "links"])
    assert args.command == "repair" and args.repair_action == "links" and not needs_kb_lock(args)
    assert needs_kb_lock(build_parser().parse_args(["repair", "links", "--yes"]))
    with pytest.raises(SystemExit):
        build_parser().parse_args(["repair"])  # 子命令必填


def test_module_main_previews(tmp_path, capsys):
    root = _kb(tmp_path)
    assert stdlink.main(["-C", str(root)]) == EXIT_OK
    assert "没有含「/」的断链" in capsys.readouterr().out
