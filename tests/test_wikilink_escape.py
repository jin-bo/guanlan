r"""表格里的 `[[目标\|别名]]`：`pages.split_wikilink` 认转义竖线，各消费方都不把 `\` 吃进目标。"""

from pathlib import Path

import pytest

from guanlan.check import run_check
from guanlan.conflicts import _LINK as CONFLICT_LINK
from guanlan.im.reply import extract_wikilinks
from guanlan.pages import link_resolution_index, link_stem, resolve_owner, split_wikilink
from guanlan.quotes import cite_marks, norm


@pytest.mark.parametrize(
    "raw,target,alias,stem",
    [
        ("GA-T 7201\\|GA/T 7201", "GA-T 7201", "GA/T 7201", "ga-t 7201"),
        ("页|别名", "页", "别名", "页"),
        ("页", "页", None, "页"),
        ("页#节\\|看这里", "页#节", "看这里", "页"),
        ("sources/页\\|x", "sources/页", "x", "页"),
        ("a\\b", "a\\b", None, "b"),  # 目标内部的 `\` 仍按路径分隔符处理（不变）
    ],
)
def test_split_wikilink(raw, target, alias, stem):
    assert split_wikilink(raw) == (target, alias)
    assert link_stem(raw) == stem


def _kb(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    (wiki / "sources").mkdir(parents=True)
    (wiki / "concepts").mkdir()
    for name in ("index.md", "log.md", "overview.md"):
        (wiki / name).write_text("# x\n", encoding="utf-8")
    (wiki / "sources" / "GA-T 7201.md").write_text(
        "---\ntitle: GA/T 7201\ntype: source\ntags: []\nsources: []\nlast_updated: 2026-12-05\n---\n\n正文\n",
        encoding="utf-8",
    )
    (wiki / "concepts" / "甲.md").write_text(
        "---\ntitle: 甲\ntype: concept\ntags: []\nsources: []\nlast_updated: 2026-12-05\n---\n\n"
        "| 标准 | 说明 |\n|---|---|\n| [[GA-T 7201\\|GA/T 7201]] | 表格里的转义 |\n",
        encoding="utf-8",
    )
    return wiki


def test_check_resolves_escaped_alias_in_table(tmp_path):
    wiki = _kb(tmp_path)
    assert not [v for v in run_check(wiki).violations if "7201" in str(v)]
    idx = link_resolution_index(wiki)
    assert resolve_owner("GA-T 7201\\|GA/T 7201", idx) == "wiki/sources/GA-T 7201.md"


def test_web_render_escaped_alias_in_table(tmp_path):
    pytest.importorskip("markdown")
    from guanlan.web.render import render_page

    wiki = _kb(tmp_path)
    html = render_page(wiki, wiki / "concepts" / "甲.md")["html"]
    # 表格不拆列、链接解析到 source 页、显示别名不带竖线
    assert '<a class="wikilink" data-page="wiki/sources/GA-T 7201.md">GA/T 7201</a>' in html
    assert html.count("<td>") == 2


def test_im_conflicts_quotes_strip_escape():
    text = "见 [[GA-T 7201\\|GA/T 7201]]:12 与 [[乙|别]]"
    assert extract_wikilinks(text) == ["GA-T 7201", "乙"]
    assert [m.group(1) for m in CONFLICT_LINK.finditer(text)] == ["GA-T 7201", "乙"]
    assert cite_marks(text)[0][1:] == ("named", "GA-T 7201")
    assert "\\" not in norm("「[[GA-T 7201\\|GA/T 7201]]」") and "7201" in norm("[[GA-T 7201\\|GA/T 7201]]")


def test_web_render_alias_inline_code_kept(tmp_path):
    """还原 `\\|` 时不拍平别名里的其他行内格式：`[[页|`代码`]]` 仍渲染成 <code>。"""
    pytest.importorskip("markdown")
    from guanlan.web.render import render_markdown

    wiki = _kb(tmp_path)
    html = render_markdown("见 [[甲|`代码`]]", wiki)
    assert '<a class="wikilink" data-page="wiki/concepts/甲.md"><code>代码</code></a>' in html
