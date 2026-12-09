"""Tests for scripts/check_secrets.py.

Fake secrets are assembled at runtime (string concatenation) so this file itself
never contains a matchable secret and passes the scanner.
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_secrets", ROOT / "scripts" / "check_secrets.py")
cs = importlib.util.module_from_spec(_spec)
sys.modules["check_secrets"] = cs
_spec.loader.exec_module(cs)


def kinds(text, literals=None):
    return [f.kind for f in cs.scan_text("x.py", text, literals or [])]


def test_github_token_detected():
    assert "GitHub token" in kinds("t = '" + "ghp_" + "A1b2C3d4" * 5 + "'")


def test_google_api_key_detected():
    assert "Google API key" in kinds("key: " + "AIza" + "S" * 35)


def test_aws_key_detected():
    assert "AWS access key" in kinds("AKIA" + "ABCDEFGHIJKLMNOP")


def test_private_key_detected():
    assert "private key block" in kinds("-----BEGIN " + "RSA PRIVATE KEY-----")


def test_gmail_app_password_spaced():
    line = "GMAIL_APP_" + "PASSWORD=" + "abcd efgh " + "ijkl mnop"
    assert kinds(line)  # caught by app-password and/or generic rule


def test_gmail_app_password_compact():
    assert "hardcoded credential" in kinds("smtp_pass" + "word = '" + "qwertyui" + "opasdfgh" + "'")


def test_generic_api_key_assignment():
    assert "hardcoded credential" in kinds("API_" + "KEY = 'zX9" + "qP2mL7vB4nT8kR'")


def test_env_lookup_is_not_a_secret():
    assert kinds('password = os.environ["GMAIL_APP_PASSWORD"]') == []
    assert kinds("password: ${{ secrets.GMAIL_APP_PASSWORD }}") == []
    assert kinds("GMAIL_APP_PASSWORD=your_app_password_here") == []
    assert kinds("token = get_token(settings)") == []


def test_ordinary_prose_not_flagged():
    text = "they were very good at their jobs and this role needs responsibilities handled"
    assert kinds(text) == []


def test_allow_marker():
    line = "API_" + "KEY = 'zX9qP2mL7vB4nT8kR'  # " + "secret-scan: allow"
    assert kinds(line) == []


def test_literal_secret_values_blocked_even_in_binary():
    secret = "lit" + "eralSecret123"
    assert "literal secret value from env/.env" in kinds("blah " + secret + " blah", [secret])
    found = cs.scan_file("data/jobs.db", b"\x00\x01" + secret.encode() + b"\x00", [secret])
    assert found and "binary" in found[0].kind


def test_forbidden_filenames():
    assert cs.scan_file(".env", b"A=1", [])
    assert cs.scan_file("config/.env.local", b"A=1", [])
    assert cs.scan_file("keys/server.pem", b"x", [])
    assert not cs.scan_file(".env.example", b"GMAIL_APP_PASSWORD=", [])


def test_values_are_masked_in_output():
    secret_val = "zX9qP2mL7vB4" + "nT8kR"
    findings = cs.scan_text("x.py", "API_" + "KEY = '" + secret_val + "'", [])
    assert findings and secret_val not in str(findings[0])
