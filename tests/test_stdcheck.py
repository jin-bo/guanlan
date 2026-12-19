"""P4.30.3 三期 D：标准 raw 的结构体检（`guanlan stdcheck`；零 LLM，只读，只报告）。

夹具都是虚构的标准号与条文。误报护栏一条对应 nsstd 实测里见过的一种误报。
"""

from __future__ import annotations

import json
from pathlib import Path

from test_stdnorm import DOC

from guanlan.cli import main as cli_main
from guanlan.kblock import acquire
from guanlan.oneclick import prepare
from guanlan.stdcheck import check_body, check_text, scan


def _kinds(body: str) -> list[tuple[str, int]]:
    return [(f.kind, f.line) for f in check_body(body)]


GOOD = """# 前言

示例。

# 1 范围

本文件规定。

# 2 规范性引用文件

# 3 术语和定义

## 3.1 示例 example

# 4 要求

## 4.1 总则

### 4.1.1 细则

# 附录A （资料性） 示例

## A.1 总则

## A.2 细则
"""


def test_well_formed_standard_has_no_findings():
    assert check_body(GOOD) == []


# ── 章条编号 ─────────────────────────────────────────────────────────────────


def test_chapter_gap_and_start():
    body = "# 2 规范性引用文件\n\n# 3 术语和定义\n\n# 5 要求\n"
    assert _kinds(body) == [("chapter.start", 1), ("chapter.gap", 5)]


def test_clause_prefix_outside_its_chapter():
    body = "# 1 范围\n\n# 2 要求\n\n## 2.1 总则\n\n## 3.2 误编的条\n\n# 3 试验\n"
    assert _kinds(body) == [("clause.prefix", 7)]


def test_lost_number_on_unnumbered_heading():
    """「.2 代码问题」丢了「5」：其后第一个编号是 5.2.1，而 5.2 没出现过。"""
    body = "# 1 分类\n\n## 1.1 甲\n\n## .2 代码问题\n\n### 1.2.1 细项\n"
    (f,) = check_body(body)
    assert (f.kind, f.line, f.text) == ("clause.lost_number", 5, "## .2 代码问题")
    assert "1.2.1" in f.detail


def test_lost_chapter_number():
    body = "# 4 缩略语\n\n# 保障框架\n\n## 5.1 概述\n\n# 6 角色\n"
    assert ("clause.lost_number", 3) in _kinds(body)


def test_appendix_with_own_numbering_is_not_flagged():
    """附录里另起「1」「1.1」是附录内编号：不算正文的章，也不判前缀不符。"""
    body = "# 1 范围\n\n# 2 要求\n\n# 附录A 评价\n\n## 1 评价依据\n\n## 1.1 依据\n\n## 2 方法\n"
    assert check_body(body) == []


def test_appendix_heading_not_recognized_enters_appendix_silently():
    """附录标题没识别成标题时，A.1 / 下一个字母的 B.1 视为进了附录，不报。"""
    body = "# 1 范围\n\n# 8 接口\n\n## A.1 甲\n\n## B.1 乙\n"
    assert [k for k, _ in _kinds(body) if k != "chapter.gap"] == []


def test_skipped_appendix_reported_once():
    body = "# 附录A 甲\n\n## A.1 一\n\n## C.1 二\n\n## C.2 三\n\n## C.3 四\n"
    assert _kinds(body) == [("clause.prefix", 5)]


def test_number_only_heading_is_not_a_chapter():
    """「###### 26」是表格残片或页码：不当作第 26 章，否则其后的条全判前缀不符。"""
    body = "# 1 设计\n\n###### 26\n\n## 1.1 甲\n\n# 2 第五级\n"
    assert check_body(body) == []


def test_chapter_level_follows_most_common():
    """正文举例的结构、表格里的「8 服务」常落在更深的级别：章只认最常见的那级。"""
    body = "# 1 范围\n\n# 2 要求\n\n##### 8 服务\n\n# 3 试验\n"
    assert check_body(body) == []


def test_introduction_with_zero_numbering_not_flagged():
    """采标 ISO 的「引言」不带号、其下编 0.1：不报「0 未出现」。"""
    assert check_body("# 引言\n\n## 0.1 总则\n\n# 1 范围\n") == []


def test_missing_space_after_number_still_counts_as_numbered():
    """「3术语和定义」漏了空格，号仍在：不判「标题疑丢了编号」。"""
    assert check_body("# 1 范围\n\n# 2 引用\n\n# 3术语和定义\n\n## 3.1 甲\n") == []


