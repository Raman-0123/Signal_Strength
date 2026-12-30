"""Google AI POC finder — the manual research flow, automated.

For every company the job does exactly what a researcher does by hand:

1. Ask Google AI Mode a plain query: ``TTK Prestige Ltd senior marketing lead bangalore``.
2. Read the people the answer names ("Ankur Agarwal (DGM – Marketing): ...").
3. Take each person's LinkedIn link from the answer's sources. Google's citation
   chips are often attached to the wrong bullet, so links are matched to people
   by the name in the profile, never by position.
4. For anyone without a link, run follow-up searches for their LinkedIn profile.
5. Optionally add email + phone from ContactOut (``CONTACTOUT_API_KEY``).
"""

from __future__ import annotations

import argparse
import os
import re
import traceback
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable

import pandas as pd
import requests

from speedy_scraper.background_jobs import (
    JobHeartbeat,
    read_json,
    stop_requested,
    update_status,
    write_json,
)
from speedy_scraper.company_pocs import location_query_terms, person_lookup_queries
from speedy_scraper.company_profiles import company_name, load_company_profiles, resolve_company
from speedy_scraper.linkedin import linkedin_id, normalize_linkedin_url
from speedy_scraper.models import SearchResult
from speedy_scraper.parser import parse_profile_result
from speedy_scraper.pipeline import load_existing_people_keys, load_existing_urls
from speedy_scraper.sources import (
    GOOGLE_AI_MODE_SOURCE,
    AiModePerson,
    SearchSource,
    SourceError,
    build_sources,
    close_sources,
    configure_google_challenge_wait,
    parse_ai_mode_person_line,
)
from speedy_scraper.taxonomy import load_location_taxonomy, resolve_location
from speedy_scraper.text import clean_spaces, normalize_text, unique_terms

WORKFLOW = "ai_pocs"
MODULE = "speedy_scraper.ai_pocs"
DEFAULT_PHRASES = ("senior marketing lead",)
SUGGESTED_PHRASES = (
    "senior marketing lead",
    "CMO",
    "VP marketing",
    "brand head",
    "head of marketing",
    "head of digital marketing",
)
LOOKUP_SAME_BROWSER = GOOGLE_AI_MODE_SOURCE
MAX_RESULTS = 25
CONTACTOUT_URL = "https://api.contactout.com/v1/people/linkedin"

FOUND_IN_ANSWER = "LinkedIn link in Google answer"
FOUND_BY_LOOKUP = "Follow-up LinkedIn search"
NOT_FOUND = "Named by Google — LinkedIn not found"
CITED_ONLY = "Cited by Google (not named in answer)"

# Why a profile was kept out of the main table. They go to a separate
# "Rejected" table so the user can judge relevance and still reach out.
REJECTED_ALREADY_LISTED_URL = "Already in your lists (same LinkedIn)"
REJECTED_ALREADY_LISTED_NAME = "Already in your lists (same name + company)"
REJECTED_NAME_MISMATCH = "LinkedIn search hit — name didn't match"
# Strict filters (on by default): only real people, with a LinkedIn profile,
# confirmed in the target city, in a relevant role, reach the main table.
REJECTED_NOT_A_PERSON = "Not a person's name (answer text)"
REJECTED_NO_LINKEDIN = "No LinkedIn profile"
REJECTED_WRONG_PROFILE = "LinkedIn profile shows a different name"
REJECTED_OUTSIDE_LOCATION = "Location: outside the target city"
REJECTED_LOCATION_UNKNOWN = "Location: not found on LinkedIn"
REJECTED_LOCATION_ANSWER_ONLY = "Location: only Google's answer says so (not on LinkedIn)"
REJECTED_OTHER_COMPANY = "Company: LinkedIn shows a different company"
REJECTED_COMPANY_UNCONFIRMED = "Company: not confirmed on LinkedIn"
REJECTED_FORMER_ROLE = "Designation: former role"
REJECTED_IRRELEVANT_ROLE = "Designation: not the role you searched for"
STRICT_REASONS = (
    REJECTED_NOT_A_PERSON,
    REJECTED_NO_LINKEDIN,
    REJECTED_WRONG_PROFILE,
    REJECTED_OUTSIDE_LOCATION,
    REJECTED_LOCATION_UNKNOWN,
    REJECTED_LOCATION_ANSWER_ONLY,
    REJECTED_OTHER_COMPANY,
    REJECTED_COMPANY_UNCONFIRMED,
    REJECTED_FORMER_ROLE,
    REJECTED_IRRELEVANT_ROLE,
)
DEFAULT_STRICT = {
    "linkedin": True,  # must have a LinkedIn profile whose name matches
    "location": True,  # LinkedIn location must be in the job's city
    "answer_location_ok": False,  # accept the city from Google's answer if LinkedIn shows none
    "company": True,  # LinkedIn headline/snippet must show the company (or a known alias)
    "designation": True,  # role must match the searched phrases (function + seniority)
}
MAX_NEAR_MISSES_PER_PERSON = 3

COLUMNS = [
    "Name",
    "Designation",
    "Company",
    "LinkedIn URL",
    "Email",
    "Phone",
    "Location",
    "Location Source",
    "LinkedIn Headline",
    "Company Check",
    "Found Via",
    "Google Query",
    "AI Answer Snippet",
]
LOCATION_FROM_LINKEDIN = "LinkedIn profile"
LOCATION_FROM_ANSWER = "Google answer"
_LEGAL_SUFFIXES = {
    "ltd", "limited", "pvt", "private", "inc", "llc", "llp", "corp", "corporation",
    "co", "company", "plc", "gmbh", "india", "the", "and",
}
_BULLET = re.compile(r"^\s*(?:[•*·\-–]|\d+[.)])\s*")
_LOCATION_FIELD = re.compile(r"Location:\s*([^·|\n]{2,80})")
_COUNTRIES = (
    "India|United States|USA|United Kingdom|UK|Singapore|United Arab Emirates|UAE|Canada|"
    "Australia|Germany|France|Netherlands|Ireland|Italy|Spain|Japan|Malaysia|Philippines"
)
_PLACE_WORDS = r"[A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2}"
# LinkedIn's own location line: "Bangalore Urban, Karnataka, India", "Greater Bengaluru Area".
_LINKEDIN_PLACE = re.compile(
    rf"\b({_PLACE_WORDS}, {_PLACE_WORDS}, (?:{_COUNTRIES})|Greater {_PLACE_WORDS} Area)\b"
)
# "based in Bengaluru", "Based at TTK Prestige's HQ in Bengaluru", "based out of Pune".
_BASED_IN = re.compile(rf"\bbased (?:in|out of|at) (?:[^.;:()]*? in )?({_PLACE_WORDS})")


