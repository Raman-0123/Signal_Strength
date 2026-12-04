"""Lead quality signals: company recovery, reach, role type and company tier.

Search-result cards are noisy. This module answers the questions the strict
verification gates and the results filters need:

* What is the person's current company, even when the parser said "Unknown"
  ("CMO, Co-Founder Director - Meluha Energy | ...")?
* Is the role a real in-house leadership role, or fractional / consultant /
  mentor work?
* How much reach does the profile have (followers)?
* Is the company a known enterprise, some other named company, or unknown?
* Which country's LinkedIn domain served the profile (au.linkedin.com → AU)?
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

from speedy_scraper.taxonomy import CONFIG_DIR
from speedy_scraper.text import clean_spaces, normalize_text

KNOWN_COMPANIES_PATH = CONFIG_DIR / "known_companies.yaml"

TIER_KNOWN = "Known enterprise"
TIER_OTHER = "Other company"
TIER_UNKNOWN = "Unknown company"

FLAG_FRACTIONAL = "Fractional / interim"
FLAG_CONSULTANT = "Consultant / advisor / mentor"
FLAG_FOUNDER = "Founder-led"
FLAG_LOW_REACH = "Low reach"
FLAG_NO_COMPANY = "No company named"
FLAG_RECOVERED = "Company recovered"
FLAG_BLENDED = "Blended evidence"
FLAG_SMALL_COMPANY = "Small company"
FLAG_SIZE_UNKNOWN = "Company size unknown"
FLAG_NO_PAGE = "No LinkedIn company page"
NO_COMPANY_PAGE_MARK = "no linkedin company page found"

# Sentences produced by LinkedIn jobs pages, directories and "people also
# viewed" blocks. They mention cities and titles that are not the candidate's.
_NOISE_SENTENCE = re.compile(
    r"[^.·•]*\b(?:jobs? in|get hired|leverage your professional network|jobs added daily|"
    r"discover top|directory|connect with elite|people also viewed|similar profiles)\b[^.·•]*[.·•]?",
    re.IGNORECASE,
)
_OTHER_PERSON_CARD = re.compile(r"\bView\s+(?P<name>[^’'.·•]{3,60})[’']s\s+profile", re.IGNORECASE)

_FRACTIONAL = re.compile(
    r"\b(?:fractional|interim|part[- ]time|outsourced|virtual\s+cmo|on[- ]demand\s+cmo)\b",
    re.IGNORECASE,
)
_CONSULTANT = re.compile(
    r"\b(?:freelanc\w*|consultant|self[- ]employed|independent\s+(?:consultant|advisor|marketer)|"
    r"advisor|adviser|mentor|coach|trainer|speaker|angel investor)\b",
    re.IGNORECASE,
)
_FOUNDER = re.compile(r"\b(?:co-?\s?founder|founder)\b", re.IGNORECASE)

# Values the title parser sometimes mistakes for an employer.
_PSEUDO_COMPANIES = {
    "mentor", "advisor", "adviser", "consultant", "freelancer", "freelance",
    "self employed", "self-employed", "independent", "board member", "investor",
    "coach", "speaker", "stealth", "stealth mode", "stealth startup", "confidential",
    "various", "multiple", "na", "n a", "none", "unknown", "linkedin",
}
_EDUCATION = re.compile(r"\b(?:university|college|institute|school|academy|iim|iit)\b", re.IGNORECASE)
_LEGAL_SUFFIX = re.compile(
    r"(?<![\w&'-])(?P<company>(?:[A-Z][\w&'-]*\s+){0,4}"
    r"(?:Limited|Ltd\.?|Pvt\.?\s+Ltd\.?|Private\s+Limited|Inc\.?|LLP|LLC|Corporation|Technologies))(?![\w])"
)
_COMPANY_STOP = r"(?=\s*(?:\||·|•|\.{3}|…|\bLinkedIn\b|\.\s|;|\s+I\s|\s+Ex\b|$))"
_FOLLOWERS = r"(?P<count>[\d.,]+)\s*(?P<unit>[KkMm])?\+?\s+followers"
_COMPANY_FOLLOWERS = re.compile(
    r"(?P<count>[\d.,]+)\s*(?P<unit>[KkMm])?\+?\s+followers\s+on\s+LinkedIn", re.IGNORECASE
)
_COMPANY_EMPLOYEES = re.compile(
    r"(?:Company\s+size\s*:?\s*)?(?P<size>\d[\d,]*(?:\s*[-–]\s*\d[\d,]*|\+)?)\s+employees",
    re.IGNORECASE,
)
_LINKEDIN_COUNTRY = re.compile(r"\b(?P<cc>[a-z]{2})\.linkedin\.com/in/", re.IGNORECASE)


@dataclass(frozen=True)
class LeadQuality:
    company: str
    company_source: str  # parsed | recovered | missing
    company_tier: str
    followers: int | None
    flags: tuple[str, ...]
    linkedin_country: str
    company_followers: int | None = None
    company_size: str = ""

    @property
    def flag_text(self) -> str:
        return ", ".join(self.flags)


def strip_search_noise(text: str) -> str:
    """Remove jobs-page / directory sentences blended into a result snippet."""
    return clean_spaces(_NOISE_SENTENCE.sub(" ", text or ""))


def has_blended_evidence(text: str, name: str) -> bool:
    if _NOISE_SENTENCE.search(text or ""):
        return True
    return any(
        not _same_name(match.group("name"), name) for match in _OTHER_PERSON_CARD.finditer(text or "")
    )


def owned_by_other_person(text: str, position: int, name: str, window: int = 220) -> bool:
    """True when the text around ``position`` belongs to another person's card.

    Blended snippets read "... Location: Bengaluru · 474 connections on LinkedIn.
    View Debojyoti Banerjee's profile ..." — that location is Debojyoti's.
    """
    after = text[position : position + window]
    match = _OTHER_PERSON_CARD.search(after)
    return bool(match and not _same_name(match.group("name"), name))


_JUNK_COMPANY_WORDS = {
    "read", "more", "see", "show", "growth", "marketing", "brand", "sales", "head", "vice",
    "president", "vp", "director", "officer", "chief", "manager", "lead", "leader", "senior",
    "global", "regional", "bangalore", "bengaluru", "karnataka", "india", "remote", "and", "of",
    "the", "for", "at", "under", "impact", "top", "award", "awards", "winner",
}


def is_missing_company(value: str) -> bool:
    """Empty, a placeholder, a role/location phrase, or page chrome ("Read more")."""
    key = normalize_text(value)
    if not key or key in _PSEUDO_COMPANIES or "linkedin" in key:
        return True
    tokens = [token for token in key.split() if not token.isdigit()]
    return not tokens or all(token in _JUNK_COMPANY_WORDS for token in tokens)


def company_search_name(company: str) -> str:
    """Brand form for searching: "Isoftive Tech Private Limited" → "Isoftive Tech"."""
    name = re.sub(
        r"[\s,]+(?:private\s+limited|pvt\.?\s*ltd\.?|limited|ltd\.?|inc\.?|llp|llc)\s*$",
        "",
        clean_spaces(company),
        flags=re.IGNORECASE,
    )
    return clean_spaces(name) or clean_spaces(company)


def parse_company_page(text: str) -> tuple[int | None, str]:
    """(LinkedIn company-page followers, "11-50"-style employee range) from a snippet."""
    followers = None
    match = _COMPANY_FOLLOWERS.search(text or "")
    if match:
        followers = _parse_count(match.group("count"), match.group("unit"))
    size = _COMPANY_EMPLOYEES.search(text or "")
    return followers, (clean_spaces(size.group("size")).replace(" ", "") if size else "")


def recover_company(name: str, designation: str, title: str, body: str) -> str:
    """Find the current employer in the candidate's own headline/snippet text."""
    text = clean_spaces(f"{title} · {body}")
    if designation:
        tokens = [token for token in re.split(r"\W+", designation) if token]
        if tokens:
            role = r"\W*".join(re.escape(token) for token in tokens)
            pattern = re.compile(
                rf"{role}\s*(?:[-–—@|:]|\bat\b)\s*(?P<company>[A-Z0-9][^|·•…;]{{1,80}}?){_COMPANY_STOP}",
                re.IGNORECASE,
            )
            for match in pattern.finditer(text):
                company = tidy_company(match.group("company"))
                if company and not _is_former(text, match.start("company")):
                    return company
    own = strip_search_noise(text)
    for match in _LEGAL_SUFFIX.finditer(own):
        company = tidy_company(match.group("company"))
        if not company or _EDUCATION.search(company):
            continue
        if _is_former(own, match.start("company")):
            continue
        if name and normalize_text(name) in normalize_text(company):
            continue
        return company
    return ""


