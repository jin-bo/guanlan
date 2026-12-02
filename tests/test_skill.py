"""P2 skill 可发现性测试：bundled 解析、按需装入全局、显式 install-skill（不打真实 LLM）。"""

from pathlib import Path

import pytest

from guanlan import skill


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """把 ~/.agentao 重定向到 tmp（user_root() 经 Path.home 惰性解析，故 patch home 即可）。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def test_bundled_skill_dir_resolves():
    src = skill.bundled_skill_dir()
    assert src.is_dir()
    assert (src / "SKILL.md").is_file()


@pytest.mark.parametrize("workflow", ["heal", "audit"])
def test_low_frequency_workflow_reference_is_bundled_and_pointed_to(workflow):
    """heal/audit 正文在 `references/<wf>.md`：随包存在，且 SKILL.md 与该工作流的 prompt 都点名它。

    agentao 激活 skill 后每次请求都重发 SKILL.md 全文，低频工作流因此移出；
    改名或漏装都会让 Agent 读不到步骤，而门禁看不出来，故钉住这三处。
    """
    from guanlan import audit, heal

    src = skill.bundled_skill_dir()
    ref = f"references/{workflow}.md"
    assert (src / ref).is_file()
    assert f"]({ref})" in (src / "SKILL.md").read_text(encoding="utf-8")
    prompt = {"heal": heal.HEAL_PROMPT, "audit": audit.AUDIT_PROMPT}[workflow]
    assert f"`{ref}`" in prompt


def test_install_skill_copies_to_global(fake_home):
    dest = skill.install_skill()
    assert dest == fake_home / ".agentao" / "skills" / "guanlan-wiki"
    assert (dest / "SKILL.md").is_file()


def test_install_skill_idempotent_preserves_user_edits(fake_home):
    dest = skill.install_skill()
    (dest / "SKILL.md").write_text("USER EDIT", encoding="utf-8")
    again = skill.install_skill()  # 非 force：保留
    assert again == dest
    assert (dest / "SKILL.md").read_text(encoding="utf-8") == "USER EDIT"


def test_install_skill_force_reinstalls(fake_home):
    dest = skill.install_skill()
    (dest / "SKILL.md").write_text("USER EDIT", encoding="utf-8")
    skill.install_skill(force=True)  # 覆盖
    assert (dest / "SKILL.md").read_text(encoding="utf-8") != "USER EDIT"


def test_force_backs_up_user_edits_outside_skills_dir(fake_home):
    """--force 覆盖前把手改过的旧版整目录移到库外备份，Agentao 扫不到它。"""
    dest = skill.install_skill()
    (dest / "SKILL.md").write_text("USER EDIT", encoding="utf-8")
    (dest / "references" / "mine.md").write_text("MY NOTES", encoding="utf-8")

    again, backups = skill.install_skills(force=True)

    assert again == dest
    assert (dest / "SKILL.md").read_text(encoding="utf-8") != "USER EDIT"
    assert not (dest / "references" / "mine.md").exists()
    assert len(backups) == 1
    b = backups[0]
    assert b.parent == fake_home / ".guanlan" / "skill-backups" / skill.SKILL_NAME
    assert (b / "SKILL.md").read_text(encoding="utf-8") == "USER EDIT"
    assert (b / "references" / "mine.md").read_text(encoding="utf-8") == "MY NOTES"
    skills_root = fake_home / ".agentao" / "skills"
    assert sorted(p.name for p in skills_root.iterdir()) == sorted(skill.BUNDLED_SKILL_NAMES)


def test_force_without_changes_leaves_no_backup(fake_home):
    """与随包一致（含运行副产物 __pycache__）时不留备份，免得每次 --force 都堆一份。"""
    dest = skill.install_skill()
    cache = dest / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"\0")

    _, backups = skill.install_skills(force=True)

    assert backups == []
    assert not (fake_home / ".guanlan" / "skill-backups").exists()


def test_force_backup_names_do_not_collide(fake_home, monkeypatch):
    """同一秒内连续两次 --force，两份备份都在。"""
    monkeypatch.setattr(skill.time, "strftime", lambda fmt: "20261201-120000")
    dest = skill.install_skill()
    (dest / "SKILL.md").write_text("EDIT 1", encoding="utf-8")
    _, first = skill.install_skills(force=True)
    (dest / "SKILL.md").write_text("EDIT 2", encoding="utf-8")
    _, second = skill.install_skills(force=True)

    assert first[0] != second[0]
    assert (first[0] / "SKILL.md").read_text(encoding="utf-8") == "EDIT 1"
    assert (second[0] / "SKILL.md").read_text(encoding="utf-8") == "EDIT 2"


def test_ensure_skips_when_repo_skill_present(fake_home, tmp_path):
    """working_directory 下已有完整 skills/guanlan-wiki（开发期）→ 不写全局。"""
    wd = tmp_path / "wd"
    repo_skill = wd / "skills" / "guanlan-wiki"
    repo_skill.mkdir(parents=True)
    (repo_skill / "SKILL.md").write_text("---\nname: guanlan-wiki\n---\n", encoding="utf-8")
    assert skill.ensure_skill_available(wd) is None
    assert not skill.global_skill_dir().exists()


def test_ensure_installs_when_not_discoverable(fake_home, tmp_path):
    wd = tmp_path / "extkb"
    wd.mkdir()
    dest = skill.ensure_skill_available(wd)
    assert dest == skill.global_skill_dir()
    assert (dest / "SKILL.md").is_file()
    # 再调一次：已可发现 → no-op。
    assert skill.ensure_skill_available(wd) is None


def test_ensure_skips_when_global_present(fake_home, tmp_path):
    skill.install_skill()  # 先装全局
    wd = tmp_path / "extkb2"
    wd.mkdir()
    assert skill.ensure_skill_available(wd) is None


def test_bundled_aux_skill_dir_resolves():
    """辅助 skill pdf-to-markdown（P4.6）随包携带、可定位且含 SKILL.md。"""
    src = skill.bundled_skill_dir("pdf-to-markdown")
    assert src.is_dir()
    assert (src / "SKILL.md").is_file()


def test_install_skill_also_installs_aux(fake_home):
    """install-skill 一并把辅助 skill 铺到全局，供可写会话 Agent 发现。"""
    skill.install_skill()
    for name in skill.BUNDLED_SKILL_NAMES:
        assert (skill.global_skill_dir(name) / "SKILL.md").is_file()


def test_ensure_installs_aux_even_when_engine_already_global(fake_home, tmp_path):
    """引擎已全局可发现、但辅助 skill 缺失时，ensure 仍补齐辅助 skill（best-effort）。"""
    skill._install_one(skill.SKILL_NAME)  # 只装引擎，不装辅助
    assert not skill.global_skill_dir("pdf-to-markdown").exists()
    wd = tmp_path / "extkb_aux"
    wd.mkdir()
    assert skill.ensure_skill_available(wd) is None  # 引擎已可发现 → 不动引擎
    assert (skill.global_skill_dir("pdf-to-markdown") / "SKILL.md").is_file()  # 辅助被补齐


def test_ensure_skips_aux_when_repo_skills_present(fake_home, tmp_path):
    """开发期：wd/skills 下两 skill 齐全 → 既不装引擎也不装辅助到全局。"""
    wd = tmp_path / "wd"
    for name in skill.BUNDLED_SKILL_NAMES:
        d = wd / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
    assert skill.ensure_skill_available(wd) is None
    for name in skill.BUNDLED_SKILL_NAMES:
        assert not skill.global_skill_dir(name).exists()


def test_partial_stub_not_discoverable_and_gets_repaired(fake_home, tmp_path):
    """缺 SKILL.md 的半成品目录不算已装；ensure/install 应修复它。"""
    wd = tmp_path / "extkb3"
    stub = wd / "skills" / "guanlan-wiki"
    stub.mkdir(parents=True)  # 空桩，无 SKILL.md
    assert skill.is_discoverable(wd) is False

    # 全局也建个半成品桩，install 非 force 也应修复（而非原样返回）。
    gstub = skill.global_skill_dir()
    gstub.mkdir(parents=True)
    dest = skill.install_skill()
    assert (dest / "SKILL.md").is_file()


def test_empty_stub_is_repaired_without_backup(fake_home):
    """自动补装遇到空桩目录：直接装，不往 skill-backups 里堆空目录。"""
    stub = fake_home / ".agentao" / "skills" / skill.SKILL_NAME
    stub.mkdir(parents=True)

    dest, backup = skill._install_one(skill.SKILL_NAME)

    assert (dest / "SKILL.md").is_file()
    assert backup is None
    assert not (fake_home / ".guanlan" / "skill-backups").exists()


def test_force_replaces_symlinked_install(fake_home, tmp_path):
    """已装的是指向目录的符号链接（内容与随包一致 / 断链）：--force 换成实拷贝，不崩。"""
    skills_root = fake_home / ".agentao" / "skills"
    skills_root.mkdir(parents=True)
    dest = skills_root / skill.SKILL_NAME
    dest.symlink_to(skill.bundled_skill_dir(), target_is_directory=True)

    _, backups = skill.install_skills(force=True)
    assert not dest.is_symlink() and (dest / "SKILL.md").is_file()
    assert backups == []
    assert (skill.bundled_skill_dir() / "SKILL.md").is_file()  # 链接目标没被删

    import shutil
    shutil.rmtree(dest)
    dest.symlink_to(tmp_path / "gone", target_is_directory=True)  # 断链
    skill.install_skills(force=True)
    assert not dest.is_symlink() and (dest / "SKILL.md").is_file()


def test_reinstall_failure_names_the_backup(fake_home, monkeypatch):
    """备份已挪走、重装却失败：报错里给出备份位置，用户找得回手改内容。"""
    dest = skill.install_skill()
    (dest / "SKILL.md").write_text("USER EDIT", encoding="utf-8")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(skill.shutil, "copytree", boom)
    with pytest.raises(RuntimeError) as ei:
        skill.install_skills(force=True)

    root = fake_home / ".guanlan" / "skill-backups" / skill.SKILL_NAME
    (backup,) = list(root.iterdir())
    assert str(backup) in str(ei.value)
    assert (backup / "SKILL.md").read_text(encoding="utf-8") == "USER EDIT"
