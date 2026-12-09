"""Location scope, drop rules and 0-100 scoring against the user's profile (config/profile.yaml).

Everything location-related is judged from the user's HOME (profile `home`, `work_rights`, `work_modes`,
`onsite_places`), so the same rules work for a developer in Tunis, an accountant in Lyon or a student in Toronto:
  worldwide            anywhere / worldwide                                         kept (remote users)
  emea / africa        an inclusive region that contains home (home.regions)        kept (remote users)
  europe_tz            "European time zones / CET +-3h" and home is UTC-1..UTC+3     kept (remote users)
  eligible             remote but limited to places the user may work (home country/city, work_rights, regions
                       such as eu / us / latam listed in home.regions)              kept (remote users)
  local                on-site / hybrid in one of profile.onsite_places              kept (on-site/hybrid users)
  us_only              US-only and the user is not in the US                         dropped
  country_restricted   limited to other places ('Remote, Germany only')             kept only if contractors are
                       accepted, else status 'review' (exports/country_restricted.csv)
  onsite               on-site / hybrid somewhere else (or the user wants remote only) dropped
  unknown              region not stated                                             kept only if score >= 70
search_for (profile): jobs -> internships dropped; internships -> only internships kept; both -> both kept.
"""
from __future__ import annotations

import csv
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import config
from .sources.base import build_exclude_rx, build_role_terms, is_relevant_job

log = logging.getLogger(__name__)

KEEP_SCOPES_DEFAULT = ("worldwide", "emea", "africa", "europe_tz")

# ------------------------------------------------------------------ vocabulary

US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware", "florida",
    "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska",
    "nevada", "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming",
}
US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}
US_CITIES = r"san francisco|\bsf\b|bay area|new york|\bnyc\b|seattle|boston|austin|chicago|los angeles|\bla\b|denver|" \
            r"atlanta|miami|dallas|houston|portland|san diego|san jose|palo alto|mountain view|menlo park|" \
            r"jersey city|philadelphia|washington,? d\.?c|pittsburgh|salt lake|raleigh|nashville|phoenix"

# Country / region / city names that, when they are the ONLY location given, restrict eligibility. Places you may
# work in (profile home / work_rights / regions) are checked BEFORE this list, so they never count as restricted.
RESTRICTED_PLACES = (
    r"europe|european union|\beu\b|\beea\b|\buk\b|united kingdom|england|scotland|ireland|germany|deutschland|"
    r"\bdach\b|austria|switzerland|france|spain|portugal|italy|netherlands|belgium|luxembourg|poland|"
    r"czech|slovakia|hungary|romania|bulgaria|greece|croatia|serbia|slovenia|estonia|latvia|lithuania|"
    r"finland|sweden|norway|denmark|iceland|nordics?|baltics?|ukraine|turkey|israel|"
    r"canada|mexico|brazil|argentina|colombia|chile|peru|latam|latin america|south america|north america|"
    r"americas|india|pakistan|bangladesh|philippines|vietnam|indonesia|malaysia|singapore|thailand|japan|"
    r"korea|china|taiwan|hong kong|australia|new zealand|apac|asia|south africa|nigeria|kenya|egypt|"
    r"uae|dubai|saudi|qatar|berlin|munich|hamburg|frankfurt|cologne|london|paris|amsterdam|madrid|barcelona|"
    r"lisbon|warsaw|prague|vienna|zurich|stockholm|copenhagen|dublin|toronto|vancouver|montreal|bangalore|"
    r"bengaluru|sydney|melbourne|tunisia|morocco|algeria|ghana|lagos|nairobi|cairo"
)
_RESTRICTED_RX = re.compile(rf"(?<![a-z])(?:{RESTRICTED_PLACES})(?![a-z])", re.I)

_WORLDWIDE_RX = re.compile(
    r"anywhere(?! in (?:the )?(?:us|usa|u\.s|united states|europe|eu|uk|canada|latam|americas|india))|"
    r"world[- ]?wide|globally|\bglobal\b|any (?:time ?zone|location|country)|all countries|"
    r"international(?:ly)?|location[- ]independent|remote[- ]first,? global|work from anywhere",
    re.I,
)
_EMEA_RX = re.compile(r"\bemea\b|europe,? (?:the )?middle east,? (?:and|&) africa|\bmena\b|middle east", re.I)
_AFRICA_RX = re.compile(r"\bafrica\b|north africa|maghreb", re.I)
_AFRICA_EXCL_RX = re.compile(r"south africa\w*", re.I)
_EUROPE_TZ_RX = re.compile(
    r"europe(?:an)? time ?zones?|european time|\beu time ?zones?|\bcet\b|\bcest\b|central european|"
    r"(?:utc|gmt)\s*(?:\+|plus)\s*1\b|(?:\+|-|±|\+/-)\s*\d+\s*h(?:ours?)? (?:of|from|around) (?:cet|utc|gmt)|"
    r"overlap(?:ping)? with (?:cet|european)|(?:cet|utc|gmt)\s*(?:±|\+/-)\s*\d",
    re.I,
)
_HYBRID_ONSITE_RX = re.compile(r"\bhybrid\b|\bon-?site\b|\bin[- ]office\b|\bin[- ]person\b|\boffice[- ]based\b|"
                               r"\brelocat(?:e|ion)\b", re.I)
_REMOTE_RX = re.compile(r"\bremote(?:ly)?\b|work from home|wfh|homeoffice|home office|distributed|telecommute|"
                        r"anywhere|worldwide", re.I)

