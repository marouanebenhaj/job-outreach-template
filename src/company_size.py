"""Company size from text we already have (user rule, 2026-11-30): published size texts and job-post wording.

Returns (size, exact): exact=True when the text states the company's head count (or a range: upper bound is used),
exact=False when it's only a LOWER bound ("over 500 employees", "50+ people", "a team of 40 engineers" - engineers
are only part of a company). A lower bound can prove a company is LARGE (> small_company_max_size) but never that
it is small, so callers use it only for that.

Only phrases that describe the company itself are matched ("we're a team of 30", "our 120 employees", "a 15-person
startup", "1,200+ employees worldwide"). Counts of customers/users ("used by 10,000 people") are not matched.
"""
from __future__ import annotations

import re

_N = r"(\d{1,3}(?:,\d{3})+|\d+)"
_Q = r"(?:(about|around|approximately|roughly|nearly|almost|~|over|more than|above|upwards of)\s*)?"
_UNIT = r"(employees|people|team members|teammates|staff|full[- ]time employees|full[- ]timers|humans|colleagues|engineers|developers|members|individuals|professionals|remote workers|people strong)"

_PATTERNS = [
    # "a team of 30", "our team of about 40 engineers", "company of 120 people"
    re.compile(rf"\b(?:team|company|group|crew|family|startup|organi[sz]ation)\s+of\s+{_Q}{_N}(\+)?(?:\s*(?:-|–|—|to)\s*{_N})?\s*{_UNIT}?", re.I),
    # "we're 25 people", "we are over 300 employees", "we have 50+ team members", "grown to 80 people", "now 45 employees"
    re.compile(rf"\b(?:we\s+are|we're|we\s+have|we\s+employ|employing|grown\s+to|growing\s+to|now|currently|consist(?:s|ing)?\s+of|made\s+up\s+of)\s+(?:a\s+team\s+of\s+)?{_Q}{_N}(\+)?(?:\s*(?:-|–|—|to)\s*{_N})?\s*{_UNIT}", re.I),
    # "1,200+ employees worldwide", "300 employees across 20 countries", "our 120 employees"
    re.compile(rf"\b(?:our\s+)?{_Q}{_N}(\+)?(?:\s*(?:-|–|—|to)\s*{_N})?\s*(employees|people|team members|staff)\s+(?:worldwide|globally|around the world|across|in\s+\d+\s+countries|spread|distributed|based|working|located)", re.I),
    # "a 15-person team", "30-person company"
    re.compile(rf"\b{_N}(\+)?[- ]person\s+(?:team|company|startup|business|agency|studio)", re.I),
    # "headcount of 200"
    re.compile(rf"\bheadcount\s+of\s+{_Q}{_N}(\+)?", re.I),
]
_LOWER_Q = {"over", "more than", "above", "upwards of"}
_PART_UNITS = {"engineers", "developers", "members"}  # a part of the company, not all of it (members: "team members" handled)


def _num(s: str | None) -> int | None:
    return int(s.replace(",", "")) if s else None


def parse_size(text: str) -> tuple[int, bool] | None:
    """Largest credible size statement in the text, as (size, exact). None if nothing usable."""
    if not text:
        return None
    best: tuple[int, bool] | None = None
    for rx in _PATTERNS:
        for m in rx.finditer(text):
            before = text[max(0, m.start() - 12): m.start()].lower()
            if re.search(r"\b(in|at|for|with|join(ing)?)\s+an?\s*$", before):
                continue  # "experience in a company of 50-500 people": the candidate's background, not this company
            g = [x for x in m.groups()]
            # locate groups generically: qualifier, number, plus, range-end, unit (some patterns lack some)
            qual = next((x.lower() for x in g if x and x.lower() in _LOWER_Q | {"about", "around", "approximately",
                                                                              "roughly", "nearly", "almost", "~"}), None)
            nums = [_num(x) for x in g if x and re.fullmatch(r"\d{1,3}(?:,\d{3})+|\d+", x)]
            if not nums:
                continue
            plus = "+" in [x for x in g if x]
            unit = next((x.lower() for x in g if x and re.fullmatch(_UNIT, x, re.I)), None)
            n = max(nums)
            if not 2 <= n <= 500_000:
                continue
            if nums[0] in (2020, 2021, 2022, 2023, 2024, 2025, 2026) or n >= 1900 and n <= 2100 and unit is None:
                continue  # a year, not a size
            exact = not (plus or qual in _LOWER_Q or unit in _PART_UNITS)
            # "team members" is a whole-team unit; bare "members" (e.g. "members of our community") is not
            if unit == "members" and "team" not in m.group(0).lower():
                continue
            cand = (n, exact)
            if best is None or (cand[1] and not best[1]) or (cand[1] == best[1] and cand[0] > best[0]):
                best = cand
    return best
