"""The self updater: version compare, copying the new files, never touching your data."""
from __future__ import annotations

import pytest

from tgmedia import update as update_mod


def test_parse_version_and_compare():
    assert update_mod.parse_version('__version__ = "3.3.0"') == "3.3.0"
    assert update_mod.parse_version('__version__ = \'1.2.3\'') == "1.2.3"
    assert update_mod.parse_version("nothing here") == ""
    assert update_mod.is_newer("3.3.0", "3.2.3") is True
    assert update_mod.is_newer("3.2.3", "3.2.3") is False
    assert update_mod.is_newer("3.2.9", "3.10.0") is False, "9 < 10, not text order"
    assert update_mod.is_newer("4.0.0", "3.99.99") is True


def _tree(root, version="9.9.9"):
    (root / "tgmedia").mkdir(parents=True, exist_ok=True)
    (root / "tgmedia" / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (root / "tgmedia" / "new_module.py").write_text("x = 1\n")
    (root / "run.py").write_text("print('hi')\n")
    (root / "tgmedia_settings.json").write_text("theirs")
    (root / "tg_session.session").write_text("theirs")
    (root / "tg_media_history.sqlite").write_text("theirs")
    (root / "tgmedia.log").write_text("theirs")
    (root / "__pycache__").mkdir(exist_ok=True)
    (root / "__pycache__" / "junk.pyc").write_bytes(b"x")
    return root


def test_copy_tree_leaves_your_data_alone(tmp_path):
    src = _tree(tmp_path / "new")
    dst = tmp_path / "app"
    dst.mkdir()
    (dst / "tgmedia_settings.json").write_text("mine")
    (dst / "tg_session.session").write_text("mine")
    (dst / "tg_media_history.sqlite").write_text("mine")
    (dst / "tgmedia.log").write_text("mine")
    written = update_mod.copy_tree(src, dst)
    assert (dst / "tgmedia" / "__init__.py").read_text().strip() == '__version__ = "9.9.9"'
    assert "tgmedia/new_module.py" in written
    assert not any("__pycache__" in w for w in written)
    for name in ("tgmedia_settings.json", "tg_session.session", "tg_media_history.sqlite", "tgmedia.log"):
        assert (dst / name).read_text() == "mine", f"{name} must not be overwritten"


def test_update_installs_the_new_version(tmp_path, monkeypatch):
    src = _tree(tmp_path / "new")
    root = tmp_path / "app"
    (root / "tgmedia").mkdir(parents=True)
    monkeypatch.setattr(update_mod, "remote_version", lambda timeout=15: "9.9.9")
    monkeypatch.setattr(update_mod, "download_tarball", lambda dest, timeout=60: dest / "x.tar.gz")
    monkeypatch.setattr(update_mod, "extract", lambda tarball, into: src)
    report = update_mod.update(root)
    assert report["ok"] and report["updated"] and report["to"] == "9.9.9"
    assert "Restart" in report["message"]
    assert (root / "tgmedia" / "__init__.py").exists()


def test_update_says_when_there_is_nothing_new(tmp_path, monkeypatch):
    monkeypatch.setattr(update_mod, "remote_version", lambda timeout=15: update_mod.__version__)
    report = update_mod.update(tmp_path)
    assert report["ok"] and report["updated"] is False and "up to date" in report["message"]


def test_update_check_only(tmp_path, monkeypatch):
    monkeypatch.setattr(update_mod, "remote_version", lambda timeout=15: "99.0.0")
    report = update_mod.update(tmp_path, check_only=True)
    assert report["ok"] and report["behind"] and "99.0.0" in report["message"]
    assert not (tmp_path / "tgmedia").exists(), "check only must not write anything"


def test_update_reports_a_network_problem(tmp_path, monkeypatch):
    def boom(timeout=15):
        raise OSError("no network")

    monkeypatch.setattr(update_mod, "remote_version", boom)
    report = update_mod.update(tmp_path)
    assert report["ok"] is False and "Could not reach GitHub" in report["error"]


def test_update_is_a_cli_command():
    from tgmedia import cli

    assert "update" in cli.LOCAL_COMMANDS
    assert "update" in cli.build_parser()._subparsers._group_actions[0].choices