_US_STRONG_RX = re.compile(
    r"\bus[- ]?only\b|\busa[- ]?only\b|\bu\.s\.?(?:a\.?)?[- ]only\b|united states only|"
    r"\((?:us|usa|u\.s\.?|united states)(?:[ ,/&]+(?:only|citizens?|residents?|based|timezones?))?\)|"
    r"\b(?:us|u\.s\.?|usa)[- ]based\b|\b(?:us|u\.s\.?) citizen(?:ship)?\b|\bus work authori[sz]ation\b|"
    r"\b(?:us|u\.s\.?|usa) (?:residents?|persons?|employees)\b|"
    r"(?:authori[sz]ed|eligible|legally able) to work in the (?:us|u\.s\.?|usa|united states)|"
    r"\bremote[- ](?:us|usa|u\.s\.?)\b|\b(?:us|usa)[- ]remote\b|\bremote,? (?:us|usa|united states)\b|"
    r"\bunited states\b|(?-i:\bUSA?\b|\bU\.S\.(?:A\.)?)|\bus/canada\b|\bus & canada\b",
    re.I,
)
_US_TZ_RX = re.compile(
    r"\b(?:est|edt|pst|pdt|cst|cdt|mst|et|pt|ct)\b(?: ?(?:hours|time|timezone|overlap|business hours))|"
    r"\b(?:eastern|pacific|central|mountain) (?:time|standard time|hours)\b|"
    r"\b(?:us|usa|u\.s\.?|north american?|americas?) time ?zones?\b|"
    r"(?:est|pst|et|pt)[- ](?:hours|aligned|overlap)",
    re.I,
)
_TZ_RANGE_RX = re.compile(
    r"(?:utc|gmt)\s*([+-−]\s*\d{1,2}(?::\d{2})?)\s*(?:to|-|–|/|and|through)\s*(?:utc|gmt)?\s*([+-−]\s*\d{1,2}(?::\d{2})?)",
    re.I,
)

# description-level restriction phrases (stronger evidence needed than in the location field)
_DESC_US_ONLY_RX = re.compile(
    r"(?:must|need to|required to) (?:be )?(?:currently )?(?:based|located|living|reside|residing) in the "
    r"(?:us|u\.s\.?|usa|united states)|"
    r"(?:only|exclusively) (?:open to|accepting|considering|hiring) (?:candidates|applicants|people) "
    r"(?:based |located |residing )?in the (?:us|u\.s\.?|usa|united states)|"
    r"(?:us|u\.s\.?|usa)[- ]based candidates only|this (?:role|position) is (?:only )?open to (?:us|u\.s\.?) |"
    r"must be (?:a )?(?:us|u\.s\.?) citizen|requires? (?:us|u\.s\.?) citizenship|security clearance",
    re.I,
)
_DESC_COUNTRY_ONLY_RX = re.compile(
    r"(?:must|need to|required to) (?:be )?(?:currently )?(?:based|located|living|reside|residing) in "
    r"(?:the )?(?P<place>[A-Z][\w ]{2,30}?)(?:[.,;)]| or | and |$)|"
    r"(?P<eu>eu|eea|european union) (?:residents?|citizens?|work (?:permit|authori[sz]ation)) (?:only|required)|"
    r"right to work in the (?P<rtw>uk|eu|european union|netherlands|germany)",
    re.I,
)
_DESC_WORLDWIDE_RX = re.compile(
    r"work from anywhere|anywhere in the world|hire (?:globally|anywhere|worldwide)|"
    r"fully remote,? (?:worldwide|globally|anywhere)|we are a (?:fully )?distributed team across \d+ countries",
    re.I,
)


@dataclass
class ScopeResult:
    scope: str
    reason: str


REGION_PLACES = {     # region code in profile home.regions -> place words that then count as "you may work there"
    "eu": ["eu", "european union", "eea", "europe", "european economic area"],
    "europe": ["europe", "eu", "european union", "eea"],
    "uk": ["uk", "united kingdom", "england", "scotland", "wales"],
    "dach": ["dach", "germany", "deutschland", "austria", "switzerland"],
    "nordics": ["nordics", "nordic", "sweden", "norway", "denmark", "finland", "iceland"],
    "us": ["us", "usa", "united states", "north america", "americas"],
    "north_america": ["north america", "americas", "us", "usa", "united states", "canada"],
    "americas": ["americas", "north america", "latam", "latin america", "south america"],
    "latam": ["latam", "latin america", "south america"],
    "apac": ["apac", "asia", "asia pacific", "asia-pacific"],
    "asia": ["asia", "apac"],
    "mena": ["mena", "middle east"],
    "middle_east": ["middle east", "mena"],
    "africa": ["africa"],
    "emea": ["emea"],
}


@dataclass(frozen=True)
class Home:
    """Where the user is and where they may work (built from profile.yaml by home_from_profile)."""
    country: str = ""                       # 'Tunisia' (as written in English)
    utc_offset: float = 0.0
    regions: frozenset = frozenset()        # emea, africa, eu, us, latam, apac, ...
    eligible: tuple = ()                    # lower-case place words: remote jobs limited to these are fine
    onsite: tuple = ()                      # lower-case places accepted for on-site / hybrid work
    modes: frozenset = frozenset({"remote"})

    @property
    def in_us(self) -> bool:
        return bool({"us", "north_america"} & self.regions)

    @property
    def in_americas(self) -> bool:
        return self.in_us or bool({"americas", "latam"} & self.regions) or self.utc_offset <= -3

    @property
    def european_tz(self) -> bool:
        return -1 <= self.utc_offset <= 3


def home_from_profile(profile: dict[str, Any]) -> Home:
    h = profile.get("home") or {}
    regions = frozenset(str(r).lower() for r in h.get("regions") or [])
    places = [h.get("country"), h.get("city"), h.get("country_code") if len(str(h.get("country_code") or "")) > 2 else None]
    places += list(profile.get("work_rights") or [])
    for r in regions:
        places += REGION_PLACES.get(r, [r])
    onsite = [str(x) for x in profile.get("onsite_places") or []]
    modes = frozenset(str(m).lower() for m in profile.get("work_modes") or ["remote"])
    clean = lambda xs: tuple(dict.fromkeys(str(x).strip().lower() for x in xs if x and str(x).strip()))
    return Home(country=str(h.get("country") or ""), utc_offset=float(h.get("utc_offset") or 0), regions=regions,
                eligible=clean(places), onsite=clean(onsite), modes=modes)


def _place_rx(words: tuple) -> re.Pattern[str] | None:
    if not words:
        return None
    return re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) + r")(?![a-z])", re.I)


def _mentions(text: str, words: tuple) -> str | None:
    rx = _place_rx(words)
    m = rx.search(text) if rx else None
    return m.group(0) if m else None


