"""P4.30.1 国家 / 行业标准文件的整理。夹具全部是虚构的标准号、名称和条文，只模仿 GB/T 1.1 的版式。"""

from __future__ import annotations

from guanlan.normalize import normalize
from guanlan.stdnorm import STD_STRUCT_START_RE, detect_standard, preprocess, strip_toc_leaders
from guanlan.tocnorm import normalize_by_toc

COVER = """<!-- page 1 of 6 -->

ICS 01.234 A 00

GB

# 中华人民共和国国家标准

GB/T 12345—2020/ISO 99999:2019

代替 GB/T 12345—2010

# 示例实验室能力通用要求

# General requirements for example laboratories

(ISO 99999:2019, IDT)

2020-01-01 发布

2020-07-01 实施

示例市场监督管理总局 发布
"""

TOC = """<!-- page 2 of 6 -->

GB/T 12345—2020

## 目次

- 前言 …… I
- 1 范围 …… 1
- 2 规范性引用文件 …… 1
- 3 术语和定义 …… 1
- 4 通用要求 …… 2
- 4.1 公正性 …… 2
- 4.2 保密性 …… 2
- 附录A（资料性附录） 示例溯源 …… 3
- 参考文献 …… 4
"""

BODY = """<!-- page 3 of 6 -->

GB/T 12345—2020

# 前言

本标准按照示例规则起草。

<!-- page 4 of 6 -->

GB/T 12345—2020

# 示例实验室能力通用要求

## 1 范围

本标准规定了示例实验室的通用要求。

## 2 规范性引用文件

下列文件对于本文件的应用是必不可少的。

## 3 术语和定义

下列术语和定义适用于本文件。

## 3.1

## 示例性 exampleness

一种示例的性质。

## 3.2

## 样品 sample

用于示例的物品。

## 4 通用要求

### 4.1 公正性

#### 4.1.1 实验室应确保其示例活动公正，且不受任何不当压力的影响:

a) 第一项；

### 4.2 保密性

实验室应对示例信息保密。

<!-- page 5 of 6 -->

GB/T 12345—2020

# 附录A

# （资料性附录）

# 示例溯源

## A.1 总则

本附录给出示例溯源的信息。

<!-- page 6 of 6 -->

GB/T 12345—2020

## 参考文献

[1] 示例文献
"""

DOC = COVER + "\n" + TOC + "\n" + BODY


def _headings(text: str) -> list[str]:
    return [ln for ln in text.split("\n") if ln.startswith("#")]


# ── 识别 ──────────────────────────────────────────────────────────────────────


def test_detect_cover_fields():
    info = detect_standard(DOC.split("\n"))
    assert info is not None
    assert info.code == "GB/T 12345—2020"
    assert info.name == "示例实验室能力通用要求"
    assert info.title == "GB/T 12345—2020 示例实验室能力通用要求"
    assert info.meta == {
        "code": "GB/T 12345—2020",
        "replaces": ["GB/T 12345—2010"],
        "adopts": "ISO 99999:2019, IDT",
        "issued": "2020-01-01",
        "effective": "2020-07-01",
        # P4.30.2：封面其余要素也写进来，封面行才能删
        "ics": "01.234",
        "ccs": "A00",
        "category": "中华人民共和国国家标准",
        "title_en": "General requirements for example laboratories",
        "issuer": ["示例市场监督管理总局"],
    }


def test_detect_industry_codes():
    for code, cover in (
        ("SF/T 0999—2023", "司法鉴定技术规范"),
        ("GA/T 9999—2021", "中华人民共和国公共安全行业标准"),
        ("SF/Z JD0999001—2018", "司法鉴定技术规范"),
    ):
        text = f"<!-- page 1 of 3 -->\n\n{cover}\n\n{code}\n\n# 示例检验技术规范\n\n2021-01-01 发布\n\n<!-- page 2 of 3 -->\n\n正文"
        info = detect_standard(text.split("\n"))
        assert info is not None, code
        assert info.name == "示例检验技术规范"


def test_detect_two_line_name_joined():
    text = (
        "<!-- page 1 of 2 -->\n\nICS 07.140\n\nGB/T 12345—2020\n\n# 示例科学 某物质检验\n\n# 某色谱法\n\n"
        "# Forensic sciences—Example\n\n<!-- page 2 of 2 -->\n\n正文"
    )
    info = detect_standard(text.split("\n"))
    assert info is not None and info.name == "示例科学 某物质检验　某色谱法"


def test_not_detected_when_only_cited():
    """正文里引用标准号的普通文档、只有标准号没有封面特征的片段：不启用。"""
    cited = "<!-- page 1 of 2 -->\n\n# 某单位质量手册\n\n本手册依据 GB/T 12345—2020 编写。\n\n<!-- page 2 of 2 -->\n\n正文"
    assert detect_standard(cited.split("\n")) is None
    bare = "<!-- page 1 of 2 -->\n\nGB/T 12345—2020\n\n# 示例要求\n\n<!-- page 2 of 2 -->\n\n正文"
    assert detect_standard(bare.split("\n")) is None
    # 第二页才出现封面特征：只看第一页
    late = "<!-- page 1 of 2 -->\n\n# 汇编前言\n\n<!-- page 2 of 2 -->\n\nICS 01.234\n\nGB/T 12345—2020\n\n# 示例要求"
    assert detect_standard(late.split("\n")) is None


def test_detect_without_anchors_uses_first_lines():
    text = "ICS 01.234\n\nGB/T 12345—2020\n\n# 示例要求\n\n2020-01-01 发布"
    info = detect_standard(text.split("\n"))
    assert info is not None and info.name == "示例要求"


# ── 预处理 ────────────────────────────────────────────────────────────────────


def test_appendix_lines_merged():
    lines, ops = preprocess(BODY.split("\n"))
    assert "# 附录A （资料性附录） 示例溯源" in lines
    assert "## A.1 总则" in lines  # 紧跟的 A.1 不被吞进附录标题
    assert ("std_appendix", "附录A （资料性附录） 示例溯源") in ops


def test_appendix_reference_in_sentence_untouched():
    src = ["参见附录 A。", "", "附录内容另见说明"]
    lines, ops = preprocess(src)
    assert lines == src and not ops


def test_terms_merged_only_inside_terms_chapter():
    lines, _ops = preprocess(BODY.split("\n"))
    assert "## 3.1 示例性 exampleness" in lines
    assert "## 3.2 样品 sample" in lines
    outside = ["## 4 通用要求", "", "## 4.3", "", "## 示例", "", "正文"]
    assert preprocess(outside)[0] == outside


def test_untitled_clause_demoted_but_titled_kept():
    lines, ops = preprocess(BODY.split("\n"))
    assert "4.1.1 实验室应确保其示例活动公正，且不受任何不当压力的影响:" in lines
    assert "### 4.1 公正性" in lines
    assert any(k == "std_clause" for k, _ in ops)


def test_title_words_with_ying_ke_are_not_modal():
    """「应用」「响应」「可信」「可用性」里的「应 / 可」不是情态词；术语条目与带组件代码的条标题保持标题。"""
    kept = [
        "## 3.1.41 软件应用 software application",
        "## 3.1.9 事件响应 incident response",
        "## 6.3.1 应用保护(O.Application\\_Protection)",
        "## 7.42 TSF 间可用性不超过既定可用性度量(FPT\\_ITA.1)",
        "## 8.22 可测量的生命周期模型(ALC\\_LCD.2)",
        "## 7.1.1 应急管理北斗应用终端至北斗应急综合服务系统指令上报测试",
        "## 3.6 IT 应急风险管理 information technology emergency risk management",
    ]
    lines, ops = preprocess(kept)
    assert lines == kept and not ops


