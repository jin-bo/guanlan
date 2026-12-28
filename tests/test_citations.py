"""P4.39 结构化引用（见 docs/P4.39-结构化引用.md）。零 LLM；`ask` 一律打桩。"""

import asyncio
import hashlib
from pathlib import Path

import pytest
from conftest import write_page

from guanlan import citations as cit
from guanlan.citations import CitationResolver, parse_refs
from guanlan.runtime import AgentRunResult

RAW_REL = "raw/std/标准甲.md"
ORIGINAL = b"%PDF original"
RAW = f"""---
title: 标准甲
source_sha256: {hashlib.sha256(ORIGINAL).hexdigest()}
---

<!-- page 1 of 9 -->
# 标准甲
<!-- page 4 of 9 -->
## 4.2 技术要求 ##
```
# 不是标题
```
应每年检修一次。
<!-- page 5 -->
不得少于三次。
"""
LINE = RAW.splitlines().index("应每年检修一次。") + 1


def _raw(kb: Path, text: str = RAW, rel: str = RAW_REL) -> str:
    path = kb / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return hashlib.sha256(text.encode()).hexdigest()


def _source(kb: Path, stem: str = "标准甲", body: str = "正文。", *, digest: str | None = None, sources: str = "") -> str:
    rel = f"wiki/sources/{stem}.md"
    path = kb / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"raw_digest: '{digest}'\n" if digest else ""
    path.write_text(
        f"---\ntitle: {stem}\ntype: source\ntags: []\nsources: [{sources}]\n{extra}---\n\n{body}\n", encoding="utf-8"
    )
    return rel


@pytest.fixture
def std(kb: Path) -> Path:
    """一篇有版本记录、带分页锚点的标准，与它的摘要页。"""
    _source(kb, digest=f"{RAW_REL}@sha256:{_raw(kb)}")
    return kb


def _ref(kb: Path, text: str) -> dict:
    (ref,) = parse_refs(text)
    return CitationResolver(kb, "库").ref(ref)


# ───────────────────────── 引用文本 ─────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("见 [[甲|该标准]]:31 和 [[甲]]:56。", [("[[甲|该标准]]:31", 31, None), ("[[甲]]:56", 56, None)]),
        ("[[甲]]：31-35；", [("[[甲]]：31-35", 31, 35)]),
        ("[[甲]]:31–35）", [("[[甲]]:31–35", 31, 35)]),
        ("[[甲]]:31-:35）", [("[[甲]]:31-:35", 31, 35)]),
        ("[[甲]]:31—:35、:40", [("[[甲]]:31—:35", 31, 35)]),
        ("[[甲]]:120,125）", [("[[甲]]:120", 120, None)]),
        ("[[甲]]:100,000元", [("[[甲]]", None, None)]),
        ("[[甲]]:35-31", [("[[甲]]:35-31", 35, None)]),
        ("`[[甲]]`", [("[[甲]]", None, None)]),
        ("[[甲]]:31和[[乙]]", [("[[甲]]:31", 31, None), ("[[乙]]", None, None)]),
        # 正文里的数字不是行号
        ("[[甲]]：2024年起", [("[[甲]]", None, None)]),
        ("[[甲]]：3 个原因", [("[[甲]]", None, None)]),
        ("[[甲]]:3.5 倍", [("[[甲]]", None, None)]),
        ("[[甲]]:30%", [("[[甲]]", None, None)]),
        ("[[甲]]：30％", [("[[甲]]", None, None)]),
        ("[[甲]]：5 ℃", [("[[甲]]", None, None)]),
        ("[[甲]]：10:30 开会", [("[[甲]]", None, None)]),
        ("[[甲]]：2024/5/1", [("[[甲]]", None, None)]),
        ("[[甲]]：100,000 元", [("[[甲]]", None, None)]),
        ("[[甲]]:31，2024年起", [("[[甲]]:31", 31, None)]),
        ("[[甲]]:2023-2024年", [("[[甲]]", None, None)]),
        # 行号不跨行：下一行的列表项不是止行
        ("[[甲]]:31\n- 50 元以上", [("[[甲]]:31", 31, None)]),
        ("[[甲]]:31\n- 2024年起", [("[[甲]]:31", 31, None)]),
        # 去重保序；围栏里的数据不算
        ("[[甲]] [[乙]] [[甲]]", [("[[甲]]", None, None), ("[[乙]]", None, None)]),
        ("```\n[[1,2]]\n```\n", []),
    ],
)
def test_parse_refs(text, expected):
    refs = parse_refs(text)
    assert [(r.text, r.line, r.line_end) for r in refs] == expected
    assert all(r.text in text for r in refs)  # 调用方靠它在答案里定位


