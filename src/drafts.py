"""Phase 6: rule-based email drafts (no AI, no paid service).

Templates: config/templates/{job_initial,cold_initial,followup1,followup2}.txt. First line "Subject: ...", then a blank
line, then the body. Variables (anything else in braces is an error):
  {first_name_or_team} {company} {role} {matched_skills} {job_detail} {my_name} {links}     (spec, Phase 6)
  {headline} {location} {timezone} {experience} {contractor_line} {extra_line} {opt_out}    (from profile/settings)
  {original_subject} {sent_date} {about}                                                    (follow-ups only)
A paragraph that renders empty (e.g. no {job_detail} found) is dropped.

Rules enforced here (CLAUDE.md hard rules):
  - only confirmed skills from profile.yaml; the profile.bonus line/link only for matching companies;
  - never any pay: details are taken from sentences without pay words, and the final text is checked again;
  - < email.max_words words (body incl. signature and footer); optional lines are dropped to fit;
  - every email ends with email.footer_opt_out; assets/cv.pdf attached to every email;
  - contractor wording from profile (mention_contractor_ok; contractor-only for country-restricted jobs).
A draft that cannot meet a rule (no confirmed skill in the post, still too long, CV missing, pay word) is saved with
status 'needs_review' and is never sent automatically.

Table `drafts`: one row per (contact, stage) draft; status queued / needs_review / sent / superseded.
Files: exports/drafts/<date>/<company>_<stage>.txt (committed by the workflow).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import string
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import config
from .filter import compile_skills, is_bonus_match, match_skills, search_for
from .ai_line import ai_line
from .software_check import _TECH_RX

log = logging.getLogger(__name__)

STAGES = ("job_initial", "cold_initial", "followup1", "followup2")
INITIAL_STAGES = ("job_initial", "cold_initial")
SENIOR_TITLE_RX = re.compile(r"\b(senior|sr\.?)\b", re.I)
ALLOWED_VARS = {"first_name_or_team", "company", "role", "matched_skills", "job_detail", "my_name", "links",
                "headline", "location", "timezone", "experience", "contractor_line", "extra_line", "opt_out",
                "original_subject", "sent_date", "about", "internship_line", "cold_role"}

DRAFT_COLUMNS = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "contact_id": "INTEGER NOT NULL",
    "company_id": "INTEGER NOT NULL",
    "job_id": "INTEGER",
    "stage": "TEXT NOT NULL",            # job_initial / cold_initial / followup1 / followup2
    "to_email": "TEXT NOT NULL",
    "subject": "TEXT NOT NULL",
    "body": "TEXT NOT NULL",
    "word_count": "INTEGER",
    "attachments": "TEXT",               # JSON list of repo paths
    "status": "TEXT NOT NULL",           # queued / needs_review / sent / superseded
    "review_reason": "TEXT",
    "file_path": "TEXT",
    "created_at": "TEXT NOT NULL",
    "parent_outreach_id": "INTEGER",     # Phase 8: follow-ups only, the outreach row (email) this one replies to
}
SCHEMA = ("CREATE TABLE IF NOT EXISTS drafts (" + ", ".join(f"{k} {v}" for k, v in DRAFT_COLUMNS.items()) + ");\n"
          "CREATE INDEX IF NOT EXISTS idx_drafts_contact ON drafts(contact_id, stage, status);")

# ------------------------------------------------------------------ text helpers

PAY_RX = re.compile(r"\b(salary|salaries|compensation|pay|paid|wage|equity|stock options?|per (hour|month|year|annum)|"
                    r"hourly|bonus|benefits|k/year)\b|[$€£]\s?\d|\d\s?(k|K)\b|\d+\s?(usd|eur|gbp)\b|/\s?(hr|hour|yr|year)\b",
                    re.I)
# sentences that are about the job/hiring process, not about the company's product or mission
NOT_ABOUT_PRODUCT_RX = re.compile(
    r"\b(you('ll| will| would)?|your|we('re| are) (looking|hiring|seeking)|looking for|hiring|apply|applicants?|"
    r"candidates?|headquarters|url:|visa|remote|full[- ]time|part[- ]time|contract(or)?|years? of experience|"
    r"requirements?|responsibilit\w+|qualifications?|interview\w*|role|position|team of|reports? to|(in|at) (the|our) office|"
    r"located|based in|time ?zones?|click|http|www\.)\b|\S+@\S+", re.I)
PUFFERY_RX = re.compile(r"\b(world'?s (best|leading)|leading|world[- ]class|premier|best[- ]in[- ]class|"
                        r"elite|cutting[- ]edge|top[- ]notch)\s+", re.I)
PRED_VERBS = (r"(is|are|builds?|helps?|develops?|provides?|powers?|processes|makes?|offers?|creates?|runs?|"
              r"operates?|enables?|connects?|specializ\w+ in|focus\w* on|empowers?|transforms?|solves?|delivers?|"
              r"designs?|turns?|lets?|gives?|automates?)")
LEGAL_SUFFIX_RX = re.compile(r",?\s+(inc\.?|llc\.?|ltd\.?|limited|gmbh|s\.?a\.?s?\.?|corp\.?|co\.|b\.?v\.?|"
                             r"oy|ab|srl|sarl|pty\.? ltd\.?)$", re.I)
GENERIC_SKILLS = {"Git", "Linux", "REST APIs", "SQL"}


def words(text: str) -> int:
    return len(re.findall(r"\S+", text))


def clean_text(text: str) -> str:
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")      # markdown links -> label
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[*_`>#]+", " ", t)
    t = re.sub(r"\((YC|S|W)\s?\w*\d{2}\)", " ", t)                # (YC S11)
    t = t.replace("’", "'").replace("‑", "-").replace("–", "-").replace("—", " - ")
    return re.sub(r"[ \t]+", " ", t)


def sentences(text: str, limit_chars: int = 2500) -> list[str]:
    t = clean_text(text)[:limit_chars]
    parts = re.split(r"(?<=[.!?])\s+|\n+|\s[|•·]\s|\s{2,}", t)
    return [p.strip(" -:;,") for p in parts if p and len(p.strip()) > 15]


def display_company(name: str) -> str:
    n = re.sub(r"\s*\((?:[A-Z]{2,}|YC[^)]*)\)\s*", " ", name or "").strip()
    n = LEGAL_SUFFIX_RX.sub("", n).strip(" ,.")
    return n or (name or "").strip()


def clean_role(title: str) -> str:
    t = re.sub(r"\s*[-–|,]\s*(100% |fully )?remote\b.*$", "", title or "", flags=re.I)
    t = re.sub(r"\s*\((?:[^)]*remote[^)]*)\)", "", t, flags=re.I)
    t = re.sub(r"\b(Engineer|Developer)s\b$", r"\1", t.strip())
    return re.sub(r"\s+", " ", t).strip(" -,") or (config.profile().get("cold_role") or "this role")


def join_and(items: list[str]) -> str:
    items = [i for i in items if i]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


def _first_upper(s: str) -> str:
    return s[:1].upper() + s[1:]


# a pronoun that needs the previous sentence: "we're building them", "is solving this with ..."
DANGLING_RX = re.compile(r"\b(them|it|this|that|these|those|they|such)\W*$|"
                         r"^(\S+\s+){0,3}(this|these|those|them|it)\b", re.I)


def fix_articles(s: str) -> str:
    """'a enterprise' -> 'an enterprise' (after puffery words were removed)."""
    return re.sub(r"\b(a|an) (\w)", lambda m: ("an " if m.group(2).lower() in "aeiou" else "a ") + m.group(2), s)


def _shorten(pred: str, max_words: int = 22, min_words: int = 5) -> str | None:
    """Cut a predicate to <= max_words at a clause boundary; None if no clean cut exists, or if it is too short
    or ends in a pronoun that needs the previous sentence ("we're building them")."""
    pred = fix_articles(pred.strip().rstrip(".!;:"))
    if words(pred) < min_words or DANGLING_RX.search(pred):
        return None
    if words(pred) <= max_words:
        return pred
    cut = None
    for m in re.finditer(r",\s|\s(and|while|with|so that|which|that|by)\s|\s-\s", pred):
        if words(pred[:m.start()]) <= max_words and words(pred[:m.start()]) >= 6:
            cut = m.start()
    return pred[:cut].rstrip(" ,") if cut else None


def _swap_pronouns(s: str) -> str:
    rep = {"we're": "you're", "we are": "you are", "we": "you", "our": "your", "ours": "yours", "us": "you"}
    return re.sub(r"\b(we're|we are|we|our|ours|us)\b", lambda m: rep[m.group(0).lower()], s, flags=re.I)


# A company describing itself ("X is a software development company in Ahmedabad") is not a product: user rule
# 2026-11-30 "never describe the company to itself". Such sentences give no detail line.
SELF_DESCRIPTION_NOUNS = {"company", "companies", "consultancy", "agency", "firm", "studio", "provider", "partner",
                          "leader", "startup", "start-up", "business", "organization", "organisation", "team", "house",
                          "shop", "vendor", "specialist", "boutique", "player", "name", "community", "group", "brand",
                          "corporation", "enterprise", "employer", "collective", "outsourcing", "consulting"}
GERUND = {"is": None, "are": None, "build": "building", "builds": "building", "help": "helping", "helps": "helping",
          "develop": "developing", "develops": "developing", "provide": "providing", "provides": "providing",
          "power": "powering", "powers": "powering", "processes": "processing", "make": "making", "makes": "making",
          "offer": "offering", "offers": "offering", "create": "creating", "creates": "creating",
          "enable": "enabling", "enables": "enabling", "connect": "connecting", "connects": "connecting",
          "empower": "empowering", "empowers": "empowering", "transform": "transforming",
          "transforms": "transforming", "solve": "solving", "solves": "solving", "deliver": "delivering",
          "delivers": "delivering", "design": "designing", "designs": "designing", "turn": "turning",
          "turns": "turning", "automate": "automating", "automates": "automating"}
WORK_VERBS = "|".join(sorted((k for k in GERUND if k not in ("is", "are")), key=len, reverse=True))
CORE_CUT_RX = re.compile(r"\s(that|which|for|to|with|in|from|based|offering|built|serving|used|where|who|by|"
                         r"specializing|specialising|building|empowering|helping|providing|focused|dedicated|"
                         r"creating|developing|delivering|across|around|without|so|while|at|on|of|into)\b|[,;:]|\s-\s")
# objects introduced by these words name the actual product area: "... ship software faster through FEATURE MANAGEMENT"
THROUGH_RX = re.compile(r"\s(through|via|using|powered by)\s+(?P<obj>.+)$", re.I)
# a gerund whose object is a group of people followed by a verb ("helping teams ship ...") has no noun area
PEOPLE_VERBS = {"helping", "enabling", "empowering", "connecting", "letting"}
# words that say nothing about the product on their own
GENERIC_WORDS = {"enterprise", "saas", "b2b", "b2c", "digital", "online", "modern", "innovative", "new", "next",
                 "generation", "global", "smart", "custom", "complete", "simple", "easy", "powerful", "best", "first",
                 "product", "products", "solution", "solutions", "service", "services", "platform", "platforms",
                 "app", "apps", "application", "applications", "software", "tool", "tools", "system", "systems",
                 "technology", "technologies", "way", "world", "one", "all", "end-to-end", "full", "range", "suite"}
MAX_AREA_WORDS = 5
MAX_DETAIL_WORDS = 21                   # "max ~20 words" (user 2026-11-30): longer -> the skill part is dropped


def core_phrase(phrase: str) -> str | None:
    """The core noun phrase: cut at the first relative clause / preposition / comma, article dropped, <= 5 words,
    at least one word that says what the product does. None if nothing clean is left."""
    core = CORE_CUT_RX.split(fix_articles(phrase.strip().rstrip(".!;:")), maxsplit=1)[0].strip()
    core = re.sub(r"^(a|an|the|your|its|their)\s+", "", core, flags=re.I).strip()
    toks = re.findall(r"[A-Za-z0-9][\w&+.'-]*", core)
    if not toks or len(toks) > MAX_AREA_WORDS or DANGLING_RX.search(core):
        return None
    if toks[-1].lower() in SELF_DESCRIPTION_NOUNS or re.search(r"(able|ible|ful|ous|ive|first|best|ly)$",
                                                                 toks[-1].lower()):
        return None
    if not [t for t in toks if t.lower() not in GENERIC_WORDS and t.lower() not in ("and", "&")]:
        return None
    if re.search(r"\b(and|or|&)$", core, re.I):
        return None
    if any(rx.search(core) for rx in _TECH_RX.values()):
        return None                     # a technology list ("verified Angular, React ... developers"), not a product
    return core


def work_area(text: str, name_variants: list[str]) -> str | None:
    """A short product/area phrase from the post / profile ('automated communication', 'feature management',
    'the AI therapy chat app'), or None. Never a company self-description, never the whole marketing sentence."""
    variants = sorted({re.escape(v) for v in name_variants if v and len(v) >= 3}, key=len, reverse=True)
    name_rx = re.compile(rf"^(?:{'|'.join(variants)})(?:'s)?\b(?:\s*\([^)]*\))?,?\s+(?P<verb>is|are|{WORK_VERBS})\s+"
                         rf"(?P<rest>.+)$", re.I) if variants else None

    def from_object(gerund: str, obj: str) -> str | None:
        obj = _swap_pronouns(obj)
        if (t := THROUGH_RX.search(obj)):
            return core_phrase(t.group("obj"))
        if gerund in PEOPLE_VERBS:
            return None
        return core_phrase(obj)

    for s in sentences(text):
        if PAY_RX.search(s) or NOT_ABOUT_PRODUCT_RX.search(s):
            continue
        # "a leading X" -> "a X"; puffery anywhere else would leave a broken phrase, so the sentence is skipped
        s = re.sub(r"\b(a|an|the)\s+" + PUFFERY_RX.pattern.removeprefix(r"\b"), r"\1 ", s, flags=re.I)
        if PUFFERY_RX.search(s):
            continue
        if name_rx and (m := name_rx.match(s)):
            verb, rest = m.group("verb").lower(), m.group("rest")
            if re.search(r"\b(we|our|us)\b", rest, re.I):
                continue
            if verb in ("is", "are"):
                if re.match(r"^(a|an|the)\s", rest, re.I) and (c := core_phrase(rest)):
                    return f"the {c}"
                continue
            if (c := from_object(GERUND[verb], rest)):
                return c
            continue
        m = re.match(r"^(?:at \S+, )?we(?:'re| are)\s+building\s+(?P<rest>.+)$", s, re.I)
        if m and (c := core_phrase(_swap_pronouns(m.group("rest")))):
            return c
        m = re.match(rf"^we\s+(?P<v>{WORK_VERBS})\s+(?P<rest>.+)$", s, re.I)
        if m and (g := GERUND.get(m.group("v").lower())) and (c := from_object(g, m.group("rest"))):
            return c
    return None


DETAIL_GENERIC_SKILLS = {"SQL", "Git", "Linux", "REST APIs", "Docker", "HTML", "CSS", "HTML/CSS"}


def detail_skill(candidates: list[str], opening: list[str], title: str, text: str, compiled) -> str | None:
    """A confirmed skill that the company's OWN post / tech list names and that the opening sentence did not
    already name (user 2026-11-30). Generic skills (DETAIL_GENERIC_SKILLS) are never named there (user 2026-11-30):
    if only those match, the line has no skill part. JavaScript and TypeScript count as one."""
    taken = set(opening)
    if taken & {"JavaScript", "TypeScript"}:
        taken |= {"JavaScript", "TypeScript"}
    rest = [c for c in candidates if c not in taken and c not in DETAIL_GENERIC_SKILLS]
    picked = pick_skills(rest, title, text, compiled, n=1)
    return picked[0] if picked else None


def detail_line(area: str | None, skill: str | None = None) -> str | None:
    """'Your work on <area> caught my attention[, especially since you use <skill>, which I work with daily].'"""
    if not area:
        return None
    if skill:
        line = f"Your work on {area} caught my attention, especially since you use {skill}, which I work with daily."
        if words(line) <= MAX_DETAIL_WORDS:
            return line
    line = f"Your work on {area} caught my attention."
    return line if words(line) <= MAX_DETAIL_WORDS else None


# ------------------------------------------------------------------ choosing skills, links, extra lines

def skills_from_tags(tags: list[str], profile: dict[str, Any]) -> list[str]:
    """Confirmed skills named by a company's lowercase tech tags ('react', 'go', 'nodejs'): exact tag = skill name or
    alias, so the case-sensitive text matchers (React, Go) are not needed here."""
    norm = {re.sub(r"[^a-z0-9+#]", "", t.lower()) for t in tags or []}
    out = []
    for items in (profile.get("skills") or {}).values():
        for it in items:
            names = [it["name"], *(it.get("aliases") or [])]
            if any(re.sub(r"[^a-z0-9+#]", "", n.lower()) in norm for n in names):
                out.append(it["name"])
    return out


def pick_skills(candidates: list[str], title: str, text: str, compiled, n: int = 2) -> list[str]:
    """1-2 confirmed skills: title matches first, then how often the post names them; generic ones last."""
    pats = {name: p for name, _g, p in compiled}
    order = {name: i for i, (name, _g, _p) in enumerate(compiled)}

    def score(s: str) -> tuple:
        ps = pats.get(s, [])
        in_title = any(p.search(title or "") for p in ps)
        count = sum(len(p.findall(text or "")) for p in ps)
        return (-int(in_title), int(s in GENERIC_SKILLS), -count, order.get(s, 99))

    chosen: list[str] = []
    for s in sorted(dict.fromkeys(c for c in candidates if c in pats), key=score):
        if s == "JavaScript" and "TypeScript" in chosen or s == "TypeScript" and "JavaScript" in chosen:
            continue
        chosen.append(s)
        if len(chosen) == n:
            break
    return chosen


def pick_samples(profile: dict[str, Any], text: str = "", skills: list[str] | None = None, bonus: bool = False,
                 n: int = 1, found_skills: list[str] | None = None) -> list[str]:
    """Link lines above the profile links: "Portfolio: <url>" when links.portfolio_url is set, then the main work
    sample (first work_samples entry) as "Recent work: <url> (<label>)", then profile.bonus.link for companies that
    match the bonus signals."""
    links = profile.get("links") or {}
    out = []
    if links.get("portfolio_url"):
        out.append(f"Portfolio: {links['portfolio_url']}")
    main = next(iter(profile.get("work_samples") or []), None)
    if main and main.get("url"):
        out.append(f"Recent work: {main['url']}" + (f" ({main['label']})" if main.get("label") else ""))
    b = profile.get("bonus") or {}
    if bonus and b.get("link"):
        out.append(f"{b.get('link_label') or 'Related project'}: {b['link']}")
    return out


def links_block(profile: dict[str, Any], samples: list[str]) -> str:
    links = profile.get("links") or {}
    named = [("GitHub", links.get("github")), ("LinkedIn", links.get("linkedin"))]
    named += [(str(k), v) for k, v in (links.get("other") or {}).items()]
    prof = " | ".join(f"{k}: {v}" for k, v in named if v)
    return "\n".join([*samples, prof]).strip()


def plus_language_lines(profile: dict[str, Any], job: dict[str, Any] | None, company: dict[str, Any]) -> list[str]:
    """'I'm also fluent in <language>.' for profile.languages entries with plus_signals / plus_tlds that this job or
    company matches (e.g. French for a company on a .fr domain or a post that mentions French)."""
    flags = json.loads((job or {}).get("flags") or "[]")
    dom = (company.get("domain") or "").lower()
    desc = company.get("description") or ""
    out = []
    for l in profile.get("languages") or []:
        if not isinstance(l, dict) or not (l.get("plus_signals") or l.get("plus_tlds")):
            continue
        name = str(l["name"])
        hit = f"language:{name.lower()}" in flags
        hit = hit or any(dom.endswith(str(t).lower()) for t in l.get("plus_tlds") or [])
        sig = [str(x) for x in l.get("plus_signals") or []]
        hit = hit or bool(sig and re.search(r"(?<![\w])(?:" + "|".join(re.escape(x) for x in sig) + r")(?![\w])", desc, re.I))
        if hit:
            out.append(f"I'm also fluent in {name}.")
    return out


def bonus_line(profile: dict[str, Any]) -> str:
    return str((profile.get("bonus") or {}).get("line") or "")


def about_text(profile: dict[str, Any], role: str | None, internship: bool) -> str:
    """What a follow-up says the first email was about: the job's role, else the profile's cold wording."""
    if role:
        return f"the {role} {'internship' if internship and 'intern' not in role.lower() else 'role'}"
    if internship:
        return (profile.get("internship") or {}).get("cold_about") or "an internship with your team"
    return profile.get("cold_about") or "opportunities with your team"


def internship_line(profile: dict[str, Any]) -> str:
    """'I'm studying <degree> at <school> and can start <start> for <length>.' from profile.internship."""
    i = profile.get("internship") or {}
    parts = []
    if i.get("degree") and i.get("school"):
        parts.append(f"I'm studying {i['degree']} at {i['school']}")
    if i.get("start") or i.get("length"):
        when = " ".join(x for x in (f"can start {i['start']}" if i.get("start") else "",
                                    f"for {i['length']}" if i.get("length") else "") if x)
        parts.append(("and " if parts else "I ") + when)
    line = " ".join(parts)
    if line:
        line += "."
    if i.get("for_credit"):
        line += " The internship would count toward my degree."
    return line.strip()