def test_requirement_clause_still_demoted_despite_title_words():
    """漏报反例：抹掉「相应」「应用」后仍有情态词的要求句照降；「应对」「不应用于」是情态词 + 动词。"""
    src = [
        "## 7.7.2.1 数据库应根据保密要求采取相应的安全保密措施",
        "## 6.2.4 系统应对重要业务数据的传输过程进行完整性校验",
        "## 6.2.5 用于签名的密钥对不应用于加密等其他任何用途",
        "## A.3.1.5 进行安全检测的方法应声明为 private 或 final",
    ]
    lines, _ops = preprocess(src)
    assert lines == [ln[3:] for ln in src]


def test_untitled_clause_in_toc_is_promoted_back():
    """漏报反例：目次里列出的条款即使形似无标题条，按目录定层级后仍是标题。"""
    toc = "## 目次\n\n" + "\n".join(f"- {n} 第{n}章 …… {n}" for n in range(1, 6)) + "\n- 5.1 实验室应确保: …… 5\n"
    body = "\n".join(f"## {n} 第{n}章\n\n正文" for n in range(1, 6)) + "\n\n### 5.1 实验室应确保:\n\n正文"
    lines, _ = preprocess((toc + "\n" + body).split("\n"))
    res = normalize_by_toc(lines, standard=True)
    assert res.applied
    assert "## 5.1 实验室应确保:" in res.lines


# ── 层级 ──────────────────────────────────────────────────────────────────────


def test_levels_appendix_and_fixed_elements_top():
    res = normalize(DOC, title_hint="x")
    heads = _headings(res.body)
    assert "# 前言" in heads
    assert "# 1 范围" in heads and "## 4.1 公正性" in heads
    assert "# 附录A （资料性附录） 示例溯源" in heads
    assert "## A.1 总则" in heads  # 与 4.1 同级
    assert "# 参考文献" in heads  # 不跟随上一条
    assert "## 3.1 示例性 exampleness" in heads


def test_frontmatter_title_standard_profile():
    res = normalize(DOC, title_hint="x")
    assert res.title == "GB/T 12345—2020 示例实验室能力通用要求"
    assert res.meta["standard"]["code"] == "GB/T 12345—2020"
    norm = res.meta["normalized"]
    assert norm["profile"] == "standard"
    assert norm["appendices_merged"] == 1 and norm["terms_merged"] == 2 and norm["clauses_demoted"] == 1
    assert norm["toc_applied"] is True


def test_title_fallback_logged():
    text = "<!-- page 1 of 2 -->\n\nICS 01.234\n\n# GB/T 12345—2020\n\n# General requirements\n\n<!-- page 2 of 2 -->\n\n正文"
    res = normalize(text, title_hint="样本")
    assert res.meta["normalized"]["profile"] == "standard"
    assert any(o.kind == "standard_title_fallback" for o in res.ops)
    assert res.title == "GB/T 12345—2020"  # 退回首个一级标题


def test_non_standard_document_unchanged_by_profile():
    """通用文档：不写 profile / standard；附录编号形式不认，A.1 照旧排在目录最深层之下（与原行为一致）。"""
    entries = ["第1章 章1 …… 1", "第1节 节1 …… 1"] + [f"第{n}章 章{n} …… {n}" for n in range(2, 6)] + ["附录A 资料 …… 9"]
    text = "# 某书\n\n## 目录\n\n" + "\n".join(f"- {e}" for e in entries) + "\n\n"
    text += "# 第1章 章1\n\n正文\n\n## 第1节 节1\n\n正文\n\n"
    text += "\n".join(f"# 第{n}章 章{n}\n\n正文" for n in range(2, 6)) + "\n\n# 附录A 资料\n\n## A.1 总则\n\n正文"
    res = normalize(text, title_hint="x")
    assert "profile" not in res.meta["normalized"] and "standard" not in res.meta
    heads = _headings(res.body)
    assert "# 附录A 资料" in heads  # 无编号条目跟随上一条（第5章，第 1 级）
    assert "### A.1 总则" in heads  # 认不出编号：目录最深层（2）之下


# ── 跨页接句 ──────────────────────────────────────────────────────────────────


def test_std_struct_markers():
    for s in ("5.2.1 实验室应", "A.3 证明", "a) 第一项", "b）第二项", "注 1：说明", "示例：", "表 1 示例", "图A.2 示意", "附录 B", "[22] A Description", "[3]示例出版社"):
        assert STD_STRUCT_START_RE.match(s), s
    for s in ("规定，", "实验室应", "15 倍的"):
        assert not STD_STRUCT_START_RE.match(s), s


def test_join_vetoed_before_reference_entry_in_standard():
    """参考文献条目「[22] …」在页首：不把上一页末的网址行接过来（也不把网址尾挪到下一页）。"""
    std = (
        COVER.replace("<!-- page 1 of 6 -->", "<!-- page 1 of 2 -->")
        + "\nNote: The model may be available as\n\nhttp://www.example.org/pub/mm003.95.pdf"
        + "\n\n<!-- page 2 of 2 -->\n\n[22] A Description of the Appraisal Method, Version 1.1 A, March 1996."
    )
    res = normalize(std, title_hint="x")
    assert "\nhttp://www.example.org/pub/mm003.95.pdf\n" in res.body
    assert "\n[22] A Description of the Appraisal Method" in res.body


def test_join_vetoed_for_clause_at_page_top_in_standard_only():
    page_break = "\n\n<!-- page 2 of 2 -->\n\n"
    std = COVER.replace("<!-- page 1 of 6 -->", "<!-- page 1 of 2 -->") + "\n实验室应满足下列要求" + page_break + "5.2.1 设备应经校准。"
    res = normalize(std, title_hint="x")
    assert "实验室应满足下列要求\n" in res.body and "5.2.1 设备应经校准。" in res.body
    plain = "<!-- page 1 of 2 -->\n\n# 某报告\n\n产量增长了" + page_break + "1.5 倍，创历史新高。"
    res2 = normalize(plain, title_hint="x")
    assert "产量增长了1.5 倍，" in res2.body  # 通用模式照接


def test_detected_when_cover_code_equals_running_header():
    """封面标准号行与每页页眉相同、又落在第一页页首窗口里：识别须在去噪之前，否则它先被当页眉删掉。"""
    pages = ["<!-- page 1 of 4 -->\n\n# 司 法 鉴 定 技 术 规 范\n\nSF/Z JD0999001— 2018\n\n# 示例鉴定技术规范\n\n2018-11-08 发布 2019-01-01 实施"]
    for n in range(2, 5):
        pages.append(f"<!-- page {n} of 4 -->\n\nSF/Z JD0999001— 2018\n\n第{n}页正文。\n\n{n}")
    res = normalize("\n\n".join(pages), title_hint="x")
    assert res.meta["normalized"].get("profile") == "standard"
    assert res.title == "SF/Z JD0999001—2018 示例鉴定技术规范"  # 破折号两侧的空白去掉


def test_review_fix_jjf_code_and_metrology_cover():
    """评审补漏：JJF / JJG 三字母代号不被拆成「JJ F」；「国家计量技术规范」是封面类别行，不进标准名称。"""
    from guanlan.stdnorm import detect_standard

    info = detect_standard(
        ["<!-- page 1 -->", "JJF 1069—2012", "中华人民共和国国家计量技术规范", "示例机构考核规范", "2012-03-02 发布", "2012-06-01 实施"]
    )
    assert info is not None
    assert info.code == "JJF 1069—2012"
    assert info.title == "JJF 1069—2012 示例机构考核规范"


def test_review_fix_appendix_marker_only_line():
    from guanlan.stdnorm import preprocess

    lines, _ops = preprocess(["附录A", "## ", "正文。"])
    assert lines[0] == "附录A"


def test_review_fix_terms_after_toc_entry():
    """目次里页码另起一行时，目次条目「3 术语和定义」不挡住正文那一章的术语合并。"""
    from guanlan.stdnorm import preprocess

    lines = ["目次", "3 术语和定义", "1", "4 通用要求", "2", "", "## 3 术语和定义", "3.1", "示例术语 example", "定义文字。", "## 4 通用要求"]
    out, ops = preprocess(lines)
    assert "3.1 示例术语 example" in out
    assert any(k == "std_term" for k, _ in ops)


