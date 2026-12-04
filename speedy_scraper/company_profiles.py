"""Per-company query refinement for the Company + Designation POC finder.

A company profile carries what a generic ``"<company>"`` query misses:

* ``aliases`` – how employees actually write the employer on LinkedIn
  ("J.P. Morgan", "Walmart Global Tech India", "Accenture Song"). The first
  few are OR-ed into the search; all of them count as a company match.
* ``exclude`` – look-alike firms that share a word ("Blue Frog" for frog).
* ``titles`` – the company's own title conventions per function family
  (banks use "Executive Director – Marketing", Accenture uses
  "Managing Director – Marketing"). They run as one extra search per company.

Profiles come from ``config/company_profiles.yaml``; aliases can also be typed
inline in the UI as ``Company | alias | alias``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from speedy_scraper.taxonomy import CONFIG_DIR, resolve_role
from speedy_scraper.text import clean_spaces, normalize_text, unique_terms

COMPANY_PROFILES_PATH = CONFIG_DIR / "company_profiles.yaml"
INLINE_ALIAS_SEPARATOR = "|"
MAX_QUERY_ALIASES = 3

# Role functions that share one set of company title conventions.
_FUNCTION_FAMILIES = {
    "marketing": "marketing",
    "brand": "marketing",
    "growth": "marketing",
    "field_marketing": "marketing",
    "demand_generation": "marketing",
    "communications": "marketing",
    "experiential_marketing": "marketing",
}


@dataclass(frozen=True)
class CompanyProfile:
    name: str
    aliases: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    titles: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def names(self) -> list[str]:
        """Canonical name first, then aliases; used for validation."""
        return unique_terms([self.name, *self.aliases])

    @property
    def query_names(self) -> list[str]:
        return self.names[:MAX_QUERY_ALIASES]

    def titles_for(self, designations: list[str]) -> list[str]:
        families = {function_family(resolve_role(item).function) for item in designations}
        return unique_terms(
            [title for family in families for title in self.titles.get(family, ())]
        )


def function_family(function: str) -> str:
    return _FUNCTION_FAMILIES.get(function, function)


def split_company_line(line: str) -> tuple[str, list[str]]:
    """``"JPMorgan Chase | J.P. Morgan"`` → ``("JPMorgan Chase", ["J.P. Morgan"])``."""
    parts = [clean_spaces(part) for part in str(line or "").split(INLINE_ALIAS_SEPARATOR)]
    parts = [part for part in parts if part]
    if not parts:
        return "", []
    return parts[0], parts[1:]


def company_name(line: str) -> str:
    return split_company_line(line)[0]


@lru_cache(maxsize=4)
def load_company_profiles(path: str | Path = COMPANY_PROFILES_PATH) -> dict[str, CompanyProfile]:
    """Profiles keyed by every normalized name/alias they answer to."""
    file = Path(path)
    if not file.is_file():
        return {}
    with file.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    section = raw.get("companies") if isinstance(raw, dict) else None
    if not isinstance(section, dict):
        raise ValueError(f"{file.name} must contain a 'companies' mapping")
    index: dict[str, CompanyProfile] = {}
    for key, value in section.items():
        item = value if isinstance(value, dict) else {}
        titles_raw = item.get("titles") or {}
        if not isinstance(titles_raw, dict):
            titles_raw = {"marketing": titles_raw}
        profile = CompanyProfile(
            name=clean_spaces(str(key)),
            aliases=tuple(_strings(item.get("aliases"))),
            exclude=tuple(_strings(item.get("exclude"))),
            titles={
                function_family(normalize_text(str(family)).replace(" ", "_")): tuple(_strings(titles))
                for family, titles in titles_raw.items()
            },
        )
        for name in profile.names:
            index.setdefault(normalize_text(name), profile)
    return index


def resolve_company(line: str) -> CompanyProfile:
    """Profile for a UI line; the typed name stays canonical, inline aliases merge in."""
    name, inline_aliases = split_company_line(line)
    stored = load_company_profiles().get(normalize_text(name))
    if stored is None:
        return CompanyProfile(name=name, aliases=tuple(unique_terms(inline_aliases)))
    return CompanyProfile(
        name=name,
        aliases=tuple(
            term for term in unique_terms([*inline_aliases, stored.name, *stored.aliases])
            if normalize_text(term) != normalize_text(name)
        ),
        exclude=stored.exclude,
        titles=stored.titles,
    )


def profiles_by_name(lines: list[str]) -> dict[str, CompanyProfile]:
    """Map each canonical company name in a job config to its resolved profile."""
    profiles: dict[str, CompanyProfile] = {}
    for line in lines:
        profile = resolve_company(line)
        if profile.name:
            profiles.setdefault(normalize_text(profile.name), profile)
    return profiles


_FORMER_EMPLOYER = re.compile(r"\b(?:ex|former|formerly|previously|past|alumn[ia]|alumnus)\b", re.I)


def headline_company(title: str, profile: CompanyProfile) -> str:
    """Return the profile name a search-result headline names as the current employer.

    Rescues results whose parsed company is "Unknown" although the headline
    reads "Chief Marketing Officer, JPMorgan Chase". The name must follow a
    delimiter (``,`` ``|`` ``-`` ``@`` ``at``) and be followed by one, so
    "@ Profound Capital" never counts as "Profound"; nothing earlier may mark
    it as a former employer ("Ex Flipkart, Myntra").
    """
    text = clean_spaces(title)
    for name in profile.names:
        pattern = re.compile(
            rf"(?:^|[,|@·–—-]|\bat\b)\s*{re.escape(name)}\s*(?=$|[,|·–—-]|\(|\bLinkedIn\b)",
            re.IGNORECASE,
        )
        match = pattern.search(text)
        if not match:
            continue
        if _FORMER_EMPLOYER.search(text[: match.end()]):
            continue
        return name
    return ""


def _strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [clean_spaces(value)] if clean_spaces(value) else []
    return [clean_spaces(str(item)) for item in value if clean_spaces(str(item))]