def template_for(stage: str, ctx: dict[str, Any]) -> str:
    """Internship emails use internship_<stage>.txt when it exists (follow-ups and jobs use <stage>.txt)."""
    if ctx.get("internship") and stage in INITIAL_STAGES:
        name = f"internship_{stage}"
        if (config.CONFIG_DIR / "templates" / f"{name}.txt").is_file():
            return name
    return stage


# ------------------------------------------------------------------ rendering

class _Strict(dict):
    def __missing__(self, key):
        raise KeyError(f"template variable {{{key}}} is not provided")


def load_template(stage: str, templates_dir: Path | None = None) -> tuple[str, str]:
    path = (templates_dir or config.CONFIG_DIR / "templates") / f"{stage}.txt"
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    first, _, body = raw.partition("\n")
    if not first.startswith("Subject:"):
        raise ValueError(f"{path.name}: first line must be 'Subject: ...'")
    names = {f for _t, f, _s, _c in string.Formatter().parse(raw) if f}
    unknown = names - ALLOWED_VARS
    if unknown:
        raise ValueError(f"{path.name}: unknown variable(s) {sorted(unknown)}")
    return first[len("Subject:"):].strip(), body.strip("\n")


def render(stage: str, values: dict[str, str], templates_dir: Path | None = None) -> tuple[str, str]:
    subj_t, body_t = load_template(stage, templates_dir)
    vals = _Strict({k: (v or "").strip() for k, v in values.items()})
    subject = re.sub(r"\s+", " ", subj_t.format_map(vals)).strip()
    body = body_t.format_map(vals)
    paras = []
    for para in re.split(r"\n\s*\n", body):
        lines = [ln.strip() for ln in para.split("\n")]
        lines = [re.sub(r"\s{2,}", " ", ln) for ln in lines if ln]
        if lines:
            paras.append("\n".join(lines))
    return subject, "\n\n".join(paras) + "\n"