@dataclass
class AiPoc:
    name: str
    designation: str
    company: str
    linkedin_url: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    linkedin_headline: str = ""
    company_check: str = ""
    found_via: str = ""
    google_query: str = ""
    answer_snippet: str = ""
    location_source: str = ""
    linkedin_snippet: str = ""  # Google's snippet of the LinkedIn profile (for the company check)

    def key(self) -> str:
        return self.linkedin_url or f"{normalize_text(self.name)}|{normalize_text(self.company)}"

    def as_row(self) -> dict[str, str]:
        return dict(zip(COLUMNS, [
            self.name,
            self.designation,
            self.company,
            self.linkedin_url,
            self.email,
            self.phone,
            self.location,
            self.location_source,
            self.linkedin_headline,
            self.company_check,
            self.found_via,
            self.google_query,
            self.answer_snippet,
        ], strict=True))


REJECTED_COLUMNS = [
    "Reject Reason",
    "Name",
    "Designation",
    "Company",
    "LinkedIn URL",
    "Location",
    "Location Source",
    "LinkedIn Headline",
    "Searched For",
    "Company Check",
    "Found Via",
    "Google Query",
    "AI Answer Snippet",
]


@dataclass
class RejectedPoc(AiPoc):
    """A profile kept out of the main table, with the reason it was rejected."""

    reject_reason: str = ""
    searched_for: str = ""

    def as_row(self) -> dict[str, str]:
        return dict(zip(REJECTED_COLUMNS, [
            self.reject_reason,
            self.name,
            self.designation,
            self.company,
            self.linkedin_url,
            self.location,
            self.location_source,
            self.linkedin_headline,
            self.searched_for,
            self.company_check,
            self.found_via,
            self.google_query,
            self.answer_snippet,
        ], strict=True))


# --------------------------------------------------------------------------- queries


DEFAULT_TEMPLATE = "{company} {role} {location}"
RETRY_SUFFIX = "names and LinkedIn profiles"

# Words that start the role part of a typed query ("TTK Prestige Ltd | senior marketing lead | bangalore").
_ROLE_START_WORDS = {
    "senior", "sr", "top", "key", "chief", "head", "heads", "vp", "svp", "evp", "avp", "vice",
    "director", "directors", "lead", "leads", "leader", "leaders", "manager", "managers",
    "marketing", "brand", "branding", "communications", "growth", "digital", "gtm", "cmo", "cxo",
    "cxos", "ceo", "cto", "cio", "cfo", "coo", "chro", "cdo", "ciso", "hr", "sales", "president",
    "founder", "founders", "gm", "dgm", "agm", "product", "demand", "pr", "who", "list",
    "people", "executive", "executives", "leadership",
}


def refine_role_phrase(phrase: str) -> str:
    """"senior marketing leaders/heads" → "senior marketing leaders or heads";
    "senior marketing lead, head" → "senior marketing lead or head"."""
    text = clean_spaces(re.sub(r"\s*[/,;]\s*", " or ", str(phrase or "")))
    return re.sub(r"(?:\s+or)+\s*$", "", re.sub(r"(?:or\s+){2,}", "or ", text)).strip()


def _location_in_query(query: str) -> tuple[str, int, int]:
    """The city a typed query names (as typed) and its span, or ("", -1, -1)."""
    best = ("", -1, -1)
    for definition in load_location_taxonomy().values():
        for term in sorted(definition.terms, key=len, reverse=True):
            match = re.search(rf"(?<![\w]){re.escape(term)}(?![\w])", query, re.IGNORECASE)
            if match and (best[1] < 0 or match.start() < best[1]):
                best = (match.group(0), match.start(), match.end())
    return best


def _known_company_prefix(text: str) -> str:
    """Longest company name/alias from company_profiles.yaml that starts ``text``."""
    lowered = normalize_text(text)
    best = ""
    for name in load_company_profiles():
        if name and (lowered == name or lowered.startswith(name + " ")) and len(name) > len(best):
            best = name
    if not best:
        return ""
    words = len(best.split())
    return " ".join(clean_spaces(text).split()[:words])


def parse_custom_query(line: str, default_location: str = "") -> dict[str, str]:
    """Split a query typed by the user into what the checks need.

    ``TTK Prestige Ltd senior marketing lead bangalore`` →
    company "TTK Prestige Ltd", role "senior marketing lead", location "bangalore".
    ``[Lead School] head of marketing bangalore`` forces the company. The query
    itself goes to Google exactly as typed (brackets removed).
    """
    raw = clean_spaces(line)
    forced = re.match(r"^\[([^\]]+)\]\s*(.*)$", raw)
    query = clean_spaces(f"{forced.group(1)} {forced.group(2)}") if forced else raw
    place, start, end = _location_in_query(query)
    rest = clean_spaces(f"{query[:start]} {query[end:]}") if place else query
    rest = re.sub(r"\b(?:in|at|from|based)\s*$", "", rest, flags=re.IGNORECASE).strip()
    if forced:
        company = clean_spaces(forced.group(1))
    else:
        company = _known_company_prefix(rest)
        if not company:
            words = rest.split()
            cut = next(
                (i for i, w in enumerate(words) if normalize_text(w) in _ROLE_START_WORDS and i > 0),
                len(words),
            )
            company = " ".join(words[:cut])
    role = clean_spaces(rest[len(company):]) if rest.lower().startswith(company.lower()) else rest
    role = re.sub(r"^(?:of|at|in|for)\b\s*", "", role, flags=re.IGNORECASE)
    role = re.sub(r"\s+(?:in|at|from|based)$", "", role, flags=re.IGNORECASE)
    role = clean_spaces(re.sub(r"\b(?:linkedin|profiles?|names?|contacts?|details)\b", " ", role, flags=re.I))
    return {
        "query": query,
        "company": company,
        "phrase": role,
        "location": place or clean_spaces(default_location),
    }


def build_ai_queries(
    companies: list[str],
    phrases: list[str],
    location: str = "",
    template: str = DEFAULT_TEMPLATE,
) -> list[dict[str, str]]:
    """One Google query per company × role, from ``template`` (default
    ``{company} {role} {location}``). Role phrases are tidied first."""
    loc = clean_spaces(location)
    pattern = clean_spaces(template) or DEFAULT_TEMPLATE
    if "{company}" not in pattern:
        pattern = f"{{company}} {pattern}"
    tasks: list[dict[str, str]] = []
    seen: set[str] = set()
    for company in unique_terms([company_name(line) for line in companies if clean_spaces(line)]):
        for phrase in unique_terms(phrases) or list(DEFAULT_PHRASES):
            role = refine_role_phrase(phrase)
            query = clean_spaces(
                pattern.replace("{company}", company).replace("{role}", role).replace("{location}", loc)
            )
            if normalize_text(query) in seen:
                continue
            seen.add(normalize_text(query))
            tasks.append({"company": company, "phrase": role, "location": loc, "query": query})
    return tasks