def follower_count(name: str, text: str) -> int | None:
    """The candidate's own follower count ("Sonam Chaudhary 90+ followers")."""
    value = text or ""
    if clean_spaces(name):
        match = re.search(rf"{re.escape(clean_spaces(name))}\s+{_FOLLOWERS}", value, re.IGNORECASE)
        if match:
            return _parse_count(match.group("count"), match.group("unit"))
    counts = {
        _parse_count(match.group("count"), match.group("unit"))
        for match in re.finditer(_FOLLOWERS, value, re.IGNORECASE)
    }
    counts.discard(None)
    return counts.pop() if len(counts) == 1 else None


def linkedin_country(text: str) -> str:
    countries = {
        match.group("cc").lower()
        for match in _LINKEDIN_COUNTRY.finditer(text or "")
        if match.group("cc").lower() != "ww"
    }
    return countries.pop() if len(countries) == 1 else ""


def role_flags(role_text: str) -> list[str]:
    flags: list[str] = []
    if _FRACTIONAL.search(role_text or ""):
        flags.append(FLAG_FRACTIONAL)
    if _CONSULTANT.search(role_text or ""):
        flags.append(FLAG_CONSULTANT)
    if _FOUNDER.search(role_text or ""):
        flags.append(FLAG_FOUNDER)
    return flags


