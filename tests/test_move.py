import importlib.util
import io
import sqlite3
import tarfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("move", Path(__file__).parent.parent / "deploy" / "move.py")
move = importlib.util.module_from_spec(spec)
spec.loader.exec_module(move)


def test_env_keeps_password_and_only_known_settings():
    a = move.make_env({"CLIPAGENT_KEK": "k", "DATABASE_URL": "sqlite:///var/x.db", "OTHER": "z"}, {}, "Asia/Kolkata")
    assert "DATABASE_URL" not in a and "OTHER" not in a and "DATA_DIR=/data" in a
    b = move.make_env({"CLIPAGENT_KEK": "k"}, {"DASHBOARD_TOKEN": "same-as-before"}, "UTC")
    assert "DASHBOARD_TOKEN=same-as-before\n" in b
    with pytest.raises(SystemExit):
        move.make_env({}, {}, "UTC")


def test_server_checks():
    ok = dict(arch="x86_64", uid=0, cpus=4, ram=7.8, disk=70, os="ubuntu 24.04", ip="1.2.3.4")
    assert move.problems(ok) == []
    assert len(move.problems({**ok, "arch": "aarch64", "disk": 9})) == 2


def test_resume_sends_only_missing_or_cut_off_files():
    assert move.missing_media({"a/1 x.mp4": 5, "b": 3, "c": 1}, "5 a/1 x.mp4\n2 b") == ["b", "c"]


def test_upload_has_no_secrets_or_local_data(tmp_path, monkeypatch):
    from clipagent.media import bold_edit
    for n in ("scripts/setup.py", ".venv/x.py", ".git/config", ".platform.json"):
        (tmp_path / "skill" / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "skill" / n).write_text("x")
    monkeypatch.setattr(bold_edit, "SKILL_DIR", tmp_path / "skill")
    names = [n for _, n in move.code_files()]
    assert "clipagent/api/static/index.html" in names and "vendor/video-edit/scripts/setup.py" in names
    assert not [n for n in names if n.endswith((".env", ".db")) or "/.git/" in n or ".venv" in n or ".platform.json" in n or n.startswith("var/")]


def test_server_copy_is_not_marked_as_moved(tmp_path):
    db = tmp_path / "c.db"
    c = sqlite3.connect(db)
    c.execute("create table system_flags(key text, value text)")
    c.executemany("insert into system_flags values(?, '{}')", [("moved_to_server",), ("halt",)])
    c.commit(); c.close()
    move.clean_copy(db)
    c = sqlite3.connect(db)
    assert c.execute("select key from system_flags").fetchall() == [("halt",)]
    c.close()
