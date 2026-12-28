"""ingest 页面名录与 overview 结构（`guanlan/catalog.py`）。**零 LLM。**

名录是 ingest 语义查重的依据（不再整读 index），漏一页、丢一个别名都是**沉默的**——模型会以为名录是
全集、照常建出重复页。所以这里的主断言是**完整性**：把名录按 `CATALOG_FORMAT` 解析回来，逐页对照
磁盘枚举与 frontmatter，一页不多、一页不少、别名逐字一致。唯一的有意省略是 `wiki/sources/`（按路径，
不按 type），其页数如实计入 `omitted_sources`、写进 prompt。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import make_runner, write_page

from guanlan import catalog as catalog_mod
from guanlan.catalog import (
    READ_FILE_MAX_LINE_CHARS,
    build_catalog,
    overview_outline,
    raw_outline,
)
from guanlan.errors import EXIT_OK
from guanlan.ingest import build_ingest_prompt, run_ingest
from guanlan.pages import alias_index, iter_pages, link_stem, load_page

SOURCES = "wiki/sources/"


def _parse(text: str) -> dict[str, list]:
    """按 `CATALOG_FORMAT` 把名录解析回 {页路径: [标题, 别名, 标记]}——测试侧的独立实现。"""
    out: dict[str, list] = {}
    current: str | None = None
    for line in text.splitlines():
        rec = json.loads(line)
        if isinstance(rec, dict):
            current = rec["dir"]
            continue
        assert current is not None, "页记录出现在任何节头之前"
        name, *rest = rec
        rest += [None] * (3 - len(rest))
        path = f"{current}/{name}.md"
        assert path not in out, f"名录重复列出 {path}"
        out[path] = rest
    return out


def _page(kb: Path, rel: str, frontmatter: str, body: str = "正文") -> None:
    p = kb / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")


def _assert_complete(kb: Path) -> dict[str, list]:
    """名录 ⇔ 磁盘（除 `wiki/sources/`）：页集合相等、省略数如实；标题、别名与 frontmatter 逐字对应；
    非 sources 页在别名解析表里的每个键都能在名录里找到。"""
    wiki = kb / "wiki"
    cat = build_catalog(wiki)
    parsed = _parse(cat.text)
    every = {p.relative_to(kb).as_posix(): p for p in iter_pages(wiki)}
    disk = {rel: p for rel, p in every.items() if not rel.startswith(SOURCES)}
    assert set(parsed) == set(disk)
    assert cat.pages == len(disk)
    assert cat.omitted_sources == len(every) - len(disk)
    for rel, (title, aliases, flag) in parsed.items():
        meta, _ = load_page(disk[rel])
        if not isinstance(meta, dict):
            assert flag == "frontmatter-unreadable"
            continue
        assert flag is None
        expected_title = meta.get("title")
        if isinstance(expected_title, str) and expected_title.strip() and expected_title != disk[rel].stem:
            assert title == expected_title
        else:
            assert title is None
        expected_aliases = [a for a in (meta.get("aliases") or []) if isinstance(a, str)]
        assert (aliases or []) == expected_aliases
    # 解析口径对照：alias_index 认的每个别名（经 link_stem 归一），名录里都有原文可对上。
    listed = {
        (link_stem(a), Path(rel).stem.lower())
        for rel, (_t, aliases, _f) in parsed.items()
        for a in aliases or []
    }
    source_stems = {Path(rel).stem.lower() for rel in every if rel.startswith(SOURCES)}
    for key, owner in alias_index(wiki).items():
        if owner in source_stems:
            continue  # sources 页的别名不进名录（门禁照常覆盖）
        assert any(a == key and o == owner for a, o in listed), f"别名 {key!r} 未出现在名录"
    return parsed


def test_catalog_lists_every_page_with_aliases_verbatim(kb: Path):
    _page(kb, "wiki/entities/Alpha.md", 'title: "Alpha"\ntype: entity\naliases: ["甲", "A|B", "引号\\"q", "反斜\\\\杠", "换\\n行", "😀", "[[x]]"]')
    _page(kb, "wiki/concepts/beta.md", 'title: "贝塔概念"\ntype: concept\naliases: [Beta, 2024, null, "β"]')  # 非字符串别名不收
    _page(kb, "wiki/concepts/a.b.c.md", 'title: "a.b.c"\ntype: concept')  # 文件名含点
    _page(kb, "wiki/concepts/tab\tq\"uote.md", 'title: "T"\ntype: concept')  # 文件名含 Tab 与引号
    _page(kb, "wiki/sources/beta.md", 'title: "beta"\ntype: source')  # 与 concepts/beta 同名、在 sources 下 → 省略
    (kb / "wiki" / "entities" / "Broken.md").write_text("---\ntitle: [坏\n---\n正文\n", encoding="utf-8")

    parsed = _assert_complete(kb)
    assert parsed["wiki/entities/Alpha.md"][1] == ["甲", "A|B", '引号"q', "反斜\\杠", "换\n行", "😀", "[[x]]"]
    assert parsed["wiki/concepts/beta.md"][:2] == ["贝塔概念", ["Beta", "β"]]
    assert parsed["wiki/entities/Broken.md"] == [None, None, "frontmatter-unreadable"]
    assert "wiki/index.md" not in parsed and "wiki/overview.md" not in parsed  # config 页不列
    assert "wiki/sources/beta.md" not in parsed


def test_catalog_omits_sources_by_path_not_by_type(kb: Path):
    """省略只看路径：type 写成 source 却躺在 concepts/ 的页照列（不被藏起来）；sources/ 下的页
    哪怕 type 写成 concept 也省略并计数；子目录同样算 sources/；根下名为 sources.md 的页不受影响。"""
    _page(kb, "wiki/concepts/误标.md", 'title: "误标"\ntype: source\naliases: ["别名甲"]')
    _page(kb, "wiki/sources/错型.md", 'title: "错型"\ntype: concept')
    _page(kb, "wiki/sources/2024/深层.md", 'title: "深层"\ntype: source')
    _page(kb, "wiki/sources.md", 'title: "sources"\ntype: concept')

    cat = build_catalog(kb / "wiki")
    parsed = _assert_complete(kb)
    assert set(parsed) == {"wiki/concepts/误标.md", "wiki/sources.md"}
    assert parsed["wiki/concepts/误标.md"][1] == ["别名甲"]
    assert cat.omitted_sources == 2


def test_catalog_reopens_section_when_directory_pages_are_not_adjacent(kb: Path):
    """`iter_pages` 按完整路径排序：`a/x` < `a/y/z` < `a/zz`，同目录页被子目录隔开——必须再开一节。"""
    for rel in ("wiki/concepts/x.md", "wiki/concepts/y/z.md", "wiki/concepts/zz.md"):
        write_page(kb, rel)
    parsed = _assert_complete(kb)
    assert set(parsed) == {"wiki/concepts/x.md", "wiki/concepts/y/z.md", "wiki/concepts/zz.md"}


def test_catalog_covers_pages_beyond_index_read_truncation(kb: Path):
    """index 超 2000 行时 `read_file` 默认只回前 2000 行；名录不依赖 index，2,500 页一页不落。"""
    lines = ["# 索引", "", "## Concepts"]
    for i in range(2500):
        write_page(kb, f"wiki/concepts/c{i:04d}.md")
        lines.append(f"- [c{i:04d}](concepts/c{i:04d}.md) — 第 {i} 页")
    (kb / "wiki" / "index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    parsed = _assert_complete(kb)
    assert len(parsed) == 2500
    prompt = build_ingest_prompt(kb, "doc.md")
    assert '["c2499","T"]' in prompt  # 第 2,500 页（index 第 2,503 行）在 prompt 里


def test_catalog_size_scales_linearly_and_stays_under_index(kb: Path):
    """合成 1,000 / 5,000 页：名录字符数近似线性，且小于同库 index。只比字符/字节，不估 token。"""
    sizes = {}
    for n in (1000, 5000):
        root = kb.parent / f"kb{n}"
        wiki = root / "wiki"
        index = ["# 索引", "", "## Entities"]
        for i in range(n):
            _page(root, f"wiki/entities/实体{i:05d}.md", f'title: "实体{i:05d}"\ntype: entity\naliases: ["别名{i}"]')
            index.append(f"- [实体{i:05d}](entities/实体{i:05d}.md) — 一句话说明第 {i} 个实体（别名：别名{i}）")
        cat = build_catalog(wiki)
        assert cat.pages == n
        index_chars = len("\n".join(index))
        assert cat.chars < index_chars
        sizes[n] = cat.chars
    assert 4.5 < sizes[5000] / sizes[1000] < 5.5


def test_ingest_prompt_carries_catalog_and_outline(kb: Path):
    _page(kb, "wiki/entities/Alpha.md", 'title: "Alpha"\ntype: entity\naliases: ["甲"]')
    (kb / "wiki" / "overview.md").write_text("# 综述\n\n正文\n\n## 角度一\n\n```\n# 不是标题\n```\n", encoding="utf-8")
    (kb / "raw" / "doc.md").write_text("资料\n", encoding="utf-8")
    runner = make_runner(
        lambda root: write_page(root, "wiki/sources/doc.md", type="source", sources='["doc"]')
    )

    rc = run_ingest("raw/doc.md", root=kb, runner=runner)
    assert rc == EXIT_OK
    prompt = runner.calls[0]["prompt"]
    assert "不要整读 `wiki/index.md`" in prompt
    assert "`wiki/sources/` 下另有 0 页未逐页列出" in prompt
    assert "wrapper 未定位到本篇 source 页" in prompt
    assert '〈页面名录〉共 1 页：\n{"dir":"wiki/entities"}\n["Alpha",null,["甲"]]\n〈页面名录完〉' in prompt
    assert "L1 # 综述\nL5 ## 角度一\n〈overview 结构完〉" in prompt
    assert "不是标题" not in prompt  # 围栏里的 # 不算标题


def test_over_budget_catalog_is_reported_not_truncated(kb: Path, monkeypatch, capsys):
    """超预算：stderr 明确报告、整份不注入、退回整读 index——绝不只给一部分或只给页名。"""
    for i in range(20):
        write_page(kb, f"wiki/concepts/c{i}.md")
    monkeypatch.setattr(catalog_mod, "CATALOG_BUDGET_CHARS", 50)

    prompt = build_ingest_prompt(kb, "doc.md")
    err = capsys.readouterr().err
    assert "超出预算 50 字" in err and "不截断" in err
    assert "〈页面名录〉" not in prompt and '"c0"' not in prompt
    assert "读该 `.md` 源与 `wiki/index.md` 建上下文" in prompt
    assert "〈overview 结构〉" in prompt  # overview 结构照给


def test_prompt_locates_existing_source_page_including_verbatim_stub(kb: Path):
    """本篇 source 页已存在（含批量导入用原文件名建的桩页）→ prompt 给出准确路径并要求合并、不覆盖。"""
    _page(kb, "wiki/sources/某“示例”提议 第1期.md", 'title: "桩"\ntype: source')
    for i in range(3):
        _page(kb, f"wiki/sources/s{i}.md", 'title: "s"\ntype: source')

    prompt = build_ingest_prompt(kb, "专题/某“示例”提议 第1期.md")
    assert "本篇 source 页**已存在**：`wiki/sources/某“示例”提议 第1期.md`" in prompt
    assert "不整页覆盖，也不另建一张" in prompt
    assert "`wiki/sources/` 下另有 4 页未逐页列出" in prompt
    assert "s0" not in prompt.split("〈页面名录〉")[1]  # source 页名不进名录


def test_empty_kb_catalog_says_so(kb: Path):
    prompt = build_ingest_prompt(kb, "doc.md")
    assert "〈页面名录〉共 0 页：\n（本库尚无页面）" in prompt


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
def test_outline_line_numbers_match_read_file(tmp_path: Path, eol: str):
    """行号必须与 agentao `read_file` 一致（它按 Python 文本模式通用换行切行）——否则 offset 读错章节。

    `\\u2028` / `\\x85` 在 `str.splitlines` 里算换行、在文本模式与 markdown 里不算：放一个在标题前，
    若实现误用 `splitlines`，其后行号全部错位。
    """
    p = tmp_path / "overview.md"
    text = eol.join(["# 总览", "正文 续\x85续", "", "```", "## 围栏里", "```", "## 角度", "### 细分"]) + eol
    p.write_bytes(text.encode("utf-8"))

    with p.open(encoding="utf-8") as fh:  # newline=None：与 agentao open_text 同口径
        file_lines = [line.rstrip("\n") for line in fh]
    outline = overview_outline(p).splitlines()
    assert outline[0].startswith(f"全文 {len(file_lines)} 行")
    for entry in outline[1:]:
        num, heading = entry.split(" ", 1)
        assert file_lines[int(num[1:]) - 1] == heading
    assert [e.split(" ", 1)[1] for e in outline[1:]] == ["# 总览", "## 角度", "### 细分"]


def test_outline_missing_file(tmp_path: Path):
    assert overview_outline(tmp_path / "nope.md") is None


def test_outline_keeps_commonmark_indented_headings(tmp_path: Path):
    """CommonMark 允许 ATX 标题前至多 3 个空格；4 个空格是缩进代码块，不算。"""
    p = tmp_path / "overview.md"
    p.write_text("# 总览\n   ## 缩进三格\n    ## 四格是代码\n", encoding="utf-8")
    assert overview_outline(p).splitlines()[1:] == ["L1 # 总览", "L2    ## 缩进三格"]


def test_outline_skips_frontmatter_comments_but_keeps_line_numbers(tmp_path: Path):
    """frontmatter 里的 YAML `# 注释` 不算标题；其后标题的行号仍按全文计（与 read_file 一致）。"""
    p = tmp_path / "overview.md"
    p.write_text("---\ntitle: 总览\n# 维护说明\n---\n\n# 总览\n\n## 角度\n", encoding="utf-8")
    assert overview_outline(p).splitlines()[1:] == ["L6 # 总览", "L8 ## 角度"]

    # 未闭合的 `---` 不算 frontmatter（与 split_frontmatter 同判）：其后标题照列。
    p.write_text("---\n# 甲\n", encoding="utf-8")
    assert overview_outline(p).splitlines()[1:] == ["L2 # 甲"]


# ---- 〈资料结构〉（raw_outline + ingest prompt） ----


def test_ingest_prompt_carries_raw_structure_before_overview(kb: Path):
    (kb / "raw" / "doc.md").write_text(
        "---\ntitle: 资料\n# 注释\n---\n\n# 资料\n\n## 一、甲\n\n```\n# 围栏\n```\n### 细目\n", encoding="utf-8"
    )
    prompt = build_ingest_prompt(kb, "doc.md")
    assert "不要再用任何工具统计行数或字数" in prompt
    block = prompt.split("\n\n〈资料结构〉", 1)[1].split("〈资料结构完〉", 1)[0]
    assert block.splitlines() == ["全文 13 行、58 字，3 个标题", "L6 # 资料", "L8 ## 一、甲", "L13 ### 细目"]
    assert prompt.index("〈资料结构完〉") < prompt.index("\n\n〈overview 结构〉")


def test_raw_structure_missing_file_does_not_fail(kb: Path):
    prompt = build_ingest_prompt(kb, "不存在.md")
    assert "〈资料结构〉raw 文件读不出，规模未知" in prompt


def test_raw_outline_reports_long_lines_at_exact_threshold(tmp_path: Path):
    """超长行按 agentao read_file 的判法：去行尾后 **大于** 2000 字才截断。

    漏报是沉默的（模型以为整行都读到了），所以边界两侧都要钉住：2000 字不报、2001 字必须报，
    且 `\r\n` 行尾不算进长度。
    """
    p = tmp_path / "a.md"
    n = READ_FILE_MAX_LINE_CHARS
    p.write_bytes(("短\r\n" + "字" * n + "\r\n" + "长" * (n + 1) + "\r\n").encode("utf-8"))
    ro = raw_outline(p)
    assert ro.long_lines == ((3, n + 1),)
    assert f"L3（{n + 1:,} 字）" in ro.text
    # 说「读不到」会让模型把工具的显示上限记成资料缺损；要给出读全的办法
    assert "原文是完整的" in ro.text and "`search_file_content`" in ro.text and "读不到" not in ro.text
    assert "省略中段" not in ro.text
    p.write_text("字" * 40_000 + "\n", encoding="utf-8")  # 搜索结果也会被落盘线省掉中段，不能说能读全
    assert "省略中段" in raw_outline(p).text


def test_raw_outline_long_flags(tmp_path: Path):
    p = tmp_path / "a.md"
    p.write_text("行\n" * 2001, encoding="utf-8")
    assert raw_outline(p).is_long
    p.write_text("行\n" * 2000, encoding="utf-8")
    assert not raw_outline(p).is_long
    p.write_text("字" * 40_001, encoding="utf-8")
    assert raw_outline(p).is_long


def test_raw_outline_over_budget_lists_top_levels_and_says_so(tmp_path: Path):
    """目录超预算：只列高层标题，并写明省略数与「非全集」——不静默截断。"""
    p = tmp_path / "a.md"
    body = ["# 书名"]
    for i in range(1, 6):
        body.append(f"## 第{i}章")
        body += [f"### 第{i}章第{j}节" for j in range(1, 30)]
    p.write_text("\n".join(body) + "\n", encoding="utf-8")

    full = raw_outline(p, budget=10**6)
    assert full.listed_headings == full.headings == 151
    ro = raw_outline(p, budget=200)
    assert ro.headings == 151 and ro.listed_headings == 6
    assert "仅列最高两级（另有 145 个下级标题未列，此目录非全集）" in ro.text
    assert "L2 ## 第1章" in ro.text and "第1章第1节" not in ro.text

    tiny = raw_outline(p, budget=20)
    assert "此目录非全集" in tiny.text and tiny.listed_headings < 6


def test_raw_outline_line_numbers_match_read_file(tmp_path: Path):
    """与 overview 结构同一切行口径：`\x85` 不是换行，标题行号与按文本模式读出的行一致。"""
    p = tmp_path / "a.md"
    p.write_bytes("# 甲\r\n正文\x85续\r\n## 乙\r\n".encode("utf-8"))
    with p.open(encoding="utf-8") as fh:
        file_lines = [line.rstrip("\n") for line in fh]
    for entry in raw_outline(p).text.splitlines()[1:]:
        num, heading = entry.split(" ", 1)
        assert file_lines[int(num[1:]) - 1] == heading


def test_long_raw_reported_on_stderr(kb: Path, capsys):
    (kb / "raw" / "big.md").write_text("# 甲\n" + ("长" * 2500 + "\n") + "行\n" * 2100, encoding="utf-8")
    build_ingest_prompt(kb, "big.md")
    err = capsys.readouterr().err
    assert "资料较长" in err and "1 行超过 2,000 字" in err


# ---------------------------------------------------------------- 名录命中候选（flash 名录超预算时）


def _hpage(kb: Path, rel: str, *, title: str | None = None, aliases: list[str] | None = None) -> None:
    p = kb / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    if title is not None:
        lines.append(f"title: {json.dumps(title, ensure_ascii=False)}")
    lines += ["type: concept", "tags: []", "sources: []"]
    if aliases is not None:
        lines.append(f"aliases: {json.dumps(aliases, ensure_ascii=False)}")
    lines += ["last_updated: 2026-12-02", "---", "", "正文", ""]
    p.write_text("\n".join(lines), encoding="utf-8")


def _hits(kb: Path, text: str, **kw) -> dict[str, dict[str, int]]:
    """页面名 → {命中名称: 次数}；同时断言每行都能按 HITS_FORMAT 解析回来。"""
    res = catalog_mod.literal_hits(kb / "wiki", text, **kw)
    out: dict[str, dict[str, int]] = {}
    for line in res.lines:
        stem, dir_rel, pairs = json.loads(line)
        assert dir_rel.startswith("wiki/")
        out[stem] = {n: c for n, c in pairs}
    return out


def test_literal_hits_counts_names_title_and_aliases(kb):
    _hpage(kb, "wiki/concepts/内标法.md", aliases=["内标", "internal standard"])
    _hpage(kb, "wiki/entities/某研究院.md", title="某研究院（全称）")
    text = "采用内标法定量。内标溶液另配。internal standard 见附录。某研究院（全称）起草。"
    assert _hits(kb, text) == {
        "内标法": {"内标": 1, "内标法": 1, "internal standard": 1},
        "某研究院": {"某研究院（全称）": 1},
    }


def test_literal_hits_skips_sources_and_config_pages(kb):
    _hpage(kb, "wiki/sources/资料甲.md")
    assert _hits(kb, "资料甲提到索引与综述") == {}


def test_literal_hits_contained_in_longer_name_not_counted(kb):
    _hpage(kb, "wiki/concepts/生物检材.md")
    _hpage(kb, "wiki/concepts/检材.md")
    # 「生物检材」里的「检材」不重复计；单独出现的「检材」照计。
    assert _hits(kb, "生物检材与生物检材，另有检材一份。") == {"生物检材": {"生物检材": 2}, "检材": {"检材": 1}}


def test_literal_hits_reports_short_name_when_longer_text_is_not_a_page(kb):
    """漏报用例：包含关系只看**名称**之间——「生物检材」不是页名时，其中的「检材」必须报出。"""
    _hpage(kb, "wiki/concepts/检材.md")
    assert _hits(kb, "生物检材两份。") == {"检材": {"检材": 1}}


def test_literal_hits_partial_overlap_counts_both(kb):
    _hpage(kb, "wiki/concepts/液相色谱-质谱法.md", aliases=["LC-MS"])
    _hpage(kb, "wiki/concepts/串联质谱.md", aliases=["MS/MS"])
    assert _hits(kb, "采用 LC-MS/MS 检测。") == {
        "液相色谱-质谱法": {"LC-MS": 1},
        "串联质谱": {"MS/MS": 1},
    }


def test_literal_hits_non_cjk_names_need_length_and_word_boundary(kb):
    _hpage(kb, "wiki/concepts/毛细管电泳.md", aliases=["CE"])  # 两字符：不参与匹配
    _hpage(kb, "wiki/concepts/多反应监测.md", aliases=["MRM"])
    _hpage(kb, "wiki/concepts/高效液相色谱法.md", aliases=["HPLC"])
    text = "碰撞能量(CE)优化；检测方式 MRM；UHPLC 柱；HPLCX 不算；HPLC 级甲醇。"
    assert _hits(kb, text) == {"多反应监测": {"MRM": 1}, "高效液相色谱法": {"HPLC": 1}}


def test_literal_hits_single_cjk_char_names_ignored(kb):
    _hpage(kb, "wiki/concepts/血.md")
    assert _hits(kb, "血液样品") == {}


def test_literal_hits_ignore_frontmatter_code_and_html_comments(kb):
    _hpage(kb, "wiki/concepts/保留时间.md")
    text = (
        "---\ntitle: 保留时间说明\n---\n"
        "<!-- 保留时间 -->\n"
        "```\n保留时间\n```\n"
        "正文里的保留时间。\n"
    )
    assert _hits(kb, text) == {"保留时间": {"保留时间": 1}}


def test_literal_hits_order_and_budget_truncation(kb):
    _hpage(kb, "wiki/concepts/甲概念.md")
    _hpage(kb, "wiki/concepts/乙概念.md")
    _hpage(kb, "wiki/concepts/丙概念.md")
    text = "乙概念乙概念乙概念 甲概念甲概念 丙概念"
    full = catalog_mod.literal_hits(kb / "wiki", text)
    assert [json.loads(x)[0] for x in full.lines] == ["乙概念", "甲概念", "丙概念"]
    assert full.pages == 3 and full.omitted == 0
    one = catalog_mod.literal_hits(kb / "wiki", text, budget=len(full.lines[0]) + 1)
    assert [json.loads(x)[0] for x in one.lines] == ["乙概念"]
    assert one.pages == 3 and one.omitted == 2


def test_literal_hits_unreadable_frontmatter_still_matches_by_file_name(kb):
    p = kb / "wiki" / "concepts" / "定量限.md"
    p.parent.mkdir(parents=True)
    p.write_text("---\ntitle: [坏\n---\n正文\n", encoding="utf-8")
    assert _hits(kb, "定量限为 0.1") == {"定量限": {"定量限": 1}}