def _tz_covers(text: str, offset: float) -> bool | None:
    """True/False when a UTC offset range is stated, None when none found."""
    m = _TZ_RANGE_RX.search(text)
    if not m:
        return None

    def off(s: str) -> float:
        s = s.replace("−", "-").replace(" ", "")
        sign = -1 if s.startswith("-") else 1
        hh, _, mm = s.lstrip("+-").partition(":")
        return sign * (int(hh) + (int(mm) / 60 if mm else 0))

    a, b = sorted((off(m.group(1)), off(m.group(2))))
    return a <= offset <= b


def _tz_range_is_americas(text: str) -> bool:
    m = _TZ_RANGE_RX.search(text)
    if not m:
        return False
    vals = [float(g.replace("−", "-").replace(" ", "").split(":")[0]) for g in m.groups()]
    return max(vals) <= -3


_AMBIGUOUS_CODES = {"IN", "OR", "ME", "OK", "HI", "DE", "LA", "ID", "CO", "PA", "SC", "AL", "MA", "MO", "NE"}


def _has_us_state(text: str) -> bool:
    """Full US state names, 'City, XX' with a US state code, or 2+ unambiguous state codes ('NY/CA/TX')."""
    low = text.lower()
    if any(re.search(rf"(?<![a-z]){re.escape(st)}(?![a-z])", low) for st in US_STATES - {"washington", "georgia"}):
        return True
    if re.search(r"washington,? d\.?c|\batlanta\b", low):
        return True
    for m in re.finditer(r"[A-Z][a-z]+(?: [A-Z][a-z]+)?,\s*([A-Z]{2})(?![A-Za-z])", text):
        if m.group(1) in US_STATE_CODES and m.group(1) not in {"DE"}:
            return True
    codes = [c for c in re.findall(r"(?<![A-Za-z])([A-Z]{2})(?![A-Za-z])", text)
             if c in US_STATE_CODES and c not in _AMBIGUOUS_CODES]
    return len(set(codes)) >= 2


def classify_location(text: str, home: Home) -> ScopeResult:
    """Classify the location field (plus title / HN first line) for this user. Order matters; see the tests."""
    t = (text or "").strip()
    if not t:
        return ScopeResult("unknown", "no location given")
    low = t.lower()
    has_remote = bool(_REMOTE_RX.search(t))
    worldwide = bool(_WORLDWIDE_RX.search(t))
    emea = bool(_EMEA_RX.search(t)) and bool({"emea", "mena", "middle_east"} & home.regions)
    africa = bool(_AFRICA_RX.search(_AFRICA_EXCL_RX.sub(" ", t))) and "africa" in home.regions
    eu_tz = bool(_EUROPE_TZ_RX.search(t))
    # 'South Africa' must not count as the region 'Africa' (unless you live there)
    eligible = _mentions(t if "south africa" in home.eligible else _AFRICA_EXCL_RX.sub(" ", t), home.eligible)
    inclusive = worldwide or emea or africa or (eu_tz and home.european_tz)
    onsite_words = bool(_HYBRID_ONSITE_RX.search(t))
    local = _mentions(t, home.onsite)
    wants_onsite = bool({"onsite", "hybrid"} & home.modes)

    # 1. on-site / hybrid with no remote option at all
    if onsite_words and not has_remote and not inclusive:
        hybrid = bool(re.search(r"\bhybrid\b", t, re.I))
        if local and ("onsite" in home.modes or (hybrid and "hybrid" in home.modes)):
            return ScopeResult("local", f"{'hybrid' if hybrid else 'on-site'} in {local}")
        return ScopeResult("onsite", "on-site/hybrid, no remote option" + (" (not one of your places)" if wants_onsite else ""))

    # 2. explicit timezone range
    covers = _tz_covers(t, home.utc_offset)
    if covers is False:
        if _tz_range_is_americas(t) and not home.in_americas:
            return ScopeResult("us_only", f"timezone range in the Americas, excludes UTC{home.utc_offset:+g}")
        return ScopeResult("country_restricted", f"timezone range excludes UTC{home.utc_offset:+g}")

    # 3. US working hours required (even if 'anywhere')
    if _US_TZ_RX.search(t) and not eu_tz:
        if home.in_americas:
            return ScopeResult("eligible", "US time zone hours (you are in the Americas)")
        return ScopeResult("us_only", "US timezone/hours required")

    # 4. US-only signals: '(US)', 'US only', states, US cities, citizenship ... unless an inclusive region is
    #    also offered ('USA, EMEA', 'US or Europe' -> handled below)
    us = bool(_US_STRONG_RX.search(t)) or _has_us_state(t) or bool(re.search(US_CITIES, low))
    if us and not inclusive:
        if home.in_us:
            return ScopeResult("eligible", "US (you are in the US)")
        if eligible:
            return ScopeResult("eligible", f"US or {eligible}")
        rest = re.sub(US_CITIES + r"|canada|north america|americas|mexico", " ", low)
        restricted_other = _RESTRICTED_RX.search(rest)
        if restricted_other and not re.search(r"only|citizen|authori", low):
            return ScopeResult("country_restricted", f"US + {restricted_other.group(0)} only")
        return ScopeResult("us_only", "US-only (explicit US / state / city / citizenship)")

    # 5. inclusive regions that contain home
    if covers is True or (eu_tz and home.european_tz):
        return ScopeResult("europe_tz" if eu_tz or home.european_tz else "eligible",
                           f"time zone / range includes UTC{home.utc_offset:+g}")
    if emea:
        return ScopeResult("emea", "EMEA")
    if africa:
        return ScopeResult("africa", "Africa")
    if worldwide:
        return ScopeResult("worldwide", "anywhere / worldwide")

    # 5b. an inclusive region that does NOT contain you ('Remote (EMEA)' for someone in Toronto)
    eligible_first = _mentions(t if "south africa" in home.eligible else _AFRICA_EXCL_RX.sub(" ", t), home.eligible)
    if not eligible_first:
        if _EMEA_RX.search(t):
            return ScopeResult("country_restricted", "EMEA (you are outside it)")
        if _AFRICA_RX.search(_AFRICA_EXCL_RX.sub(" ", t)):
            return ScopeResult("country_restricted", "Africa (you are outside it)")

    # 6. places: one you may work in -> eligible; a place you accept on-site and no remote wording -> local
    if local and not has_remote and wants_onsite:
        return ScopeResult("local", f"on-site in {local}")
    if eligible:
        return ScopeResult("eligible", f"limited to {eligible} (you can work there)")
    if eu_tz:
        return ScopeResult("country_restricted", f"European time zones (you are UTC{home.utc_offset:+g})")
    m = _RESTRICTED_RX.search(t)
    if m:
        return ScopeResult("country_restricted", f"limited to {m.group(0)}")

    # 6b. a bare place name with no remote wording ('Czechia', 'Oceania Only'): the job is tied to that place
    if not has_remote and len(t) <= 80:
        return ScopeResult("country_restricted", f"limited to '{t[:40]}'")

    # 7. remote but nothing else said
    if has_remote:
        return ScopeResult("unknown", "remote, region not stated")
    return ScopeResult("unknown", "location not recognised")