def build_tasks(config: dict[str, Any]) -> list[dict[str, str]]:
    """The job's Google queries: the user's own lines, or company × role from the template."""
    location = str(config.get("location") or "")
    own = [clean_spaces(q) for q in config.get("queries") or [] if clean_spaces(q)]
    if own:
        tasks, seen = [], set()
        for line in own:
            task = parse_custom_query(line, location)
            if normalize_text(task["query"]) not in seen:
                seen.add(normalize_text(task["query"]))
                tasks.append(task)
        return tasks
    return build_ai_queries(
        list(config.get("companies") or []),
        list(config.get("phrases") or []),
        location,
        str(config.get("template") or DEFAULT_TEMPLATE),
    )


# --------------------------------------------------------------------------- answer parsing


def parse_answer_people(answer: str) -> list[AiModePerson]:
    """Every person the AI answer names with a title, in answer order.

    Handles long bullets ("Anil Gurnani (Chief Operating Officer): Based in
    Bengaluru, he oversees ...") by matching on the part before the first colon.
    """
    people: list[AiModePerson] = []
    seen: set[str] = set()
    for raw in str(answer or "").splitlines():
        line = clean_spaces(_BULLET.sub("", raw.replace("**", "")))
        if not line:
            continue
        heads = []
        if ": " in line[:200]:
            heads.append(line.split(": ", 1)[0])
        heads.append(line[:200])
        for head in heads:
            person = parse_ai_mode_person_line(head)
            if person is None or not looks_like_person_name(person.name):
                continue
            key = normalize_text(person.name)
            if key not in seen:
                seen.add(key)
                people.append(replace(person, context=line[:600]))
            break
    return people


def _name_tokens(name: str) -> list[str]:
    return [token for token in normalize_text(name).split() if token]


# Words that show a "name" is really answer text ("Reports To", "At Lenovo",
# "Official Careers Portal", "Stakeholder Management").
_NOT_NAME_WORDS = {
    "at", "to", "on", "in", "of", "for", "and", "with", "via", "by", "from", "the", "a", "an",
    "reports", "reporting", "stakeholder", "stakeholders", "management", "cross-functional",
    "cross", "collaboration", "official", "portal", "careers", "career", "jobs", "job", "hiring",
    "openings", "opening", "requisitions", "website", "page", "presence", "professional",
    "networks", "network", "summary", "background", "experience", "education", "skills",
    "highlights", "achievements", "responsibility", "scope", "mission", "vision", "approach",
    "tools", "platform", "community", "india", "bangalore", "bengaluru", "here", "this", "how",
    "what", "where", "when", "you", "your", "our", "their", "key", "focus", "leads", "lead",
    "head", "marketing", "brand", "team", "teams", "leadership", "role", "strategy", "global",
    "regional", "senior", "director", "manager", "officer", "chief", "president", "vice",
    "linkedin", "profile", "profiles", "contact", "note", "notes", "overview", "company",
    "office", "offices", "location", "based", "current", "former", "other", "major", "main",
}


def looks_like_person_name(name: str) -> bool:
    """True for "Sujay M. Singh", "Shashank U", "Nisanth PS"; False for answer text."""
    value = clean_spaces(re.sub(r"['’]s$", "", str(name or "")))
    if not value or len(value) > 50 or re.search(r"[:@/&|\d()]", value):
        return False
    tokens = value.split()
    if not 2 <= len(tokens) <= 5:
        return False
    if any(not token[0].isupper() for token in tokens):
        return False
    return not any(token.lower().strip(".,") in _NOT_NAME_WORDS for token in tokens)


def location_matches(value: str, place: str) -> bool:
    """Does a LinkedIn location ("Bangalore Urban, Karnataka, India") sit in ``place``?"""
    text = f" {normalize_text(value)} "
    if not text.strip() or not clean_spaces(place):
        return False
    wanted = {normalize_text(place), *(normalize_text(t) for t in resolve_location(place).terms)}
    # Neighbourhoods listed under the city ("Whitefield, Bengaluru") count too.
    for definition in load_location_taxonomy().values():
        terms = [normalize_text(t) for t in definition.terms]
        if any(f" {w} " in f" {t} " for t in terms for w in wanted if w):
            wanted.update(terms)
    return any(w and f" {w} " in text for w in wanted)


_FUNCTION_FAMILIES = {
    "marketing": (
        "marketing", "brand", "branding", "communications", "comms", "cmo", "growth",
        "demand generation", "demand gen", "gtm", "go-to-market", "go to market",
        "public relations", "pr", "advertising", "media", "content", "digital",
        "product marketing", "customer experience", "events", "corporate affairs",
    ),
    "sales": (
        "sales", "business development", "revenue", "cro", "commercial", "partnerships",
        "alliances", "channel",
    ),
    "technology": (
        "cio", "cto", "cdo", "ciso", "technology", "it", "information", "digital",
        "engineering", "data", "security", "infrastructure", "transformation",
    ),
    "hr": ("hr", "human resources", "people", "talent", "chro", "culture"),
    "finance": ("cfo", "finance", "financial", "treasury", "controller"),
}
_FAMILY_TRIGGERS = {
    "marketing": ("marketing", "brand", "cmo", "communications", "growth", "advertising", "pr"),
    "sales": ("sales", "revenue", "cro", "business development"),
    "technology": ("cio", "cto", "technology", "it head", "digital", "ciso", "cdo"),
    "hr": ("hr", "chro", "human resources", "people", "talent"),
    "finance": ("cfo", "finance"),
}
_SENIOR_ROLE = re.compile(
    r"\b(?:head|heads|lead|leader|director|vp|svp|evp|avp|vice[\s-]president|chief|c[a-z]{1,2}o|"
    r"president|gm|dgm|agm|general manager|country manager|principal|"
    r"partner|founder|co-founder|managing director|md)\b",
    re.IGNORECASE,
)
_MANAGER_ROLE = re.compile(r"\bmanager\b", re.IGNORECASE)
_SENIOR_MANAGER_ROLE = re.compile(r"\b(?:senior|sr)\b\.?[^|,;@]{0,40}?\bmanager\b", re.IGNORECASE)
_FORMER_ROLE = re.compile(r"^\W*(?:former|ex)\b|\bformerly\b|\(former|\bex-", re.IGNORECASE)


def _has_term(text: str, terms: tuple[str, ...]) -> bool:
    lowered = f" {normalize_text(text)} "
    return any(f" {normalize_text(term)} " in lowered for term in terms)


