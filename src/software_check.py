"""Is a company really a software company? (user rules 2026-11-30, revised after Phase 5)

1. Industry check, applied REGARDLESS of any software signal: a name/blurb describing a moving, transport,
   logistics brokerage, real-estate agency, cleaning, insurance-sales (and similar) business removes the company.
2. Otherwise the company counts as software if ANY of these holds:
   - it comes from YC (yc-oss list, already filtered by software industry tags);
   - it has a kept software job;
   - its profile/description mentions software, SaaS, platform, API, developer tools, open source, app, cloud
     or similar (SOFTWARE_SIGNAL_RX, matched on blurb + technologies field + 'Company technologies' text);
   - it lists >= `min_tech_terms` (2) DISTINCT concrete technologies (category tags like devops/data/ml don't
     count as technologies; 'cloud' still counts as a software word under the rule above).
   Only when none holds is it removed ("no software signal").
Manual companies are never removed by this check (the user added them); config/company_overrides.csv can
exclude any company explicitly.
"""
from __future__ import annotations

import re

# concrete technologies (languages, frameworks, databases, platforms, tools)
TECH_TERMS: dict[str, str] = {
    "javascript": r"javascript|\bjs\b", "typescript": r"typescript", "python": r"python", "go": r"\bgo\b|golang",
    "ruby": r"\bruby\b", "rails": r"\brails\b", "java": r"\bjava\b(?!\s*script)", "kotlin": r"kotlin",
    "scala": r"\bscala\b", "php": r"\bphp\b", "laravel": r"laravel", "symfony": r"symfony", "dotnet": r"dotnet|\.net\b|c#",
    "c/c++": r"\bc\+\+|\bc/c\+\+|\bcpp\b", "rust": r"\brust\b", "elixir": r"elixir", "erlang": r"erlang",
    "clojure": r"clojure", "haskell": r"haskell", "swift": r"\bswift\b", "objective-c": r"objective-?c",
    "dart/flutter": r"\bdart\b|flutter", "react": r"\breact", "react native": r"react native", "vue": r"\bvue",
    "angular": r"angular", "svelte": r"svelte", "next.js": r"next\.?js", "ember": r"\bember", "node": r"\bnode",
    "express": r"\bexpress(\.?js)?\b", "django": r"django", "flask": r"\bflask\b", "fastapi": r"fastapi",
    "spring": r"\bspring\b", "graphql": r"graphql", "sql": r"\bsql\b", "nosql": r"nosql", "postgres": r"postgre?s",
    "mysql": r"mysql|mariadb", "mongodb": r"mongo", "redis": r"\bredis\b", "elasticsearch": r"elastic\s*search",
    "kafka": r"kafka", "rabbitmq": r"rabbitmq", "aws": r"\baws\b|amazon web services", "gcp": r"\bgcp\b|google cloud",
    "azure": r"\bazure\b", "docker": r"docker", "kubernetes": r"kubernetes|\bk8s\b", "terraform": r"terraform",
    "ansible": r"ansible", "linux": r"\blinux\b", "html/css": r"\bhtml|\bcss\b|tailwind|sass\b", "redux": r"redux",
    "jquery": r"jquery", "wordpress": r"wordpress", "shopify": r"shopify", "salesforce": r"salesforce",
    "android": r"android", "ios": r"\bios\b", "tensorflow": r"tensorflow|pytorch", "spark": r"\bspark\b",
    "snowflake": r"snowflake", "nginx": r"nginx", "git": r"\bgit(hub|lab)?\b", "solidity": r"solidity|soldity",
    "firebase": r"firebase", "supabase": r"supabase", "prisma": r"prisma", "webrtc": r"webrtc", "unity": r"\bunity\b",
}
_TECH_RX = {k: re.compile(v, re.I) for k, v in TECH_TERMS.items()}