def classify_job(job: dict[str, Any], home: Home) -> ScopeResult:
    """Combine structured source data, the location text, the title and (weaker) description phrases."""
    extra = _json(job.get("extra"), {})
    source = job.get("source") or ""
    title = job.get("title") or ""

    # Himalayas: queried with the user's country code, and it gives structured restrictions.
    if source == "himalayas" and "location_restrictions" in extra:
        countries = extra.get("location_restrictions") or []
        tzs = extra.get("timezone_restrictions") or []
        ok = [c for c in countries if _mentions(c, home.eligible)]
        if countries and not ok:
            return ScopeResult("country_restricted", f"Himalayas: {home.country or 'your country'} not in allowed countries")
        if tzs and len(set(tzs)) < 24 and not (min(tzs) <= home.utc_offset <= max(tzs)):
            return ScopeResult("us_only" if max(tzs) <= -3 and not home.in_americas else "country_restricted",
                               f"Himalayas: timezone restriction excludes UTC{home.utc_offset:+g}")
        if not countries:
            if tzs and len(set(tzs)) < 24:
                return ScopeResult("europe_tz" if home.european_tz else "eligible",
                                   f"Himalayas: worldwide, timezone range includes UTC{home.utc_offset:+g}")
            return ScopeResult("worldwide", "Himalayas: no location restriction")
        if len(countries) > 120:
            return ScopeResult("worldwide", f"Himalayas: {len(countries)} countries incl. {ok[0]}")
        return ScopeResult("emea" if "emea" in home.regions and len(countries) > 10 else "eligible",
                           f"Himalayas: {ok[0]} explicitly allowed ({len(countries)} countries)")

    loc = job.get("location_text") or ""
    if source == "hn":
        loc = extra.get("first_line") or loc   # HN rule: judge REMOTE together with the rest of the line
    # WWR: a non-empty <country> list is the list of allowed countries ('Anywhere in the World' + 'India')
    if source == "wwr" and extra.get("country"):
        if not _mentions(extra["country"], home.eligible):
            return ScopeResult("country_restricted", f"WWR: only {extra['country'][:60]}")
    if source == "wwr" and extra.get("region"):
        loc = extra["region"] + (" " + extra.get("country", "") if extra.get("country") else "")

    # the title often carries location tags: 'Senior Engineer (US)', 'Backend Dev | Ireland | Remote'
    title_loc = ""
    if re.search(r"\((?:us|usa|uk|eu|emea|latam|canada|remote[^)]*)\)|\|", title, re.I) or \
            re.search(r"[-–]\s*(?:us|usa|uk|eu|emea|latam|remote)\b", title, re.I):
        title_loc = title
    res = classify_location(" | ".join(x for x in (loc, title_loc) if x), home)

    desc = (job.get("description") or "")[:4000]
    if res.scope in ("worldwide", "unknown", "emea", "europe_tz", "africa") and desc:
        if _DESC_US_ONLY_RX.search(desc) and not home.in_us:
            return ScopeResult("us_only", res.reason + "; description requires US location/citizenship")
        m = _DESC_COUNTRY_ONLY_RX.search(desc)
        if m and res.scope in ("unknown", "worldwide"):
            place = (m.group("place") or m.group("eu") or m.group("rtw") or "").strip()
            if place and not _mentions(place, home.eligible) and \
                    not re.search(r"africa|emea|anywhere|any|time ?zone|europe(?:an)? time", place, re.I):
                return ScopeResult("country_restricted", f"description requires being in {place}")
    if res.scope == "unknown" and desc:
        if _DESC_WORLDWIDE_RX.search(desc):
            return ScopeResult("worldwide", "description: work from anywhere")
        d = classify_location(desc[:1500], home) if re.search(r"\bemea\b|cet\b|european time", desc[:1500], re.I) else None
        if d and d.scope in ("emea", "europe_tz"):
            return ScopeResult(d.scope, "description: " + d.reason)
    if source == "arbeitnow" and res.scope == "unknown":
        if _mentions("germany dach", home.eligible):
            return ScopeResult("eligible", "Arbeitnow remote job without region: usually Germany (you can work there)")
        return ScopeResult("country_restricted", "Arbeitnow remote job without region: usually Germany/DACH only")
    return res


# ------------------------------------------------------------------ seniority, skills, pay, languages

_DROP_SENIORITY_RX = re.compile(r"\b(lead|staff|principal|head of|director|vp|vice president|chief|cto|cio|"
                                r"engineering manager|manager,? engineering|distinguished|fellow)\b", re.I)
_SENIOR_RX = re.compile(r"\b(senior|sr\.?|snr|expert|iii|iv)\b", re.I)
_JUNIOR_RX = re.compile(r"\b(junior|jr\.?|entry[- ]level|graduate|new grad|associate|early career|trainee)\b", re.I)
_INTERN_RX = re.compile(r"\b(intern(ship)?|praktikum|werkstudent|working student|stagiaire|alternance|"
                        r"stage (?:pfe|de fin d'[ée]tudes|d'[ée]t[ée])|pfe)\b|\[stage\b|\(stage\)", re.I)