def designation_verdict(designation: str, headline: str, phrases: list[str]) -> str:
    """"" when the role fits the searched phrases, else the reject reason."""
    texts = [t for t in (clean_spaces(designation), _headline_role(headline)) if t]
    if not texts:
        return REJECTED_IRRELEVANT_ROLE
    if any(_FORMER_ROLE.search(t) for t in texts):
        return REJECTED_FORMER_ROLE
    wanted = " ".join(phrases)
    families = [f for f, triggers in _FAMILY_TRIGGERS.items() if _has_term(wanted, triggers)]
    function_terms = tuple(term for f in families for term in _FUNCTION_FAMILIES[f])
    # "senior marketing manager" → senior managers and up; "marketing manager" → any manager.
    allow_senior_manager = bool(re.search(r"\b(?:manager|senior|sr)\b", wanted, re.IGNORECASE))
    allow_manager = any(
        _MANAGER_ROLE.search(p) and not re.search(r"\b(?:senior|sr)\b", p, re.IGNORECASE)
        for p in phrases
    )
    for text in texts:
        if function_terms and not _has_term(text, function_terms):
            continue
        if (
            _SENIOR_ROLE.search(text)
            or (allow_senior_manager and _SENIOR_MANAGER_ROLE.search(text))
            or (allow_manager and _MANAGER_ROLE.search(text))
        ):
            return ""
    return REJECTED_IRRELEVANT_ROLE


def _headline_role(headline: str) -> str:
    """"Name - Senior Marketing Manager - Dell | LinkedIn" → the role part."""
    text = re.sub(r"\|\s*LinkedIn.*$", "", str(headline or ""), flags=re.IGNORECASE)
    parts = [p for p in re.split(r"\s[-–]\s", text) if p.strip()]
    return clean_spaces(" ".join(parts[1:]) if len(parts) > 1 else text)


_EX_EMPLOYER = re.compile(r"\b(?:ex|former|formerly|previously|past)\b[\s-]*(?:\w+\s+){0,4}$", re.IGNORECASE)


def company_verdict(poc: AiPoc, company: str) -> str:
    """"" when LinkedIn's own text names ``company`` (or an alias from
    company_profiles.yaml / ``Company | alias``) as the employer."""
    if not clean_spaces(company):
        return ""
    text = clean_spaces(f"{poc.linkedin_headline} {poc.linkedin_snippet}")
    text = re.sub(r"LinkedIn\s*(?:India|·)?", " ", text, flags=re.IGNORECASE)
    words = normalize_text(text).split()
    if len(words) < 2:
        return REJECTED_COMPANY_UNCONFIRMED
    for name in resolve_company(company).names:
        core = [t for t in normalize_text(name).split() if t not in _LEGAL_SUFFIXES]
        if not core:
            continue
        for i in range(len(words) - len(core) + 1):
            if words[i:i + len(core)] == core and not _EX_EMPLOYER.search(" ".join(words[max(0, i - 5):i])):
                return ""
    return REJECTED_OTHER_COMPANY


def strict_verdict(
    poc: AiPoc,
    settings: dict[str, Any],
    location: str,
    phrases: list[str],
    company: str = "",
) -> str:
    """"" when ``poc`` passes every enabled strict filter, else the first reject reason."""
    if poc.found_via != CITED_ONLY and not looks_like_person_name(poc.name):
        return REJECTED_NOT_A_PERSON
    if settings.get("linkedin", True):
        if not poc.linkedin_url:
            return REJECTED_NO_LINKEDIN
        if poc.company_check.startswith("Check — LinkedIn name"):
            return REJECTED_WRONG_PROFILE
    if settings.get("location", True) and clean_spaces(location):
        from_linkedin = poc.location_source != LOCATION_FROM_ANSWER
        if not poc.location:
            return REJECTED_LOCATION_UNKNOWN
        if not location_matches(poc.location, location):
            return REJECTED_OUTSIDE_LOCATION
        if not from_linkedin and not settings.get("answer_location_ok", False):
            return REJECTED_LOCATION_ANSWER_ONLY
    if settings.get("company", True) and poc.linkedin_url:
        verdict = company_verdict(poc, company or poc.company)
        if verdict:
            return verdict
    if settings.get("designation", True):
        verdict = designation_verdict(poc.designation, poc.linkedin_headline, phrases)
        if verdict:
            return verdict
    return ""


def task_lookup(config: dict[str, Any], tasks: list[dict[str, str]] | None = None) -> Callable[[AiPoc], dict[str, Any]]:
    """For a POC: the company, city and role phrases of the query (or queries) that found it."""
    tasks = tasks if tasks is not None else build_tasks(config)
    by_query: dict[str, dict[str, str]] = {}
    phrases_by_company: dict[str, list[str]] = {}
    for task in tasks:
        by_query[normalize_text(task["query"])] = task
        by_query[normalize_text(f"{task['query']} {RETRY_SUFFIX}")] = task
        if task.get("phrase"):
            phrases_by_company.setdefault(normalize_text(task["company"]), []).append(task["phrase"])
    fallback_phrases = list(config.get("phrases") or []) or list(DEFAULT_PHRASES)
    fallback_location = str(config.get("location") or "")

    def lookup(poc: AiPoc) -> dict[str, Any]:
        task = by_query.get(normalize_text(poc.google_query))
        company = task["company"] if task else poc.company
        return {
            "company": company,
            "location": (task or {}).get("location") or fallback_location,
            # Every role asked for this company counts (a manager found by the
            # "head" query still passes if you also searched "senior manager").
            "phrases": phrases_by_company.get(normalize_text(company)) or fallback_phrases,
        }

    return lookup


def strict_settings(config: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULT_STRICT, **(config.get("strict") or {})}


def apply_strict_filters(
    pocs: dict[str, AiPoc],
    rejected: dict[str, RejectedPoc],
    config: dict[str, Any],
    tasks: list[dict[str, str]] | None = None,
) -> None:
    """Move every POC that fails a strict filter into ``rejected`` (in place)."""
    settings = strict_settings(config)
    context_for = task_lookup(config, tasks)
    for key in list(pocs):
        poc = pocs[key]
        if poc.found_via == CITED_ONLY and poc.linkedin_url and not looks_like_person_name(poc.name):
            # Cited link whose chip text was answer prose: name it from the URL instead.
            poc = pocs[key] = replace(poc, name=_name_from_link(poc.linkedin_url, ""))
        ctx = context_for(poc)
        reason = strict_verdict(poc, settings, ctx["location"], ctx["phrases"], ctx["company"])
        if reason:
            del pocs[key]
            rejected.setdefault(key, RejectedPoc(**_poc_fields(poc), reject_reason=reason))


def _poc_fields(poc: AiPoc) -> dict[str, Any]:
    return {f: getattr(poc, f) for f in AiPoc.__dataclass_fields__}