def test_unnumbered_entry_after_appendix_follows_corrected_level():
    """附录改为第 1 级后，紧跟的无编号条目跟随改过之后的上一条（第 1 级），不沿用附录前的第 2 级。"""
    toc = ["1 范围 …… 1", "2 要求 …… 1", "2.1 甲 …… 1", "2.2 乙 …… 2", "附录A（资料性） 示例 …… 3", "补充说明 …… 4"]
    text = "## 目次\n\n" + "\n".join(f"- {e}" for e in toc) + "\n\n"
    text += "# 1 范围\n\n正文\n\n# 2 要求\n\n## 2.1 甲\n\n正文\n\n## 2.2 乙\n\n正文\n\n# 附录A（资料性） 示例\n\n正文\n\n# 补充说明\n\n正文"
    res = normalize_by_toc(text.split("\n"), standard=True)
    assert res.applied
    levels = {d["title"]: d["level"] for d in res.toc}
    assert levels["附录A（资料性） 示例"] == 1
    assert levels["补充说明"] == 1


# ── 去冗余（P4.30.2） ─────────────────────────────────────────────────────────


def _page(n: int, total: int, body: str) -> str:
    return f"<!-- page {n} of {total} -->\n\n{body}\n"


def test_cover_removed_into_frontmatter():
    res = normalize(DOC, title_hint="x")
    assert "ICS" not in res.body and "示例市场监督管理总局" not in res.body and "General requirements" not in res.body
    assert "中华人民共和国国家标准" not in res.body and "2020-07-01 实施" not in res.body
    assert "<!-- page 1 of 6 -->" not in res.body  # 封面删空后，锚点一并去掉
    assert res.meta["normalized"]["cover_lines_removed"] == 11
    assert res.meta["standard"]["issuer"] == ["示例市场监督管理总局"]


def test_cover_second_adopts_line_kept():
    """漏报反例：封面上第二条采标括注没写进 `adopts`（只取第一条），不能随第一条一起删掉。"""
    from guanlan.stdnorm import _strip_cover

    lines = [
        "<!-- page 1 of 2 -->", "ICS 01.234", "中华人民共和国国家标准", "GB/T 12345—2020", "示例规程",
        "(ISO 1111:2010, MOD)", "(ISO 2222:2012, MOD)", "2020-01-01发布 2020-07-01实施", "<!-- page 2 of 2 -->", "正文",
    ]
    info = detect_standard(lines)
    assert info is not None and info.meta["adopts"] == "ISO 1111:2010, MOD"
    out = _strip_cover(list(lines), info, [])
    assert "(ISO 1111:2010, MOD)" not in out and "(ISO 2222:2012, MOD)" in out


def test_cover_unknown_line_and_image_kept():
    """漏报反例：认不出的封面行（备案号）、图片不删。"""
    doc = DOC.replace("ICS 01.234 A 00", "ICS 01.234 A 00\n\n备案号：12345-2020\n\n![Image block](images/logo.png)")
    res = normalize(doc, title_hint="x")
    assert "备案号：12345-2020" in res.body and "![Image block](images/logo.png)" in res.body
    assert "<!-- page 1 of 6 -->" in res.body


def test_cover_kept_when_name_not_found():
    text = "<!-- page 1 of 2 -->\n\nICS 01.234\n\n# GB/T 12345—2020\n\n# General requirements\n\n<!-- page 2 of 2 -->\n\n正文"
    res = normalize(text, title_hint="样本")
    assert "ICS 01.234" in res.body and "General requirements" in res.body


def test_cover_issuer_two_orgs_and_spaced_dates():
    page = [
        "ICS 03.120.20 CCS A 00",
        "GB/T 12345—2020",
        "示例要求",
        "2020 - 01 - 01 发布 2020‑07‑01 实施",
        "示例市场监督管理总局",
        "示例标准化管理委员会 发 布",
    ]
    info = detect_standard(page)
    assert info is not None
    assert info.meta["issued"] == "2020-01-01" and info.meta["effective"] == "2020-07-01"  # U+2011 连字符也认
    assert info.meta["ics"] == "03.120.20" and info.meta["ccs"] == "A00"
    assert info.meta["issuer"] == ["示例市场监督管理总局", "示例标准化管理委员会"]


IMPRINT = "中华人民共和国\n\n国家标准\n\n示例实验室能力通用要求\n\n示例出版社出版发行\n\n开本 880×1230 1/16 印张 1\n\n书号：155066·1-00000\n\n版权专有 侵权必究"


def test_imprint_page_removed():
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n" + _page(7, 7, IMPRINT))
    res = normalize(doc, title_hint="x")
    assert "书号" not in res.body and "版权专有" not in res.body and "示例出版社" not in res.body
    assert "[1] 示例文献" in res.body
    assert res.meta["normalized"]["imprint_pages_removed"] == 1


def test_imprint_tail_on_last_body_page():
    """版权页被并进正文末页：只截页尾那一段，正文末句保留。"""
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献。\n\n" + IMPRINT + "\n")
    res = normalize(doc, title_hint="x")
    assert "[1] 示例文献。" in res.body and "书号" not in res.body


def test_imprint_words_in_body_sentence_kept():
    """漏报反例：正文条款里讲到书号、定价、开本（以句号结尾），不是版权页。"""
    body = "## 5 样品要求\n\n样品出版物应记录书号、定价、开本等信息。"
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n" + _page(7, 7, body))
    res = normalize(doc, title_hint="x")
    assert "样品出版物应记录书号、定价、开本等信息。" in res.body


def _std_pages(bodies: list[str]) -> str:
    total = len(bodies) + 1
    out = [COVER.replace("<!-- page 1 of 6 -->", f"<!-- page 1 of {total} -->")]
    out += [_page(n + 2, total, b) for n, b in enumerate(bodies)]
    return "\n".join(out)


def test_own_code_header_removed_below_ratio():
    """§2.9：本标准号单独成行即页眉，不看出现次数（短标准凑不够通用规则的 30%）；标题、加粗、OCR 破折号、Word 书签都认。"""
    doc = _std_pages(
        [
            "## 1 范围\n\n本文件规定了示例要求。",
            "## GB/T 12345—2020\n\n## 2 要求\n\n应满足 a)。",
            "**GB/T 12345--2020**<a id=\"SectionMark4\"></a>\n\n## 3 检验\n\n检验应按 2 进行。",
            "## 4 判定\n\n应符合 3。\n\nGB/T 12345— — 2020",
            "## 5 记录\n\n应记录。",
            "## 6 报告\n\n应出具。",
            "## 7 保存\n\n应保存。",
        ]
    )
    res = normalize(doc, title_hint="x")
    assert "12345" not in res.body.replace(res.meta["title"], "")
    assert res.meta["standard"]["code"] == "GB/T 12345—2020"
    assert res.meta["normalized"]["headers_removed"] >= 3
    assert "## 2 要求" in res.body and "## 3 检验" in res.body


def test_own_code_header_kept_cases():
    """漏报反例：别的标准号、编号后跟文字的引用条目、代码块、表格行里的本标准号都不删。"""
    doc = _std_pages(
        [
            "## 1 范围\n\n本文件规定了示例要求。",
            "## 2 规范性引用文件\n\nGB/T 12345—2020 示例要求\n\nGB/T 54321—2019",
            "## 3 示例\n\n```text\nGB/T 12345—2020\n```\n\n| GB/T 12345—2020 |\n| --- |",
        ]
    )
    lines = normalize(doc, title_hint="x").body.split("\n")
    assert "GB/T 12345—2020 示例要求" in lines and "GB/T 54321—2019" in lines
    assert "GB/T 12345—2020" in lines  # 代码块里那一行
    assert "| GB/T 12345—2020 |" in lines