_YEARS_RX = re.compile(r"(\d{1,2})\s*\+?\s*(?:-\s*\d{1,2}\s*)?(?:years?|yrs?)(?:'|’)?\s*(?:of\s+)?(?:professional\s+|"
                       r"relevant\s+|hands-on\s+|industry\s+|commercial\s+|production\s+)?(?:experience|exp\b)", re.I)
_CONTRACT_RX = re.compile(
    r"\bcontractors?\b|\bfreelanc\w*|\bb2b contract|\b1099\b|\bdeel\b|\boyster hr\b|\bremote\.com\b|"
    r"employer of record|\beor\b|\bcontract (?:role|position|basis|work|engagement|job|to hire|-to-hire)\b|"
    r"\bon a contract\b|\bcontract-to-hire\b|\bfixed[- ]term contract\b",
    re.I,
)
_OTHER_LANG_RX = re.compile(
    r"(?:fluent|fluency|native|proficient|proficiency|business[- ]level|c1|c2|excellent|strong)\s+(?:in\s+)?"
    r"(?:written and spoken\s+|spoken and written\s+)?(german|dutch|spanish|portuguese|italian|polish|swedish|"
    r"danish|norwegian|finnish|czech|japanese|korean|mandarin|chinese|hebrew|turkish|russian)\b|"
    r"\b(german|dutch|spanish|portuguese|italian|polish|swedish|japanese|hebrew)\s+(?:\(?c1|\(?c2|fluent|native|"
    r"is (?:a )?(?:must|required))|deutschkenntnisse|(?:fließend|sehr gute?n?|verhandlungssicher\w*)\s+deutsch",
    re.I,
)
_GERMAN_TEXT_RX = re.compile(r"\b(und|der|die|das|wir|sie|mit|für|bei|eine?n?|ist|auf|zu|von|nicht)\b", re.I)

FX_TO_EUR_DEFAULT = {"EUR": 1.0, "USD": 0.92, "GBP": 1.17, "CHF": 1.05, "CAD": 0.67, "AUD": 0.60, "INR": 0.011,
                     "PLN": 0.23, "SEK": 0.087, "NOK": 0.085, "DKK": 0.134, "BRL": 0.17, "MXN": 0.05}
PERIOD_TO_MONTH = {"year": 1 / 12, "month": 1.0, "week": 4.33, "day": 21.0, "hour": 160.0, "fortnight": 2.17}

# ambiguous skill names need stricter patterns than 'case-insensitive word'
# Ambiguous skill names need stricter patterns than 'case-insensitive word'. All patterns are compiled with
# re.I; '(?-i:...)' marks the parts that must match case-sensitively (e.g. 'Go', 'C', 'REST').
_SPECIAL_SKILL_PATTERNS = {
    "Go": [r"\bgolang\b",
           r"(?<![\w.-])(?-i:Go)(?=\s*(?:,|/|\)|\band\b|\bor\b|developer|engineer|services?|backend|microservices))",
           r"(?:\bin|\bwith|\busing|\b(?:python|java|rust|typescript|node(?:\.js)?|kotlin|ruby|scala),)\s+(?-i:Go)\b"
           r"(?!\s+(?:to|ahead|live|beyond|through|above|the|for|from|back|out|on)\b)"],
    "C": [r"(?<![\w+#.-])(?-i:C)(?=\s*(?:/C\+\+|,|\band\b|\bor\b|programming|language))(?![+#])",
          r"(?:\bin|,|/)\s*(?-i:C)(?![\w+#-])(?=\s*(?:,|\.|$|\band\b|\bor\b|/))"],
    "React": [r"\b(?-i:React)(?:\.js|JS)?\b(?!\s+native)", r"\breactjs\b"],
    "React Native": [r"\breact[- ]native\b"],
    "Express": [r"\b(?-i:Express)(?:\.js|JS)?\b(?!\s+(?:interest|your|yourself|ideas))", r"\bexpressjs\b|\bexpress\.js\b"],
    "Node.js": [r"\bnode\.?js\b", r"\b(?-i:Node)(?![\w-])(?!\s+(?:of|in|on))"],
    "REST APIs": [r"\b(?-i:REST)(?:ful)?\b", r"\brestful\b", r"\brest apis?\b"],
    "Git": [r"(?<![\w.-])(?-i:Git)(?![\w-])", r"(?<![\w.-])git(?![\w-])"],
    "TypeScript": [r"\btypescript\b", r"(?<![\w.])(?-i:TS)(?![\w])"],
    "JavaScript": [r"\bjavascript\b", r"(?<![\w.])(?-i:JS)(?![\w])", r"\bes6\b|\becmascript\b"],
    "Java": [r"\bjava\b(?!\s*script)"],
    "Spring Boot": [r"\bspring[- ]?boot\b", r"\bspring\b(?=.{0,40}(?:java|framework|kotlin|boot))"],
    "SQL": [r"(?<![\w-])sql(?![\w-])", r"\bpostgres(?:ql)?\b|\bmysql\b"],
    "CNNs": [r"\bcnns?\b|convolutional neural"],
    "Transformers": [r"\btransformers?\b(?=.{0,60}(?:model|architecture|attention|hugging|nlp|llm|bert|gpt|vision))",
                     r"\bhugging ?face transformers\b"],
    "deep learning": [r"\bdeep[- ]learning\b"],
}


def compile_skills(profile: dict[str, Any]) -> list[tuple[str, str, list[re.Pattern[str]]]]:
    """(name, group, patterns) for every confirmed skill in profile.yaml."""
    out = []
    for group, items in (profile.get("skills") or {}).items():
        for it in items:
            name = it["name"]
            if name in _SPECIAL_SKILL_PATTERNS:
                pats = [re.compile(p, re.I) for p in _SPECIAL_SKILL_PATTERNS[name]]
            else:
                words = [name] + [a for a in (it.get("aliases") or []) if len(a) > 2]
                pats = [re.compile(rf"(?<![\w.]){re.escape(w)}(?![\w])", re.I) for w in words]
            out.append((name, group, pats))
    return out