def test_fenced_code_is_skipped():
    assert check_body("# 1 范围\n\n```\n# 7 不是章\n```\n\n# 2 要求\n") == []


# ── 式中 / 图片公式 ───────────────────────────────────────────────────────────


def test_where_block_lines_missing_symbol():
    body = "按下式计算：\n\nS = A/B\n\n式中：\n\n——社会责任绩效总分；\n\nB ——适用评价指标数量。\n\n# 1 结论\n\n——前言列项不算\n"
    assert _kinds(body) == [("where.symbol", 7)]


def test_formula_as_image():
    body = "得分按式（1）计算：\n\n![Image block](images/x.jpg)\n\n（1）\n\n正文。\n\n![图 1 流程](images/y.jpg)\n\n图 1 流程\n"
    assert _kinds(body) == [("formula.image", 3)]


# ── 整库扫描与出口 ─────────────────────────────────────────────────────────────


def _std(title: str, body: str, split: str = "") -> str:
    return f"---\ntitle: {title}\nstandard:\n  code: GB/T 1—2020\n{split}---\n{body}"


def test_scan_joins_split_parts_and_reports_file_lines(kb: Path):
    d = kb / "raw" / "std" / "GB-T-1"
    d.mkdir(parents=True)
    sp = "split:\n  parent: GB-T-1\n  index: {}\n  total: 2\n"
    # 分卷 2 在文件名排序上先出现：须按 split.index 拼
    (d / "GB-T-1-01.md").write_text(_std("甲", "# 1 范围\n\n# 2 要求\n", sp.format(1)), encoding="utf-8")
    (d / "GB-T-1-00.md").write_text(_std("乙", "# 4 试验\n", sp.format(2)), encoding="utf-8")
    (kb / "raw" / "plain.md").write_text("# 7 不是标准\n", encoding="utf-8")
    rep = scan(kb)
    assert (rep.docs_scanned, rep.files_scanned) == (1, 2)
    (f,) = rep.findings
    assert (f.kind, f.file, f.line) == ("chapter.gap", "raw/std/GB-T-1/GB-T-1-00.md", 10)


def test_cli_text_and_json(kb: Path, capsys):
    (kb / "raw" / "a.md").write_text(_std("甲", "# 1 范围\n\n# 3 要求\n"), encoding="utf-8")
    assert cli_main(["-C", str(kb), "stdcheck"]) == 0
    out = capsys.readouterr().out
    assert "章号不连续" in out and "raw/a.md" in out and ":8" in out
    assert cli_main(["-C", str(kb), "stdcheck", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"] == {"chapter.gap": 1} and data["docs_scanned"] == 1


def test_cli_clean_kb(kb: Path, capsys):
    assert cli_main(["-C", str(kb), "stdcheck"]) == 0
    assert "未发现可疑结构" in capsys.readouterr().out


def test_check_text_counts_frontmatter_lines():
    (f,) = check_text("---\ntitle: x\n---\n# 1 范围\n\n# 3 要求\n")
    assert f.line == 6


def test_oneclick_records_stdcheck_in_task(kb: Path, tmp_path: Path):
    """一键入库：标准整理后跑体检，计数与明细进任务清单（行号按整理稿整个文件计），不写进 raw。"""
    src = tmp_path / "src" / "示例标准.md"
    src.parent.mkdir()
    src.write_text(DOC.replace("### 4.2 保密性", "### 5.2 保密性"), encoding="utf-8")
    with acquire(kb, "test"):
        task = prepare(kb, src, origin_kind="cli")
    sc = task["stdcheck"]
    assert sc["counts"] == {"clause.prefix": 1}
    assert sc["file"] == f"workspace/parsed/{task['sample']}.md"
    (item,) = sc["items"]
    parsed = (kb / sc["file"]).read_text(encoding="utf-8").split("\n")
    assert parsed[item["line"] - 1] == item["text"]
    assert not any("stdcheck" in ln for ln in parsed)


def test_oneclick_non_standard_has_no_stdcheck(kb: Path, tmp_path: Path):
    src = tmp_path / "src" / "笔记.md"
    src.parent.mkdir()
    src.write_text("# 笔记\n\n" + "正文。" * 80 + "\n\n# 7 不是标准\n", encoding="utf-8")
    with acquire(kb, "test"):
        task = prepare(kb, src, origin_kind="cli")
    assert "stdcheck" not in task