def test_own_code_on_cover_without_anchors_kept():
    """漏报反例：没有分页锚点时，第一处本标准号是封面上的，留给封面规则处理，这条规则不删。"""
    from guanlan.stdnorm import _strip_code_headers

    info = detect_standard(["ICS 01.234", "中华人民共和国国家标准", "GB/T 12345—2020", "示例规程", "2020-01-01发布 2020-07-01实施"])
    assert info is not None
    lines = ["GB/T 12345—2020", "示例规程", "", "正文。", "", "GB/T 12345—2020", "", "正文二。"]
    out = _strip_code_headers(list(lines), info, [])
    assert out.count("GB/T 12345—2020") == 1 and out[0] == "GB/T 12345—2020"


def test_std_page_numbers_mid_page_and_roman():
    """MinerU 把页码排进页中间；前言页码是全角罗马数字。"""
    doc = _std_pages(
        [
            "# 前 言\n\n本文件按照示例规则起草。\n\nⅠ\n\n本文件由示例单位提出。",
            "## 1 范围\n\n本文件规定了示例要求。\n\n1\n\n## 2 规范性引用文件\n\n无。",
            "## 3 要求\n\n应满足 a)。\n\n2\n\n应满足 b)。",
            "## 4 检验\n\n检验应按 3 进行。\n\n3",
        ]
    )
    res = normalize(doc, title_hint="x")
    lines = res.body.split("\n")
    for v in ("Ⅰ", "1", "2", "3"):
        assert v not in lines, v
    assert "# 前言" in lines  # 固定要素标题的空格去掉


def test_std_lone_number_without_support_kept():
    """漏报反例：只有一页有独立数字行，偏移凑不出跨页证据 → 保留（可能是图注、峰号）。"""
    doc = _std_pages(["## 1 范围\n\n正文一。", "## 2 图\n\n峰号如下\n\n2\n\n正文二。", "## 3 结论\n\n正文三。"])
    res = normalize(doc, title_hint="x")
    assert "2" in res.body.split("\n")


def test_toc_page_numbers_on_own_lines_kept_for_toc():
    """漏报反例：目次条目页码单独成行时不当页码删（按目录定层级要用）；目次页只删页尾自己的罗马页码。"""
    toc = "## 目 次\n\n" + "\n\n".join(f"{n} 第{n}章\n\n{n}" for n in range(1, 6)) + "\n\nI"
    bodies = [toc] + [f"## {n} 第{n}章\n\n第{n}章正文。\n\n{n}" for n in range(1, 6)]
    res = normalize(_std_pages(bodies), title_hint="x")
    toc_part = res.body.split("<!-- page 3 of 7 -->")[0].split("\n")
    assert all(str(n) in toc_part for n in range(1, 6))
    assert "I" not in toc_part
    assert "第3章正文。\n\n<!-- page 6" in res.body  # 正文页码照删


def test_toc_continuation_page_numbers_kept():
    """漏报反例：续页「目次（续）」上单独成行的条目页码也不当页码删，哪怕偏移碰巧与正文页码一致。"""
    from guanlan.normalize import _classify, _paginate, _std_page_numbers

    pages = [
        "目次\n\n1 范围\n\n1",
        "目次（续）\n\n5 要求\n\n1",  # 条目页码「1」：偏移 1 − 2 = −1，与正文页码相同
        "正文一段。\n\n2\n\n正文二段。",
        "正文三段。\n\n3\n\n正文四段。",
    ]
    lines = "\n\n".join(f"<!-- page {n} of 4 -->\n\n{b}" for n, b in enumerate(pages, 1)).split("\n")
    kinds = _classify(lines)
    paged, _total = _paginate(lines, kinds)
    delete: dict = {}
    _std_page_numbers(lines, kinds, [p for p in paged if p.lines], 4, delete)
    assert sorted(op.page for op in delete.values()) == [3, 4]


def test_respace_only_fixed_elements():
    lines, ops = preprocess(["# 参 考 文 献", "", "# 附 录 A", "", "（规范性附录）", "", "示例名称", "", "## 程 序 功 能 检 验", "", "正文 前 言"])
    assert "# 参考文献" in lines
    assert "# 附录A （规范性附录） 示例名称" in lines
    assert "## 程 序 功 能 检 验" in lines and "正文 前 言" in lines  # 非固定要素、长句不动
    assert sum(1 for k, _ in ops if k == "std_respace") == 2


def test_toc_index_entry_pointing_to_clause_kept():
    """漏报反例：索引条目「…… 3.3.49」指向条号，不是页码，不去。"""
    from guanlan.stdnorm import strip_toc_leaders

    lines, n = strip_toc_leaders(["## 目 次", "- 1 范围.... 1", "- Nd-YAG laser .... 3.3.49", "## 4.1 公正性.... 2"])
    assert lines == ["## 目 次", "- 1 范围", "- Nd-YAG laser .... 3.3.49", "## 4.1 公正性.... 2"] and n == 1


def test_toc_leaders_outside_toc_kept():
    """漏报反例：目次区以外的「1、2……10」是正文省略号，不当目次条目去掉。"""
    from guanlan.stdnorm import strip_toc_leaders

    src = ["编号依次为 1、2……10", "## 目次", "1 范围.... 1", "## 1 范围", "编号依次为 1、2……10"]
    lines, n = strip_toc_leaders(src)
    assert lines == ["编号依次为 1、2……10", "## 目次", "1 范围", "## 1 范围", "编号依次为 1、2……10"] and n == 1


def test_toc_ends_at_unheaded_body_clause():
    """漏报反例：正文章标题没排成标题（「1 范围」重复了目次条目）时目次区到此为止，其后正文的省略号加数字不动。"""
    from guanlan.stdnorm import strip_toc_leaders

    src = ["目次", "1 范围.... 1", "2 术语.... 2", "", "1 范围", "", "编号依次为 1、2……10"]
    lines, n = strip_toc_leaders(src)
    assert lines == ["目次", "1 范围", "2 术语", "", "1 范围", "", "编号依次为 1、2……10"] and n == 2


def test_toc_ends_at_body_clause_repeating_heading_entry():
    """漏报反例：写成标题行的目次条目（不动）也要登记——正文里不带标记的「1 范围」重复了它，目次区到此为止。"""
    from guanlan.stdnorm import strip_toc_leaders

    src = ["## 目次", "## 1 范围 .... 1", "2 术语.... 2", "", "1 范围", "", "编号依次为 1、2……10"]
    lines, n = strip_toc_leaders(src)
    assert lines == ["## 目次", "## 1 范围 .... 1", "2 术语", "", "1 范围", "", "编号依次为 1、2……10"] and n == 1


def test_imprint_marks_not_joined_across_lines():
    """漏报反例：出版标记逐行找。行尾「公开」接下一行「本标准」不能拼出「开本」，凑数把正文末页当版权页删。"""
    from guanlan.stdnorm import _strip_imprint

    lines = ["<!-- page 9 -->", "", "信息应公开", "本标准由示例单位提出", "价目另行确定", "价格见附表", "书号说明", "号段"]
    assert _strip_imprint(list(lines), []) == lines


def test_imprint_tail_keeps_unpunctuated_references():
    """漏报反例：版权页并进参考文献末页，不以句号结尾的文献条目不能跟着版权页一起删。"""
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n[2] 示例文献二\n\n" + IMPRINT + "\n")
    res = normalize(doc, title_hint="x")
    assert "[1] 示例文献" in res.body and "[2] 示例文献二" in res.body and "书号" not in res.body


def test_imprint_tail_keeps_unnumbered_code_references():
    """漏报反例：不带「[n]」编号、以标准号开头的文献条目（不以句号结尾）不能跟着并进末页的版权页一起删。"""
    from guanlan.stdnorm import _strip_imprint

    refs = ["## 参考文献", "", "GB/T 2828.1 计数抽样检验程序 第1部分", "", "JJF 1059.1 测量不确定度评定与表示", ""]
    out = _strip_imprint(["<!-- page 9 -->", "", *refs, *IMPRINT.split("\n")], [])
    assert out[: 2 + len(refs) - 1] == ["<!-- page 9 -->", "", *refs[:-1]]
    assert not any("书号" in x or "示例出版社" in x for x in out)


