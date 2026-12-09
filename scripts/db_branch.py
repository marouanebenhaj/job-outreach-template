#!/usr/bin/env python3
"""Keep data/jobs.db on a separate `data` branch that always holds exactly ONE commit (no history growth).

    python scripts/db_branch.py pull                  # restore data/jobs.db from origin/data (no-op if branch missing)
    python scripts/db_branch.py push                  # replace origin/data with a single fresh commit of data/jobs.db
    python scripts/db_branch.py push --file backup.db # restore a backup: publish that file as the new data branch

Uses git plumbing (hash-object / mktree / commit-tree / push --force), so it never switches branches or
touches the working tree. The workflow calls `pull` at the start and `push` at the end, inside its
concurrency group, so two runs can never race on the force-push.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "jobs.db"
BRANCH = "data"
README = (
    "This branch is managed by scripts/db_branch.py. It always contains a single commit with the latest\n"
    "jobs.db. Do not commit to it by hand. Backups: weekly GitHub Actions artifact 'jobs-db-<date>'.\n"
)


def git(*args: str, cwd: Path = ROOT, input_bytes: bytes | None = None, check: bool = True) -> bytes:
    r = subprocess.run(["git", *args], cwd=cwd, input=input_bytes, capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def _secret_check(db: Path) -> None:
    """The DB never goes through the pre-commit hook, so check it for literal secret values here."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_secrets", Path(__file__).with_name("check_secrets.py"))
    cs = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("check_secrets", cs)
    spec.loader.exec_module(cs)  # type: ignore[union-attr]
    findings = cs.scan_bytes("jobs.db", db.read_bytes(), cs.load_literal_secrets())
    if findings:
        raise SystemExit("REFUSING to push jobs.db: it contains a literal secret value (masked).")


def pull(remote: str = "origin", repo: Path = ROOT, db: Path = DB) -> bool:
    """True = restored. False = the branch does not exist yet (first run). Any other failure (network, auth) raises:
    a run must never start from an empty DB and then force-push it over the real one."""
    heads = subprocess.run(["git", "ls-remote", "--heads", remote, BRANCH], cwd=repo, capture_output=True)
    if heads.returncode != 0:
        raise SystemExit(f"cannot reach {remote} to restore the DB: "
                         f"{heads.stderr.decode(errors='replace').strip()[:200]}")
    if not heads.stdout.strip():
        print(f"no '{BRANCH}' branch on {remote} yet; keeping local DB ({'exists' if db.exists() else 'none'})")
        return False
    r = subprocess.run(["git", "fetch", "--depth=1", remote, BRANCH], cwd=repo, capture_output=True)
    if r.returncode != 0:
        raise SystemExit(f"fetching {remote}/{BRANCH} failed: {r.stderr.decode(errors='replace').strip()[:200]}")
    data = git("show", f"FETCH_HEAD:jobs.db", cwd=repo)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(data)
    print(f"restored {db} from {remote}/{BRANCH} ({len(data):,} bytes)")
    return True


def push(remote: str = "origin", repo: Path = ROOT, db: Path = DB, message: str | None = None) -> str:
    if not db.is_file():
        raise SystemExit(f"{db} not found; nothing to push")
    _secret_check(db)
    db_blob = git("hash-object", "-w", str(db), cwd=repo).decode().strip()
    readme_blob = git("hash-object", "-w", "--stdin", cwd=repo, input_bytes=README.encode()).decode().strip()
    tree_spec = f"100644 blob {readme_blob}\tREADME.md\n100644 blob {db_blob}\tjobs.db\n"
    tree = git("mktree", cwd=repo, input_bytes=tree_spec.encode()).decode().strip()
    msg = message or f"db snapshot {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
    commit = git("commit-tree", tree, "-m", msg, cwd=repo).decode().strip()  # no parent => single commit
    git("push", "--force", remote, f"{commit}:refs/heads/{BRANCH}", cwd=repo)
    print(f"pushed {db.name} ({db.stat().st_size:,} bytes) to {remote}/{BRANCH} as single commit {commit[:8]}")
    return commit


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["pull", "push"])
    ap.add_argument("--file", type=Path, help="push this DB file instead of data/jobs.db (restore a backup)")
    ap.add_argument("--remote", default="origin")
    a = ap.parse_args(argv)
    if a.action == "pull":
        pull(a.remote)
    else:
        push(a.remote, db=a.file or DB, message="db restored from backup" if a.file else None)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