def own_role_text(name: str, designation: str, title: str, body: str) -> str:
    """The candidate's own role strings: parsed title, structured Title:, headline."""
    structured = re.search(r"\bTitle\s*:\s*([^·•|\n]{2,100})", body or "", re.IGNORECASE)
    headline = re.split(r"\bLinkedIn\b", title or "", maxsplit=1, flags=re.IGNORECASE)[0]
    if name:
        headline = re.sub(rf"^\s*{re.escape(clean_spaces(name))}\s*[-–—|]\s*", "", clean_spaces(headline))
    return clean_spaces(
        " | ".join(
            part for part in (designation, structured.group(1) if structured else "", headline) if part
        )
    )


def assess(
    *,
    name: str,
    designation: str,
    company: str,
    title: str,
    body: str,
    minimum_followers: int = 300,
    company_evidence: str = "",
    minimum_company_followers: int = 0,
) -> LeadQuality:
    text = clean_spaces(f"{title} {body}")
    flags: list[str] = []
    company_source = "parsed"
    resolved = clean_spaces(company)
    if is_missing_company(resolved):
        recovered = recover_company(name, designation, title, body)
        if recovered:
            resolved, company_source = recovered, "recovered"
            flags.append(FLAG_RECOVERED)
        else:
            resolved, company_source = "Unknown", "missing"
            flags.append(FLAG_NO_COMPANY)
    flags.extend(role_flags(own_role_text(name, designation, title, body)))
    followers = follower_count(name, text)
    if followers is not None and followers < max(1, minimum_followers):
        flags.append(FLAG_LOW_REACH)
    if has_blended_evidence(text, name):
        flags.append(FLAG_BLENDED)
    company_followers, company_size = parse_company_page(company_evidence)
    if company_source == "parsed":
        tidied = tidy_company(resolved)
        resolved = tidied or resolved
    if company_source == "missing":
        tier = TIER_UNKNOWN
    elif is_known_company(resolved):
        tier = TIER_KNOWN
    else:
        tier = TIER_OTHER
        if NO_COMPANY_PAGE_MARK in normalize_text(company_evidence):
            flags.append(FLAG_NO_PAGE)
            if minimum_company_followers:
                # No findable company page while a size floor is set: treat as small.
                flags.append(FLAG_SMALL_COMPANY)
        elif company_followers is None and not company_size:
            flags.append(FLAG_SIZE_UNKNOWN)
        elif is_small_company(company_followers, company_size, minimum_company_followers):
            flags.append(FLAG_SMALL_COMPANY)
    return LeadQuality(
        company=resolved,
        company_source=company_source,
        company_tier=tier,
        followers=followers,
        flags=tuple(dict.fromkeys(flags)),
        linkedin_country=linkedin_country(text),
        company_followers=company_followers,
        company_size=company_size,
    )


