import sys

import pytest

from trackio import cli, mcp_skills


def _run_cli(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["trackio", *args])
    cli.main()


def _tree(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.fixture
def packaged_copy(tmp_path, monkeypatch):
    skill_dir = tmp_path / "package" / "_skill"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_bytes(
        b"---\nname: huggingface-trackio\ndescription: Packaged\n---\r\n"
    )
    (skill_dir / "references" / "extra.md").write_bytes("Café 🤗\n".encode("utf-8"))
    (skill_dir / ".DS_Store").write_bytes(b"\x00")
    commands_dir = tmp_path / "package" / "_commands"
    commands_dir.mkdir()
    (commands_dir / "logbook.md").write_text(
        "---\ndescription: Packaged logbook\n---\n\nRun the logbook.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp_skills, "PACKAGED_SKILL_DIR", skill_dir)
    monkeypatch.setattr(mcp_skills, "PACKAGED_COMMANDS_DIR", commands_dir)
    return skill_dir


def test_skills_add_copies_the_source_checkout_skill(tmp_path, monkeypatch, capsys):
    _run_cli(monkeypatch, "skills", "add", "--dest", str(tmp_path))

    source = mcp_skills.SOURCE_SKILL_DIR
    assert _tree(tmp_path / "trackio") == {
        path.relative_to(source).as_posix(): path.read_bytes()
        for path in mcp_skills.skill_files(source)
    }
    assert "Using local Trackio source" in capsys.readouterr().out


def test_skills_add_copies_the_packaged_skill(
    packaged_copy, tmp_path, monkeypatch, capsys
):
    _run_cli(monkeypatch, "skills", "add", "--dest", str(tmp_path / "skills"))

    assert _tree(tmp_path / "skills" / "trackio") == {
        "SKILL.md": b"---\nname: huggingface-trackio\ndescription: Packaged\n---\r\n",
        "references/extra.md": "Café 🤗\n".encode("utf-8"),
    }
    assert "Using local Trackio source" not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlink privileges")
def test_skills_add_installs_the_packaged_logbook_command(
    packaged_copy, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    _run_cli(monkeypatch, "skills", "add", "--claude", "--no-hook")

    assert (tmp_path / ".claude" / "skills" / "trackio").is_symlink()
    assert (tmp_path / ".claude" / "skills" / "trackio" / "SKILL.md").is_file()
    command = (tmp_path / ".claude" / "commands" / "logbook.md").read_text(
        encoding="utf-8"
    )
    assert "Packaged logbook" in command


def test_skills_add_fails_without_a_bundled_skill(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mcp_skills, "PACKAGED_SKILL_DIR", tmp_path / "missing")
    monkeypatch.setattr(mcp_skills, "SOURCE_SKILL_DIR", tmp_path / "missing")

    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, "skills", "add", "--dest", str(tmp_path / "skills"))

    assert exc.value.code != 0
    assert "doesn't include the Trackio skill" in capsys.readouterr().err
    assert not (tmp_path / "skills" / "trackio").exists()
