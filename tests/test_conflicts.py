"""`guanlan conflicts` 冲突清单测试：只认约定格式、漏读看得见、含 overview、体检接入。零 LLM。"""

import json

from conftest import write_page

from guanlan.cli import main
from guanlan.conflicts import bilateral_open, parse_entry, scan
from guanlan.doctor import run_doctor

H = "## ⚠️ 资料冲突与待核"


def _page(kb, rel, lines: list[str], *, extra: str = "") -> None:
    write_page(kb, rel, body="正文足够长，避免被判为桩页。\n\n" + H + "\n\n" + "\n".join(lines) + "\n" + extra)


def _kind(text):
    d = parse_entry(text)
    return d and (d["side"], d["status"], d["type"])


def test_parse_entry_accepts_only_the_two_agreed_forms():
    assert _kind("- A 为 8 层（[[示例报告]]）↔ A 为 12 层（[[示例数据]]）— open · 数据冲突 · 待核") == (
        "bilateral", "open", "数据冲突")
    # 双边省略类型：按约定归数据冲突，后面那段算备注
    assert _kind("- A（[[示例报告]]）↔ B（[[示例数据]]）— resolved · 已按新版核对") == (
        "bilateral", "resolved", "数据冲突")
    assert _kind("- 引语未注出处（[[示例报告]]）— open · 待核 · 需核原文") == ("single", "open", "待核")
    # 反引号是同一格式的排版变体
    assert _kind("- 引语未注出处（[[示例报告]]）— `open` · `待核` · 需核原文") == ("single", "open", "待核")
    # 不合约定：括号式状态、单边缺类型、自造类型、没有状态
    assert parse_entry("- **口径未界定**（`open` · 口径）— 说明") is None
    assert parse_entry("- 引语未注出处（[[示例报告]]）— open") is None
    assert parse_entry("- 引语未注出处（[[示例报告]]）— open · 口径 · 说明") is None
    assert parse_entry("- 只是一条说明，没有状态") is None


def test_parse_entry_splits_fields_for_display():
    d = parse_entry("- **A** 为 8 层（[[示例报告]] 3.1）↔ A 为 12 层（[[示例数据]]）— open · 数据冲突 · 待核 · 两处都要回原文")
    assert (d["claim"], d["claim_b"], d["note"]) == (
        "**A** 为 8 层（[[示例报告]] 3.1）", "A 为 12 层（[[示例数据]]）", "待核 · 两处都要回原文")
    d = parse_entry("- A（[[示例报告]]）↔ B（[[示例数据]]）— open · 已按新版核对")
    assert (d["type"], d["note"]) == ("数据冲突", "已按新版核对")
    d = parse_entry("- 引语未注出处（[[示例报告]]）— open · 待核 · 需核原文")
    assert (d["claim"], d["claim_b"], d["note"]) == ("引语未注出处（[[示例报告]]）", "", "需核原文")


def test_arrow_in_prose_is_not_a_bilateral_separator():
    """约定写法里 ↔ 紧跟 A 的出处括号；正文里的「文档↔程序」、同篇两处定位「8.1 ↔ 7.1.1」不算双边。"""
    assert _kind("- 没有文档↔程序的比对步骤（[[示例报告]] 5.3）— open · 待核 · 条文未写") == ("single", "open", "待核")
    assert _kind("- 两处浓度相差两个数量级（8.1 ↔ 7.1.1）— open · 数据冲突 · 说明") == ("single", "open", "数据冲突")


def test_scan_lists_bilateral_open_and_counts_unrecognized(kb):
    _page(kb, "wiki/concepts/Transformer.md", [
        "- 层数 8（[[示例报告]]）↔ 层数 12（[[示例数据]]）— open · 数据冲突 · 待核",
        "- 旧结论（[[示例报告]]）↔ 新结论（[[示例数据]]）— resolved · 时序变化 · 已核",
        "- 引语未注出处（[[示例报告]]）— open · 待核 · 需核原文",
        "- **口径未界定**（`open` · 口径）— 说明",
    ])
    rep = scan(kb)
    bil = bilateral_open(rep)
    assert [(e.page, e.type, e.links) for e in bil] == [
        ("wiki/concepts/Transformer.md", "数据冲突", ["示例报告", "示例数据"])]
    assert len(rep.entries) == 3
    assert [(u.page, u.text) for u in rep.unrecognized] == [
        ("wiki/concepts/Transformer.md", "- **口径未界定**（`open` · 口径）— 说明")]
    assert rep.pages_with_section == 1


def test_malformed_entries_are_never_silently_dropped(kb):
    """漏报是沉默的：冲突节里每个列表项要么识别，要么进「无法识别」，总数守恒。"""
    lines = [
        "- A（[[示例报告]]）↔ B（[[示例数据]]）— open · 解释分歧 · 说明",
        "- 结论未定。`open`",
        "- **范围未界定**（`open` · 可核性缺口）— 说明",
        "- 缺年份（[[示例报告]]）— open · 待核 · 说明",
        "- 两说并存（[[示例报告]]）：open，数据冲突",
    ]
    _page(kb, "wiki/concepts/去中心化金融.md", lines)
    rep = scan(kb)
    assert len(rep.entries) + len(rep.unrecognized) == len(lines)
    assert len(rep.unrecognized) == 3


