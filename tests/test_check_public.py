import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("check_public", Path(__file__).resolve().parent.parent / "scripts" / "check_public.py")
cp = importlib.util.module_from_spec(spec); spec.loader.exec_module(cp)


def test_blocks_keys_and_private_files():
    assert cp.problems("a.py", b"x = 'GOC" + b"SPX-abcdefghijklmnop'", [])
    assert cp.problems("notes.md", b"CLIPAGENT_" + b"KEK=abcdefghijklmnopqrstuvwxyz0123456789", [])
    for name in (".env", "deploy/server.env", "var/clipagent.db", "campaigns/some-brand.json", "campaigns/discovered/x.json", "clip.mp4"):
        assert cp.problems(name, b"", []), name
    assert cp.problems("README.md", b"posted by @MyHandle", ["myhandle"])


def test_lets_normal_files_through():
    for name in (".env.example", "campaigns/TEMPLATE.json", "campaigns/README.md", "clipagent/cli.py"):
        assert not cp.problems(name, b"CLIPAGENT_KEK=\nYOUTUBE_CLIENT_SECRET=\n", ["myhandle"]), name