# businesses whose product is not software (matched on name + blurb)
NON_SOFTWARE_RX = re.compile(
    r"\b(moving (company|services?)|movers?\b|relocation services|auto (transport|shipping)|car shipping|freight|"
    r"trucking|logistics (and \w+ )?(company|services|brokerage|broker|provider)|freight broker\w*|"
    r"transport(ation)? (company|services?|solutions)|real estate (agency|agents?|brokerage|company|firm|investment\w*)|"
    r"realty|realtors?|property management company|mortgage (broker\w*|lender)|cleaning (company|services?)|"
    r"janitorial|maid service|insurance (agency|sales|brokers?|brokerage|agents?)|staffing agency|"
    r"recruit(ing|ment) agency|placement|law firm|legal services|call cent(er|re)s?|lead generation|travel agency|"
    r"tour operator|roofing|plumbing|landscaping|home services)", re.I)

# words that say the company makes software (user list 2026-11-30: software, SaaS, platform, API, developer tools,
# open source, app, cloud, "or similar")
SOFTWARE_SIGNAL_RX = re.compile(
    r"\b(software|saas|paas|platforms?|apis?|sdks?|developers?|developer tools?|dev ?tools|open[- ]source|"
    r"free software|apps?|applications?|web ?apps?|mobile apps?|cloud(-based|-native)?|web(site)?s?|online (tools?|"
    r"platform|service|learning|courses?)|e-?learning|browser engines?|kernel|databases?|chatbots?|automation|"
    r"machine learning|artificial intelligence|ai|data (mining|science|platform|engineering)|analytics|"
    r"dashboards?|programming|tech(nology)? company|digital products?|devops|hosting|serverless|cybersecurity|"
    r"endpoint protection)\b", re.I)


def tech_terms(tech_list: list[str], tech_text: str) -> list[str]:
    text = " ".join([" , ".join(tech_list or []), tech_text or ""])
    return [k for k, rx in _TECH_RX.items() if rx.search(text)]


def non_software_industry(name: str, description: str) -> str | None:
    """The matched industry phrase when the name/blurb describes a non-software business, else None."""
    m = NON_SOFTWARE_RX.search(f"{name} . {description}")
    return m.group(0).lower() if m else None


def software_signal(rec: dict) -> str | None:
    """The first software word in the blurb / technologies, else None."""
    text = " . ".join([rec.get("description") or "", " , ".join(rec.get("tech") or []), rec.get("tech_text") or ""])
    m = SOFTWARE_SIGNAL_RX.search(text)
    return m.group(0).lower() if m else None


def software_check(rec: dict, min_tech_terms: int = 2, origins: list[str] | tuple = (),
                   has_kept_job: bool = False) -> str | None:
    """None if the company counts as software, else the reason it is removed."""
    ind = non_software_industry(rec.get("name") or "", rec.get("description") or "")
    if ind:
        return f"non-software industry ('{ind}')"
    if "yc" in origins or has_kept_job or software_signal(rec):
        return None
    terms = tech_terms(rec.get("tech") or [], rec.get("tech_text") or "")
    if len(terms) >= min_tech_terms:
        return None
    return (f"no software signal (not YC, no kept job, no software words, {len(terms)} technolog"
            f"{'y' if len(terms) == 1 else 'ies'} listed" + (f": {terms[0]}" if terms else "") + ")")


def is_tech_field(profile: dict) -> bool:
    """profile.field.tech (set by onboarding): true for software / IT / data work. Only then the tech-company lists
    (remoteintech, YC), Hacker News and the 'is it a software company' check are used."""
    return bool((profile.get("field") or {}).get("tech"))


def field_check(rec: dict, profile: dict) -> str | None:
    """Non-tech fields: a company is removed only when its name/blurb contains one of the user's
    profile.company_exclude_words (e.g. 'staffing agency'). None = keep."""
    words = [str(w).strip() for w in profile.get("company_exclude_words") or [] if str(w).strip()]
    if not words:
        return None
    m = re.search(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b",
                  f"{rec.get('name') or ''} . {rec.get('description') or ''}", re.I)
    return f"excluded industry ('{m.group(0).lower()}')" if m else None