def refilter_job(job_dir: Path | str, strict: dict[str, Any] | None = None) -> tuple[int, int]:
    """Re-run the strict filters on a saved job (no searching). Returns (kept, rejected)."""
    path = Path(job_dir)
    config_path = path / "config.json"
    config: dict[str, Any] = read_json(config_path, default={}) or {}
    if strict is not None:
        config["strict"] = {**DEFAULT_STRICT, **strict}
        write_json(config_path, config)
    pocs = {poc.key(): _with_location(poc) for poc in load_ai_pocs(path)}
    rejected: dict[str, RejectedPoc] = {}
    for r in load_rejected_pocs(path):
        if r.reject_reason in STRICT_REASONS:  # give it another chance under the new settings
            pocs.setdefault(r.key(), _with_location(AiPoc(**_poc_fields(r))))
        else:
            rejected[r.key()] = r
    apply_strict_filters(pocs, rejected, config, load_tasks(path, config))
    final_rejected = _save(path, pocs, None, rejected)
    write_ai_poc_exports(list(pocs.values()), path / "AI_POCs")
    write_rejected_exports(final_rejected, path / "AI_POCs_Rejected")
    update_status(path, found=len(pocs))
    return len(pocs), len(final_rejected)


def load_tasks(job_dir: Path | str, config: dict[str, Any]) -> list[dict[str, str]]:
    saved = read_json(Path(job_dir) / "tasks.json", default=None)
    return saved if isinstance(saved, list) else build_tasks(config)


def link_matches_person(url: str, anchor_text: str, name: str) -> bool:
    """True when a LinkedIn link belongs to ``name`` (by URL slug or link text)."""
    tokens = _name_tokens(name)
    if len(tokens) < 2:
        return False
    first, last = tokens[0], tokens[-1]
    slug = linkedin_id(url).lower()
    slug_tokens = set(re.split(r"[^a-z]+", slug))
    slug_flat = re.sub(r"[^a-z]", "", slug)
    if first in slug_tokens and last in slug_tokens:
        return True
    if len(first + last) >= 7 and slug_flat.startswith(first + last):
        return True
    # Link text such as "Yashkumar Sotta - Head Retail Marketing | LinkedIn" or a
    # truncated chip "LinkedIn India · Ankur Aga…".
    text_tokens = _name_tokens(re.sub(r"(?:\.\.\.|…)", " ", str(anchor_text or "")))
    if first not in text_tokens:
        return False
    if last in text_tokens:
        return True
    tail = text_tokens[text_tokens.index(first) + 1:]
    return bool(tail) and len(tail[0]) >= 3 and last.startswith(tail[0])


def company_check(requested: str, text: str) -> str:
    core = [t for t in normalize_text(requested).split() if t not in _LEGAL_SUFFIXES]
    if not core:
        return ""
    haystack = set(normalize_text(text).split())
    return "Matches" if all(token in haystack for token in core) else "Check company"


def _known_place(text: str) -> str:
    """First known city mentioned in ``text``, spelled as written ("Gurugram")."""
    best: tuple[int, str] | None = None
    for definition in load_location_taxonomy().values():
        for term in definition.terms:
            match = re.search(rf"(?<![\w]){re.escape(term)}(?![\w])", text, re.IGNORECASE)
            if match and (best is None or match.start() < best[0]):
                best = (match.start(), match.group(0))
    return best[1] if best else ""


def _profile_location(hit: SearchResult) -> str:
    """Location from a LinkedIn search snippet ("Location: Bengaluru · 500+ connections")."""
    for text in (hit.body, hit.title):
        match = _LOCATION_FIELD.search(str(text or ""))
        if match:
            # "Location: Charlotte. View Dawn's profile" → "Charlotte"
            return clean_spaces(re.split(r"\.\s", match.group(1))[0]).strip(" .,")
    for text in (hit.body, hit.title):
        match = _LINKEDIN_PLACE.search(str(text or ""))
        if match:
            return clean_spaces(match.group(1))
    return _known_place(f"{hit.body} {hit.title}")


def location_from_answer(snippet: str) -> str:
    """Where Google's answer line says the person is based, or ""."""
    text = clean_spaces(snippet)
    if not text:
        return ""
    match = _LOCATION_FIELD.search(text)
    if match:
        return clean_spaces(match.group(1)).strip(" .,()")
    match = _LINKEDIN_PLACE.search(text)
    if match:
        return clean_spaces(match.group(1))
    known = _known_place(text)
    if known:
        return known
    match = _BASED_IN.search(text)
    return clean_spaces(match.group(1)) if match else ""


def _with_location(poc: AiPoc) -> AiPoc:
    """Fill location from Google's answer when nothing better is known yet."""
    if poc.location:
        return poc if poc.location_source else replace(poc, location_source=LOCATION_FROM_LINKEDIN)
    place = location_from_answer(poc.answer_snippet)
    return replace(poc, location=place, location_source=LOCATION_FROM_ANSWER) if place else poc


def _name_from_link(url: str, anchor_text: str) -> str:
    candidate = parse_profile_result(SearchResult(title=anchor_text, body="", href=url, source="", query=""))
    name = clean_spaces(candidate.name if candidate else "")
    if name and "linkedin" not in name.lower() and "…" not in name and looks_like_person_name(name):
        return name
    parts = [p for p in linkedin_id(url).split("-") if p.isalpha()]
    return " ".join(p.capitalize() for p in parts[:3])


# --------------------------------------------------------------------------- contact enrichment

Enricher = Callable[[str], tuple[str, str]]


class EnrichmentStopped(RuntimeError):
    """The contact provider refused further lookups (bad key, no credits, rate limit)."""


def contactout_enricher(api_key: str, *, timeout: int = 30) -> Enricher:
    """Email + phone for a LinkedIn URL via ContactOut's people/linkedin endpoint."""

    def enrich(linkedin_url: str) -> tuple[str, str]:
        response = requests.get(
            CONTACTOUT_URL,
            params={"profile": linkedin_url, "include_phone": "true"},
            headers={"authorization": "basic", "token": api_key},
            timeout=timeout,
        )
        if response.status_code in {401, 402, 403, 429}:
            raise EnrichmentStopped(f"ContactOut stopped lookups (HTTP {response.status_code})")
        if response.status_code == 404:
            return "", ""
        response.raise_for_status()
        profile = (response.json() or {}).get("profile") or {}
        emails = unique_terms([
            *_strings(profile.get("work_email")),
            *_strings(profile.get("email")),
            *_strings(profile.get("personal_email")),
        ])
        phones = unique_terms(_strings(profile.get("phone")))
        return ", ".join(emails), ", ".join(phones)

    return enrich


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item or "").strip()]
    return []