def match_skills(text: str, compiled) -> list[str]:
    return [name for name, _g, pats in compiled if any(p.search(text) for p in pats)]


def detect_seniority(title: str, extra: dict[str, Any], tags: list[str]) -> str:
    if _DROP_SENIORITY_RX.search(title):
        return "lead+"
    if _INTERN_RX.search(title):
        return "intern"
    if _JUNIOR_RX.search(title):
        return "junior"
    if _SENIOR_RX.search(title):
        return "senior"
    hints = " ".join([str(extra.get("job_level") or ""), " ".join(extra.get("seniority") or []), " ".join(tags)]).lower()
    if re.search(r"\b(director|executive|manager|lead)\b", hints):
        return "lead+" if not re.search(r"senior|mid", hints) else "senior"
    if re.search(r"entry|junior", hints):
        return "junior"
    if re.search(r"senior", hints):
        return "senior"
    return "mid"


def required_years(desc: str) -> int | None:
    vals = [int(m.group(1)) for m in _YEARS_RX.finditer(desc or "") if 0 < int(m.group(1)) <= 20]
    return min(vals) if vals else None


_SYM = {"$": "USD", "€": "EUR", "£": "GBP"}


def parse_salary_text(text: str) -> tuple[float | None, float | None, str | None, str | None]:
    """Best-effort parse of free-text salaries. Returns (min, max, currency, period) or Nones when unsure."""
    if not text:
        return None, None, None, None
    t = text.replace(",", "").replace("–", "-").replace("—", "-")
    cur = next((c for sym, c in _SYM.items() if sym in t), None)
    m = re.search(r"\b(USD|EUR|GBP|CHF|CAD|AUD)\b", t, re.I)
    cur = cur or (m.group(1).upper() if m else None)
    nums = []
    for n, k in re.findall(r"(\d+(?:\.\d+)?)\s*([kK])?", t):
        v = float(n) * (1000 if k else 1)
        if v >= 5:
            nums.append(v)
    if not cur or not nums:
        return None, None, None, None
    if re.search(r"/\s*h(?:ou)?r|per hour|hourly|an hour", t, re.I):
        period = "hour"
    elif re.search(r"/\s*mo(?:nth)?|per month|monthly", t, re.I):
        period = "month"
    elif re.search(r"/\s*day|per day|daily", t, re.I):
        period = "day"
    elif max(nums) >= 10000:
        period = "year"
    else:
        return None, None, None, None
    nums = nums[:2]
    return min(nums), max(nums), cur, period


def monthly_eur(job: dict[str, Any], fx: dict[str, float]) -> tuple[float | None, float | None]:
    if not job.get("salary_period") and job.get("salary"):
        lo, hi, c, per = parse_salary_text(job["salary"])
        if per:
            job = {**job, "salary_min": lo, "salary_max": hi, "salary_currency": c, "salary_period": per}
    period = job.get("salary_period")
    cur = (job.get("salary_currency") or "").upper()
    if not period or cur not in fx or period not in PERIOD_TO_MONTH:
        return None, None
    f = PERIOD_TO_MONTH[period] * fx[cur]
    lo, hi = job.get("salary_min"), job.get("salary_max")
    return (lo * f if lo else None), (hi * f if hi else None)


def user_languages(profile: dict[str, Any]) -> set[str]:
    return {str(l.get("name", "")).lower() for l in profile.get("languages") or [] if isinstance(l, dict)}


def needs_other_language(desc: str, title: str, spoken: set[str] | None = None) -> str | None:
    """A language the post requires that the user does not speak (profile.languages)."""
    spoken = spoken or set()
    m = _OTHER_LANG_RX.search(desc or "") or _OTHER_LANG_RX.search(title or "")
    if m:
        lang = (next((g for g in m.groups() if g), None) or "german").lower()
        if lang not in spoken:
            return lang
    if "german" not in spoken:
        words = re.findall(r"\w+", (desc or "")[:2000])
        if len(words) > 80 and len(_GERMAN_TEXT_RX.findall(" ".join(words))) / len(words) > 0.06:
            return "german (post written in German)"
    return None


