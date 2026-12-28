"""P4.30.3 二期 B：raw 重整后的引文行号改写 `guanlan repair raw`（零 LLM，见 docs/P4.30.3-标准库维护.md §2）。"""

import json
from pathlib import Path

import pytest

import guanlan.rawfix as rawfix
from guanlan.cli import build_parser
from guanlan.errors import EXIT_CHECK_FAILED, EXIT_OK, EXIT_USAGE
from guanlan.kblock import needs_kb_lock
from guanlan.provenance import compute_raw_digest, format_digest_value, parse_digest_value
from guanlan.rawfix import build_line_map, plan_rawfix, rawfix_entrypoint

OLD_A = "\n".join(
    [
        "---",
        "title: GA/T 1—2020 甲规范",
        "---",
        "GA/T 1—2020",  # 4：封面标准号行，新版移进 frontmatter
        "第一段正文。",  # 5
        "",  # 6
        "页眉噪声",  # 7：新版删掉
        "第二段正文，讲甲乙丙丁戊己。",  # 8
        "第三段正文。",  # 9
        "",
    ]
)
NEW_A = "\n".join(
    [
        "---",
        "title: GA/T 1—2020 甲规范",
        "standard:",
        "  code: GA/T 1—2020",  # 4
        "---",
        "第一段正文。",  # 6
        "",  # 7
        "第二段正文，讲甲乙丙丁戊己庚。",  # 8：改了一个字
        "第三段正文。",  # 9
        "",
    ]
)
OLD_B = "b1\nb2\nb3\nb4\n"
NEW_B = "b0\nb1\nb2\nb3\nb4\n"


def _kb(tmp: Path) -> Path:
    tmp.mkdir(parents=True)
    (tmp / "AGENTAO.md").write_text("# A\n", encoding="utf-8")
    (tmp / "SCHEMA.md").write_text("# S\n", encoding="utf-8")
    wiki = tmp / "wiki"
    for d in ("sources", "concepts"):
        (wiki / d).mkdir(parents=True)
    for name in ("index.md", "log.md", "overview.md"):
        (wiki / name).write_text("# x\n", encoding="utf-8")
    (tmp / "raw").mkdir()
    return tmp