def test_imprint_tail_keeps_figure_and_caption():
    """漏报反例：版权页并进正文末页，图片、图题与其上不以句号结尾的说明行不跟着版权页一起删。"""
    from guanlan.stdnorm import _strip_imprint

    lines = ["<!-- page 9 -->", "", "## 附录 A", "", "见下图", "", "![](img/fig.png)", "", "图 A.1 结构示意", ""]
    lines += ["", *IMPRINT.split("\n")]
    out = _strip_imprint(lines, [])
    assert "见下图" in out and "![](img/fig.png)" in out and "图 A.1 结构示意" in out and not any("书号" in x for x in out)


def test_toc_entries_across_pages_not_joined():
    """目次条目去掉页码后不以句末标点结尾：页尾一条不能被接句接上下一页的条目。"""
    doc = _std_pages(["## 目次\n\n1 范围 ...... 1", "2 规范性引用文件 ...... 1", "## 1 范围\n\n正文。", "## 2 规范性引用文件\n\n正文。"])
    body = normalize(doc, title_hint="x").body.split("\n")
    assert "1 范围" in body and "2 规范性引用文件" in body


def test_std_roman_kept_without_arabic_page_numbers():
    """漏报反例：一个阿拉伯页码都没认出时，正文里独立的「V」（量符号）不当前置页罗马页码删。"""
    doc = _std_pages(["## 1 范围\n\n电压记为\n\nV\n\n其余。", "## 2 其他\n\n正文。"])
    assert "V" in normalize(doc, title_hint="x").body.split("\n")


def test_non_standard_keeps_empty_pages_and_roman():
    text = "<!-- page 1 of 3 -->\n\n# 某报告\n\n正文。\n\nⅠ\n\n<!-- page 2 of 3 -->\n\n<!-- page 3 of 3 -->\n\n版权专有 侵权必究 书号 定价"
    res = normalize(text, title_hint="x")
    assert "<!-- page 2 of 3 -->" in res.body and "Ⅰ" in res.body and "书号" in res.body


# ── OCR 产物（P4.30.2 §2.8） ─────────────────────────────────────────────────


def test_ocr_chatter_removed_in_chinese_document():
    page = "\n\n<!-- page 2 of 2 -->\n\nThe image contains no text to OCR. It is a graphical barcode pattern.\n"
    res = normalize("<!-- page 1 of 2 -->\n\n# 某规定\n\n第一条 为了规范示例工作，制定本规定。" + page, title_hint="x")
    assert "The image contains" not in res.body
    assert res.meta["normalized"]["ocr_lines_removed"] == 1


def test_ocr_chatter_kept_in_english_document_and_code():
    """漏报反例：英文文档里同样的句子可能是正文；代码块里的不动；只认固定句式（「The image shows…」不删）。"""
    en = "# OCR notes\n\nThe image contains no text when the scanner fails, so the pipeline retries the page.\n"
    assert "The image contains no text" in normalize(en, title_hint="x").body
    cn = "# 某规定\n\n示例条文内容很多很多。\n\n```\nThe image contains no text to OCR.\n```\n\nThe image shows a sample."
    body = normalize(cn, title_hint="x").body
    assert "The image contains no text to OCR." in body and "The image shows a sample." in body


def test_ocr_chatter_kept_when_not_about_text():
    """漏报反例：双语标准里的英文正文「The image contains no defects…」不是自言自语——句式后须说到文字。"""
    cn = "\n\n".join(f"第{n}条 示例条文。" for n in range(1, 21))
    text = f"# 某规范\n\n{cn}\n\nThe image contains no defects larger than 2 pixels.\n"
    assert "The image contains no defects" in normalize(text, title_hint="x").body


def test_ocr_numseq_removed_but_lists_kept():
    text = (
        "<!-- page 1 of 2 -->\n\n# 某规定\n\n1. 第一项\n2. 第二项\n\n答题卡\n\n1. 2. 3. 4. 5. 6. 7. 8.\n\n请填写。\n\n"
        "<!-- page 2 of 2 -->\n\n1. 2. 3. 4. 5. 6. 7. 8. 9.\n"
    )
    body = normalize(text, title_hint="x").body
    assert "1. 2. 3. 4. 5. 6. 7. 8. 9." not in body  # 空白页上只有这一行：编造
    assert "1. 2. 3. 4. 5. 6. 7. 8.\n" in body  # 答题卡有上下文：保留
    assert "1. 第一项" in body and "2. 第二项" in body


def test_front_heading_fixed():
    lines, ops = preprocess(["## 前", "", "本文件按照示例规则起草。", "", "前", "", "## 前期准备"])
    assert lines[0] == "## 前言" and "前" in lines and "## 前期准备" in lines  # 只改标题；正文单字、其他标题不动
    assert ("std_ocr_fix", "前 → 前言") in ops


def test_spaced_clause_numbers_fixed_with_evidence():
    src = ["# 附录A （资料性） 示例", "", "## A. 1 总则", "", "## 10.14 示例", "", "10. 14.1 应满足要求。", "", "10.14.2 次条", "", "B. 2 无附录B"]
    lines, _ops = preprocess(src)
    assert "## A.1 总则" in lines and "10.14.1 应满足要求。" in lines
    assert "B. 2 无附录B" in lines  # 文中没有附录B：不改


def test_spaced_number_in_body_list_kept():
    """漏报反例：「3. 3.5 倍」是列项，前一个条款号（7.2.1）不是 3.3 或其下级 → 不并成 3.3.5。"""
    src = ["## 3.3 示例", "", "正文。", "", "### 7.2.1 浓度", "", "3. 3.5 倍以上的稀释", ""]
    lines, ops = preprocess(src)
    assert "3. 3.5 倍以上的稀释" in lines and not any(k == "std_ocr_fix" for k, _ in ops)


def test_ocr_chatter_removed_when_sequences_outnumber_chinese():
    """标准里的序列 / 数据行多于中文段落：含汉字段落达到 20 段仍算中文为主（按字数计会误判成英文文档）。"""
    seq = "\n\n".join("TCTATCTATCTATCTATCTATCTATCTA GATAGATAGATA" for _ in range(40))
    cn = "\n\n".join(f"第{n}条 示例条文。" for n in range(1, 21))
    text = f"# 某规范\n\n{cn}\n\n{seq}\n\nThe image contains no text or symbols to OCR. It is a graphical barcode.\n"
    assert "The image contains" not in normalize(text, title_hint="x").body


def test_pangram_kept_in_chinese_document():
    """漏报反例：字体、字符集类标准里的全字母示例句不是 OCR 编造。"""
    text = "# 某字体规范\n\n示例文本如下。\n\nThe quick brown fox jumps over the lazy dog\n"
    assert "The quick brown fox jumps over the lazy dog" in normalize(text, title_hint="x").body


def test_cover_name_ending_with_fabu_not_taken_as_issuer():
    """名称里带「发布」（「示例信息发布」）不当发布机关；名称行照样按名称删。"""
    page = [
        "ICS 35.240",
        "GB/T 12345—2020",
        "示例信息发布",
        "服务规范",
        "Specification for example publishing service",
        "2020-01-01 发布",
        "2020-07-01 实施",
        "示例市场监督管理总局",
        "示例标准化管理委员会 发布",
    ]
    info = detect_standard(page)
    assert info is not None
    assert info.meta["issuer"] == ["示例市场监督管理总局", "示例标准化管理委员会"]
    doc = "\n\n".join(["<!-- page 1 of 2 -->", *page, "<!-- page 2 of 2 -->", "## 1 范围", "正文。"])
    body = normalize(doc, title_hint="x").body
    assert "示例信息发布" not in body.split("\n")


