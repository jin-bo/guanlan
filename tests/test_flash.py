"""快速收录（flash ingest）原型：fake runner 下的写集约束、提交校验、index/log 登记与加深。"""

from pathlib import Path

from conftest import make_runner, write_page

from guanlan import catalog as catalog_mod
from guanlan import flash as flash_mod
from guanlan.errors import EXIT_CHECK_FAILED, EXIT_OK, EXIT_RAW_MUTATED, EXIT_USAGE
from guanlan.flash import SUMMARY_KEY, run_flash_ingest
from guanlan.ingest import run_ingest
from guanlan.pages import load_page
from guanlan.provenance import FLASH_KEY, RAW_DIGEST_KEY

BODY = "本篇讲述[[示例概念]]在二〇二四年的进展，给出三条关键结论与限定条件。" * 3


def _put_raw(kb: Path, name: str = "doc.md") -> str:
    (kb / "raw" / name).write_text("# 标题\n\n原始资料正文\n", encoding="utf-8")
    return f"raw/{name}"


def _candidate(slug="doc", *, type_="source", sources=None, body=BODY, summary="一句话摘要"):
    srcs = sources if sources is not None else [slug]
    return (
        "---\n"
        "title: '示例资料'\n"
        f"type: {type_}\n"
        "tags: []\n"
        f"sources: {srcs!r}\n"
        "last_updated: 2026-11-23\n"
        f"{SUMMARY_KEY}: '{summary}'\n"
        "---\n\n"
        f"# 示例资料\n\n{body}\n"
    )


def _write_candidate(text: str):
    def action(root: Path) -> None:
        p = root / "workspace" / "flash" / "doc.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    return action


def test_flash_commits_source_page_index_and_log(kb):
    runner = make_runner(_write_candidate(_candidate()))
    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=runner)
    assert rc == EXIT_OK
    page = kb / "wiki" / "sources" / "doc.md"
    meta, body = load_page(page)
    assert meta[FLASH_KEY] == "flash"
    assert meta[RAW_DIGEST_KEY].startswith("raw/doc.md")
    assert SUMMARY_KEY not in meta  # 候选专用键不落盘
    assert "[[示例概念]]" in body
    index = (kb / "wiki" / "index.md").read_text(encoding="utf-8")
    assert "- [示例资料](sources/doc.md) — 一句话摘要" in index
    assert "## Sources" in index
    log = (kb / "wiki" / "log.md").read_text(encoding="utf-8")
    assert log.endswith("ingest | 示例资料（快速收录）\n")
    assert "\n\n## [" not in log  # 不插空行，与既有条目连排
    assert not (kb / "workspace" / "flash" / "doc.md").exists()
    prompt = runner.calls[0]["prompt"]
    assert "workspace/flash/doc.md" in prompt and "〈资料结构〉" in prompt


def test_flash_restores_stray_wiki_writes(kb):
    def action(root: Path) -> None:
        _write_candidate(_candidate())(root)
        write_page(root, "wiki/concepts/示例概念.md", sources='["doc"]')
        (root / "wiki" / "index.md").write_text("被改了\n", encoding="utf-8")

    before_index = (kb / "wiki" / "index.md").read_bytes()
    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=make_runner(action))
    assert rc == EXIT_CHECK_FAILED
    assert not (kb / "wiki" / "concepts" / "示例概念.md").exists()
    assert (kb / "wiki" / "index.md").read_bytes() == before_index
    assert not (kb / "wiki" / "sources" / "doc.md").exists()


def test_flash_repairs_bad_candidate(kb):
    texts = iter([_candidate(type_="concept"), _candidate()])

    def action(root: Path) -> None:
        _write_candidate(next(texts))(root)

    runner = make_runner(action)
    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=runner)
    assert rc == EXIT_OK
    assert len(runner.calls) == 2
    assert "type 须为 'source'" in runner.calls[1]["prompt"]


def test_flash_repairs_gate_violation_and_rolls_back_page(kb):
    """候选自身合法但过不了门禁（来源名不存在）→ 正式页回滚、问题回喂；修不好则什么都不留。"""
    runner = make_runner(_write_candidate(_candidate(sources=["doc", "不存在的来源"])))
    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=runner)
    assert rc == EXIT_CHECK_FAILED
    assert len(runner.calls) == 3  # 首轮 + 两轮自愈
    assert "sources.unresolved" in runner.calls[1]["prompt"]
    assert not (kb / "wiki" / "sources" / "doc.md").exists()
    assert "doc.md" not in (kb / "wiki" / "index.md").read_text(encoding="utf-8")


