from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_SOURCE_NAMES = ["ddgs"]


@dataclass(frozen=True)
class SearchResult:
    title: str
    body: str
    href: str
    source: str
    query: str


@dataclass(frozen=True)
class SearchPage:
    results: list[SearchResult]
    page: int
    has_next: bool


@dataclass
class RawCandidate:
    name: str
    designation: str
    company: str
    linkedin_url: str
    title: str
    body: str
    source: str
    query: str
    evidence: str
    sources_seen: set[str] = field(default_factory=set)
    queries_seen: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class VerifiedLead:
    name: str
    designation: str
    company: str
    location: str
    linkedin_id: str
    linkedin_url: str
    source: str
    confidence: int
    evidence: str
    # How strongly the candidate's location matched the request: exact / fuzzy /
    # region / city_mention / unknown. Lets the verified list stay sortable by
    # location precision even though near-matches are now accepted.
    location_tier: str = ""
    # Quality signals (see lead_quality.py) used by strict gates and UI filters.
    company_tier: str = ""
    followers: int | None = None
    flags: str = ""
    company_source: str = ""
    company_followers: int | None = None
    company_size: str = ""


@dataclass(frozen=True)
class RejectedCandidate:
    name: str
    designation: str
    company: str
    linkedin_url: str
    reason: str
    source: str
    evidence: str
    # True when the candidate is worth a manual look (e.g. role matched but the
    # current location is outside the requested area) rather than plain noise.
    reviewable: bool = False
    location_tier: str = ""


@dataclass
class ScrapeConfig:
    roles: list[str]
    locations: list[str]
    industries: list[str]
    company_names: list[str] = field(default_factory=list)
    business_model: str = "Any"
    target_count: int = 150
    sources: list[str] = field(default_factory=lambda: list(DEFAULT_SOURCE_NAMES))
    max_queries: int = 40
    max_results_per_query: int = 20
    max_pages_per_query: int = 2
    candidate_pool_multiplier: int = 4
    browser_headless: bool = True
    google_manual_challenge_seconds: int = 60
    require_target_company: bool = False
    minimum_confidence: int = 85
    minimum_sources: int = 1
    source_failure_limit: int = 3
    include_terms: list[str] = field(default_factory=list)
    exclude_terms: list[str] = field(default_factory=list)
    query_mode: str = "Balanced"
    existing_files: list[Path] = field(default_factory=list)
    # Strict verification. All off by default; the UI turns them on.
    require_named_company: bool = False
    reject_fractional_roles: bool = False
    location_precision: str = "any"  # exact | near | any
    minimum_followers: int = 0
    require_known_company: bool = False
    enrich_unknown_companies: bool = False
    enrichment_limit: int = 60
    minimum_company_followers: int = 0


@dataclass
class ScrapeResult:
    leads: list[VerifiedLead]
    rejections: list[RejectedCandidate]
    metrics: dict[str, int]
    queries: list[str]
    source_errors: list[str] = field(default_factory=list)