def plus_languages(job: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    """profile.languages entries with `plus_signals` (e.g. French: [french, français, francophone]) that the post
    mentions: a small score bonus and an 'I'm also fluent in X' line for those companies."""
    text = f"{job.get('title') or ''} {(job.get('description') or '')[:6000]}"
    out = []
    for l in profile.get("languages") or []:
        sig = [str(x) for x in (l.get("plus_signals") or [])] if isinstance(l, dict) else []
        if sig and re.search(r"(?<![\w])(?:" + "|".join(re.escape(x) for x in sig) + r")(?![\w])", text, re.I):
            out.append(str(l["name"]))
    return out


def is_bonus_match(job: dict[str, Any], signals: list[str]) -> bool:
    """profile.bonus.signals: a special interest (e.g. audio/music) -> score bonus + the bonus line/link in emails."""
    head = f"{job.get('title', '')} {job.get('company', '')}".lower()
    body = (job.get("description") or "")[:2500].lower()
    rx = [re.compile(rf"(?<![a-z]){re.escape(s.lower())}(?![a-z])") for s in signals]
    return any(r.search(head) for r in rx) or sum(1 for r in rx if r.search(body)) >= 2


def contractor_ok(job: dict[str, Any]) -> bool:
    et = job.get("employment_type") or ""
    return "contract" in et or bool(_CONTRACT_RX.search((job.get("description") or "")[:6000]))


# ------------------------------------------------------------------ scoring

@dataclass
class Evaluation:
    scope: str
    scope_reason: str
    score: int
    reasons: list[str]
    matched_skills: list[str]
    seniority: str
    status: str                 # kept / review / dropped
    drop_reason: str | None
    flags: list[str] = field(default_factory=list)


_RELEVANCE_CACHE: dict[int, tuple[dict, list[str], Any]] = {}


def _relevance(profile: dict[str, Any]) -> tuple[list[str], Any]:
    """(role terms, exclude regex) per profile object. The object is kept in the entry and compared with `is`,
    so a new profile that happens to get a recycled id() never reuses another profile's rules."""
    hit = _RELEVANCE_CACHE.get(id(profile))
    if hit is None or hit[0] is not profile:
        hit = (profile, build_role_terms(profile), build_exclude_rx(profile))
        _RELEVANCE_CACHE[id(profile)] = hit
    return hit[1], hit[2]


def _role_terms(profile: dict[str, Any]) -> list[str]:
    return _relevance(profile)[0]


def _exclude_rx(profile: dict[str, Any]):
    return _relevance(profile)[1]


def _role_fit(title: str, profile: dict[str, Any]) -> tuple[int, str]:
    low = title.lower()
    for words in (profile.get("target_roles") or {}).values():
        for w in words:
            if re.search(rf"(?<![a-z]){re.escape(w.lower())}(?![a-z])", low):
                return 15, f"title matches target role '{w}'"
    if profile.get("match_uppercase_it") and re.search(r"(?<![A-Za-z])IT(?![A-Za-z])", title):   # 'IT Administrator'
        return 8, "adjacent role (IT)"
    for w in profile.get("adjacent_roles") or []:
        if re.search(rf"(?<![a-z]){re.escape(str(w).lower())}(?![a-z])", low):
            return 8, f"adjacent role '{w}'"
    for w in profile.get("generic_role_words") or []:
        if re.search(rf"(?<![a-z]){re.escape(str(w).lower())}(?![a-z])", low):
            return 8, f"generic title word '{w}'"
    return 3, "title is not a core target role"


def search_for(profile: dict[str, Any]) -> str:
    v = str(profile.get("search_for") or "jobs").lower()
    return v if v in ("jobs", "internships", "both") else "jobs"


def is_internship(job: dict[str, Any], seniority: str) -> bool:
    return seniority == "intern" or "internship" in (job.get("employment_type") or "")


def pay_floor_eur(profile: dict[str, Any], st: dict[str, Any], internship: bool) -> float:
    """Monthly floor in EUR from profile.pay_floor (or internship.pay_floor for internships). 0 = no floor."""
    f = st.get("filter", {})
    pf = ((profile.get("internship") or {}).get("pay_floor") if internship else None) or profile.get("pay_floor") or {}
    amount = float(pf.get("amount") or 0)
    if not amount:
        return 0.0
    fx = {**FX_TO_EUR_DEFAULT, **(f.get("fx_to_eur") or {})}
    cur = str(pf.get("currency") or "EUR").upper()
    return amount * fx.get(cur, 1.0) * PERIOD_TO_MONTH.get(str(pf.get("period") or "month"), 1.0)


def evaluate(job: dict[str, Any], profile: dict[str, Any], st: dict[str, Any], compiled_skills,
             home: Home | None = None) -> Evaluation:
    f = st.get("filter", {})
    home = home or home_from_profile(profile)
    extra = _json(job.get("extra"), {})
    tags = _json(job.get("tags"), [])
    title = job.get("title") or ""
    desc = job.get("description") or ""
    reasons: list[str] = []
    flags: list[str] = []
    want = search_for(profile)

    sc = classify_job(job, home)
    seniority = detect_seniority(title, extra, tags)
    intern = is_internship(job, seniority)

    # --- skills (0-40)
    title_sk = match_skills(title, compiled_skills)
    all_sk = match_skills(" ".join([title, " ".join(map(str, tags)), desc]), compiled_skills)
    body_only = [s for s in all_sk if s not in title_sk]
    skill_pts = min(40, 14 * len(title_sk) + 5 * len(body_only))
    reasons.append(f"skills +{skill_pts}: " + (", ".join(all_sk) if all_sk else "none of the confirmed skills found"))

    # --- role fit (0-15)
    role_pts, role_why = _role_fit(title, profile)
    reasons.append(f"role +{role_pts}: {role_why}")

    # --- seniority (0-15); internships score full marks when the user looks for internships
    sen_pts = {"junior": 15, "mid": 13, "senior": 15 - int(f.get("senior_score_penalty", 10)),
               "intern": 15 if want != "jobs" else 4, "lead+": 0}[seniority]
    yrs = required_years(desc)
    if yrs is not None and yrs >= 5:
        sen_pts -= 6
    elif yrs is not None and yrs >= 3:
        sen_pts -= 2
    sen_pts = max(0, sen_pts)
    reasons.append(f"seniority +{sen_pts}: {seniority}" + (f", asks {yrs}+ years" if yrs else ""))

    # --- salary (0-10)
    fx = {**FX_TO_EUR_DEFAULT, **(f.get("fx_to_eur") or {})}
    lo_m, hi_m = monthly_eur(job, fx)
    floor = pay_floor_eur(profile, st, intern)
    top = hi_m or lo_m
    if top is None:
        sal_pts, sal_why = 6, "salary not stated"
    elif floor and top < floor:
        sal_pts, sal_why = 0, f"pays ~{top:,.0f} EUR/month, below your floor"
    else:
        sal_pts, sal_why = 10, f"pays ~{top:,.0f} EUR/month (meets your floor)"
    reasons.append(f"salary +{sal_pts}: {sal_why}")

    # --- location fit (0-10)
    tz_pts = {"local": 10, "eligible": 10, "europe_tz": 10, "emea": 10, "africa": 10, "worldwide": 9,
              "country_restricted": 6, "unknown": 5}.get(sc.scope, 0)
    reasons.append(f"location +{tz_pts}: {sc.scope}")

    # --- contractors accepted (0-10)
    c_ok = contractor_ok(job)
    con_pts = 10 if c_ok else 5
    reasons.append(f"contract +{con_pts}: " + ("contractors/freelance/EOR mentioned" if c_ok else "employee role, contractor not mentioned"))

    score = skill_pts + role_pts + sen_pts + sal_pts + tz_pts + con_pts

    # --- bonuses / penalties
    bonus = profile.get("bonus") or {}
    if bonus.get("signals") and is_bonus_match(job, bonus.get("signals") or []):
        b = int(bonus.get("points", f.get("bonus_points", 10)))
        score += b
        flags.append("bonus")
        reasons.append(f"{bonus.get('label') or 'special interest'} +{b}")
    for lang in plus_languages(job, profile):
        score += 5
        flags.append(f"language:{lang.lower()}")
        reasons.append(f"{lang} mentioned +5 (you speak it)")
    lang = needs_other_language(desc, title, user_languages(profile))
    if lang:
        score -= 30
        flags.append("other_language_required")
        reasons.append(f"requires {lang} -30")
    score = max(0, min(100, score))

    # --- decision
    status, drop = "kept", None
    remote_ok = "remote" in home.modes
    keep_scopes = set(f.get("keep_scopes") or ("worldwide", "emea", "africa", "europe_tz", "eligible", "local"))
    drop_sen = re.compile(r"\b(" + "|".join(map(re.escape, (profile.get("seniority") or {}).get("drop") or [])) + r")\b", re.I) \
        if (profile.get("seniority") or {}).get("drop") else None
    if not is_relevant_job(title, _role_terms(profile), _exclude_rx(profile),
                           match_uppercase_it=bool(profile.get("match_uppercase_it"))):
        status, drop = "dropped", "not a target role"
    elif seniority == "lead+" or (drop_sen and drop_sen.search(title)):
        status, drop = "dropped", "seniority you excluded (lead/manager/...)"
    elif want == "jobs" and intern:
        status, drop = "dropped", "internship (you look for jobs)"
    elif want == "internships" and not intern:
        status, drop = "dropped", "not an internship (you look for internships)"
    elif top is not None and floor and top < floor:
        status, drop = "dropped", f"pay below your floor ({floor:.0f} EUR/month)"
    elif sc.scope in ("us_only", "onsite"):
        status, drop = "dropped", f"scope {sc.scope}"
    elif sc.scope != "local" and not remote_ok:
        status, drop = "dropped", "remote job (you only want on-site/hybrid)"
    elif sc.scope == "country_restricted":
        if c_ok:
            flags.append("country_restricted_contractor")
        elif lang:
            status, drop = "dropped", f"country-restricted and requires {lang}"
        else:
            if f.get("review_country_restricted", True):
                status, drop = "review", "country-restricted, contractor not mentioned"
            else:
                status, drop = "dropped", "country-restricted, contractor not mentioned (review disabled)"
    elif sc.scope == "unknown":
        if score >= int(f.get("unknown_scope_min_score", 70)):
            flags.append("unknown_scope")
        else:
            status, drop = "dropped", f"scope unknown and score {score} < {f.get('unknown_scope_min_score', 70)}"
    elif sc.scope not in keep_scopes:
        status, drop = "dropped", f"scope {sc.scope}"
    if intern:
        flags.append("internship")

    return Evaluation(sc.scope, sc.reason, score, reasons, all_sk, seniority, status, drop, flags)


# ------------------------------------------------------------------ runner

def _json(v: Any, default: Any) -> Any:
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v) if v else default
    except (TypeError, ValueError):
        return default