def test_flash_missing_candidate_fails_cleanly(kb):
    runner = make_runner(None)
    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=runner)
    assert rc == EXIT_CHECK_FAILED
    assert "不存在" in runner.calls[1]["prompt"]
    assert not (kb / "wiki" / "sources").exists() or not any((kb / "wiki" / "sources").iterdir())


def test_flash_skips_existing_full_page(kb):
    write_page(kb, "wiki/sources/doc.md", type="source", sources='["doc"]', body="已整合的正文")
    runner = make_runner(None)
    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=runner)
    assert rc == EXIT_OK
    assert runner.calls == []
    assert "已整合的正文" in (kb / "wiki" / "sources" / "doc.md").read_text(encoding="utf-8")


def test_reflash_keeps_sources_and_does_not_duplicate_index_or_log(kb):
    target = _put_raw(kb)
    write_page(kb, "wiki/sources/other.md", type="source", sources='["other"]')
    assert run_flash_ingest(target, root=kb, runner=make_runner(_write_candidate(_candidate()))) == EXIT_OK
    page = kb / "wiki" / "sources" / "doc.md"
    text = page.read_text(encoding="utf-8").replace("- doc", "- doc\n- other", 1)
    page.write_text(text, encoding="utf-8")
    assert run_flash_ingest(target, root=kb, runner=make_runner(_write_candidate(_candidate()))) == EXIT_OK
    meta, _ = load_page(page)
    assert meta["sources"] == ["other", "doc"] or set(meta["sources"]) == {"doc", "other"}
    index = (kb / "wiki" / "index.md").read_text(encoding="utf-8")
    assert index.count("sources/doc.md") == 1
    log = (kb / "wiki" / "log.md").read_text(encoding="utf-8")
    assert log.count("（快速收录）") == 1


def test_flash_raw_mutation_fails(kb):
    def action(root: Path) -> None:
        _write_candidate(_candidate())(root)
        (root / "raw" / "doc.md").write_text("改了\n", encoding="utf-8")

    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=make_runner(action))
    assert rc == EXIT_RAW_MUTATED
    assert not (kb / "wiki" / "sources" / "doc.md").exists()


def test_flash_refuses_ambiguous_candidates(kb):
    write_page(
        kb, "wiki/sources/别名页.md", type="source", sources='["别名页"]',
        body="正文提到 `raw/doc.md` 但不是声明行",
    )
    runner = make_runner(None)
    rc = run_flash_ingest(_put_raw(kb), root=kb, runner=runner)
    assert rc == EXIT_USAGE
    assert runner.calls == []


def test_full_ingest_deepens_flash_page(kb):
    target = _put_raw(kb)
    assert run_flash_ingest(target, root=kb, runner=make_runner(_write_candidate(_candidate()))) == EXIT_OK
    page = kb / "wiki" / "sources" / "doc.md"

    def deepen(root: Path) -> None:
        write_page(root, "wiki/concepts/示例概念.md", sources='["doc"]')

    runner = make_runner(deepen)
    assert run_ingest(target, root=kb, runner=runner) == EXIT_OK
    assert "快速收录" in runner.calls[0]["prompt"]
    meta, _ = load_page(page)
    assert FLASH_KEY not in meta
    assert meta[RAW_DIGEST_KEY].startswith("raw/doc.md")


def test_health_lists_flash_pending_without_failing(kb):
    import json

    from guanlan.health import format_report, run_health

    assert run_flash_ingest(_put_raw(kb), root=kb, runner=make_runner(_write_candidate(_candidate()))) == EXIT_OK
    report = run_health(kb / "wiki")
    assert report.flash_pending == ["wiki/sources/doc.md"]
    assert all(f.page != "wiki/sources/doc.md" for f in report.findings)  # 状态不是问题
    assert "待加深：1 篇" in format_report(report, json_output=False)
    assert json.loads(format_report(report, json_output=True))["flash_pending"] == ["wiki/sources/doc.md"]


