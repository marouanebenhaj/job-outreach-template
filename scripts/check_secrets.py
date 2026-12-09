#!/usr/bin/env python3
"""Secret scanner. Blocks commits that contain API keys, app passwords or tokens.

Usage:
    python scripts/check_secrets.py            # scan staged files (pre-commit hook mode)
    python scripts/check_secrets.py --all      # scan every tracked + untracked (non-ignored) file
    python scripts/check_secrets.py --install-hook

Exit code 0 = clean, 1 = findings (commit blocked), 2 = usage error.

Besides regex patterns, it also blocks any literal occurrence of the current values of
GMAIL_APP_PASSWORD / GMAIL_ADDRESS-style secrets found in the environment or in a local
.env file (values are never printed). Binary files (pdf, db, ...) are checked only for
those literal values.

To allow a deliberate false positive on one line, add the marker:  secret-scan: allow
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOW_MARKER = "secret-scan: allow"

# Files that must never be committed, whatever their content.
FORBIDDEN_NAME_RE = re.compile(
    r"(^|/)(\.env(\.(?!example$)[^/]+)?|id_rsa|id_ed25519|credentials[^/]*\.json|"
    r"token[^/]*\.json|client_secret[^/]*\.json|[^/]+\.pem|[^/]+\.key|[^/]+\.p12)$"
)

BINARY_EXT = {".pdf", ".db", ".sqlite", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".zip", ".gz", ".eml_bin"}

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("Google OAuth secret", re.compile(r"\bGOCSPX-[0-9A-Za-z_\-]{20,}\b")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[0-9A-Za-z\-]{10,}\b")),
    ("OpenAI/Anthropic-style key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{20,}\b")),
    ("Groq key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")),
    # Gmail app password next to a password-ish keyword: 16 lowercase letters, optionally in 4 groups.
    (
        "Gmail app password",
        re.compile(
            r"(?i:pass(?:word)?|app[_ ]?pw|smtp|gmail)[^\n]{0,40}?[\"'=: ]\s*"
            r"(?-i:\b[a-z]{4}[ \-]?[a-z]{4}[ \-]?[a-z]{4}[ \-]?[a-z]{4}\b)"
        ),
    ),
    # Generic "secret-ish name = long value" assignment.
    (
        "hardcoded credential",
        re.compile(
            r"(?i)\b[\w\-]*(?:api[_\-]?key|apikey|secret|token|passwd|password|app_password)\b"
            r"\s*[:=]\s*[\"']?(?P<val>[^\s\"'#,;)]{12,})"
        ),
    ),
]

PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:\$\{\{.*|\$\{?[A-Z_]+\}?|<.*>|your[_\-].*|x{4,}.*|\*{4,}.*|changeme.*|placeholder.*|"
    r"example.*|dummy.*|redacted.*|none|null|true|false|os\.environ.*|os\.getenv.*|env\[.*|"
    r"getenv\(.*|settings\..*|self\..*|config\..*|cfg\..*|args\..*|required|optional|str|bytes)$"
)

# Env var names whose literal values must never appear in the repo.
LITERAL_SECRET_VARS = ("GMAIL_APP_PASSWORD", "SMTP_PASSWORD", "GITHUB_TOKEN", "GH_TOKEN", "GEMINI_API_KEY", "GROQ_API_KEY")


@dataclass
class Finding:
    path: str
    line: int
    kind: str
    preview: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.kind}: {self.preview}"


def mask(value: str) -> str:
    value = value.strip()
    if len(value) <= 6:
        return "***"
    return value[:3] + "***" + value[-2:]


def load_literal_secrets(root: Path = REPO_ROOT) -> list[str]:
    values: list[str] = []
    for var in LITERAL_SECRET_VARS:
        v = os.environ.get(var, "").strip()
        if len(v) >= 8:
            values.append(v)
    env_file = root / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" not in raw or raw.lstrip().startswith("#"):
                continue
            key, _, val = raw.partition("=")
            key = key.strip()
            val = val.strip().strip("'\"")
            if key in LITERAL_SECRET_VARS and len(val) >= 8:
                values.append(val)
    # App passwords are often written with or without spaces.
    expanded = set(values)
    for v in values:
        expanded.add(v.replace(" ", ""))
    return [v for v in expanded if len(v) >= 8]


def scan_text(path: str, text: str, literals: list[str] | None = None) -> list[Finding]:
    findings: list[Finding] = []
    literals = literals or []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if ALLOW_MARKER in line:
            continue
        for kind, rx in PATTERNS:
            for m in rx.finditer(line):
                if kind == "hardcoded credential":
                    val = m.group("val")
                    if PLACEHOLDER_RE.match(val) or val.startswith(("${", "os.", "env.", "secrets.")):
                        continue
                    # function calls / attribute access are code, not literals
                    if "(" in val or val.endswith(")"):
                        continue
                    findings.append(Finding(path, lineno, kind, mask(val)))
                else:
                    findings.append(Finding(path, lineno, kind, mask(m.group(0))))
        for lit in literals:
            if lit in line:
                findings.append(Finding(path, lineno, "literal secret value from env/.env", "***"))
    return findings


def scan_bytes(path: str, data: bytes, literals: list[str]) -> list[Finding]:
    out = []
    for lit in literals:
        if lit.encode() in data:
            out.append(Finding(path, 0, "literal secret value from env/.env (binary file)", "***"))
    return out


def scan_file(path: str, data: bytes, literals: list[str]) -> list[Finding]:
    norm = path.replace("\\", "/")
    findings: list[Finding] = []
    if FORBIDDEN_NAME_RE.search(norm):
        findings.append(Finding(norm, 0, "forbidden file name (secrets file)", norm))
    if Path(norm).suffix.lower() in BINARY_EXT or b"\x00" in data[:4096]:
        return findings + scan_bytes(norm, data, literals)
    return findings + scan_text(norm, data.decode("utf-8", errors="ignore"), literals)


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, check=True, capture_output=True).stdout


def staged_files() -> list[tuple[str, bytes]]:
    names = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").decode().split("\0")
    return [(n, _git("show", f":{n}")) for n in names if n]


def all_files() -> list[tuple[str, bytes]]:
    names = _git("ls-files", "-co", "--exclude-standard", "-z").decode().split("\0")
    out = []
    for n in names:
        p = REPO_ROOT / n
        if n and p.is_file():
            out.append((n, p.read_bytes()))
    return out


def install_hook() -> int:
    hook = REPO_ROOT / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n"
        "# installed by scripts/check_secrets.py --install-hook\n"
        "if command -v py >/dev/null 2>&1; then PY='py -3.11'; "
        "elif command -v python3 >/dev/null 2>&1; then PY=python3; else PY=python; fi\n"
        "exec $PY scripts/check_secrets.py\n",
        encoding="utf-8",
        newline="\n",
    )
    try:
        hook.chmod(0o755)
    except OSError:
        pass
    print(f"pre-commit hook installed at {hook}")
    return 0


def main(argv: list[str]) -> int:
    if "--install-hook" in argv:
        return install_hook()
    mode_all = "--all" in argv
    files = all_files() if mode_all else staged_files()
    literals = load_literal_secrets()
    findings: list[Finding] = []
    for name, data in files:
        findings.extend(scan_file(name, data, literals))
    if findings:
        print("SECRET SCAN FAILED: possible secrets found (values masked):", file=sys.stderr)
        for f in findings:
            print(f"  {f}", file=sys.stderr)
        print(f"Fix them, or add '{ALLOW_MARKER}' to a line that is a known false positive.", file=sys.stderr)
        return 1
    print(f"secret scan OK ({len(files)} file(s) checked, {'whole repo' if mode_all else 'staged'})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