def run_filter(conn: sqlite3.Connection, refilter_all: bool = False) -> dict[str, Any]:
    profile, st = config.profile(), config.settings()
    compiled = compile_skills(profile)
    home = home_from_profile(profile)
    where = "description IS NOT NULL" if refilter_all else "filtered_at IS NULL"
    rows = conn.execute(f"SELECT * FROM jobs WHERE {where}").fetchall()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts: dict[str, int] = {}
    scopes: dict[str, int] = {}
    for r in rows:
        job = dict(r)
        ev = evaluate(job, profile, st, compiled, home)
        counts[ev.status] = counts.get(ev.status, 0) + 1
        scopes[ev.scope] = scopes.get(ev.scope, 0) + 1
        conn.execute(
            """UPDATE jobs SET remote_scope=?, scope_reason=?, score=?, score_reasons=?, matched_skills=?,
                   seniority=?, status=?, drop_reason=?, flags=?, filtered_at=?,
                   description = CASE WHEN ? = 'dropped' THEN NULL ELSE description END
               WHERE id=?""",
            (ev.scope, ev.scope_reason, ev.score, json.dumps(ev.reasons, ensure_ascii=False),
             json.dumps(ev.matched_skills), ev.seniority, ev.status, ev.drop_reason, json.dumps(ev.flags), now,
             ev.status, job["id"]),
        )
    conn.commit()
    n_export = export_country_restricted(conn)
    return {"processed": len(rows), "status": counts, "scopes": scopes, "review_exported": n_export}


def export_country_restricted(conn: sqlite3.Connection) -> int:
    path = config.EXPORTS_DIR / "country_restricted.csv"
    if not config.settings().get("filter", {}).get("review_country_restricted", True):
        if path.exists():
            path.unlink()      # review disabled: no file (avoid a stale list)
        return 0
    rows = conn.execute(
        """SELECT score, title, company, location_text, employment_type, scope_reason, source, url, posted_at
           FROM jobs WHERE status = 'review' ORDER BY score DESC, posted_at DESC"""
    ).fetchall()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["score", "title", "company", "location", "employment_type", "why_restricted", "source", "url", "posted_at"])
        for r in rows:
            w.writerow(list(r))
    return len(rows)


def export_dropped_sample(conn: sqlite3.Connection, n: int = 50, min_not_relevant: int = 20) -> int:
    """Random sample of dropped jobs (for the user to spot false drops), with >= min_not_relevant
    'not a target role' rows when available. Written to exports/dropped_sample.csv."""
    ns = conn.execute(
        "SELECT title, company, location_text, drop_reason, url, source FROM jobs "
        "WHERE status='dropped' AND drop_reason='not a target role' ORDER BY RANDOM() LIMIT ?", (min_not_relevant,)
    ).fetchall()
    rest = conn.execute(
        "SELECT title, company, location_text, drop_reason, url, source FROM jobs "
        "WHERE status='dropped' AND drop_reason!='not a target role' ORDER BY RANDOM() LIMIT ?", (n - len(ns),)
    ).fetchall()
    rows = list(ns) + list(rest)
    path = config.EXPORTS_DIR / "dropped_sample.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["title", "company", "location_text", "drop_reason", "url", "source"])
        for r in sorted(rows, key=lambda r: (r[3] or "", r[0] or "")):
            w.writerow(list(r))
    return len(rows)