# ───────────────────────── 位置与版本 ─────────────────────────


def test_verified_source_has_location(std):
    rec = _ref(std, f"[[标准甲|该标准]]:{LINE}")
    assert rec == {
        "ref": f"[[标准甲|该标准]]:{LINE}",
        "kb_id": "库",
        "page": "wiki/sources/标准甲.md",
        "title": "标准甲",
        "raw": RAW_REL,
        "raw_sha256": hashlib.sha256(RAW.encode()).hexdigest(),
        "source_sha256": hashlib.sha256(ORIGINAL).hexdigest(),
        "version_status": "verified",
        "line": LINE,
        "line_end": None,
        "pdf_page": 4,
        "heading": "4.2 技术要求",  # 围栏里的 `# 不是标题` 不算
    }
    after = _ref(std, f"[[标准甲]]:{LINE + 2}-{LINE + 99}")
    assert (after["pdf_page"], after["line_end"]) == (5, None)  # 止行超出原文：不给


def test_line_out_of_range_keeps_page_only(std):
    rec = _ref(std, "[[标准甲]]:9999")
    assert rec["version_status"] == "verified" and rec["line"] is None and rec["pdf_page"] is None


def test_frontmatter_line_has_no_page_or_heading(std):
    rec = _ref(std, "[[标准甲]]:2")
    assert (rec["line"], rec["pdf_page"], rec["heading"]) == (2, None, None)


def test_drifted_raw_never_mixes_two_versions(std):
    """原文已换成新版：保留旧版记录的指纹，不给新原件的指纹，也不给位置。"""
    old = hashlib.sha256(RAW.encode()).hexdigest()
    _raw(std, RAW.replace("每年", "每两年"))
    rec = _ref(std, f"[[标准甲]]:{LINE}")
    assert (rec["version_status"], rec["raw_sha256"], rec["source_sha256"]) == ("drifted", old, None)
    assert rec["line"] is rec["pdf_page"] is rec["heading"] is None


def test_missing_raw(std):
    (std / RAW_REL).unlink()
    rec = _ref(std, f"[[标准甲]]:{LINE}")
    assert (rec["version_status"], rec["raw"], rec["line"]) == ("missing", RAW_REL, None)


def test_unreadable_raw_keeps_the_page(std, monkeypatch):
    """原文读不了：页面照给，只是没有版本核对与位置。"""

    def deny(self, path):
        raise PermissionError("无权限")

    monkeypatch.setattr(CitationResolver, "_raw", deny)
    rec = _ref(std, f"[[标准甲]]:{LINE}")
    assert (rec["page"], rec["raw"], rec["version_status"]) == ("wiki/sources/标准甲.md", RAW_REL, "missing")
    assert rec["line"] is rec["source_sha256"] is None


def test_anchor_inside_fence_and_heading_ending_with_hash(kb):
    text = "<!-- page 1 -->\n# 使用 C#\n```\n<!-- page 2 -->\n# 注释\n```\n正文\n"
    _source(kb, digest=f"{RAW_REL}@sha256:{_raw(kb, text)}")
    rec = _ref(kb, "[[标准甲]]:7")
    assert (rec["pdf_page"], rec["heading"]) == (2, "使用 C#")


@pytest.mark.parametrize(
    ("pages", "body", "expected"),
    [
        ("[5, 6]", "## 附录\n甲\n<!-- page 6 -->\n乙\n", [5, 5, 6, 6]),  # 页中间切开：第 5 页的锚点在上一卷
        ("[5, 5]", "## 附录\n甲\n", [5, 5]),
        ("[1, 1]", "封面前\n<!-- page 1 -->\n甲\n", [None, 1, 1]),  # 整本首个锚点之前：不属于任何页
        ("bad", "甲\n", [None]),
    ],
)
def test_split_part_opening_lines_use_its_first_page(kb, pages, body, expected):
    head = f"---\ntitle: 甲\nsplit:\n  pages: {pages}\n---\n"
    _source(kb, digest=f"{RAW_REL}@sha256:{_raw(kb, head + body)}")
    n = head.count("\n")
    assert [_ref(kb, f"[[标准甲]]:{n + i}")["pdf_page"] for i in range(1, len(expected) + 1)] == expected
    assert _ref(kb, "[[标准甲]]:2")["pdf_page"] is None  # frontmatter 不在任何页


def test_without_digest_only_a_single_declaration_counts(kb):
    _raw(kb)
    _source(kb, "唯一", f"> 原始资料：`{RAW_REL}`")
    rec = _ref(kb, f"[[唯一]]:{LINE}")
    assert (rec["raw"], rec["version_status"]) == (RAW_REL, "unknown")
    assert rec["raw_sha256"] is rec["source_sha256"] is rec["line"] is None
    _source(kb, "两篇", f"> 原始资料：`{RAW_REL}`\n\n> 原始资料：`raw/b.md`")
    assert _ref(kb, "[[两篇]]")["raw"] is None