def test_continuation_lines_join_and_section_ends_at_next_h2(kb):
    _page(kb, "wiki/concepts/Transformer.md", [
        "- 层数 8（[[示例报告]]）↔ 层数 12",
        "  （[[示例数据]]）— open · 数据冲突 · 说明",
    ], extra="\n## 其他\n\n- 这一节的列表项 — open · 待核 · 不该计入\n")
    rep = scan(kb)
    assert len(bilateral_open(rep)) == 1 and bilateral_open(rep)[0].line > 0
    assert rep.unrecognized == []


def test_overview_is_scanned_but_index_and_log_are_not(kb):
    item = "- A（[[示例报告]]）↔ B（[[示例数据]]）— open · 数据冲突 · 说明"
    for name in ("overview.md", "index.md", "log.md"):
        (kb / "wiki" / name).write_text(f"# x\n\n{H}\n\n{item}\n", encoding="utf-8")
    assert [e.page for e in bilateral_open(scan(kb))] == ["wiki/overview.md"]


def test_legacy_heading_and_fenced_example_ignored(kb):
    item = "- A（[[示例报告]]）↔ B（[[示例数据]]）— open · 数据冲突 · 说明"
    write_page(kb, "wiki/concepts/旧页.md", body=f"正文\n\n## ⚠️ 矛盾与存疑\n\n{item}\n")
    write_page(kb, "wiki/concepts/示例页.md", body=f"正文\n\n```\n{H}\n\n{item}\n```\n")
    assert [e.page for e in bilateral_open(scan(kb))] == ["wiki/concepts/旧页.md"]


def test_cli_text_and_json(kb, capsys):
    _page(kb, "wiki/concepts/Transformer.md", [
        "- 层数 8（[[示例报告]]）↔ 层数 12（[[示例数据]]）— open · 数据冲突 · 待核",
        "- 结论未定。`open`",
    ])
    assert main(["-C", str(kb), "conflicts"]) == 0
    out = capsys.readouterr().out
    assert "双边 open：1 条" in out and "无法识别：1 条" in out
    assert main(["-C", str(kb), "conflicts", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert len(d["bilateral_open"]) == 1 and d["unrecognized"] == 1
    assert d["unrecognized_top_pages"] == [["wiki/concepts/Transformer.md", 1]]


def test_doctor_lists_conflicts_as_status_not_counted(kb):
    _page(kb, "wiki/concepts/Transformer.md", [
        "- 层数 8（[[示例报告]]）↔ 层数 12（[[示例数据]]）— open · 数据冲突 · 待核",
        "- 结论未定。`open`",
    ])
    r = run_doctor(kb)
    cats = {c["key"]: c for c in r["categories"]}
    assert cats["conflicts"]["section"] == "status"
    assert cats["conflicts"]["items"] == [{
        "kind": "数据冲突", "page": "wiki/concepts/Transformer.md", "line": 13,
        "claim": "层数 8（[[示例报告]]）", "claim_b": "层数 12（[[示例数据]]）", "note": "待核"}]
    assert cats["conflicts_unrecognized"]["items"] == [
        {"page": "wiki/concepts/Transformer.md", "detail": "1 条写法不合约定格式"}]
    assert r["total"] == sum(c["count"] for c in r["categories"] if c["section"] in ("blocking", "suggest"))


def test_heading_without_emoji_is_still_read(kb):
    item = "- A（[[示例报告]]）↔ B（[[示例数据]]）— open · 数据冲突 · 说明"
    write_page(kb, "wiki/concepts/无图标.md", body=f"正文\n\n## 资料冲突与待核\n\n{item}\n")
    assert [e.page for e in bilateral_open(scan(kb))] == ["wiki/concepts/无图标.md"]


def test_other_list_markers_and_nested_items_are_not_swallowed(kb):
    """`+` / 有序列表项、嵌套子项各算一条：要么识别、要么进「无法识别」，不并进上一条也不丢。"""
    lines = [
        "1. 缺年份（[[示例报告]]）— open · 待核 · 说明",
        "+ 缺口径（[[示例报告]]）— open · 待核 · 说明",
        "- 引语未注出处（[[示例报告]]）— open · 待核 · 说明",
        "  - 子项缺出处（[[示例数据]]）— open · 待核 · 说明",
        "  - 子项只是补充说明",
    ]
    _page(kb, "wiki/concepts/Transformer.md", lines)
    rep = scan(kb)
    assert len(rep.entries) == 4
    assert [u.text for u in rep.unrecognized] == ["- 子项只是补充说明"]


def test_lazy_continuation_and_fence_inside_section(kb):
    _page(kb, "wiki/concepts/Transformer.md", [
        "- 层数 8（[[示例报告]]）↔ 层数 12（[[示例数据]]）",
        "— open · 数据冲突 · 懒续行",
        "",
        "```",
        "## 代码里的标题不结束本节",
        "```",
        "",
        "- 缺年份（[[示例报告]]）— open · 待核 · 说明",
    ])
    rep = scan(kb)
    assert len(bilateral_open(rep)) == 1
    assert len(rep.entries) == 2 and rep.unrecognized == []