def _raw(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _source(root: Path, slug: str, raw_rel: str, body: str = "正文。", digest: bool = True) -> Path:
    d = format_digest_value(raw_rel, compute_raw_digest(root / raw_rel)) if digest else None
    fm = f"---\ntitle: '{slug}'\ntype: source\ntags: []\nsources: ['{slug}']\nlast_updated: '2026-12-04'\n"
    if d:
        fm += f"raw_digest: '{d}'\n"
    p = root / "wiki" / "sources" / f"{slug}.md"
    p.write_text(fm + f"---\n\n# {slug}\n\n> 原始资料：`{raw_rel}`\n\n{body}\n", encoding="utf-8")
    return p


def _concept(root: Path, name: str, body: str, sources: str = "[]") -> Path:
    p = root / "wiki" / "concepts" / f"{name}.md"
    fm = f"---\ntitle: '{name}'\ntype: concept\ntags: []\nsources: {sources}\nlast_updated: '2026-12-04'\n---\n\n"
    p.write_text(fm + body + "\n", encoding="utf-8")
    return p


def _from(tmp: Path, files: dict[str, str]) -> Path:
    src = tmp.parent / (tmp.name + "-from")
    for rel, text in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return src


@pytest.fixture
def kb(tmp_path):
    root = _kb(tmp_path / "kb")
    _raw(root, "raw/std/a.md", OLD_A)
    _raw(root, "raw/b.md", OLD_B)
    _source(root, "a", "raw/std/a.md", body="封面（:4）；正文（:5、:8–9）。")
    _source(root, "b", "raw/b.md")
    src = _from(tmp_path / "kb", {"std/a.md": NEW_A, "b.md": NEW_B})
    return root, src


# ── 行对照 ───────────────────────────────────────────────────────────


def test_build_line_map():
    m = build_line_map(OLD_A, NEW_A)
    assert m[1] == (1, "ok") and m[2] == (2, "ok")
    assert m[4] == (4, "frontmatter")  # 封面行 → standard.code 所在行
    assert m[5] == (6, "ok") and m[6] == (7, "ok")
    assert m[7] == (None, "gone")
    assert m[8] == (8, "moved")  # 改了一个字，相似度够
    assert m[9] == (9, "ok")


# ── 计划 ─────────────────────────────────────────────────────────────


def _cites(plan):
    return [(c.page.rsplit("/", 1)[-1], c.old, c.new, c.status) for c in plan.cites]


def test_plan_source_page_bare_and_range(kb):
    root, src = kb
    plan = plan_rawfix(root, src)
    assert sorted(plan.raws) == ["raw/b.md", "raw/std/a.md"]
    assert _cites(plan) == [
        ("a.md", 4, 4, "frontmatter"),
        ("a.md", 5, 6, "ok"),
        ("a.md", 8, 8, "moved"),
        ("a.md", 9, 9, "ok"),  # 区间后半一起核
    ]
    assert "封面（:4）；正文（:6、:8–9）。" in plan.page_texts["wiki/sources/a.md"]


def test_plan_citation_forms(kb):
    root, src = kb
    body = "\n".join(
        [
            "带名 [[b]]:2，同上 :3。",
            "反引号 `raw/b.md`:1；纯路径 raw/b.md:4。",
            "省略写法 `raw/…:1` 与 `…:2`。",
            "**章条**：3 不是行号。",
            "```",
            "[[b]]:2",
            "```",
        ]
    )
    _concept(root, "甲", body, sources="['b']")
    plan = plan_rawfix(root, src)
    text = plan.page_texts["wiki/concepts/甲.md"]
    assert "带名 [[b]]:3，同上 :4。" in text
    assert "反引号 `raw/b.md`:2；纯路径 raw/b.md:5。" in text
    assert "省略写法 `raw/…:2` 与 `…:3`。" in text
    assert "**章条**：3 不是行号。" in text
    assert "```\n[[b]]:2\n```" in text


# 40 行正文，新版在最前面插 3 行、删掉第 20 行：旧 n → n+3（n<20）、n+2（n>20）
LONG_OLD = "\n".join(f"第{i}段的正文内容" if i != 30 else "" for i in range(1, 41)) + "\n"
LONG_NEW = "新增甲\n新增乙\n新增丙\n" + "".join(s + "\n" for i, s in enumerate(LONG_OLD.split("\n")[:-1], 1) if i != 20)


@pytest.fixture
def longkb(tmp_path):
    root = _kb(tmp_path / "kb")
    _raw(root, "raw/c.md", LONG_OLD)
    _raw(root, "raw/b.md", OLD_B)
    _source(root, "b", "raw/b.md")
    return root, _from(tmp_path / "kb", {"c.md": LONG_NEW})


def _body_after(root, src, body):
    p = _source(root, "c", "raw/c.md", body=body)
    plan = plan_rawfix(root, src)
    text = plan.page_texts.get("wiki/sources/c.md", p.read_text(encoding="utf-8"))
    return text.rstrip("\n").rsplit("\n", 1)[-1], [(c.old, c.new, c.status) for c in plan.cites]


@pytest.mark.parametrize(
    "old, new",
    [
        ("见 L12。", "见 L15。"),
        ("（raw L12–L14、L25）", "（raw L15–L17、L27）"),
        ("（L12-14）", "（L15-17）"),
        ("（raw 第 12 行）", "（raw 第 15 行）"),
        ("（第 11–13、25 行）", "（第 14–16、27 行）"),
        ("（L28–L30）", "（L30–L31）"),  # 端点 30 是空行：收到 29
        ("（L30）", "（L32）"),  # 没改动段里的空行照样对得上
        ("（L19–L20）", "（L22）"),  # 缩成一行
        ("（:12，L12）", "（:15，L15）"),  # 与带冒号的写法同行
        ("ICS 13.310、A 92（L22）", "ICS 13.310、A 92（L24）"),  # 括号里的是行号
        ("见《分类规范.md》 L22", "见《分类规范.md》 L24"),
    ],
)
def test_line_word_forms_rewritten(longkb, old, new):
    assert _body_after(*longkb, old)[0] == new


@pytest.mark.parametrize(
    "body",
    ["限值 L12=65dB", "ICS 35.030、CCS L12", "| ICS / CCS | 33.040.40 / L12 |", "中国标准分类号 L12", "本页第 12 行",
     "引物 HL12", "第 12 行业", "`L12`"],
)
def test_line_word_forms_not_citations(longkb, body):
    assert _body_after(*longkb, body) == (body, [])


@pytest.mark.parametrize(
    "body, statuses",
    [
        ("引物 L2", ["unsure"]),
        ("表 2 第 12 行", ["unsure"]),
        ("第 12 行第 16 列", ["unsure"]),
        ("（第 12、20 行）", ["gone", "gone"]),  # 一个对不上，整处不改
        ("（L20）", ["gone"]),
        ("（L35–L99）", ["out_of_range", "out_of_range"]),
        ("[[b]] 说法不同（L12）", ["ambiguous"]),
    ],
)
def test_line_word_forms_listed_only(longkb, body, statuses):
    text, cites = _body_after(*longkb, body)
    assert text == body
    assert [c[2] for c in cites] == statuses and all(c[1] is None for c in cites)


def test_line_word_forms_on_concept_page(longkb):
    root, src = longkb
    _source(root, "c", "raw/c.md")
    _concept(root, "概念", "甲（[[c]] L12）；乙（[[b]] 第 12 行）；丙（`raw/c.md` 第 13 行）")
    text = plan_rawfix(root, src).page_texts["wiki/concepts/概念.md"]
    assert "甲（[[c]] L15）；乙（[[b]] 第 12 行）；丙（`raw/c.md` 第 16 行）" in text


def test_plan_multi_raw_ambiguous_and_disambiguated(kb):
    root, src = kb
    # 一张 source 页声明两份 raw：行号对两份都改了且结果不同 → 歧义；引语能在其中一份旧行里找到 → 认那份
    p = root / "wiki" / "sources" / "ab.md"
    p.write_text(
        "---\ntitle: ab\ntype: source\ntags: []\nsources: [ab]\nlast_updated: '2026-12-04'\n---\n\n"
        "> 原始资料：`raw/std/a.md`\n> 原始资料：`raw/b.md`\n\n正文。\n",
        encoding="utf-8",
    )
    _concept(root, "乙", "说 [[ab]]:2；又说「第二段正文，讲甲」[[ab]]:8。")
    plan = plan_rawfix(root, src)
    got = [(c.old, c.new, c.status) for c in plan.cites if c.page.endswith("乙.md")]
    assert got == [(2, None, "ambiguous"), (8, 8, "moved")]


def test_disambiguation_reaches_unchanged_raw(kb, tmp_path):
    """多份 raw 时引语出自**没改的**那份：跳过，不报歧义、不错改。"""
    root, src = kb
    _raw(root, "raw/c.md", "c1\n第二段正文，讲甲乙丙丁戊己。\n")
    p = root / "wiki" / "sources" / "ac.md"
    p.write_text(
        "---\ntitle: ac\ntype: source\ntags: []\nsources: [ac]\nlast_updated: '2026-12-04'\n---\n\n"
        "> 原始资料：`raw/std/a.md`\n> 原始资料：`raw/c.md`\n\n正文。\n",
        encoding="utf-8",
    )
    _concept(root, "丙", "说「第二段正文，讲甲」[[ac]]:2。")
    plan = plan_rawfix(root, src)
    assert [c for c in plan.cites if c.page.endswith("丙.md")] == []


def test_bare_cr_page_line_numbers(kb):
    """裸 CR 断行的页：frontmatter 行数与正文切行同一口径。"""
    root, src = kb
    p = root / "wiki" / "concepts" / "丁.md"
    p.write_bytes("---\rtitle: 丁\rtype: concept\rsources: [b]\r---\r\r见 [[b]]:2。\r".encode())
    plan = plan_rawfix(root, src)
    assert [(c.line, c.old, c.new) for c in plan.cites if c.page.endswith("丁.md")] == [(7, 2, 3)]
    assert plan.page_texts["wiki/concepts/丁.md"].endswith("见 [[b]]:3。\r")


def test_symlinked_raw_refused(kb, tmp_path, capsys):
    root, src = kb
    outside = tmp_path / "outside.md"
    outside.write_text(OLD_B, encoding="utf-8")
    (root / "raw" / "b.md").unlink()
    (root / "raw" / "b.md").symlink_to(outside)
    assert rawfix_entrypoint(root, src=str(src), yes=False, json_output=False) == EXIT_USAGE
    assert "符号链接" in capsys.readouterr().err


def test_unreadable_source_page_skipped(kb):
    root, src = kb
    (root / "wiki" / "sources" / "bad.md").write_bytes(b"---\nraw_digest: x\n---\n\xff\xfe")
    plan = plan_rawfix(root, src)  # 不抛
    assert {d.page.rsplit("/", 1)[-1] for d in plan.digests} == {"a.md", "b.md"}


def test_plan_digest_only_for_undrifted(kb):
    root, src = kb
    page = root / "wiki" / "sources" / "b.md"
    text = page.read_text(encoding="utf-8")
    real = compute_raw_digest(root / "raw/b.md")
    page.write_text(text.replace(real, "0" * len(real)), encoding="utf-8")  # 改前就已漂移
    plan = plan_rawfix(root, src)
    assert {(d.page.rsplit("/", 1)[-1], d.action) for d in plan.digests} == {
        ("a.md", "restamp"),
        ("b.md", "drifted_before"),
    }


def test_plan_ignores_identical_and_lists_missing(kb):
    root, src = kb
    (src / "b.md").write_text(OLD_B, encoding="utf-8")  # 与 raw 相同
    (src / "new.md").write_text("x\n", encoding="utf-8")  # raw/ 里没有
    plan = plan_rawfix(root, src)
    assert plan.raws == ["raw/std/a.md"] and plan.not_in_raw == ["raw/new.md"]


# ── 写入与核对 ───────────────────────────────────────────────────────


def test_preview_writes_nothing(kb, capsys):
    root, src = kb
    before = {p: p.read_bytes() for p in root.rglob("*.md")}
    assert rawfix_entrypoint(root, src=str(src), yes=False, json_output=False) == EXIT_OK
    assert {p: p.read_bytes() for p in root.rglob("*.md")} == before
    out = capsys.readouterr().out
    assert "预览" in out and "需人工看" not in out


def test_apply(kb, tmp_path, monkeypatch, capsys):
    root, src = kb
    monkeypatch.setenv("GUANLAN_JOBS_HOME", str(tmp_path / "jobs"))
    old_page = (root / "wiki/sources/a.md").read_bytes()
    assert rawfix_entrypoint(root, src=str(src), yes=True, json_output=True) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert (root / "raw/std/a.md").read_text(encoding="utf-8") == NEW_A
    page = (root / "wiki/sources/a.md").read_text(encoding="utf-8")
    assert "（:6、:8–9）" in page
    d = parse_digest_value(page.split("raw_digest: ", 1)[1].split("\n", 1)[0].strip("'"))
    assert d == ("raw/std/a.md", compute_raw_digest(root / "raw/std/a.md"))
    backup = Path(data["backup"])
    assert (backup / "files/wiki/sources/a.md").read_bytes() == old_page
    assert (backup / "files/raw/std/a.md").read_text(encoding="utf-8") == OLD_A
    assert (backup / "plan.tsv").read_text(encoding="utf-8").startswith("page\tline\traw")
    assert data["metrics"]["after"]["drifted"] == []


def _fake_metrics(seq):
    it = iter(seq)

    def f(_root):
        return next(it)

    return f


BASE = {"check": 1, "health": 0, "quotes_passed": 10, "quotes_strict": 0, "quotes_bad": [], "drifted": []}


def test_rollback_on_structural_regression(kb, tmp_path, monkeypatch, capsys):
    root, src = kb
    monkeypatch.setenv("GUANLAN_JOBS_HOME", str(tmp_path / "jobs"))
    snap = {p: p.read_bytes() for p in root.rglob("*.md")}
    monkeypatch.setattr(rawfix, "_metrics", _fake_metrics([BASE, {**BASE, "check": 2}]))
    assert rawfix_entrypoint(root, src=str(src), yes=True, json_output=False, accept_quotes=True) == EXIT_CHECK_FAILED
    assert {p: p.read_bytes() for p in root.rglob("*.md")} == snap
    assert "check 违规 1 → 2" in capsys.readouterr().err


def test_quotes_regression_needs_accept(kb, tmp_path, monkeypatch, capsys):
    root, src = kb
    monkeypatch.setenv("GUANLAN_JOBS_HOME", str(tmp_path / "jobs"))
    snap = {p: p.read_bytes() for p in root.rglob("*.md")}
    worse = {**BASE, "quotes_passed": 9, "quotes_bad": [("wiki/x.md", 3, "某句引语")]}
    monkeypatch.setattr(rawfix, "_metrics", _fake_metrics([BASE, worse]))
    assert rawfix_entrypoint(root, src=str(src), yes=True, json_output=False) == EXIT_CHECK_FAILED
    assert {p: p.read_bytes() for p in root.rglob("*.md")} == snap
    err = capsys.readouterr().err
    assert "新增不符引语 1 条" in err and "wiki/x.md:3" in err and "--accept-quotes" in err
    monkeypatch.setattr(rawfix, "_metrics", _fake_metrics([BASE, worse]))
    assert rawfix_entrypoint(root, src=str(src), yes=True, json_output=False, accept_quotes=True) == EXIT_OK
    assert (root / "raw/std/a.md").read_text(encoding="utf-8") == NEW_A
    assert "按 --accept-quotes 保留写入" in capsys.readouterr().out


def test_from_must_be_outside_raw(kb, capsys):
    root, _src = kb
    assert rawfix_entrypoint(root, src=str(root / "raw" / "std"), yes=False, json_output=False) == EXIT_USAGE
    assert "--from 不能是" in capsys.readouterr().err


def test_cli_wiring():
    args = build_parser().parse_args(["repair", "raw", "--from", "x"])
    assert args.command == "repair" and args.repair_action == "raw" and args.src == "x" and not needs_kb_lock(args)
    assert needs_kb_lock(build_parser().parse_args(["repair", "raw", "--from", "x", "--yes"]))