@pytest.mark.parametrize("bad", ["raw/../../secret.md", "/etc/passwd", "wiki/index.md"])
def test_unsafe_digest_path_is_not_exposed(kb, bad):
    _source(kb, digest=f"{bad}@sha256:{'0' * 64}")
    rec = _ref(kb, "[[标准甲]]")
    assert rec["raw"] is None and rec["raw_sha256"] is None and rec["version_status"] == "unknown"


# ───────────────────────── 页面解析 ─────────────────────────


def test_same_stem_line_ref_means_the_source_page(std):
    """同名概念页在：不带行号的按普通链接解析，带行号或写明 sources/ 的指 source 页。"""
    write_page(std, "wiki/concepts/标准甲.md", type="concept")
    assert _ref(std, "[[标准甲]]")["page"] == "wiki/concepts/标准甲.md"
    assert _ref(std, "[[标准甲]]")["raw"] is None  # 概念页不猜来源
    assert _ref(std, f"[[标准甲]]:{LINE}")["page"] == "wiki/sources/标准甲.md"
    assert _ref(std, "[[sources/标准甲]]")["page"] == "wiki/sources/标准甲.md"


def test_page_uses_the_name_on_disk(kb):
    """文件系统不分大小写时也给磁盘上的真名，同一页不因大小写列两次。"""
    _source(kb, "DeFi", digest=f"{RAW_REL}@sha256:{_raw(kb)}")
    assert _ref(kb, f"[[defi]]:{LINE}")["page"] == "wiki/sources/DeFi.md"
    out = CitationResolver(kb, "库").page("wiki/entities/x.md", {"sources": ["DeFi", "defi"]}, "")
    assert [c["page"] for c in out] == ["wiki/sources/DeFi.md"]


def test_declared_source_name_is_not_parsed_as_a_link(kb):
    """`sources:` 写的是页名：`C#入门` 不能按锚点切开、落到 `C`。"""
    _source(kb, "C")
    _source(kb, "C#入门")
    out = CitationResolver(kb, "库").page("wiki/entities/x.md", {"sources": ["C#入门"]}, "")
    assert [c["page"] for c in out] == ["wiki/sources/C#入门.md"]


def test_unresolved_ref_is_kept_without_page(std):
    rec = _ref(std, "[[没有这页]]")
    assert rec["ref"] == "[[没有这页]]" and rec["page"] is None


def test_one_bad_ref_does_not_break_others(std, monkeypatch):
    real = cit.load_page
    write_page(std, "wiki/entities/坏.md")

    def load(path):
        if path.stem == "坏":
            raise OSError("读不了")
        return real(path)

    monkeypatch.setattr(cit, "load_page", load)
    resolver = CitationResolver(std, "库")
    bad, good = (resolver.ref(r) for r in parse_refs("[[坏]] [[标准甲]]"))
    assert bad["page"] is None and good["raw"] == RAW_REL


def test_page_citations(std):
    """本页来源（没有自引用也给）、`sources:`、带行号的引用、本页 raw 路径；裸行号与别篇 raw 路径不解析。"""
    sha = _raw(std, "第一行\n第二行\n", "raw/乙.md")
    _source(std, "乙", digest=f"raw/乙.md@sha256:{sha}")
    body = (
        f"甲（[[乙]]:2）、[[乙]]、`{RAW_REL}:{LINE}-{LINE + 1}`、`{RAW_REL}`:{LINE}、{RAW_REL}:{LINE + 2}。"
        f"裸行号（:7）、`raw/乙.md:1`。`{RAW_REL}`：3 个原因。"
    )
    page = _source(std, body=body, digest=f"{RAW_REL}@sha256:{_raw(std)}", sources="乙, 没有")
    meta, text = cit.load_page(std / page)
    out = CitationResolver(std, "库").page(page, meta, text)
    assert [(c["ref"], c["page"], c["line"], c["line_end"]) for c in out] == [
        (None, page, None, None),
        (None, "wiki/sources/乙.md", None, None),
        ("[[乙]]:2", "wiki/sources/乙.md", 2, None),
        (f"`{RAW_REL}:{LINE}-{LINE + 1}`", page, LINE, LINE + 1),
        (f"`{RAW_REL}`:{LINE}", page, LINE, None),
        (f"{RAW_REL}:{LINE + 2}", page, LINE + 2, None),
    ]


# ───────────────────────── MCP 工具 ─────────────────────────