def is_small_company(followers: int | None, size: str, minimum_followers: int = 0) -> bool:
    """Below the follower threshold, or an employee range topping out under 200."""
    if minimum_followers and followers is not None and followers < minimum_followers:
        return True
    upper = re.findall(r"\d[\d,]*", size or "")
    if upper and not (size or "").endswith("+"):
        return int(upper[-1].replace(",", "")) < 200
    return False


@lru_cache(maxsize=2)
def known_company_keys(path: str | Path = KNOWN_COMPANIES_PATH) -> frozenset[str]:
    names: list[str] = []
    file = Path(path)
    if file.is_file():
        raw = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
        names.extend(str(item) for item in (raw.get("companies") or []) if item)
    profiles = CONFIG_DIR / "company_profiles.yaml"
    if profiles.is_file():
        raw = yaml.safe_load(profiles.read_text(encoding="utf-8")) or {}
        for key, value in (raw.get("companies") or {}).items():
            names.append(str(key))
            if isinstance(value, dict):
                names.extend(str(alias) for alias in value.get("aliases") or [])
    return frozenset(key for key in (_company_key(name) for name in names) if key)


def is_known_company(company: str) -> bool:
    key = _company_key(company)
    if not key:
        return False
    known = known_company_keys()
    if key in known:
        return True
    tokens = key.split()
    # "Infosys BPM" / "Walmart Global Tech India" start with a known brand. Very
    # short brands ("Meta", "Ola") only count on an exact match.
    return any(
        len(prefix) >= 5 and prefix in known
        for prefix in (" ".join(tokens[:size]) for size in range(1, len(tokens)))
    )


_COMPANY_KEY_NOISE = {
    "the", "limited", "ltd", "pvt", "private", "inc", "llp", "llc", "corp",
    "corporation", "co", "company", "india", "group", "systems", "technologies",
    "technology", "solutions", "services", "software",
}


def _company_key(value: str) -> str:
    tokens = [token for token in normalize_text(value).split() if token not in _COMPANY_KEY_NOISE]
    return " ".join(tokens)


def same_company_page(page_title: str, company: str) -> bool:
    """Does a LinkedIn company-page title ("Hexnode | LinkedIn") belong to ``company``?

    Equal brand keys match. A token prefix ("Hexnode" for "Hexnode Endpoint
    Management") matches only when the shared brand is at least 6 letters, so
    "Next Inc" is not taken for "Next expertinc".
    """
    brand = re.split(r"\s+[|–—-]\s+|\s*\|", clean_spaces(page_title), maxsplit=1)[0]
    left = _company_key(brand).split()
    right = _company_key(company_search_name(company)).split()
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = sorted((left, right), key=len)
    return longer[: len(shorter)] == shorter and len("".join(shorter)) >= 6


def tidy_company(value: str) -> str:
    """Trim snippet prose glued to a company ("Tech Mahindra. With nearly 25 years")."""
    company = clean_spaces(value).strip(" -–—|·•,.:")
    company = re.split(r"\s+\.{3}|…|\.\s+(?=[A-Z])", company, maxsplit=1)[0]
    company = company.strip(" -–—|·•,.:")
    if is_missing_company(company) or len(company.split()) > 8 or len(company) < 2:
        return ""
    return company


def _is_former(text: str, position: int) -> bool:
    before = normalize_text(text[max(0, position - 12) : position])
    return bool(re.search(r"\b(?:ex|former|formerly|previously)\s*$", before))


def _same_name(left: str, right: str) -> bool:
    a = [token for token in normalize_text(left).split() if len(token) > 1]
    b = set(token for token in normalize_text(right).split() if len(token) > 1)
    return bool(a) and a[0] in b


def _parse_count(count: str, unit: str | None) -> int | None:
    try:
        number = float(count.replace(",", ""))
    except ValueError:
        return None
    multiplier = {"k": 1_000, "m": 1_000_000}.get((unit or "").lower(), 1)
    return int(number * multiplier)