# --------------------------------------------------------------------------- job


def run_ai_poc_job(
    job_dir: Path | str,
    *,
    source_builder: Callable[[list[str]], list[SearchSource]] | None = None,
    enricher: Enricher | None = None,
) -> list[AiPoc]:
    path = Path(job_dir)
    config: dict[str, Any] = read_json(path / "config.json", default={}) or {}
    tasks = build_tasks(config)
    if not tasks:
        raise ValueError("Enter at least one query or company")
    write_json(path / "tasks.json", tasks)
    headless = not bool(config.get("show_browser"))
    lookup_name = str(config.get("lookup_source") or LOOKUP_SAME_BROWSER)
    names = [GOOGLE_AI_MODE_SOURCE] + ([lookup_name] if lookup_name != GOOGLE_AI_MODE_SOURCE else [])
    sources = (source_builder or build_sources)(names)
    if config.get("manual_recovery_seconds"):
        configure_google_challenge_wait(sources, int(config["manual_recovery_seconds"]))
    ai_source = sources[0]
    resolver = sources[1] if len(sources) > 1 else sources[0]

    exclude_files = [Path(p) for p in config.get("exclude_files") or []]
    excluded_urls = load_existing_urls(exclude_files) if exclude_files else set()
    excluded_people = load_existing_people_keys(exclude_files) if exclude_files else set()
    if enricher is None and os.environ.get("CONTACTOUT_API_KEY") and config.get("enrich_contacts", True):
        enricher = contactout_enricher(os.environ["CONTACTOUT_API_KEY"])

    pocs: dict[str, AiPoc] = {}
    rejected: dict[str, RejectedPoc] = {}
    answers: list[dict[str, Any]] = []
    looked_up: dict[str, SearchResult | None] = {}
    state = "completed"
    update_status(path, state="running", total=len(tasks), processed=0, message="Starting")

    def reject(poc: AiPoc, reason: str, searched_for: str = "") -> None:
        if poc.key() not in rejected:
            rejected[poc.key()] = RejectedPoc(
                **asdict(_with_location(poc)), reject_reason=reason, searched_for=searched_for
            )

    def add(poc: AiPoc) -> None:
        poc = _with_location(poc)
        if poc.linkedin_url and poc.linkedin_url in excluded_urls:
            reject(poc, REJECTED_ALREADY_LISTED_URL)
            return
        if f"{poc.name.lower()}|{poc.company.lower()}" in excluded_people:
            reject(poc, REJECTED_ALREADY_LISTED_NAME)
            return
        existing = pocs.get(poc.key())
        if existing is None:
            pocs[poc.key()] = poc
        elif not existing.designation and poc.designation:
            keep_place = existing.location and existing.location_source != LOCATION_FROM_ANSWER
            pocs[poc.key()] = replace(
                poc,
                email=existing.email,
                phone=existing.phone,
                **({"location": existing.location, "location_source": existing.location_source}
                   if keep_place or not poc.location else {}),
            )

    try:
        for index, task in enumerate(tasks):
            if stop_requested(path):
                state = "stopped"
                break
            query, company, location = task["query"], task["company"], task["location"]
            update_status(
                path, processed=index, message=f"Asking Google: {query}", current_query=query
            )
            asked = _ask_google(path, ai_source, query, company, headless, answers)
            if asked is None:
                if answers and answers[-1].get("disabled"):
                    state = "completed_with_warnings"
                    update_status(path, message=f"Google stopped answering: {answers[-1]['error']}")
                    break
                continue
            links, people = asked
            if not people and config.get("retry_when_no_names", True) and not stop_requested(path):
                # Google described the company instead of naming people: ask once more for names.
                retry_query = f"{query} {RETRY_SUFFIX}"
                update_status(path, message=f"No names — asking again: {retry_query}")
                retried = _ask_google(path, ai_source, retry_query, company, headless, answers)
                if retried is not None:
                    links = links + [link for link in retried[0] if link not in links]
                    people = retried[1]
                    query = retry_query
            used_links: set[str] = set()
            for person in people:
                if stop_requested(path):
                    break
                link = next(
                    (url for url, text in links if link_matches_person(url, text, person.name)),
                    "",
                )
                if link:
                    used_links.add(link)
                    add(AiPoc(
                        name=person.name,
                        designation=person.title,
                        company=company,
                        linkedin_url=link,
                        company_check="From Google answer",
                        found_via=FOUND_IN_ANSWER,
                        google_query=query,
                        answer_snippet=person.context,
                    ))
                    continue
                hit, near_misses = _lookup_person(
                    path, resolver, person, company, location, looked_up, headless
                )
                for miss in near_misses:
                    miss_url = normalize_linkedin_url(miss.href)
                    reject(
                        AiPoc(
                            name=_name_from_link(miss_url, miss.title),
                            designation="",
                            company=company,
                            linkedin_url=miss_url,
                            location=_profile_location(miss),
                            linkedin_headline=clean_spaces(miss.title.replace("| LinkedIn", ""))[:200],
                            company_check=company_check(company, f"{miss.title} {miss.body}"),
                            found_via=FOUND_BY_LOOKUP,
                            google_query=query,
                            answer_snippet=person.context,
                        ),
                        REJECTED_NAME_MISMATCH,
                        searched_for=f"{person.name} ({person.title})" if person.title else person.name,
                    )
                if hit is None:
                    add(AiPoc(
                        name=person.name,
                        designation=person.title,
                        company=company,
                        found_via=NOT_FOUND,
                        google_query=query,
                        answer_snippet=person.context,
                    ))
                    continue
                url = normalize_linkedin_url(hit.href)
                used_links.add(url)
                add(AiPoc(
                    name=person.name,
                    designation=person.title,
                    company=company,
                    linkedin_url=url,
                    location=_profile_location(hit),
                    linkedin_headline=clean_spaces(hit.title.replace("| LinkedIn", ""))[:200],
                    linkedin_snippet=clean_spaces(hit.body)[:400],
                    company_check=company_check(company, f"{hit.title} {hit.body}"),
                    found_via=FOUND_BY_LOOKUP,
                    google_query=query,
                    answer_snippet=person.context,
                ))
            for url, text in links:
                if url in used_links:
                    continue
                used_links.add(url)
                add(AiPoc(
                    name=_name_from_link(url, text),
                    designation="",
                    company=company,
                    linkedin_url=url,
                    linkedin_headline=clean_spaces(text)[:200],
                    company_check=company_check(company, text),
                    found_via=CITED_ONLY,
                    google_query=query,
                ))
            _save(path, pocs, answers, rejected)
            update_status(
                path,
                processed=index + 1,
                found=len(pocs),
                message=f"{len(pocs)} POCs so far · {index + 1}/{len(tasks)} Google queries",
            )

        if config.get("verify_locations", True) and state != "stopped":
            state = _verify_locations(path, resolver, pocs, headless, state, task_lookup(config, tasks))
        apply_strict_filters(pocs, rejected, config, tasks)
        if enricher is not None and state != "stopped":
            state = _enrich(path, pocs, enricher, state)
    finally:
        close_sources(sources)

    final_rejected = _save(path, pocs, answers, rejected)
    write_ai_poc_exports(list(pocs.values()), path / "AI_POCs")
    write_rejected_exports(final_rejected, path / "AI_POCs_Rejected")
    excluded = _excluded_count(final_rejected)
    update_status(
        path,
        state=state,
        found=len(pocs),
        excluded=excluded,
        rejected=len(final_rejected),
        message=f"Done: {len(pocs)} POCs from {len(answers)} Google answers"
        + (f" · {excluded} skipped (already in your lists)" if excluded else "")
        + (f" · {len(final_rejected)} in the Rejected table" if final_rejected else ""),
    )
    return list(pocs.values())