def test_cover_title_en_ignores_english_before_code():
    """标准号行之前的英文（封面顶部英文类别名）不算英文名称。"""
    page = [
        "ICS 35.240",
        "National Standard of the People's Republic of China",
        "GB/T 12345—2020",
        "示例要求",
        "Example requirements",
        "2020-01-01 发布",
        "2020-07-01 实施",
    ]
    info = detect_standard(page)
    assert info is not None and info.meta["title_en"] == "Example requirements"


def test_std_roman_after_generic_roman_pages_removed():
    """漏报反例：通用规则已删「II」「III」「IV」时，紧随其后的前置页「V」照样按罗马页码删。"""
    romans = ["II", "III", "IV", "V"]
    bodies = [f"## 前言 {n}\n\n前言正文。\n\n{r}" for n, r in enumerate(romans)]
    bodies += [f"## {n} 第{n}章\n\n第{n}章正文。\n\n{n}" for n in range(1, 4)]
    lines = normalize(_std_pages(bodies), title_hint="x").body.split("\n")
    for r in romans:
        assert r not in lines, r


def test_toc_leaders_stop_at_unheaded_body():
    """漏报反例：正文的「前言」没排成标题时，目次区到它为止，其后正文的省略号加数字不动。"""
    from guanlan.stdnorm import strip_toc_leaders

    src = ["目次", "- 1 范围.... 1", "前言", "编号依次为 1、2……10", "本条款适用于示例。", "另见 1、2……10"]
    lines, n = strip_toc_leaders(src)
    assert lines == ["目次", "- 1 范围", "前言", "编号依次为 1、2……10", "本条款适用于示例。", "另见 1、2……10"] and n == 1


def test_ocr_numseq_exactly_eight_items_removed():
    text = "<!-- page 1 of 2 -->\n\n# 某规定\n\n正文。\n\n<!-- page 2 of 2 -->\n\n1. 2. 3. 4. 5. 6. 7. 8.\n"
    body = normalize(text, title_hint="x").body
    assert "1. 2. 3." not in body and "正文。" in body


def test_spaced_number_list_item_inside_parent_clause_kept():
    """漏报反例：「3.3」节里的列项「3. 3.5 倍」——前一条正是上级 3.3，但合成的 3.3.5 不是顺序上的下一条（应为 3.3.1）。"""
    lines, ops = preprocess(["## 3.3 稀释", "", "3. 3.5 倍以上的稀释", "", "## 3.3.1 示例", "", "3.3. 2 第二条"])
    assert "3. 3.5 倍以上的稀释" in lines and not any(t.startswith("3. 3.5") for k, t in ops if k == "std_ocr_fix")
    sib, _ = preprocess(["### 10.14.3 第三条", "", "10. 14.4 第四条", "", "10.14.5 第五条"])
    assert "10.14.4 第四条" in sib  # 前后都接得上：照修


def test_spaced_number_list_item_after_sibling_kept():
    """漏报反例：列项「3. 3.5 倍」碰巧接在同级 3.3.4 之后，但后面没有 3.3.6 / 3.3.5.1 → 不并。"""
    lines, ops = preprocess(["### 3.3.4 某条", "", "3. 3.5 倍的距离", "", "## 3.4 下一节"])
    assert "3. 3.5 倍的距离" in lines and not any(k == "std_ocr_fix" for k, _ in ops)
    # 后一条自己也被拆开时按合成编号核对
    chain, _ = preprocess(["## 10.14 示例", "", "10. 14.1 甲", "", "10. 14.2 乙", "", "10.14.3 丙"])
    assert "10.14.1 甲" in chain and "10.14.2 乙" in chain


def test_imprint_tail_stops_at_clause_entries():
    """漏报反例：出版类标准的术语条目（含书号、开本、印张）不以句号结尾，往回截到条款号即停。"""
    terms = "## 3 术语和定义\n\n3.1 书号 book number\n\n3.2 开本 format\n\n3.3 印张 printed sheet"
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n" + _page(7, 7, terms))
    res = normalize(doc, title_hint="x")
    assert "印张 printed sheet" in res.body and "书号 book number" in res.body


def test_imprint_tail_keeps_index_entries():
    """漏报反例：版权页并进索引页时，索引条目「安全性 3.2.1」不以句号结尾，往回截到它即停。"""
    from guanlan.stdnorm import _strip_imprint

    src = ["<!-- page 9 -->", "", "## 索 引", "", "安全性 3.2.1", "", "电磁兼容 A.4", "",
           "书号：155066·1-12345", "定价 16.00", "印张 0.75", "版权专有 侵权必究"]
    ops: list = []
    out = _strip_imprint(list(src), ops)
    assert "安全性 3.2.1" in out and "电磁兼容 A.4" in out
    assert not any("书号" in ln or "印张" in ln for ln in out)


def test_imprint_page_logo_on_top_removed():
    """整页版权页顶上的徽标图：上面没有正文，随版权页一起删（正文末页的图见上一条，保留）。"""
    imprint = "![](images/logo.png)\n\n中国标准出版社出版发行\n\n书号:155066\n\n版权专有 侵权必究"
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n" + _page(7, 7, imprint))
    res = normalize(doc, title_hint="x")
    assert "logo.png" not in res.body and "书号" not in res.body


def test_spaced_appendix_option_item_not_merged():
    """漏报反例：有附录A时，正文选项「A. 10 个样本」没有顺序旁证，不并成「A.10」。"""
    lines, ops = preprocess(["## 附录 A", "", "选项：", "", "A. 10 个样本", "B. 20 个样本"])
    assert "A. 10 个样本" in lines and not any(k == "std_ocr_fix" for k, _ in ops)


def test_imprint_tail_stops_at_fullwidth_semicolon_line():
    """NFKC 把全角「；」变成半角：以「；」结尾的正文行仍须挡住版权页段，不被一并删掉。"""
    from guanlan.stdnorm import _strip_imprint

    src = ["<!-- page 9 -->", "正文最后一项要求；", "", "版权专有 侵权必究", "书号：155066·1-00000", "定价 16.00 元"]
    lines = _strip_imprint(list(src), [])
    assert "正文最后一项要求；" in lines and "定价 16.00 元" not in lines


def test_std_circled_number_line_not_crash():
    """独占一行的圈号「①」isdigit 为真、int() 却抛错：不能让整份导入崩掉，也不当页码删。"""
    doc = _std_pages(["## 1 范围\n\n正文一。\n\n①\n\n其余。", "## 2 其他\n\n正文。"])
    assert "①" in normalize(doc, title_hint="x").body.split("\n")


def test_cover_issuer_not_taken_from_name_when_fabu_on_own_line():
    """漏报反例：发布机关行与「发布」分成两行（认不出「××发布」）时，名称行「示例信息发布」不当发布机关。"""
    page = ["ICS 35.240", "GB/T 12345—2020", "示例信息发布", "服务规范", "2020-01-01 发布", "2020-07-01 实施", "示例市场监督管理总局", "发布"]
    info = detect_standard(page)
    assert info is not None and "issuer" not in info.meta


def test_cover_english_fragment_not_in_title_en_kept():
    """漏报反例：只是英文名称子串的封面英文行（不是名称的那几行）不删。"""
    page = ["ICS 35.240", "GB/T 12345—2020", "示例要求", "General requirements for example laboratories", "2020-01-01 发布", "2020-07-01 实施", "laboratories"]
    info = detect_standard(page)
    assert info is not None
    lines, _ = preprocess(["<!-- page 1 of 2 -->", *page, "<!-- page 2 of 2 -->", "正文"], info)
    assert "laboratories" in lines and "General requirements for example laboratories" not in lines


