"""只读会话的读取范围：真 Agentao 工具 + 真会话，离线（不发模型请求）。"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from guanlan.init import run_init  # noqa: E402
from guanlan.search import CorpusCache  # noqa: E402

MARK = "口令甲乙丙"
DENIED = "只读会话只能读取"


@pytest.fixture
def kb(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "kb"
    run_init(root)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LLM_PROVIDER", "OPENAI")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setattr("guanlan.web.chat.ensure_skill_available", lambda _kb: None)
    outside = tmp_path / "outside"
    outside.mkdir()
    files = [
        outside / "o.md",
        root / "wiki/entities/甲.md",
        root / "raw/源.md",
        root / ".env.bak",
        root / "agentao.log",
        root / "workspace/parsed/p.md",
        root / ".agentao/tool-outputs/别的会话.txt",
        root / "skills/别的技能/SKILL.md",
        root / "skills/guanlan-wiki/references/conventions.md",
        root / "skills/flint-chart-author/references/flint-spec.md",
    ]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"{MARK}\n", encoding="utf-8")
    return root


@pytest.fixture
def make_conv(kb: Path):
    from guanlan.web.conversation import Conversation

    made = []

    def make(cid: str = "c", root: Path = kb, **kw):
        conv = Conversation(cid, root, None, persist=False, search_cache=CorpusCache(), **kw)
        made.append(conv)
        return conv

    yield make
    for c in made:
        c.close()


def _run(conv, tool: str, **args) -> str:
    return conv.agent.tools.get(tool).execute(**args)


READABLE = [
    "wiki/entities/甲.md",
    "raw/源.md",
    "skills/guanlan-wiki/references/conventions.md",
    "skills/flint-chart-author/references/flint-spec.md",
]
BLOCKED = [
    "../outside/o.md",
    "wiki/../../outside/o.md",
    "~/outside/o.md",
    ".env.bak",
    "agentao.log",
    "workspace/parsed/p.md",
    ".agentao/tool-outputs/别的会话.txt",
    "skills/别的技能/SKILL.md",
]


def test_read_file_scope(kb: Path, make_conv) -> None:
    conv = make_conv()
    for rel in READABLE:
        assert MARK in _run(conv, "read_file", file_path=rel), rel
        assert MARK in _run(conv, "read_file", file_path=str(kb / rel)), rel
    for name in ("AGENTAO.md", "SCHEMA.md"):
        assert "Showing lines" in _run(conv, "read_file", file_path=name)
    for rel in [*BLOCKED, str(kb.parent / "outside/o.md")]:
        out = _run(conv, "read_file", file_path=rel)
        assert MARK not in out and DENIED in out, rel
    # 范围外的文件存在与否，回答相同
    missing = _run(conv, "read_file", file_path=str(kb.parent / "outside/没有.md"))
    assert missing == _run(conv, "read_file", file_path=str(kb.parent / "outside/o.md"))


def test_search_glob_list_scope(kb: Path, make_conv) -> None:
    """搜索、枚举与读文件同一范围；不带目录时照常可用，只是结果里没有范围外的。"""
    conv = make_conv()
    out = _run(conv, "search_file_content", pattern="口令甲", file_pattern="**/*")
    assert "甲.md" in out and "源.md" in out
    for hidden in ("agentao.log", ".env.bak", "p.md", "别的会话", "别的技能"):
        assert hidden not in out, hidden
    outside = str(kb.parent / "outside")
    for directory in (outside, "../outside", "~/outside", "workspace", ".agentao"):
        assert MARK not in _run(conv, "search_file_content", pattern="口令甲", directory=directory)
        assert "Found" not in _run(conv, "glob", pattern="**/*", directory=directory)
        assert DENIED in _run(conv, "list_directory", directory_path=directory)
    assert MARK not in _run(conv, "search_file_content", pattern="口令甲", directory="wiki", file_pattern="../../outside/*")
    assert "o.md" not in _run(conv, "glob", pattern="../outside/*")
    listing = _run(conv, "list_directory")
    assert "wiki/" in listing and "raw/" in listing and "AGENTAO.md" in listing
    assert ".env" not in listing and "agentao.log" not in listing and "workspace" not in listing
    recursive = _run(conv, "list_directory", recursive=True)
    assert "甲.md" in recursive and "o.md" not in recursive and "p.md" not in recursive


def test_links_are_judged_by_real_location(kb: Path, make_conv) -> None:
    outside = kb.parent / "outside"
    (kb / "wiki/漏.md").symlink_to(outside / "o.md")
    (kb / "wiki/漏目录").symlink_to(outside, target_is_directory=True)
    (kb / "SCHEMA.md").unlink()
    (kb / "SCHEMA.md").symlink_to(outside / "o.md")
    conv = make_conv()
    for rel in ("wiki/漏.md", "wiki/漏目录/o.md", "SCHEMA.md"):
        assert MARK not in _run(conv, "read_file", file_path=rel), rel
    assert MARK not in _run(conv, "search_file_content", pattern="口令甲", directory="wiki/漏目录")
    assert "漏" not in _run(conv, "search_file_content", pattern="口令甲", directory="wiki")


def test_config_linked_to_directory_opens_nothing(kb: Path, make_conv) -> None:
    (kb / "SCHEMA.md").unlink()
    (kb / "SCHEMA.md").symlink_to(kb.parent / "outside", target_is_directory=True)
    conv = make_conv()
    for rel in ("SCHEMA.md/o.md", str(kb.parent / "outside/o.md")):
        assert MARK not in _run(conv, "read_file", file_path=rel), rel


def test_link_loop_does_not_break_search(kb: Path, make_conv) -> None:
    (kb / "环").symlink_to("环")
    (kb / "wiki/环").symlink_to("环")
    conv = make_conv()
    assert "甲.md" in _run(conv, "search_file_content", pattern="口令甲")
    assert "甲.md" in _run(conv, "glob", pattern="**/*.md")
    assert "wiki/" in _run(conv, "list_directory")


def test_raw_store_mounted_after_session_start(kb: Path, make_conv) -> None:
    """会话建立时 `raw/` 指向的盘还没挂上，挂上后照常可读。"""
    store = kb.parent / "store"
    (kb / "raw").rename(kb.parent / "unmounted")
    (kb / "raw").symlink_to(store, target_is_directory=True)
    conv = make_conv()
    (kb.parent / "unmounted").rename(store)
    assert MARK in _run(conv, "read_file", file_path="raw/源.md")


def test_external_raw_and_linked_skill_stay_readable(kb: Path, make_conv) -> None:
    """`raw/` 自身链接到库外存储、技能目录链接到开发目录，都是支持的布局。"""
    store = kb.parent / "store"
    store.mkdir()
    (kb / "raw").rename(store / "raw")
    (kb / "raw").symlink_to(store / "raw", target_is_directory=True)
    (store / "旁边.md").write_text(MARK, encoding="utf-8")
    dev = kb.parent / "dev-skill"
    (kb / "skills/guanlan-wiki").rename(dev)
    (kb / "skills/guanlan-wiki").symlink_to(dev, target_is_directory=True)
    conv = make_conv()
    assert MARK in _run(conv, "read_file", file_path="raw/源.md")
    assert "源.md" in _run(conv, "search_file_content", pattern="口令甲", directory="raw")
    assert MARK in _run(conv, "read_file", file_path="skills/guanlan-wiki/references/conventions.md")
    assert MARK not in _run(conv, "read_file", file_path=str(store / "旁边.md"))


def test_kb_entered_through_link(kb: Path, make_conv) -> None:
    alias = kb.parent / "alias"
    alias.symlink_to(kb, target_is_directory=True)
    conv = make_conv(root=alias)
    assert MARK in _run(conv, "read_file", file_path="wiki/entities/甲.md")
    assert MARK not in _run(conv, "read_file", file_path="agentao.log")


def test_scope_follows_mode_switch(kb: Path, make_conv) -> None:
    """可写会话读取不受限（现状）；切回只读立即收紧，切换失败时停在较严的一边。"""
    conv = make_conv(mode="workspace-write")
    assert MARK in _run(conv, "read_file", file_path="workspace/parsed/p.md")
    conv.set_mode("read-only")
    assert MARK not in _run(conv, "read_file", file_path="workspace/parsed/p.md")
    conv.set_mode("workspace-write")
    assert MARK in _run(conv, "read_file", file_path="workspace/parsed/p.md")
    conv.set_mode("read-only")

    def boom(_mode):
        raise RuntimeError("切换失败")

    conv.agent.set_permission_mode = boom
    with pytest.raises(RuntimeError):
        conv.set_mode("workspace-write")
    assert MARK not in _run(conv, "read_file", file_path="workspace/parsed/p.md")


def test_sessions_do_not_share_scope(kb: Path, make_conv) -> None:
    """一个会话切成可写，不放宽另一个只读会话；IM 用的参数同样受限。"""
    reader = make_conv("a")
    im = make_conv("b", confirm_ui=False, mcp_registry=None)
    writer = make_conv("c", mode="workspace-write")
    target = ".agentao/tool-outputs/别的会话.txt"
    assert MARK in _run(writer, "read_file", file_path=target)
    for conv in (reader, im):
        assert MARK not in _run(conv, "read_file", file_path=target)


def test_uploads_readable_only_in_local_web(kb: Path) -> None:
    """对话附件存在 `workspace/uploads/`：本地单用户 Web 的只读会话可读，`--reader` 与 IM（默认值）不可。"""
    from guanlan.web.app import create_app
    from guanlan.web.conversation_store import ConversationStore

    uploads = kb / "workspace/uploads"
    uploads.mkdir(parents=True)
    (uploads / "附件.md").write_text(MARK, encoding="utf-8")
    (uploads / "漏.md").symlink_to(kb.parent / "outside/o.md")
    stores = {
        "local": create_app(kb, session_persist=False).state.conversations,
        "reader": create_app(kb, reader=True).state.conversations,
        "im": ConversationStore(kb, None, persist=False, confirm_ui=False),
    }
    for name, store in stores.items():
        conv = store.create()
        try:
            assert conv.mode == "read-only"
            got = _run(conv, "read_file", file_path="workspace/uploads/附件.md")
            assert (MARK in got) is (name == "local"), name
            for rel in ("workspace/uploads/漏.md", "workspace/parsed/p.md"):
                assert MARK not in _run(conv, "read_file", file_path=rel), (name, rel)
        finally:
            conv.close()


def test_links_inside_raw_are_not_followed(kb: Path, make_conv) -> None:
    (kb / "raw/ext").symlink_to(kb.parent / "outside", target_is_directory=True)
    assert MARK not in _run(make_conv(), "read_file", file_path="raw/ext/o.md")