# ------------------------------------------------------------------ building one email

def _settings() -> tuple[dict, dict, dict]:
    st = config.settings()
    return st, st.get("email", {}), config.profile()


def context_for(conn: sqlite3.Connection, contact: dict[str, Any], compiled=None) -> dict[str, Any]:
    """Everything a template needs for one contact (job or cold), plus review reasons."""
    st, est, profile = _settings()
    compiled = compiled or compile_skills(profile)
    company = dict(conn.execute("SELECT * FROM companies WHERE id = ?", (contact["company_id"],)).fetchone())
    job_id = contact.get("job_id") or (company.get("best_job_id") if company.get("outreach_type") == "job" else None)
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone() if job_id else None
    job = dict(job) if job else None
    cname = display_company(company["name"])
    review: list[str] = []

    if job:
        stage = "job_initial"
        text = job.get("description") or ""
        candidates = json.loads(job.get("matched_skills") or "[]")
        title = job.get("title") or ""
        skills = pick_skills(candidates, title, text, compiled)
        role = clean_role(title)
        bonus = is_bonus_match(job, (profile.get("bonus") or {}).get("signals") or [])
        restricted_contractor = "country_restricted_contractor" in json.loads(job.get("flags") or "[]")
        internship = "internship" in json.loads(job.get("flags") or "[]")
    else:
        stage = "cold_initial"
        tech = json.loads(company.get("tech") or "[]")
        text = " . ".join([company.get("description") or "", company.get("tech_text") or ""])
        candidates = list(dict.fromkeys(skills_from_tags(tech, profile) + match_skills(text, compiled)))
        skills = pick_skills(candidates, "", " , ".join(tech) + " . " + text, compiled)
        role = profile.get("cold_role") or "this role"
        bonus = is_bonus_match({"title": "", "company": company["name"], "description": text},
                               (profile.get("bonus") or {}).get("signals") or [])
        restricted_contractor = False
        internship = search_for(profile) == "internships"
    if not skills:
        review.append("no confirmed skill of yours appears in the post/profile")

    variants = [company["name"], cname, cname.split()[0] if cname.split() else ""]
    title_for_skill = (job or {}).get("title") or ""
    rule_line = detail_line(work_area(text, variants),
                            detail_skill(candidates, skills, title_for_skill, text, compiled))
    # AI line: job emails only, never cold (user 2026-11-30); provider rules in src/ai_line.py
    ai, ai_status = ai_line(cname, role, text, skills) if job else (None, "cold email: AI line never used")
    detail = ai or rule_line

    # senior roles: no "recently graduated" (user 2026-11-30); junior/mid/unspecified keep the profile headline
    headline = profile.get("headline", "")
    if internship and (profile.get("internship") or {}).get("headline"):
        headline = profile["internship"]["headline"]
    senior = bool(job) and (job.get("seniority") == "senior" or bool(SENIOR_TITLE_RX.search(job.get("title") or "")))
    if senior:
        headline = re.sub(r"^\s*recently graduated\s+", "", headline, flags=re.I)

    extra = []
    if bonus and bonus_line(profile):
        extra.append(bonus_line(profile))
    extra += plus_language_lines(profile, job, company)
    home_country = (profile.get("home") or {}).get("country") or "abroad"
    if restricted_contractor:
        contractor = f"Since I'm based in {home_country}, I'd work with you as a contractor."
    elif profile.get("mention_contractor_ok") and not internship:
        contractor = "I can join as an employee or work as a contractor, whichever suits you."
    else:
        contractor = ""

    first_name = (contact.get("name") or "").split()[0] if contact.get("name") else ""
    greet = first_name or ("there" if contact.get("email_kind") == "person" else f"{cname} team")
    return {
        "stage": stage, "company": company, "job": job, "review": review, "skills": skills, "bonus": bonus, "internship": internship,
        "text": text, "senior": senior, "rule_line": rule_line, "ai_line": ai, "ai_status": ai_status,
        "values": {
            "first_name_or_team": greet, "company": cname, "role": role,
            "matched_skills": join_and(skills) or (profile.get("skills_fallback") or "my field"),
            "job_detail": detail or "", "my_name": profile.get("name", ""),
            "links": links_block(profile, pick_samples(profile, text, skills, bonus, found_skills=candidates)),
            "headline": headline, "location": profile.get("location", ""),
            "timezone": profile.get("timezone", ""),
            "experience": (profile.get("experience") or {}).get("summary_phrase", ""),
            "contractor_line": contractor, "extra_line": " ".join(extra),
            "opt_out": est.get("footer_opt_out", ""),
            "internship_line": internship_line(profile) if internship else "",
            "cold_role": profile.get("cold_role") or "your team",
            "about": about_text(profile, role if job else None, internship),
        },
    }