def _ask_google(
    path: Path,
    ai_source: SearchSource,
    query: str,
    company: str,
    headless: bool,
    answers: list[dict[str, Any]],
) -> tuple[list[tuple[str, str]], list[AiModePerson]] | None:
    """One Google AI Mode question → (LinkedIn links, named people); None on failure."""
    try:
        with JobHeartbeat(path, activity=f"Asking Google: {query}"):
            results = ai_source.search(query, max_results=MAX_RESULTS, headless=headless)
    except SourceError as exc:
        disabled = bool(getattr(exc, "disable_source", False))
        answers.append({"query": query, "company": company, "answer": "", "error": str(exc), "disabled": disabled})
        return None
    answer = str(getattr(ai_source, "last_answer_text", "") or "")
    pop = getattr(ai_source, "pop_unlinked_people", None)
    if callable(pop):
        pop()
    links = [(normalize_linkedin_url(r.href), r.title) for r in results if normalize_linkedin_url(r.href)]
    people = parse_answer_people(answer)
    answers.append({
        "query": query,
        "company": company,
        "answer": answer,
        "people": [person.name for person in people],
        "links": [url for url, _ in links],
    })
    return links, people


def _lookup_person(
    path: Path,
    resolver: SearchSource,
    person: AiModePerson,
    company: str,
    location: str,
    cache: dict[str, SearchResult | None],
    headless: bool,
) -> tuple[SearchResult | None, list[SearchResult]]:
    """The person's LinkedIn hit, plus profiles the search returned whose name
    didn't match (near misses, only when no match was found — returned once,
    not on cache hits)."""
    key = f"{normalize_text(person.name)}|{normalize_text(company)}"
    if key in cache:
        return cache[key], []
    found: SearchResult | None = None
    near_misses: dict[str, SearchResult] = {}
    for query in person_lookup_queries(person.name, company, person.title, location):
        try:
            with JobHeartbeat(path, activity=f"Finding LinkedIn for {person.name}"):
                hits = resolver.search(query, max_results=5, headless=headless)
        except SourceError:
            break
        for hit in hits:
            url = normalize_linkedin_url(hit.href)
            if not url:
                continue
            if link_matches_person(hit.href, hit.title, person.name):
                found = hit
                break
            near_misses.setdefault(url, hit)
        if found is not None:
            break
    cache[key] = found
    if found is not None:
        return found, []
    return found, list(near_misses.values())[:MAX_NEAR_MISSES_PER_PERSON]


def _find_profile_hit(
    path: Path, resolver: SearchSource, poc: AiPoc, headless: bool, city: str = ""
) -> SearchResult | None:
    """Google's own result for this exact LinkedIn profile. Tries up to three
    searches and stops at the first whose snippet shows a location:

    1. ``site:linkedin.com/in/<slug>`` — the profile itself.
    2. ``site:linkedin.com/in "Name" "Company"``.
    3. ``site:linkedin.com/in "Name" ("Bengaluru" OR "Bangalore")``.

    Only results for this exact profile URL count; the city is never assumed.
    """
    queries = [f"site:linkedin.com/in/{linkedin_id(poc.linkedin_url)}"]
    named = poc.found_via != CITED_ONLY and looks_like_person_name(poc.name)
    if named:
        queries.extend(person_lookup_queries(poc.name, poc.company)[:1])
        terms = location_query_terms(city) if clean_spaces(city) else []
        if terms:
            queries.append(
                f'site:linkedin.com/in "{poc.name}" (' + " OR ".join(f'"{t}"' for t in terms) + ")"
            )
    fallback: SearchResult | None = None
    for query in queries:
        try:
            with JobHeartbeat(path, activity=f"Checking LinkedIn for {poc.name}"):
                hits = resolver.search(query, max_results=5, headless=headless)
        except SourceError as exc:
            if getattr(exc, "disable_source", False):
                raise
            continue
        hit = next((h for h in hits if normalize_linkedin_url(h.href) == poc.linkedin_url), None)
        if hit is None:
            continue
        if _profile_location(hit):
            return hit
        fallback = fallback or hit
    return fallback


def _verify_locations(
    path: Path,
    resolver: SearchSource,
    pocs: dict[str, AiPoc],
    headless: bool,
    state: str,
    context_for: Callable[[AiPoc], dict[str, Any]] | None = None,
) -> str:
    """Read each POC's location, headline and snippet off their LinkedIn search result."""
    targets = [
        key for key, poc in pocs.items()
        if poc.linkedin_url and poc.location_source != LOCATION_FROM_LINKEDIN
    ]
    for count, key in enumerate(targets, start=1):
        if stop_requested(path):
            return "stopped"
        poc = pocs[key]
        update_status(path, message=f"Location from LinkedIn {count}/{len(targets)}: {poc.name}")
        try:
            city = context_for(poc)["location"] if context_for else ""
            hit = _find_profile_hit(path, resolver, poc, headless, city)
        except SourceError as exc:
            update_status(path, location_error=f"Location lookups stopped: {exc}")
            return "completed_with_warnings" if state == "completed" else state
        if hit is None:
            continue
        updates: dict[str, str] = {}
        place = _profile_location(hit)
        if place:
            updates.update(location=place, location_source=LOCATION_FROM_LINKEDIN)
        if not poc.linkedin_headline or poc.found_via == CITED_ONLY:
            updates["linkedin_headline"] = clean_spaces(hit.title.replace("| LinkedIn", ""))[:200]
        updates["linkedin_snippet"] = clean_spaces(hit.body)[:400]
        if (
            poc.found_via in {FOUND_IN_ANSWER, FOUND_BY_LOOKUP}
            and len(_name_tokens(poc.name)) >= 2
            and not link_matches_person(hit.href, hit.title, poc.name)
        ):
            shown = clean_spaces(re.split(r"\s[-–|·]\s", hit.title, maxsplit=1)[0])
            updates["company_check"] = f"Check — LinkedIn name is {shown}" if shown else "Check name"
        if updates:
            pocs[key] = replace(poc, **updates)
            _save(path, pocs, None, None)
    return state