def test_health_json_unchanged_without_flash_pages(kb):
    import json

    from guanlan.health import format_report, run_health

    data = json.loads(format_report(run_health(kb / "wiki"), json_output=True))
    assert "flash_pending" not in data


def test_flash_interrupt_restores_wiki_and_drops_candidate(kb):
    """Agent 运行中被打断（Ctrl-C / 取消）也要还原越界写、删候选，再把中断原样上抛。"""
    import pytest

    def action(root: Path) -> None:
        _write_candidate(_candidate())(root)
        write_page(root, "wiki/concepts/越界.md", sources='["doc"]')
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_flash_ingest(_put_raw(kb), root=kb, runner=make_runner(action))
    assert not (kb / "wiki" / "concepts" / "越界.md").exists()
    assert not (kb / "wiki" / "sources" / "doc.md").exists()
    assert not (kb / "workspace" / "flash" / "doc.md").exists()


def test_flash_summary_brackets_neutralized_in_index(kb):
    """模型写的摘要里的 `[x](y)` 不能被 index 解析成多一条登记。"""
    runner = make_runner(_write_candidate(_candidate(summary="见[原文](raw/doc.md)")))
    assert run_flash_ingest(_put_raw(kb), root=kb, runner=runner) == EXIT_OK
    index = (kb / "wiki" / "index.md").read_text(encoding="utf-8")
    assert "— 见［原文］(raw/doc.md)" in index
    assert "[原文](raw/doc.md)" not in index


# ---------------------------------------------------------------- 名录超预算：附名录命中候选


def _concept(kb: Path, stem: str, aliases: str = "[]") -> None:
    p = kb / "wiki" / "concepts" / f"{stem}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\ntitle: '{stem}'\ntype: concept\ntags: []\nsources: []\naliases: {aliases}\n"
        "last_updated: 2026-12-02\n---\n\n正文\n",
        encoding="utf-8",
    )


def _prompt(kb: Path, raw_text: str) -> str:
    (kb / "raw" / "doc.md").write_text(raw_text, encoding="utf-8")
    return flash_mod.build_flash_prompt(kb, "doc.md", "doc", "workspace/flash/doc.md", "2026-12-02")


def test_flash_prompt_over_budget_attaches_literal_hits(kb, monkeypatch, capsys):
    _concept(kb, "内标法", "['内标']")
    _concept(kb, "无关概念")
    monkeypatch.setattr(flash_mod, "FLASH_CATALOG_BUDGET_CHARS", 0)
    prompt = _prompt(kb, "# 方法\n\n采用内标法，内标另配。\n")
    assert flash_mod._LINK_WITH_HITS in prompt
    assert flash_mod._LINK_WITHOUT_CATALOG not in prompt
    assert "〈页面名录〉" not in prompt
    block = prompt[prompt.index("〈名录命中候选〉共") :]
    assert block.endswith("〈名录命中候选完〉")
    assert '["内标法","wiki/concepts",[["内标",1],["内标法",1]]]' in block
    assert "无关概念" not in block
    assert "已截断" not in block
    assert "改附名录命中候选 1 页" in capsys.readouterr().err


def test_flash_prompt_over_budget_zero_hits_keeps_plain_rule(kb, monkeypatch):
    _concept(kb, "无关概念")
    monkeypatch.setattr(flash_mod, "FLASH_CATALOG_BUDGET_CHARS", 0)
    prompt = _prompt(kb, "# 方法\n\n正文没有任何页名。\n")
    assert flash_mod._LINK_WITHOUT_CATALOG in prompt
    assert "〈名录命中候选〉" not in prompt


def test_flash_prompt_over_budget_truncation_is_stated(kb, monkeypatch):
    _concept(kb, "甲概念")
    _concept(kb, "乙概念")
    monkeypatch.setattr(flash_mod, "FLASH_CATALOG_BUDGET_CHARS", 0)
    monkeypatch.setattr(flash_mod, "literal_hits", lambda wiki, text: catalog_mod.literal_hits(wiki, text, budget=40))
    prompt = _prompt(kb, "甲概念甲概念 乙概念\n")
    assert "已截断：另有 1 页命中，未列出。" in prompt
    assert "〈名录命中候选〉共 2 页" in prompt