def build_email(ctx: dict[str, Any], stage: str | None = None, original_subject: str = "",
                sent_date: str = "", templates_dir: Path | None = None) -> dict[str, Any]:
    """Render, then drop optional parts until the email is under email.max_words. Returns subject/body/status."""
    st, est, _profile = _settings()
    stage = stage or ctx["stage"]
    max_words = int(est.get("max_words", 150))
    vals = dict(ctx["values"], original_subject=original_subject, sent_date=sent_date)
    review = list(ctx["review"])
    tpl = template_for(stage, ctx)
    subject, body = render(tpl, vals, templates_dir)
    # trim order: extra line -> second sample link -> product detail -> second skill
    for key, new in (("extra_line", ""), ("job_detail", ""),
                     ("matched_skills", ctx["skills"][0] if ctx["skills"] else vals["matched_skills"])):
        if words(body) < max_words:
            break
        vals[key] = new
        subject, body = render(tpl, vals, templates_dir)
    if words(body) >= max_words:
        review.append(f"{words(body)} words (limit: under {max_words})")
    if PAY_RX.search(body) or PAY_RX.search(subject):
        review.append("pay-related word in the text")
    footer = (est.get("footer_opt_out") or "").strip()
    if footer and not body.rstrip().endswith(footer):
        review.append("does not end with the opt-out sentence")
    # CV on the initial email only (user 2026-11-30); follow-ups go without attachment
    cv = est.get("attach_cv", "assets/cv.pdf")
    attachments = [cv] if stage in INITIAL_STAGES else []
    if attachments and not (config.ROOT / cv).is_file():
        review.append(f"CV file missing: {cv}")
    return {"stage": stage, "subject": subject, "body": body, "words": words(body), "attachments": attachments,
            "status": "needs_review" if review else "queued", "review_reason": "; ".join(review) or None}