def test_ocr_numseq_needs_consecutive_numbers():
    """漏报反例：不连续的数列「10. 20. 30. …」可能是真内容（刻度、答题卡），不删。"""
    text = (
        "<!-- page 1 of 3 -->\n\n# 某规定\n\n<!-- page 2 of 3 -->\n\n10. 20. 30. 40. 50. 60. 70. 80.\n\n"
        "<!-- page 3 of 3 -->\n\n3. 4. 5. 6. 7. 8. 9. 10.\n"
    )
    body = normalize(text, title_hint="x").body
    assert "10. 20. 30." in body and "3. 4. 5." not in body


def test_imprint_tail_stops_at_spaced_toc_heading_and_entries():
    """版权页段往回取时，遇到被拆开的固定要素标题（「## 目 次」「## 前 言」）或目次条目即停：它们不是版权页。"""
    from guanlan.stdnorm import _strip_imprint

    imprint = ["示例出版社出版发行", "", "书号：155066·1-12345", "", "定价 16.00 元", "", "版权专有 侵权必究"]
    ops: list[tuple[str, str]] = []
    toc = ["<!-- page 2 -->", "", "## 目 次", "", "1 范围.... 1", "", "2 规范性引用文件.... 1", ""]
    out = _strip_imprint(toc + imprint, ops)
    assert out[: len(toc)] == toc and "书号：155066·1-12345" not in out
    ops = []
    front = ["<!-- page 3 -->", "", "## 前 言", ""]
    out = _strip_imprint(front + imprint, ops)
    assert out[:3] == front[:3]


def test_cover_watermark_url_is_not_title_en():
    """封面水印网址不是英文名称：不写进 title_en，行也保留。"""
    page = ["ICS 13.310", "中华人民共和国国家标准", "GB/T 1234—2020", "示例领域 示例检验规范",
            "2020-01-01 发布", "2020-07-01 实施", "www.example-std.net", "示例部 发布"]
    info = detect_standard(["<!-- page 1 -->", *page])
    assert info is not None and "title_en" not in info.meta


def test_respace_does_not_log_unchanged_line():
    from guanlan.stdnorm import _respace_fixed

    ops: list[tuple[str, str]] = []
    assert _respace_fixed(["## **参** 考 文 献"], ops) == ["## **参** 考 文 献"] and ops == []


def test_imprint_whitelist_keeps_unpunctuated_body_caption_and_table():
    """白名单：版权页并进正文末页时，只收像版权页的行。实际库里旧的黑名单删过这三种行——
    被截断、不以句号结尾的正文；和页眉粘在一起的图题；末页的表格行（表里的名称和标准名称撞上）。"""
    tail = (
        "| 示例实验室 | 2 | 0.5 |\n\n本方法的检出限为 500 ng/mL\n\n图 A.6 示例谱图GB/T 12345-2020\n\n"
        "中国标准出版社出版发行\n\n书号:155066·2-36654\n\n版权专有 侵权必究"
    )
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n" + _page(7, 7, tail))
    body = normalize(doc, title_hint="x").body
    assert "| 示例实验室 | 2 | 0.5 |" in body and "本方法的检出限为 500 ng/mL" in body
    assert "图 A.6 示例谱图" in body and "书号" not in body


def test_imprint_title_block_removed():
    """版权页顶上「类别 + 名称 + 标准号」的标题块、带实施日期的标题行、单独的标准号行都随版权页删。"""
    page = (
        "GB/T 12345-2020\n\n2020-09-26实施中 华人 民共和 国 国 家 标 准示例实验室能力通用要求GB/T 12345—2020\n\n"
        "中国标准出版社出版发行\n\n北京复兴门外三里河北街16号\n\n书号:155066·2-36654\n\n版权专有 侵权必究"
    )
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n" + _page(7, 7, page))
    body = normalize(doc, title_hint="x").body
    assert "三里河" not in body and "实施" not in body.split("[1] 示例文献")[1]


def test_imprint_tail_keeps_bibliography_with_publisher():
    """漏报反例：以半角点结尾、带「出版社」的参考文献条目不跟着并进末页的版权页一起删。"""
    from guanlan.stdnorm import _strip_imprint

    ref = "[2] 张三. 示例手册[M]. 北京: 示例出版社, 2015."
    out = _strip_imprint(["<!-- page 9 -->", "", "## 参考文献", "", ref, "", *IMPRINT.split("\n")], [])
    assert ref in out and not any("书号" in x for x in out)


def test_imprint_tail_keeps_unnumbered_bibliography_with_publisher():
    """漏报反例：不带「[n]」编号、以半角点结尾、带「出版社」的文献条目，靠文献类型标识「[M]」认作正文。"""
    from guanlan.stdnorm import _strip_imprint

    ref = "张三. 示例手册[M]. 北京: 示例出版社, 2015."
    out = _strip_imprint(["<!-- page 9 -->", "", "## 参考文献", "", ref, "", *IMPRINT.split("\n")], [], "示例实验室能力通用要求")
    assert ref in out and not any("书号" in x for x in out)


def test_cover_strip_english_category_kept_when_code_line_gone():
    """漏报反例：标准号行已被当页眉删掉时，号行之前的英文类别名不能当英文名称删掉。"""
    from guanlan.stdnorm import StandardInfo

    info = StandardInfo(code="GB/T 12345—2020")
    info.name = "示例要求"
    info.meta = {"code": "GB/T 12345—2020", "title_en": "Example requirements"}
    page = ["<!-- page 1 of 2 -->", "National Standard of the People's Republic of China", "示例要求", "Example requirements", "<!-- page 2 of 2 -->", "正文"]
    lines, _ = preprocess(page, info)
    assert "National Standard of the People's Republic of China" in lines and "Example requirements" not in lines


def test_imprint_tail_keeps_chapter_heading_with_imprint_word():
    """漏报反例：出版类标准的章标题「## 6 定价规则」紧挨在并进来的版权页上面，不随版权页删。"""
    tail = "## 6 定价规则\n\n中国标准出版社出版发行\n\n书号:155066·2-36654\n\n版权专有 侵权必究"
    doc = DOC.replace("[1] 示例文献\n", "[1] 示例文献\n\n" + _page(7, 7, tail))
    body = normalize(doc, title_hint="x").body
    assert "6 定价规则" in body and "书号" not in body


def test_std_figure_callouts_repeated_across_pages_kept():
    """漏报反例：图注编号「1」「2」逐页重复，几个候选的偏移碰巧在两页上一致 → 不当页码删。"""
    doc = _std_pages(
        [
            "## 1 范围\n\n本文件规定了示例要求。",
            "## 2 图\n\n见图1。\n\n1\n\n2\n\n说明：部件。",
            "## 3 图\n\n见图2。\n\n1\n\n2\n\n说明：部件。",
        ]
    )
    lines = normalize(doc, title_hint="x").body.split("\n")
    assert lines.count("1") == 2 and lines.count("2") == 2


def test_imprint_address_needs_house_number():
    """正文里「区分道路编号」「各省市县道路编号」不是出版社地址。"""
    from guanlan.stdnorm import _imprint_line

    assert not _imprint_line("本区分道路编号", "")
    assert _imprint_line("北京市西城区三里河北街16号", "")


def test_std_page_number_on_page_with_extra_number_still_removed():
    """反向：真页码所在页另有一个独立数字（实际库某份标准第 7 页「6」「3」），偏移有单候选页作证时照删。"""
    doc = _std_pages(
        [
            "## 1 范围\n\n本文件规定了示例要求。\n\n1",
            "## 2 图\n\n见下表。\n\n6\n\n说明：部件。\n\n2",
            "## 3 要求\n\n应满足要求。\n\n3",
        ]
    )
    lines = normalize(doc, title_hint="x").body.split("\n")
    assert "6" in lines and "2" not in lines and "3" not in lines


