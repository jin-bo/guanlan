"""知识库根校验：`wiki/` 不能是链接（#337）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from guanlan.cli import main
from guanlan.errors import EXIT_OK, EXIT_USAGE, GuanlanError
from guanlan.paths import require_kb_root


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    assert main(["init", str(root)]) == EXIT_OK
    return root


def _link(kb: Path, name: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    (kb / name).rename(target)
    (kb / name).symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("writable", [True, False])
@pytest.mark.parametrize("target", ["store/ext", "store/wiki", "kb/data/w"])
def test_linked_wiki_rejected(kb: Path, tmp_path: Path, target: str, writable: bool):
    """目标异名、同名、在库内，读写入口都拒绝；提示里写明链接目标与怎么改。"""
    _link(kb, "wiki", tmp_path / target)
    with pytest.raises(GuanlanError) as err:
        require_kb_root(kb, writable=writable)
    assert err.value.exit_code == EXIT_USAGE
    assert str((tmp_path / target).resolve()) in str(err.value)
    assert "移动整个知识库目录" in str(err.value)


@pytest.mark.parametrize("args", [["check"], ["search", "甲"], ["ingest", "raw/x.md"], ["zip", "--dry-run"]])
def test_commands_refuse_linked_wiki(kb: Path, tmp_path: Path, capsys, args: list[str]):
    _link(kb, "wiki", tmp_path / "ext")
    assert main(["-C", str(kb), *args]) == EXIT_USAGE
    out = capsys.readouterr()
    assert "不支持 wiki/ 单独链接到别处" in out.out + out.err


def test_mcp_refuses_linked_wiki_at_startup(kb: Path, tmp_path: Path):
    server = pytest.importorskip("guanlan.mcp.server")
    _link(kb, "wiki", tmp_path / "ext")
    with pytest.raises(GuanlanError, match="不支持 wiki/"):
        server.parse_kbs([f"a={kb}"])


def test_linked_kb_dir_and_linked_raw_still_work(kb: Path, tmp_path: Path):
    _link(kb, "raw", tmp_path / "raw-store")
    alias = tmp_path / "alias"
    alias.symlink_to(kb, target_is_directory=True)
    assert require_kb_root(alias, writable=True) == kb.resolve()
    assert main(["-C", str(alias), "check"]) == EXIT_OK