# ------------------------------------------------------------------ files + table

def init_schema(conn: sqlite3.Connection) -> None:
    from .contacts import init_schema as init_contacts
    from .db import _ensure_columns

    init_contacts(conn)
    conn.executescript(SCHEMA)
    _ensure_columns(conn, "drafts", DRAFT_COLUMNS)
    conn.commit()


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "company").lower()).strip("-")[:40] or "company"


def draft_text(to: str, email: dict[str, Any]) -> str:
    head = [f"To: {to}", f"Subject: {email['subject']}", f"Attach: {', '.join(email['attachments']) or 'none'}",
            f"Words: {email['words']}", f"Status: {email['status']}"]
    if email.get("review_reason"):
        head.append(f"Review: {email['review_reason']}")
    return "\n".join(head) + "\n\n" + email["body"]


def write_draft_file(day: str, company: str, stage: str, text: str, base: Path | None = None) -> Path:
    folder = (base or config.EXPORTS_DIR / "drafts") / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{slug(company)}_{stage}.txt"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _rel(path: Path) -> str:
    try:
        return path.relative_to(config.ROOT).as_posix()
    except ValueError:
        return str(path)


def draft_all(conn: sqlite3.Connection, redo: bool = False, today: date | None = None) -> dict[str, Any]:
    """One initial draft per verified contact that has none yet. Unsent drafts of contacts that are no longer
    'verified' are superseded. --redo supersedes every unsent draft first (use after editing a template)."""
    init_schema(conn)
    _st, _est, profile = _settings()
    compiled = compile_skills(profile)
    day = (today or datetime.now(timezone.utc).date()).isoformat()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats: dict[str, Any] = {"created": 0, "queued": 0, "needs_review": 0, "superseded": 0, "review": []}

    stale = """UPDATE drafts SET status = 'superseded' WHERE status IN ('queued', 'needs_review') AND stage IN
               ('job_initial', 'cold_initial') AND contact_id NOT IN (SELECT id FROM contacts WHERE status = 'verified')"""
    stats["superseded"] += conn.execute(stale).rowcount
    if redo:
        stats["superseded"] += conn.execute("UPDATE drafts SET status = 'superseded' "
                                            "WHERE status IN ('queued', 'needs_review')").rowcount
    rows = conn.execute("""SELECT k.* FROM contacts k JOIN companies c ON c.id = k.company_id
                           WHERE k.status = 'verified' AND k.id NOT IN
                             (SELECT contact_id FROM drafts WHERE status IN ('queued', 'needs_review', 'sent'))
                           ORDER BY k.priority, c.score DESC""").fetchall()
    for r in rows:
        k = dict(r)
        ctx = context_for(conn, k, compiled)
        em = build_email(ctx)
        path = write_draft_file(day, ctx["values"]["company"], em["stage"], draft_text(k["email"], em))
        conn.execute("""INSERT INTO drafts (contact_id, company_id, job_id, stage, to_email, subject, body, word_count,
                        attachments, status, review_reason, file_path, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (k["id"], k["company_id"], (ctx["job"] or {}).get("id"), em["stage"], k["email"], em["subject"],
                      em["body"], em["words"], json.dumps(em["attachments"]), em["status"], em["review_reason"],
                      _rel(path), stamp))
        stats["created"] += 1
        stats[em["status"]] += 1
        if em["status"] == "needs_review":
            stats["review"].append({"company": ctx["values"]["company"], "email": k["email"],
                                    "reason": em["review_reason"], "file": _rel(path)})
    conn.commit()
    stats["by_stage"] = {s: n for s, n in conn.execute(
        "SELECT stage, COUNT(*) FROM drafts WHERE status = 'queued' GROUP BY stage")}
    stats["day"] = day
    return stats


def _pick(items: list[dict[str, Any]], n: int, need: int, ok) -> list[dict[str, Any]]:
    """First n items (best first), but make sure at least `need` of them satisfy ok(item)."""
    chosen = items[:n]
    missing = need - sum(1 for it in chosen if ok(it))
    extra = [it for it in items[n:] if ok(it)]
    for it in extra[:max(0, missing)]:
        drop = next((c for c in reversed(chosen) if not ok(c)), None)
        if drop is None:
            break
        chosen[chosen.index(drop)] = it
    return chosen


def write_samples(conn: sqlite3.Connection, n: int = 5, out_dir: Path | None = None,
                  ai_compare: bool = False) -> Path:
    """n samples per type from real verified contacts (initial + both follow-ups), without touching the table.
    Job samples include >= 2 senior roles, cold samples >= 2 with a detail line (when that many exist).
    Follow-ups are rendered as if the initial email was sent on 1 December. With ai_compare, the AI line
    (src/ai_line.py, forced on) is requested for the job samples and shown next to the rule-based line."""
    from .ai_line import ai_line

    init_schema(conn)
    _st, _est, profile = _settings()
    compiled = compile_skills(profile)
    out_dir = out_dir or config.EXPORTS_DIR / "drafts" / "samples"
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.txt"):
        if old.name != "report_sample.txt":
            old.unlink()
    rows = [dict(r) for r in conn.execute("""SELECT k.* FROM contacts k JOIN companies c ON c.id = k.company_id
                                             WHERE k.status = 'verified' ORDER BY k.priority, c.score DESC""")]
    by_stage: dict[str, list[dict[str, Any]]] = {"job_initial": [], "cold_initial": []}
    for k in rows:
        ctx = context_for(conn, k, compiled)
        if not ctx["review"]:                      # held drafts are never sent: not useful as samples
            by_stage[ctx["stage"]].append({"contact": k, "ctx": ctx})
    picked = {"job_initial": _pick(by_stage["job_initial"], n, 2, lambda it: it["ctx"]["senior"]),
              "cold_initial": _pick(by_stage["cold_initial"], n, 2, lambda it: bool(it["ctx"]["rule_line"]))}
    md = ["# Draft samples", "",
          "Rule-based text (drafts.ai_line_enabled is false). Follow-ups assume the first email went out on 1 December.",
          ""]
    sent = "1 December"
    fu_sources = picked["job_initial"][:3] + picked["cold_initial"][:2]
    for stage in STAGES:
        md.append(f"## {stage}\n")
        items = picked.get(stage) or fu_sources
        for i, it in enumerate(items, 1):
            ctx, k = it["ctx"], it["contact"]
            first = build_email(ctx)
            em = first if stage in INITIAL_STAGES else \
                build_email(ctx, stage, original_subject=first["subject"], sent_date=sent)
            text = draft_text(k["email"], em)
            (out_dir / f"{stage}_{i}_{slug(ctx['values']['company'])}.txt").write_text(text, encoding="utf-8",
                                                                                         newline="\n")
            tags = [t for t, on in (("senior role", ctx["senior"] and stage == "job_initial"),
                                    ("no detail line", stage in INITIAL_STAGES and not ctx["rule_line"])) if on]
            md += [f"### {i}. {ctx['values']['company']} ({em['words']} words, {em['status']}"
                   + "".join(f", {t}" for t in tags) + ")", "```", text.rstrip(), "```", ""]
    if ai_compare:
        md += ["## AI line vs rule-based line (job samples)", "",
               "| Company | Rule-based line | AI line (Groq/Gemini free tier) |", "|---|---|---|"]
        for it in picked["job_initial"]:
            ctx = it["ctx"]
            line, status = ai_line(ctx["values"]["company"], ctx["values"]["role"], ctx["text"], ctx["skills"],
                                   force=True)
            md.append(f"| {ctx['values']['company']} | {ctx['rule_line'] or '(no line)'} | "
                      f"{line or f'(fallback: {status})'} |")
        md.append("")
    (out_dir / "SAMPLES.md").write_text("\n".join(md), encoding="utf-8", newline="\n")
    return out_dir
