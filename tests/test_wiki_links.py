"""`wiki/` 里的符号链接不当页面：各读入口都读不到链接指向的内容，`check` 报出来。"""

from __future__ import annotations

from pathlib import Path

import pytest

from guanlan.catalog import build_catalog, overview_outline
from guanlan.check import run_check, source_resolves
from guanlan.citations import CitationResolver, parse_refs
from guanlan.cli import main
from guanlan.conflicts import scan
from guanlan.deadsrc import plan_dead_sources, prunable
from guanlan.errors import EXIT_OK, EXIT_USAGE
from guanlan.flash import run_flash_ingest
from guanlan.graph import build_graph
from guanlan.health import run_health
from guanlan.im.pageview import open_page
from guanlan.pages import index_sync_state, is_wiki_file, iter_pages, link_resolution_index, resolve_owner
from guanlan.quotes import source_owner_of
from guanlan.rawio import find_source_page
from guanlan.search import CorpusCache, search_pages, search_result_dict
from guanlan.sourcepage import locate_source_page

SECRET = "机密口令"
PAGE = "---\ntitle: {t}\ntype: {k}\ntags: []\nsources: []\nlast_updated: 2026-12-28\n---\n\n# {t}\n\n{b}\n"


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    assert main(["init", str(root)]) == EXIT_OK
    for d in ("entities", "sources", "concepts"):
        (root / "wiki" / d).mkdir(exist_ok=True)
    (root / "wiki/entities/甲.md").write_text(PAGE.format(t="甲", k="entity", b="普通正文"), encoding="utf-8")
    return root


def _outside(kb: Path, title: str = "漏") -> Path:
    f = kb.parent / "out" / "x.md"
    f.parent.mkdir(exist_ok=True)
    body = f"{SECRET}\n\n## ⚠️ 资料冲突与待核\n\n- 写错的条目 {SECRET}\n\n原始资料：`raw/报告.md`"
    f.write_text(PAGE.format(t=title, k="entity", b=body), encoding="utf-8")
    return f


def _hits(result) -> list[str]:
    return [r["page"] for r in search_result_dict(result)["results"]]


@pytest.mark.parametrize("rel", ["wiki/entities/漏.md", "wiki/sources/漏.md", "wiki/漏.md"])
@pytest.mark.parametrize("where", ["outside", "inside"])
def test_linked_page_is_not_a_page(kb: Path, rel: str, where: str):
    """指向库外、库内的链接都不认：检索、IM、图谱、名录、冲突清单读不到，也不能按名解析。"""
    target = _outside(kb) if where == "outside" else kb / "wiki/entities/甲.md"
    (kb / rel).symlink_to(target)
    wiki = kb / "wiki"
    assert [p.name for p in iter_pages(wiki)] == ["甲.md"]
    query = SECRET if where == "outside" else "普通正文"
    expect = [] if where == "outside" else ["wiki/entities/甲.md"]
    assert _hits(search_pages(wiki, query)) == expect
    assert _hits(CorpusCache().search(wiki, query, limit=9)) == expect
    assert open_page(kb, "漏") is None
    assert resolve_owner("漏", link_resolution_index(wiki)) is None
    assert [n.path for n in build_graph(wiki).nodes] == ["wiki/entities/甲.md"]
    assert "漏" not in build_catalog(wiki).text
    assert not scan(kb).unrecognized
    assert [(v.page, v.kind) for v in run_check(wiki).violations] == [(rel, "page.symlink")]


def test_direct_source_lookups_ignore_links(kb: Path):
    """不经公共遍历、按文件名直取 source 页的几处同样不认。"""
    wiki = kb / "wiki"
    (kb / "raw/报告.md").write_text("# 报告\n", encoding="utf-8")
    (wiki / "sources/报告.md").symlink_to(_outside(kb, "报告"))
    assert not source_resolves(wiki, "报告")
    assert source_owner_of(wiki, {}, "sources/报告") is None
    assert find_source_page(wiki / "sources", "报告", "raw/报告.md") is None
    assert locate_source_page(kb, "报告.md").page is None
    [ref] = parse_refs("见 [[报告]]:1。")
    record = CitationResolver(kb, "k").ref(ref)
    assert record["page"] is None and record["title"] is None
    assert main(["-C", str(kb), "quotes", "--page", "sources/报告"]) != EXIT_OK