pytest.importorskip("mcp.server.mcpserver")

from mcp import Client  # noqa: E402

from guanlan.mcp.server import build_mcp  # noqa: E402


def _call(mcp, tool, args):
    async def main():
        async with Client(mcp, mode="legacy") as c:
            return (await c.call_tool(tool, args)).structured_content

    return asyncio.run(main())


def test_external_app_follows_citation_to_pdf_page(std):
    """#298 的核心用法：在答案里找到引用原文 → 换成链接 → 用原件指纹认出自己手里的 PDF → 打开那一页。"""
    answer = f"应每年检修（[[标准甲|该标准]]:{LINE}），见 [[标准甲]]。"
    mcp = build_mcp({"标准": std}, runner=lambda *_a, **_k: AgentRunResult(ok=True, final_text=answer))
    out = _call(mcp, "ask", {"question": "多久检修"})
    my_files = {hashlib.sha256(ORIGINAL).hexdigest(): "https://app.example/doc/42.pdf"}
    html = out["answer"]
    for c in sorted(out["citations"], key=lambda c: -len(c["ref"])):
        url = my_files[c["source_sha256"]] + (f"#page={c['pdf_page']}" if c["pdf_page"] else "")
        html = html.replace(c["ref"], f"<{url}>")
    assert html == (
        "应每年检修（<https://app.example/doc/42.pdf#page=4>），见 <https://app.example/doc/42.pdf>。"
    )


def test_search_and_read_page_carry_citations(std):
    write_page(std, "wiki/concepts/检修.md", type="concept", sources='["标准甲"]', body="标准甲 检修")
    mcp = build_mcp({"标准": std})
    hits = {h["page"]: h["citation"] for h in _call(mcp, "search", {"query": "标准甲"})["results"]}
    assert hits["wiki/concepts/检修.md"] is None
    assert hits["wiki/sources/标准甲.md"]["raw"] == RAW_REL and hits["wiki/sources/标准甲.md"]["ref"] is None
    args = {"path": "wiki/concepts/检修.md"}
    assert _call(mcp, "read_page", args)["citations"] == []  # 默认不带
    (rec,) = _call(mcp, "read_page", {**args, "with_citations": True})["citations"]
    assert (rec["kb_id"], rec["raw"]) == ("标准", RAW_REL)


def test_cross_kb_line_changed_by_merge_is_dropped(std, tmp_path_factory):
    """汇总模型改了行号（:LINE → :1）：只给到页（仍是 source 页），不给错位置；没改的照常定位。"""
    write_page(std, "wiki/concepts/标准甲.md", type="concept")  # 同名概念页不能抢走降级后的引用
    other = tmp_path_factory.mktemp("other")
    _source(other, "乙", digest=f"raw/乙.md@sha256:{_raw(other, RAW, 'raw/乙.md')}")

    def runner(prompt, **kw):
        if kw["skills"] == ():
            return AgentRunResult(ok=True, final_text=f"甲 [[一:标准甲]]:1，乙 [[二:乙]]:{LINE}。")
        name = "标准甲" if kw["working_directory"] == std.resolve() else "乙"
        return AgentRunResult(ok=True, final_text=f"见 [[{name}]]:{LINE}。")

    out = _call(build_mcp({"一": std, "二": other}, runner=runner), "ask", {"question": "q", "kb_ids": ["一", "二"]})
    assert [(c["ref"], c["kb_id"], c["page"], c["line"], c["pdf_page"]) for c in out["citations"]] == [
        ("[[一:标准甲]]:1", "一", "wiki/sources/标准甲.md", None, None),
        (f"[[二:乙]]:{LINE}", "二", "wiki/sources/乙.md", LINE, 4),
    ]


def test_cross_kb_fallback_unclosed_fence_keeps_other_kbs_refs(std, tmp_path_factory):
    """按库分列时，前一库没闭合的围栏不能吞掉后一库的引用。"""
    other = tmp_path_factory.mktemp("other")
    _source(other, "乙")

    def runner(prompt, **kw):
        if kw["skills"] == ():
            return AgentRunResult(ok=False, final_text="汇总失败")
        if kw["working_directory"] == std.resolve():
            return AgentRunResult(ok=True, final_text="见 [[标准甲]]。\n```\n没闭合")
        return AgentRunResult(ok=True, final_text="见 [[乙]]。\n```json\n{}\n```")

    out = _call(build_mcp({"一": std, "二": other}, runner=runner), "ask", {"question": "q", "kb_ids": ["一", "二"]})
    assert "未能汇总" in out["answer"]
    assert [c["ref"] for c in out["citations"]] == ["[[一:标准甲]]", "[[二:乙]]"]
