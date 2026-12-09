"""scripts/db_branch.py: the data branch must always hold exactly one commit with jobs.db."""
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("db_branch", ROOT / "scripts" / "db_branch.py")
dbb = importlib.util.module_from_spec(_spec)
sys.modules["db_branch"] = dbb
_spec.loader.exec_module(dbb)


def sh(*args, cwd):
    return subprocess.run(list(args), cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path, name, remote):
    repo = tmp_path / name
    repo.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=repo)
    sh("git", "config", "user.email", "bot@example.invalid", cwd=repo)
    sh("git", "config", "user.name", "bot", cwd=repo)
    sh("git", "remote", "add", "origin", str(remote), cwd=repo)
    return repo


def test_push_pull_single_commit(tmp_path):
    remote = tmp_path / "remote.git"
    sh("git", "init", "-q", "--bare", str(remote), cwd=tmp_path)
    a = _repo(tmp_path, "a", remote)
    db = a / "data" / "jobs.db"
    db.parent.mkdir()

    # missing branch -> pull is a no-op
    assert dbb.pull(repo=a, db=db) is False

    db.write_bytes(b"version-1")
    dbb.push(repo=a, db=db)
    db.write_bytes(b"version-2")
    dbb.push(repo=a, db=db)

    # history never grows
    assert sh("git", "rev-list", "--count", "data", cwd=remote) == "1"

    b = _repo(tmp_path, "b", remote)
    target = b / "data" / "jobs.db"
    assert dbb.pull(repo=b, db=target) is True
    assert target.read_bytes() == b"version-2"


def test_pull_fails_loudly_when_remote_unreachable(tmp_path):
    """A network/auth error must stop the run: never continue with an empty DB that would then be force-pushed."""
    import pytest

    a = _repo(tmp_path, "a", tmp_path / "does-not-exist.git")
    with pytest.raises(SystemExit, match="cannot reach"):
        dbb.pull(repo=a, db=a / "data" / "jobs.db")
