"""Optional AI-written personal line (user request 2026-11-30). OFF by default: `drafts.ai_line_enabled: false`.

Free tiers only (checked 2026-11-30, see CLAUDE.md section 7). ONLY gemini may be used, ONLY for job_initial:
  groq   (NOT ALLOWED) https://api.groq.com/openai/v1/chat/completions, key GROQ_API_KEY. Groq does not train on or keep
         API inputs; its acceptable-use policy forbids "unsolicited mass email".
  gemini https://generativelanguage.googleapis.com, key GEMINI_API_KEY. On the free tier Google may use prompts and
         outputs to improve its products, and human reviewers may read them. Never send personal data.
What is sent: the company name, the role title, up to `ai_line_max_post_chars` of the PUBLIC job post / company
blurb, and the 1-2 confirmed skills already chosen for the email. Never the contact's address or name, and never
anything from .env.

Rules for the returned line (validate()): one sentence, <= ai_line_max_words (30), no pay words, no line breaks, no
quotes, no numbers or technologies that are not in the post or in the confirmed skills, no claims about the sender
beyond the given skills (no "years", "led", "built at", ...). Anything else, and any error, timeout, 429/quota, or
missing key -> None: the caller uses the rule-based line instead.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from . import config

log = logging.getLogger(__name__)

PROMPT = """You write ONE sentence for a short job-application email from a {sender} to {company}.
The sentence must connect one specific detail of {company}'s product, mission or technical work (taken ONLY from the
text below) to one of these skills of the sender: {skills}.
Rules: one sentence, at most {max_words} words, plain text, no quotes, no greeting, no salary or pay, do not invent any
fact about the company or the sender, do not mention years of experience or past employers, do not use any skill
other than {skills}. Address the company as "you"/"your". Reply with the sentence only.

Role: {role}
Text about {company}:
{post}"""

CLAIM_RX = re.compile(r"\b(years?|yrs|led|managed|my team|at my (last|previous)|previous (job|role|company)|"
                      r"degree|phd|award|certified|senior)\b", re.I)


def _post_terms(text: str) -> set[str]:
    from .software_check import _TECH_RX
    return {k for k, rx in _TECH_RX.items() if rx.search(text or "")}


def validate(line: str, post: str, skills: list[str], max_words: int = 30) -> str | None:
    """The cleaned line if it follows every rule, else None."""
    from .drafts import PAY_RX
    from .software_check import _TECH_RX

    s = (line or "").strip().strip('"“”\'').strip()
    if not s or "\n" in s or len(re.findall(r"\S+", s)) > max_words:
        return None
    if len(re.findall(r"[.!?](\s|$)", s)) > 1 or not re.search(r"[.!?]$", s):
        return None
    if PAY_RX.search(s) or CLAIM_RX.search(s) or re.search(r"[\"“”]", s):
        return None
    allowed = _post_terms(post) | _post_terms(" , ".join(skills))
    if {k for k, rx in _TECH_RX.items() if rx.search(s)} - allowed:
        return None                                    # a technology neither in the post nor in my skills
    post_numbers = set(re.findall(r"\d+", post or ""))
    if set(re.findall(r"\d+", s)) - post_numbers:
        return None                                    # a number the post doesn't contain
    return s


def _groq(prompt: str, st: dict[str, Any], timeout: float) -> str:
    import requests

    key = config.env("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    r = requests.post("https://api.groq.com/openai/v1/chat/completions", timeout=timeout,
                      headers={"Authorization": f"Bearer {key}"},
                      json={"model": st.get("ai_line_groq_model", "openai/gpt-oss-20b"),
                            "messages": [{"role": "user", "content": prompt}],
                            "temperature": 0.4, "max_completion_tokens": 1024, "reasoning_effort": "low"})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def _gemini(prompt: str, st: dict[str, Any], timeout: float) -> str:
    import requests

    key = config.env("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    model = st.get("ai_line_gemini_model", "gemini-flash-lite-latest")
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                      timeout=timeout, headers={"x-goog-api-key": key},
                      json={"contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"temperature": 0.4, "maxOutputTokens": 200}})
    r.raise_for_status()
    return r.json()["candidates"][0]["content"]["parts"][0]["text"]


PROVIDERS = {"groq": _groq, "gemini": _gemini}
# User decision 2026-11-30: if ever enabled, Gemini only (Groq's acceptable-use policy bans "unsolicited mass email
# ... or other solicitations"), and job_initial emails only (drafts.py never asks for cold emails). The Groq client
# stays in the code but cannot be selected.
ALLOWED_PROVIDERS = {"gemini"}


def ai_line(company: str, role: str, post: str, skills: list[str], force: bool = False) -> tuple[str | None, str]:
    """(line, status). line None -> use the rule-based line. status says why (for samples/logs; never the key)."""
    st = config.settings().get("drafts", {})
    if not (force or st.get("ai_line_enabled", False)):
        return None, "disabled"
    if not skills:
        return None, "no confirmed skill to connect"
    provider = st.get("ai_line_provider", "gemini")
    if provider not in ALLOWED_PROVIDERS:
        return None, f"provider {provider!r} not allowed (user 2026-11-30: Gemini only; Groq's policy bans solicitations)"
    fn = PROVIDERS.get(provider)
    if not fn:
        return None, f"unknown provider {provider!r}"
    max_words = int(st.get("ai_line_max_words", 30))
    post = (post or "")[: int(st.get("ai_line_max_post_chars", 2500))]
    prompt = PROMPT.format(sender=config.profile().get("headline") or "job seeker", company=company, skills=" and ".join(skills), max_words=max_words, role=role or "-",
                           post=post)
    try:
        raw = fn(prompt, st, float(st.get("ai_line_timeout_seconds", 20)))
    except Exception as e:  # network, 4xx/5xx, 429 quota, bad JSON, missing key: all fall back
        status = getattr(getattr(e, "response", None), "status_code", None)
        why = "quota / rate limit (429)" if status == 429 else f"{type(e).__name__}" + (f" {status}" if status else "")
        if "not set" in str(e):
            why = str(e)
        log.info("ai line unavailable (%s): rule-based line used", why)
        return None, why
    line = validate(raw, post, skills, max_words)
    if not line:
        return None, f"rejected by validation: {raw.strip()[:200]!r}"
    return line, "ok"
