"""Shared job model and parsing helpers for all sources."""
from __future__ import annotations

import html as htmllib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterable
from urllib.parse import urlsplit

import warnings

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)


@dataclass
class Job:
    source: str
    url: str
    title: str
    company: str
    external_id: str | None = None
    company_domain: str | None = None
    location_text: str = ""
    employment_type: str = "unknown"
    salary: str = ""
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: str | None = None
    tags: list[str] = field(default_factory=list)
    description: str = ""
    post_emails: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)       # hrefs in the post (for company-domain discovery)
    apply_url: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    posted_at: datetime | None = None


# ---------------------------------------------------------------- text helpers

def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    # bare <p> separators (HN, some feeds) must become line breaks before parsing
    html = re.sub(r"(?i)<\s*(?:p|br|li|div|h[1-6]|tr)\b", lambda m: "\n" + m.group(0), html)
    soup = BeautifulSoup(html, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(["p", "li", "div", "h1", "h2", "h3", "h4", "tr"]):
        block.insert_after("\n")
    text = soup.get_text("")
    text = htmllib.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def links_in_html(html: str | None) -> list[str]:
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    return [a.get("href", "").strip() for a in soup.find_all("a") if a.get("href")]


_SUFFIXES = (
    r"inc|incorporated|llc|l\.l\.c|ltd|limited|gmbh|ag|sa|sas|sarl|s\.a|s\.l|sl|bv|b\.v|nv|oy|ab|as|aps|"
    r"plc|corp|corporation|co|company|pty|pvt|srl|spa|kg|ug|se|lda|sp z o\.o|holdings?|group|technologies|"
    r"technology|labs?|hq"
)
_SUFFIX_RE = re.compile(rf"[\s,]+(?:{_SUFFIXES})\.?$", re.I)


def _ascii_fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def norm_company(name: str) -> str:
    s = _ascii_fold(name or "").lower().strip()
    s = re.sub(r"\(.*?\)", " ", s)            # "(YC W21)"
    s = re.sub(r"https?://\S+", " ", s)
    prev = None
    while prev != s:                           # strip stacked suffixes: "Foo Labs GmbH"
        prev = s
        s = _SUFFIX_RE.sub("", s).strip()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_title(title: str) -> str:
    s = _ascii_fold(title or "").lower()
    s = re.sub(r"\((?:m|f|w|d|x|h|all genders?)(?:\s*/\s*(?:m|f|w|d|x|h))*\)", " ", s)  # (m/w/d)
    s = re.sub(r"\b(?:100% )?remote\b|\bfully remote\b|\bwork from home\b", " ", s)
    s = re.sub(r"[^a-z0-9+#]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- domains

# Hosts that are job boards / ATS / link shorteners, never the company's own domain.
NON_COMPANY_HOSTS = (
    "greenhouse.io", "lever.co", "workable.com", "ashbyhq.com", "smartrecruiters.com", "bamboohr.com",
    "recruitee.com", "breezy.hr", "teamtailor.com", "personio.de", "personio.com", "myworkdayjobs.com",
    "workday.com", "icims.com", "jobvite.com", "applytojob.com", "rippling.com", "wellfound.com",
    "angel.co", "linkedin.com", "indeed.com", "glassdoor.com", "welcometothejungle.com", "remoteok.com",
    "remotive.com", "himalayas.app", "jobicy.com", "weworkremotely.com", "workingnomads.com",
    "arbeitnow.com", "ycombinator.com", "workatastartup.com", "github.com", "gitlab.com", "google.com",
    "forms.gle", "goo.gl", "bit.ly", "notion.site", "notion.so", "typeform.com", "calendly.com",
    "jobs.ashbyhq.com", "dover.com", "dover.io", "pinpointhq.com", "comeet.com", "join.com", "homerun.co",
    "polymer.co", "gem.com", "trinethire.com", "paylocity.com", "ultipro.com", "successfactors.com",
    "oraclecloud.com", "taleo.net", "zohorecruit.com", "freshteam.com", "hire.withgoogle.com",
    "youtube.com", "twitter.com", "x.com", "medium.com", "t.co", "lnkd.in", "docs.google.com",
    "airtable.com", "tally.so", "otta.com", "builtin.com", "lemon.io", "turing.com", "toptal.com",
)


def registrable_host(url_or_host: str) -> str:
    s = url_or_host.strip()
    host = urlsplit(s).hostname if "://" in s else s.split("/")[0]
    host = (host or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def domain_from_url(url: str | None) -> str | None:
    """Return the company's domain from a URL, or None if it's an ATS/job board/shortener."""
    if not url or url.startswith("mailto:"):
        return None
    host = registrable_host(url if "://" in url else "http://" + url)
    if not host or "." not in host:
        return None
    for bad in NON_COMPANY_HOSTS:
        if host == bad or host.endswith("." + bad):
            return None
    # strip common careers/jobs subdomains: careers.acme.com -> acme.com
    host = re.sub(r"^(?:careers|jobs|apply|boards|career|work|hiring|join)\.", "", host)
    return host


# ---------------------------------------------------------------- emails (published only, never guessed)

_EMAIL_RE = re.compile(r"(?<![\w.+-])([a-z0-9][a-z0-9._%+-]{0,63}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]{1,63})*\.[a-z]{2,24})(?![\w-])", re.I)
_OBFUSCATED_AT = re.compile(r"\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|<\s*at\s*>|\s@\s)\s*", re.I)
_OBFUSCATED_DOT = re.compile(r"\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|<\s*dot\s*>)\s*", re.I)
_BAD_EMAIL_SUFFIX = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
_BAD_EMAIL_DOMAINS = ("example.com", "example.org", "domain.com", "email.com", "sentry.io", "wixpress.com",
                      "sentry-next.wixpress.com", "yourcompany.com", "company.com")


def extract_emails(*texts: str | None) -> list[str]:
    """Extract emails literally published in text/HTML (incl. mailto: and bracket-obfuscated forms
    like 'jobs [at] acme [dot] com'). Never constructs addresses that aren't written in the text."""
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        t = htmllib.unescape(text)
        t = re.sub(r"mailto:", " ", t, flags=re.I)
        t = _OBFUSCATED_AT.sub("@", t)
        t = _OBFUSCATED_DOT.sub(".", t)
        for m in _EMAIL_RE.finditer(t):
            e = m.group(1).lower().strip(".")
            if e.endswith(_BAD_EMAIL_SUFFIX):
                continue
            dom = e.split("@", 1)[1]
            if dom in _BAD_EMAIL_DOMAINS or re.search(r"@\d+x\.", e):
                continue
            found.add(e)
    return sorted(found)


# ---------------------------------------------------------------- dates, types, salary

def parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
            v = float(value)
            if v > 1e12:  # milliseconds
                v /= 1000
            return datetime.fromtimestamp(v, tz=timezone.utc)
        s = str(value).strip()
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


_ETYPES = [
    ("internship", r"intern(?:ship)?|praktikum|werkstudent|working student|trainee"),
    ("contract", r"contract(?:or)?|freelanc\w*|b2b|temporary|temp\b|befristet|fixed[- ]term"),
    ("part_time", r"part[- ]?time|teilzeit"),
    ("full_time", r"full[- ]?time|fulltime|permanent|unbefristet|vollzeit|cdi\b"),
]


def normalize_employment_type(*values: Any) -> str:
    text = " ".join(" ".join(v) if isinstance(v, (list, tuple)) else str(v or "") for v in values).lower()
    text = text.replace("unbefristeter", "unbefristet")
    found = [name for name, rx in _ETYPES if re.search(rx, text)]
    if "full_time" in found and "contract" in found and re.search(r"unbefristet", text) and not re.search(r"\bbefristet", text.replace("unbefristet", "")):
        found.remove("contract")
    return ",".join(sorted(set(found))) if found else "unknown"


_PERIOD_MAP = {"yearly": "year", "annual": "year", "annually": "year", "per year": "year", "year": "year",
               "monthly": "month", "month": "month", "hourly": "hour", "hour": "hour", "weekly": "week",
               "week": "week", "daily": "day", "day": "day", "fortnightly": "fortnight"}


def norm_period(period: str | None) -> str | None:
    if not period:
        return None
    return _PERIOD_MAP.get(str(period).strip().lower(), str(period).strip().lower())


def salary_text(min_v: Any, max_v: Any, currency: str | None, period: str | None) -> str:
    def fmt(v: Any) -> str:
        try:
            return f"{float(v):,.0f}"
        except (TypeError, ValueError):
            return ""
    lo, hi = fmt(min_v) if min_v else "", fmt(max_v) if max_v else ""
    if not lo and not hi:
        return ""
    rng = f"{lo}-{hi}" if lo and hi and lo != hi else (lo or hi)
    return " ".join(x for x in [currency or "", rng, f"/{period}" if period else ""] if x).strip()


def as_float(v: Any) -> float | None:
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- relevance (from the user's profile)
# Which titles are relevant is decided ONLY by config/profile.yaml (filled by onboarding for the user's field):
#   target_roles (dict of lists), adjacent_roles, relevant_title_words (broad words such as 'engineer' for a
#   developer, 'accountant' for an accountant), exclude_title_words (plain words), exclude_title_regex (advanced),
#   match_uppercase_it (true = an uppercase 'IT' in a title counts, e.g. 'IT Administrator').


def build_role_terms(profile: dict[str, Any]) -> list[str]:
    terms: set[str] = set()
    for words in (profile.get("target_roles") or {}).values():
        terms.update(str(w).lower() for w in words)
    terms.update(str(w).lower() for w in profile.get("adjacent_roles") or [])
    terms.update(str(w).lower() for w in profile.get("relevant_title_words") or [])
    return sorted((t for t in terms if t.strip()), key=len, reverse=True)


def build_exclude_rx(profile: dict[str, Any]) -> re.Pattern[str] | None:
    parts = [re.escape(str(w).lower()) for w in profile.get("exclude_title_words") or [] if str(w).strip()]
    rx = []
    if parts:
        rx.append(r"\b(?:" + "|".join(sorted(parts, key=len, reverse=True)) + r")\b")
    if profile.get("exclude_title_regex"):
        rx.append(str(profile["exclude_title_regex"]))
    return re.compile("|".join(f"(?:{r})" for r in rx), re.I) if rx else None


def is_relevant_job(title: str, role_terms: Iterable[str], exclude_rx: re.Pattern[str] | None = None,
                    extra: str = "", match_uppercase_it: bool = False) -> bool:
    t = f" {(title or '').lower()} "
    if exclude_rx is not None and exclude_rx.search(t):
        return False
    if match_uppercase_it and re.search(r"(?<![A-Za-z])IT(?![A-Za-z])", title or ""):
        return True
    hay = t + " " + (extra or "").lower() + " "
    return any(re.search(rf"(?<![a-z0-9]){re.escape(term.strip())}(?![a-z0-9])", hay) for term in role_terms)


_BARE_URL_RX = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


def link_domains(links: list[str], text: str = "") -> list[str]:
    """Ordered unique company-candidate domains from post links and bare URLs (ATS/boards/shorteners removed)."""
    out: list[str] = []
    for u in list(links) + _BARE_URL_RX.findall(text or ""):
        d = domain_from_url(u.strip().rstrip(".,;"))
        if d and d not in out:
            out.append(d)
    return out[:30]


def domain_matches_company(domain: str, company: str) -> bool:
    """True when the domain's main label clearly corresponds to the company name ('Syd Life AI' ~ sydlife.ai).
    Used so a random link in a post (a partner, a product, a blog) is never taken as the company's domain."""
    if not domain or not company:
        return False
    parts = domain.lower().split(".")
    label = parts[-2] if len(parts) >= 2 else parts[0]
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "ac", "gov"}:   # acme.co.uk
        label = parts[-3]
    label = label.replace("-", "")
    name = norm_company(company)
    compact = name.replace(" ", "")
    first = name.split(" ")[0] if name else ""
    if len(label) < 3 or not compact:
        return False
    return (label == compact or (len(label) >= 4 and label in compact) or (len(compact) >= 4 and compact in label)
            or (len(first) >= 4 and label.startswith(first)))