def test_linked_directory_is_reported_and_not_read(kb: Path):
    """`wiki/` 下一整个目录是链接：按文件名直取也不能借它读到库外。"""
    wiki = kb / "wiki"
    (wiki / "sources").rmdir()
    out = _outside(kb).parent
    (wiki / "sources").symlink_to(out, target_is_directory=True)
    assert not is_wiki_file(wiki, wiki / "sources/x.md")
    assert not source_resolves(wiki, "x")
    assert locate_source_page(kb, "x.md").page is None
    assert _hits(search_pages(wiki, SECRET)) == []
    [v] = run_check(wiki).violations
    assert (v.page, v.kind) == ("wiki/sources", "page.symlink")
    assert str(out) not in v.detail  # 说明里不带服务器路径


def test_linked_overview_is_not_read(kb: Path):
    overview = kb / "wiki/overview.md"
    overview.unlink()
    overview.symlink_to(_outside(kb))
    assert open_page(kb, "overview") is None
    assert overview_outline(overview) is None
    assert not scan(kb).unrecognized
    result = run_check(kb / "wiki")
    assert [(v.page, v.kind) for v in result.violations] == [("wiki/overview.md", "page.symlink")]
    assert not result.warnings


def test_index_entry_of_linked_page_is_dangling(kb: Path):
    (kb / "wiki/entities/漏.md").symlink_to(_outside(kb))
    index = kb / "wiki/index.md"
    index.write_text(index.read_text(encoding="utf-8") + "\n- [漏](entities/漏.md)\n", encoding="utf-8")
    assert "entities/漏.md" in index_sync_state(kb / "wiki")[1]


def test_dangling_link_reported_but_editor_lock_ignored(kb: Path):
    (kb / "wiki/entities/断.md").symlink_to(kb / "没有.md")
    (kb / "wiki/entities/.#甲.md").symlink_to("user@host.123")  # Emacs 锁文件
    assert [v.page for v in run_check(kb / "wiki").violations] == ["wiki/entities/断.md"]


def test_mcp_tools_do_not_expose_linked_page(kb: Path):
    tools = pytest.importorskip("guanlan.mcp.tools")
    (kb / "wiki/entities/漏.md").symlink_to(_outside(kb))
    assert [p["path"] for p in tools.tool_list_pages(root=kb)["pages"]] == ["wiki/entities/甲.md"]
    for args in ({"name": "漏"}, {"path": "wiki/entities/漏.md"}):
        with pytest.raises(tools.ToolError) as err:
            tools.tool_read_page(**args, root=kb, kb_id="k")
        assert SECRET not in str(err.value)


@pytest.mark.parametrize("what", ["page", "dir", "index", "log"])
def test_flash_refuses_linked_targets(kb: Path, what: str):
    """落点是链接：不运行 Agent、不写库外文件，也不把库外内容抄进库。"""
    wiki = kb / "wiki"
    (kb / "raw/x.md").write_text("# x\n", encoding="utf-8")
    out = _outside(kb)
    before = out.read_bytes()
    link = {"page": "sources/x.md", "dir": "sources", "index": "index.md", "log": "log.md"}[what]
    if what == "dir":
        (wiki / link).rmdir()
    else:
        (wiki / link).unlink(missing_ok=True)
    (wiki / link).symlink_to(out.parent if what == "dir" else out)

    def runner(*_a, **_k):
        raise AssertionError("不该运行 Agent")

    assert run_flash_ingest("raw/x.md", root=kb, runner=runner) == EXIT_USAGE
    assert (wiki / link).is_symlink() and out.read_bytes() == before