def run_location_job(
    job_dir: Path | str,
    *,
    source_builder: Callable[[list[str]], list[SearchSource]] | None = None,
) -> list[AiPoc]:
    """Fill locations for a finished job without asking Google AI again."""
    path = Path(job_dir)
    config: dict[str, Any] = read_json(path / "config.json", default={}) or {}
    pocs = {poc.key(): _with_location(poc) for poc in load_ai_pocs(path)}
    rejected: dict[str, RejectedPoc] = {}
    for r in load_rejected_pocs(path):
        if r.reject_reason in STRICT_REASONS:  # re-checked after the location lookups
            pocs.setdefault(r.key(), _with_location(AiPoc(**_poc_fields(r))))
        else:
            rejected[r.key()] = RejectedPoc(
                **{**_poc_fields(_with_location(r)), "reject_reason": r.reject_reason}
            )
    headless = not bool(config.get("show_browser"))
    sources = (source_builder or build_sources)([str(config.get("lookup_source") or LOOKUP_SAME_BROWSER)])
    if config.get("manual_recovery_seconds"):
        configure_google_challenge_wait(sources, int(config["manual_recovery_seconds"]))
    update_status(path, state="running", message="Filling locations", location_error="")
    state = "completed"
    try:
        _save(path, pocs, None, rejected)
        tasks = load_tasks(path, config)
        state = _verify_locations(path, sources[0], pocs, headless, state, task_lookup(config, tasks))
    finally:
        close_sources(sources)
    apply_strict_filters(pocs, rejected, config, load_tasks(path, config))
    final_rejected = _save(path, pocs, None, rejected)
    write_ai_poc_exports(list(pocs.values()), path / "AI_POCs")
    write_rejected_exports(final_rejected, path / "AI_POCs_Rejected")
    with_place = sum(bool(poc.location) for poc in pocs.values())
    update_status(
        path,
        state=state,
        found=len(pocs),
        message=f"Locations filled: {with_place}/{len(pocs)} POCs have a location",
    )
    return list(pocs.values())


def _enrich(path: Path, pocs: dict[str, AiPoc], enricher: Enricher, state: str) -> str:
    targets = [key for key, poc in pocs.items() if poc.linkedin_url and not (poc.email or poc.phone)]
    for count, key in enumerate(targets, start=1):
        if stop_requested(path):
            return "stopped"
        poc = pocs[key]
        update_status(path, message=f"Email/phone lookup {count}/{len(targets)}: {poc.name}")
        try:
            email, phone = enricher(poc.linkedin_url)
        except EnrichmentStopped as exc:
            update_status(path, enrichment_error=str(exc))
            return "completed_with_warnings"
        except Exception as exc:  # network hiccup on one profile — keep going
            update_status(path, enrichment_error=f"{poc.name}: {exc}")
            continue
        pocs[key] = replace(poc, email=email, phone=phone)
        _save(path, pocs, None, None)
    return state


def _excluded_count(rejected: list[RejectedPoc]) -> int:
    return sum(
        r.reject_reason in {REJECTED_ALREADY_LISTED_URL, REJECTED_ALREADY_LISTED_NAME}
        for r in rejected
    )


def _save(
    path: Path,
    pocs: dict[str, AiPoc],
    answers: list[dict] | None,
    rejected: dict[str, RejectedPoc] | None,
) -> list[RejectedPoc]:
    write_json(path / "pocs.json", [asdict(poc) for poc in pocs.values()])
    if answers is not None:
        write_json(path / "answers.json", answers)
    if rejected is None:
        return []
    # A near miss for one person may turn out to be an accepted POC elsewhere.
    accepted_urls = {poc.linkedin_url for poc in pocs.values() if poc.linkedin_url}
    kept = [
        r for key, r in rejected.items()
        if key not in pocs and not (r.linkedin_url and r.linkedin_url in accepted_urls)
    ]
    write_json(path / "rejected.json", [asdict(r) for r in kept])
    update_status(path, excluded=_excluded_count(kept), rejected=len(kept))
    return kept


def load_ai_pocs(job_dir: Path | str) -> list[AiPoc]:
    rows = read_json(Path(job_dir) / "pocs.json", default=[]) or []
    return [AiPoc(**row) for row in rows if isinstance(row, dict)]


def load_rejected_pocs(job_dir: Path | str) -> list[RejectedPoc]:
    rows = read_json(Path(job_dir) / "rejected.json", default=[]) or []
    return [RejectedPoc(**row) for row in rows if isinstance(row, dict)]


def rejected_frame(rejected: list[RejectedPoc]) -> pd.DataFrame:
    return pd.DataFrame([r.as_row() for r in rejected], columns=REJECTED_COLUMNS)


def write_rejected_exports(rejected: list[RejectedPoc], stem: Path) -> tuple[Path, Path]:
    frame = rejected_frame(rejected)
    csv_path, xlsx_path = stem.with_suffix(".csv"), stem.with_suffix(".xlsx")
    frame.to_csv(csv_path, index=False)
    frame.to_excel(xlsx_path, index=False)
    return csv_path, xlsx_path


def load_ai_answers(job_dir: Path | str) -> list[dict[str, Any]]:
    return read_json(Path(job_dir) / "answers.json", default=[]) or []


def ai_pocs_frame(pocs: list[AiPoc]) -> pd.DataFrame:
    return pd.DataFrame([poc.as_row() for poc in pocs], columns=COLUMNS)


def write_ai_poc_exports(pocs: list[AiPoc], stem: Path) -> tuple[Path, Path]:
    frame = ai_pocs_frame(pocs)
    csv_path, xlsx_path = stem.with_suffix(".csv"), stem.with_suffix(".xlsx")
    frame.to_csv(csv_path, index=False)
    frame.to_excel(xlsx_path, index=False)
    return csv_path, xlsx_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Google AI POC finder job")
    parser.add_argument("--job-dir", required=True)
    args = parser.parse_args()
    config_path = Path(args.job_dir) / "config.json"
    config = read_json(config_path, default={}) or {}
    try:
        if config.get("mode") == "locations":
            run_location_job(args.job_dir)
        else:
            run_ai_poc_job(args.job_dir)
    except Exception as exc:
        update_status(args.job_dir, state="failed", message=str(exc), traceback=traceback.format_exc())
        raise
    finally:
        if config.pop("mode", None):
            write_json(config_path, config)


if __name__ == "__main__":
    main()
