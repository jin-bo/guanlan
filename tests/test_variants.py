"""heal --dry-run 的疑似同义 / 变体断链聚类（零 LLM，只给提示）。"""

import json
from pathlib import Path

from conftest import write_page

from guanlan.heal import run_heal
from guanlan.variants import format_groups, variant_groups


def _groups(targets):
    return [[t for t, _ in g.members] for g in variant_groups(targets)]


def test_groups_real_world_variants():
    """实测库里的三类：去「中华人民共和国」前缀、委员会名称增删两字、前缀表的头尾包含链。"""
    got = _groups(
        [
            ("示例部", 161),
            ("中华人民共和国示例部", 127),
            ("全国示例技术标准化技术委员会", 646),
            ("全国示例技术标准化委员会", 9),
            ("全国示例技术信息标准化技术委员会", 7),
            ("前缀表", 30),
            ("字段前缀表", 20),
            ("示例字段前缀表", 10),
        ]
    )
    assert got == [
        ["全国示例技术标准化技术委员会", "全国示例技术标准化委员会", "全国示例技术信息标准化技术委员会"],
        ["示例部", "中华人民共和国示例部"],
        ["前缀表", "字段前缀表", "示例字段前缀表"],
    ]


def test_not_grouped_when_numbers_differ():
    assert _groups([("GA/T 7101", 5), ("GA/T 7102", 5), ("第一部分", 2), ("第二部分", 2)]) == []


def test_sibling_terms_not_grouped():
    """等长差两字的并列词、常见上位词的多个下位词、3 字短词差一字，都不连。"""
    assert _groups([("甲乙信息系统", 3), ("丙丁信息系统", 3)]) == []
    hub = [("信息系统", 9), ("甲乙信息系统", 3), ("丙丁信息系统", 2), ("戊己管理信息系统", 2), ("庚信息系统", 2)]
    assert _groups(hub) == []
    assert _groups([("示例部", 5), ("示例厅", 5)]) == []


def test_hub_filter_keeps_genuine_pair():
    """上位词过滤只在较短者是 4 个以上目标的头尾时生效；少于这个数的头尾包含照常连（防漏报）。"""
    assert _groups([("规则集", 4), ("甲类规则集", 3), ("乙类规则集", 2)]) == [["规则集", "甲类规则集", "乙类规则集"]]


def test_typo_and_case_variants():
    assert _groups([("数据元素标识", 3), ("数据元素标示", 2)]) == [["数据元素标识", "数据元素标示"]]
    assert _groups([("Transformer", 3), ("transformer ", 2)]) == [["Transformer", "transformer "]]


def test_format_groups():
    assert format_groups(variant_groups([("示例部", 2), ("中华人民共和国示例部", 3)])) == [
        "    中华人民共和国示例部（3） ≈ 示例部（2）"
    ]


def _ref(kb: Path, name: str, *targets: str) -> None:
    write_page(kb, f"wiki/concepts/{name}.md", body="见 " + "、".join(f"[[{t}]]" for t in targets))


def test_heal_dry_run_lists_variant_groups(kb: Path, capsys):
    _ref(kb, "a", "示例部", "中华人民共和国示例部", "大模型")
    _ref(kb, "b", "示例部", "中华人民共和国示例部", "大模型")
    run_heal(root=kb, dry_run=True)
    out = capsys.readouterr().out
    assert "1 组疑似同一事物的不同写法" in out
    assert "中华人民共和国示例部（2） ≈ 示例部（2）" in out
    run_heal(root=kb, dry_run=True, json_output=True)
    data = json.loads(capsys.readouterr().out)
    assert data["variant_groups"] == [
        [{"target": "中华人民共和国示例部", "ref_count": 2}, {"target": "示例部", "ref_count": 2}]
    ]


def test_heal_dry_run_json_unchanged_without_variants(kb: Path, capsys):
    _ref(kb, "a", "大模型", "gpt")
    _ref(kb, "b", "大模型", "gpt")
    run_heal(root=kb, dry_run=True, json_output=True)
    assert set(json.loads(capsys.readouterr().out)) == {"worklist", "postponed"}