def test_toc_zone_ends_at_first_non_entry_line():
    """白名单：目次区遇到不像目次条目的正文行即结束（正文章标题没排成标题、也没重复条目时，旧规则收不住）。"""
    out, n = strip_toc_leaders(["目次", "1 范围 ...... 1", "<!-- page 3 -->", "正文段落讲了很多", "编号依次为 1、2……10"])
    assert out[1] == "1 范围" and out[-1] == "编号依次为 1、2……10" and n == 1
    # 续页标题、单独页码夹在目次里不结束目次区
    out, n = strip_toc_leaders(["目次", "- 前言....Ⅰ", "Ⅰ", "目次（续）", "- 附录A 示例....5"])
    assert out[-1] == "- 附录A 示例" and n == 2


def test_imprint_tail_keeps_enumerated_list_items():
    """漏报反例：出版类标准逐项列版权页该载明什么（「a) 书号」「——定价」），列项不以句号结尾，也是正文。"""
    from guanlan.stdnorm import _strip_imprint

    src = ["<!-- page 5 -->", "", "## 5 版权页的内容", "", "版权页应依次载明下列项目：", "",
           "a) 书号", "", "b) 开本与印张", "", "——定价", ""]
    ops: list[tuple[str, str]] = []
    out = _strip_imprint(list(src), ops, "示例出版物")
    assert out == src and not any(k == "std_imprint" for k, _ in ops)


def test_toc_leaders_bold_entries():
    """漏报反例：加粗的目次条目「**前言** …… Ⅰ」不能让目次区提前结束。"""
    out, n = strip_toc_leaders(["## 目次", "", "**前言** ........ Ⅰ", "", "1 范围 ........ 1"])
    assert out == ["## 目次", "", "**前言**", "", "1 范围"] and n == 2


def test_fenced_code_untouched_by_respace_and_number_fix():
    """改字的规则不进围栏代码块：「目 录」「## 前」「A. 1」在代码里原样保留。"""
    src = ["# 附录A （资料性） 示例", "", "```", "目 录", "## 前", "A. 1 x", "```", "", "A.2 次条"]
    lines, ops = preprocess(list(src))
    assert lines[2:7] == src[2:7] and not any(k in ("std_respace", "std_ocr_fix") for k, _ in ops)


def test_imprint_removed_with_html_barcode_at_page_end():
    """版权页末行是 HTML 图片（条码）也照删：和「![…]」一样按图片收。"""
    from guanlan.stdnorm import _strip_imprint

    ops: list = []
    out = _strip_imprint(["<!-- page 9 -->", "", *IMPRINT.split("\n"), "", '<img src="barcode.jpg"/>'], ops, "示例实验室能力通用要求")
    assert all(not ln.strip() for ln in out[1:])
    assert any(k == "std_imprint" for k, _ in ops)


def test_toc_region_lines_not_joined_across_pages():
    """目次里单独成行的条目页码（「3」）不以句末标点结尾，不能被跨页接句接到下一页的「目次（续）」上。"""
    region: set[int] = set()
    lines = ["## 目次", "", "- 4 要求", "", "3", "", "<!-- page 3 of 6 -->", "", "目次（续）", "", "- 5 方法....5"]
    out, _n = strip_toc_leaders(lines, region=region)
    assert {4, 8, 10} <= region  # 页码行、续页标题、条目都登记为目次区


def test_toc_fixed_entry_respaced_when_leader_removed():
    """「参 考 文 献 ........ 9」去引导线时一并去字间空格，与正文标题「参考文献」一致。"""
    out, n = strip_toc_leaders(["目次", "- 1 范围....1", "- 参 考 文 献 ........ 9"])
    assert out[-1] == "- 参考文献" and n == 2


# ── 页尾孤立页码与单格表水印（2026-12-05）──────────────────────────────


def _footer_case(*bodies: str) -> tuple[list[str], dict]:
    from guanlan.normalize import _classify, _paginate, _std_page_numbers

    n = len(bodies)
    lines = "\n\n".join(f"<!-- page {k} of {n} -->\n\n{b}" for k, b in enumerate(bodies, 1)).split("\n")
    kinds = _classify(lines)
    paged, _total = _paginate(lines, kinds)
    delete: dict = {}
    _std_page_numbers(lines, kinds, [p for p in paged if p.lines], n, delete)
    return lines, delete


def test_footer_page_number_single_body_page():
    """全书唯一的阿拉伯页码「1」（只有一页正文的标准）：偏移凑不够两页，按页尾位置删；前置页罗马同删。"""
    lines, delete = _footer_case("封面。", "前言正文。\n\nⅠ", "正文一段。\n\n1", "末页。")
    assert sorted((op.page, op.text) for op in delete.values()) == [(2, "Ⅰ"), (3, "1")]


def test_footer_page_number_split_part_increasing():
    """拆分件：第 1 页印「27」，夹着无页码的空白页，偏移逐页不同；页尾数字随页序递增即删。"""
    _lines, delete = _footer_case("正文一段。\n\n27", "图。", "正文二段。\n\n28", "正文三段。\n\n29")
    assert sorted((op.page, op.text) for op in delete.values()) == [(1, "27"), (3, "28"), (4, "29")]


def test_footer_number_not_at_page_end_kept():
    """漏报反例：页中间、或页尾但不递增且大于页序的独立数字不当页码删（可能是正文数值）。"""
    _lines, delete = _footer_case("正文。\n\n42\n\n正文续。", "结果为：\n\n85")
    assert not delete


def test_cell_watermark_repeated_across_pages_removed():
    from guanlan.stdnorm import _strip_cell_watermarks

    wm = "| 示例局 专用 |\n| --- |"
    text = (
        f"<!-- page 1 of 4 -->\n\n正文。\n\n<!-- page 2 of 4 -->\n\n{wm}\n\n"
        f"<!-- page 3 of 4 -->\n\n{wm}\n\n<!-- page 4 of 4 -->\n\n结尾。"
    )
    ops: list = []
    out = _strip_cell_watermarks(text.split("\n"), ops)
    assert "专用" not in "\n".join(out) and ops == [("std_cell_watermark", "2 处：示例局 专用")]
    assert "正文。" in out and "结尾。" in out


def test_cell_table_once_or_multi_row_kept():
    """漏报反例：只出现一次的单格表（正文框注）、多行表格里的单格行都不动。"""
    from guanlan.stdnorm import _strip_cell_watermarks

    once = "<!-- page 1 of 2 -->\n\n| 注意事项 |\n| --- |\n\n<!-- page 2 of 2 -->\n\n正文。"
    multi = (
        "<!-- page 1 of 2 -->\n\n| 名称 |\n| --- |\n| 甲 |\n\n"
        "<!-- page 2 of 2 -->\n\n| 名称 |\n| --- |\n| 乙 |"
    )
    for text in (once, multi):
        ops: list = []
        assert _strip_cell_watermarks(text.split("\n"), ops) == text.split("\n") and not ops


def test_footer_roman_limited_to_one_to_four():
    """漏报反例：没有阿拉伯页码锚时，页尾单独的「V」「X」可能是量符号，不删；I–IV 照删。"""
    _lines, delete = _footer_case("前言。\n\nIV", "正文，式中：\n\nV", "图注：\n\nX")
    assert sorted((op.page, op.text) for op in delete.values()) == [(1, "IV")]


def test_cell_table_sharing_page_with_content_kept():
    """漏报反例：与正文同页的单格表（解析器认成表格的重复表注「单位为毫米」）即使逐页重复也不动；
    没有分页锚点、判断不了是否独占一页时也不动。"""
    from guanlan.stdnorm import _strip_cell_watermarks

    cap = "| 单位为毫米 |\n| --- |"
    text = (
        f"<!-- page 1 of 2 -->\n\n{cap}\n\n表 1 尺寸。\n\n"
        f"<!-- page 2 of 2 -->\n\n{cap}\n\n表 2 尺寸。"
    )
    no_anchor = f"{cap}\n\n正文。\n\n{cap}"
    for t in (text, no_anchor):
        ops: list = []
        assert _strip_cell_watermarks(t.split("\n"), ops) == t.split("\n") and not ops