def test_flash_prompt_within_budget_unchanged(kb):
    _concept(kb, "内标法", "['内标']")
    prompt = _prompt(kb, "采用内标法。\n")
    assert "〈页面名录〉" in prompt
    assert "〈名录命中候选〉" not in prompt
    assert flash_mod._LINK_WITH_HITS not in prompt


# ── 摘要清洗、标准文件 title 校验、提示词硬约束 ──────────────────────────


def test_flash_summary_strips_wikilinks_before_bracket_neutralizing(kb):
    """摘要里的 `[[目标|显示]]` → 显示、`[[名称]]` → 名称；不能漏成「［［…|…］］」。普通方括号仍中和。"""
    summary = "规定[[GA-T 8001 示例服务总线|示例服务总线]]与[[服务注册#接口]]的接口，见[附录](x)"
    runner = make_runner(_write_candidate(_candidate(summary=summary)))
    assert run_flash_ingest(_put_raw(kb), root=kb, runner=runner) == EXIT_OK
    index = (kb / "wiki" / "index.md").read_text(encoding="utf-8")
    assert "— 规定示例服务总线与服务注册的接口，见［附录］(x)" in index
    assert "［［" not in index


def test_clip_summary_prefers_sentence_end():
    long = "甲" * 120 + "。" + "乙" * 120
    assert flash_mod._clip_summary(long, 200) == "甲" * 120 + "。"
    assert flash_mod._clip_summary("丙" * 300, 200) == "丙" * 199 + "…"  # 句读太靠前 → 硬截
    assert flash_mod._clip_summary("短句。", 200) == "短句。"


def _put_std_raw(kb: Path, code: str = "GA/T 8001—2017") -> str:
    (kb / "raw" / "doc.md").write_text(
        f"---\ntitle: '{code} 示例服务总线'\nstandard:\n  code: '{code}'\n---\n\n# 范围\n\n正文\n",
        encoding="utf-8",
    )
    return "raw/doc.md"


def _std_candidate(title: str) -> str:
    return _candidate().replace("title: '示例资料'", f"title: '{title}'")


def test_flash_std_title_must_start_with_code(kb):
    texts = iter([_std_candidate("示例服务总线技术要求"), _std_candidate("GA/T 8001-2017 示例服务总线技术要求")])
    runner = make_runner(lambda root: _write_candidate(next(texts))(root))
    assert run_flash_ingest(_put_std_raw(kb), root=kb, runner=runner) == EXIT_OK
    assert len(runner.calls) == 2  # 首轮 title 没以标准号开头 → 自愈一轮；短横年号写法也算对
    assert "GA/T 8001—2017" in runner.calls[0]["prompt"] and "须以标准号" in runner.calls[0]["prompt"]
    assert "title 须以本篇标准号「GA/T 8001—2017」开头" in runner.calls[1]["prompt"]


def test_flash_non_std_raw_has_no_title_rule(kb):
    runner = make_runner(_write_candidate(_candidate()))
    assert run_flash_ingest(_put_raw(kb), root=kb, runner=runner) == EXIT_OK
    assert "须以标准号" not in runner.calls[0]["prompt"]


def test_title_std_problem():
    assert flash_mod._title_std_problem("ＧＡ／Ｔ 8001—2017 示例服务总线", "GA/T 8001—2017") is None
    assert flash_mod._title_std_problem("GA-T 8001 示例服务总线", "GA/T 8001—2017") is None
    assert flash_mod._title_std_problem("GA/T 8002—2017 别的", "GA/T 8001—2017")
    assert flash_mod._title_std_problem("示例服务总线 GA/T 8001", "GA/T 8001—2017")
    assert flash_mod._title_std_problem("Q/XX 1-2020 企业标准", "Q/XX 1-2020") is None  # 形状认不出 → 前缀比


def test_flash_prompt_hard_rules(kb):
    _put_raw(kb)
    prompt = flash_mod.build_flash_prompt(kb, "doc.md", "doc", "workspace/flash/doc.md", "2026-12-05")
    assert f"{flash_mod.SUMMARY_PROMPT_CHARS} 字以内" in prompt
    assert "不要重复标题里已有的标准号" in prompt and "推荐性行业标准" in prompt
    assert "不要在正文写成 `[[标签]]`" in prompt
    assert "几个字段拼成的组合或公式都不加引号" in prompt