def test_linked_index_is_not_read_or_rewritten(kb: Path):
    out = _outside(kb)
    out.write_text(f"- [a](entities/{SECRET}.md)\n- [b](sources/x.md)\n", encoding="utf-8")
    index = kb / "wiki/index.md"
    index.unlink()
    index.symlink_to(out)
    assert all(SECRET not in f.detail for f in run_health(kb / "wiki").findings)
    assert main(["-C", str(kb), "reindex"]) != EXIT_OK
    (kb / "raw/x.md").write_text("# x\n", encoding="utf-8")
    assert main(["-C", str(kb), "remove", "x", "--yes"]) == EXIT_OK
    assert index.is_symlink()


def test_web_reindex_preview_reports_linked_index(kb: Path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from guanlan.web.app import create_app

    index = kb / "wiki/index.md"
    index.unlink()
    index.symlink_to(_outside(kb))
    with TestClient(create_app(kb), base_url="http://127.0.0.1") as client:
        resp = client.get("/api/reindex/preview")
    assert resp.status_code == 409 and SECRET not in resp.text


def test_graph_cache_sees_link_replaced_by_its_target(kb: Path):
    """按提示把链接换成原文件（mtime / size 不变），图谱缓存也要更新。"""
    from guanlan.web.graphview import GraphViewCache

    out, page = _outside(kb), kb / "wiki/entities/漏.md"
    page.symlink_to(out)
    cache = GraphViewCache()
    assert "漏" not in cache.snapshot(kb / "wiki").nodes
    page.unlink()
    out.rename(page)
    assert "漏" in cache.snapshot(kb / "wiki").nodes


@pytest.mark.parametrize("what", ["page", "dir", "dangling_dir"])
def test_linked_source_is_not_offered_for_removal(kb: Path, what: str):
    """摘要页是链接时来源没有失效：照报，但不提示摘除，也不列为可删页。"""
    wiki = kb / "wiki"
    out = _outside(kb)
    if what == "page":
        (wiki / "sources/x.md").symlink_to(out)
    else:
        (wiki / "sources").rmdir()
        (wiki / "sources").symlink_to(out.parent if what == "dir" else kb.parent / "没挂上")
    page = PAGE.format(t="乙", k="entity", b="正文").replace("sources: []", "sources: [x]")
    (wiki / "entities/乙.md").write_text(page, encoding="utf-8")
    [v] = [v for v in run_check(wiki).violations if v.kind == "sources.unresolved"]
    assert "是链接" in v.detail and "摘除" not in v.detail
    assert plan_dead_sources(kb) == [] and prunable(kb) == []


def test_hidden_linked_directory_is_not_reported(kb: Path):
    """多个库共用的 `.obsidian` 之类不放页面：跳过即可，不让 check 失败。"""
    (kb / "wiki/.obsidian").symlink_to(_outside(kb).parent, target_is_directory=True)
    assert [p.name for p in iter_pages(kb / "wiki")] == ["甲.md"]
    assert run_check(kb / "wiki").ok


def test_remove_refuses_linked_page_named_after_raw_file(kb: Path):
    """摘要页按原文件名逐字命名（不是 slug 形）时同样认得出是链接。"""
    raw = kb / "raw/报告（2024）.md"
    raw.write_text("# x\n", encoding="utf-8")
    (kb / "wiki/sources/报告（2024）.md").symlink_to(_outside(kb))
    assert main(["-C", str(kb), "remove", "报告（2024）", "--yes"]) == EXIT_USAGE
    assert raw.is_file()


@pytest.mark.parametrize("what", ["page", "dir"])
def test_batch_remove_refuses_linked_source(kb: Path, what: str):
    """按原件撤回全部分卷：任一卷的摘要页是链接就整批拒绝，同单篇撤回。"""
    from guanlan.remove_batch import BatchError, GroupKey, build_batch_plan

    (kb / "raw/book").mkdir()
    for i in (1, 2):
        text = f"---\ntitle: b\nsplit: {{parent: book, index: {i}, total: 2}}\n---\n\n正文\n"
        (kb / f"raw/book/b-{i}.md").write_text(text, encoding="utf-8")
    sources, out = kb / "wiki/sources", _outside(kb)
    if what == "page":
        (sources / "b-1.md").symlink_to(out)
    else:
        sources.rmdir()
        sources.symlink_to(out.parent, target_is_directory=True)
    with pytest.raises(BatchError, match="是链接"):
        build_batch_plan(kb, GroupKey(raw_dir="raw/book", parent="book"))


@pytest.mark.parametrize("what", ["page", "dir"])
def test_remove_refuses_linked_source(kb: Path, what: str, capsys):
    """摘要页经链接指到库外：撤回报错，原文、链接、库外文件都不动。"""
    wiki, out = kb / "wiki", _outside(kb)
    raw = kb / "raw/x.md"
    raw.write_text("# x\n", encoding="utf-8")
    if what == "page":
        (wiki / "sources/x.md").symlink_to(out)
    else:
        (wiki / "sources").rmdir()
        (wiki / "sources").symlink_to(out.parent, target_is_directory=True)
    assert main(["-C", str(kb), "remove", "x", "--yes"]) == EXIT_USAGE
    assert "是链接" in capsys.readouterr().err
    assert raw.is_file() and out.is_file() and not (kb / ".trash").exists()


@pytest.mark.parametrize("what", ["page", "dir"])
def test_ingest_refuses_linked_source(kb: Path, what: str, capsys):
    """完整 ingest 同 flash：不运行 Agent，否则它按「尚无 source 页」新建，会经链接盖掉别的页。"""
    from guanlan.ingest import run_ingest

    wiki = kb / "wiki"
    (kb / "raw/x.md").write_text("# x\n", encoding="utf-8")
    if what == "page":
        (wiki / "sources/x.md").symlink_to(wiki / "entities/甲.md")
    else:
        (wiki / "sources").rmdir()
        (wiki / "sources").symlink_to(wiki / "entities", target_is_directory=True)

    def runner(*_a, **_k):
        raise AssertionError("不该运行 Agent")

    assert run_ingest("raw/x.md", root=kb, runner=runner) == EXIT_USAGE
    assert "是链接" in capsys.readouterr().err


@pytest.mark.parametrize("what", ["page", "dir"])
def test_heal_does_not_create_page_over_link(kb: Path, what: str):
    """`[[漏]]` 断链是因为页是链接，不是缺页：heal 不建页；真正缺的照旧列出。"""
    from guanlan.heal import compute_worklist

    wiki = kb / "wiki"
    for name in ("乙", "丁"):
        text = PAGE.format(t=name, k="entity", b="见 [[x]] 与 [[真缺]]")
        (wiki / f"entities/{name}.md").write_text(text, encoding="utf-8")
    out = _outside(kb)
    if what == "page":
        (wiki / "concepts/x.md").symlink_to(out)
    else:
        (wiki / "concepts").rmdir()
        (wiki / "concepts").symlink_to(out.parent, target_is_directory=True)
    assert [w.target for w in compute_worklist(wiki)] == ["真缺"]


def test_flash_refuses_linked_page_named_after_raw_file(kb: Path):
    """摘要页按原文件名逐字命名且是链接：flash 不另建一张 slug 形的重复页。"""
    (kb / "raw/报告（2024）.md").write_text("# x\n", encoding="utf-8")
    (kb / "wiki/sources/报告（2024）.md").symlink_to(_outside(kb))

    def runner(*_a, **_k):
        raise AssertionError("不该运行 Agent")

    assert run_flash_ingest("raw/报告（2024）.md", root=kb, runner=runner) == EXIT_USAGE
