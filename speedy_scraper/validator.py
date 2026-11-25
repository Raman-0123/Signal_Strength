from __future__ import annotations

import re

from rapidfuzz import fuzz

from speedy_scraper.linkedin import linkedin_id, normalize_linkedin_url
from speedy_scraper.models import RawCandidate, RejectedCandidate, VerifiedLead
from speedy_scraper.sources import independent_source_families
from speedy_scraper.taxonomy import (
    canonical_location_from_text,
    location_state_tokens,
    resolve_location,
    resolve_role,
    role_definition_matches,
)
from speedy_scraper.text import any_term_in_text, clean_spaces, normalize_text, term_in_text

# Confidence each location tier contributes. Every *accepted* tier is >= 10 so a
# role-matched lead (base 60 + role 15 = 75) still clears the default confidence
# gate (85); the tier column, not the score, carries the precision distinction.
LOCATION_TIER_WEIGHTS = {
    "exact": 15,
    "fuzzy": 13,
    "region": 12,
    "city_mention": 11,
    "unknown": 10,
    "out": 0,
}
_FUZZY_LOCATION_THRESHOLD = 88

_INVALID_NAMES = {
    "new cio",
    "new cdo",
    "new cto",
    "linkedin member",
    "linkedin profile",
    "professional profile",
    "unknown",
}

_BAD_COMPANY_MARKERS = (
    "500 connections",
    "500+ connections",
    "view ",
    "professional community",
    "linkedin",
)

_BAD_DESIGNATION_MARKERS = (
    "responsible for driving",
    "looking for",
    "hiring",
    "job opening",
    "show more",
    "posted by",
    "professional community",
)

_B2B_TERMS = [
    "b2b",
    "enterprise",
    "business customers",
    "merchant",
    "api",
    "platform",
    "saas",
    "bank partners",
    "corporate",
    "payments infrastructure",
]

_INDUSTRY_EVIDENCE_TERMS = {
    "bfsi": ["BFSI", "banking", "bank", "financial services", "fintech", "insurance"],
    "banking": ["bank", "banking", "retail banking", "corporate banking", "financial services"],
    "nbfc": ["NBFC", "non-banking financial", "non banking financial company", "lending", "financial services"],
    "services": ["services", "consulting", "outsourcing", "BPO", "IT services", "professional services"],
    "gcc": [
        "GCC",
        "global capability center",
        "global capability centre",
        "global competence center",
        "global competence centre",
    ],
    "hr tech": ["HR Tech", "HR technology", "HR software", "human resources technology"],
    # Never match the raw token "it": it is also a common English pronoun.
    "it": ["information technology", "IT services", "software", "technology"],
    "saas": ["SaaS", "software as a service", "cloud software"],
}

_COMPANY_NOISE_TOKENS = {
    "co",
    "company",
    "corp",
    "corporation",
    "financial",
    "group",
    "inc",
    "india",
    "limited",
    "llc",
    "ltd",
    "payment",
    "payments",
    "private",
    "pvt",
    "services",
    "solutions",
    "systems",
    "technologies",
    "technology",
    "bank",
    "banks",
    "singapore",
    "india",
    "asia",
}


def validate_candidate(
    candidate: RawCandidate,
    *,
    roles: list[str],
    locations: list[str],
    industries: list[str],
    company_names: list[str],
    existing_urls: set[str],
    company_evidence: str = "",
    business_model: str = "Any",
    require_target_company: bool = False,
    minimum_confidence: int = 0,
    minimum_sources: int = 1,
    include_terms: list[str] | None = None,
    exclude_terms: list[str] | None = None,
) -> tuple[VerifiedLead | None, RejectedCandidate | None]:
    url = normalize_linkedin_url(candidate.linkedin_url)
    if not url:
        return None, _reject(candidate, "invalid_linkedin_url")
    if url in existing_urls:
        return None, _reject(candidate, "duplicate")
    if not _clean_identity(candidate):
        return None, _reject(candidate, "incomplete")
    reason = candidate_filter_reason(
        candidate,
        roles=roles,
        locations=locations,
        industries=industries,
        company_names=company_names,
        company_evidence=company_evidence,
        business_model=business_model,
        require_target_company=require_target_company,
        include_terms=include_terms or [],
        exclude_terms=exclude_terms or [],
    )
    if reason:
        tier, _label = location_match_tier(candidate, locations)
        return None, _reject(
            candidate, reason, reviewable=(reason == "location"), location_tier=tier
        )
    location_tier, location = location_match_tier(candidate, locations)
    if _independent_source_count(candidate.sources_seen or {candidate.source}) < max(
        1, minimum_sources
    ):
        return None, _reject(candidate, "source_count", location_tier=location_tier)
    evidence = clean_spaces(f"{candidate.evidence} {company_evidence}")[:1200]
    confidence = confidence_score(
        candidate,
        roles,
        locations,
        industries,
        company_names,
        company_evidence,
        business_model,
    )
    if confidence < minimum_confidence:
        return None, _reject(candidate, "confidence")
    return (
        VerifiedLead(
            name=clean_spaces(candidate.name),
            designation=clean_spaces(candidate.designation),
            company=clean_spaces(candidate.company),
            location=location,
            linkedin_id=linkedin_id(url),
            linkedin_url=url,
            source=", ".join(sorted(candidate.sources_seen)) or candidate.source,
            confidence=confidence,
            evidence=evidence,
            location_tier=location_tier,
        ),
        None,
    )


def role_matches(designation: str, roles: list[str]) -> bool:
    if not roles:
        return True
    # Generic seniority choices must not widen a functional brief. For example,
    # selecting "VP Marketing" and "VP" should not admit a VP of Product.
    specific_roles = [
        role
        for role in roles
        if resolve_role(role).function not in {"generic_vp", "generic_director"}
    ]
    effective_roles = specific_roles or roles
    return any(role_match_strength(designation, role) > 0 for role in effective_roles)


def role_match_strength(designation: str, role: str) -> int:
    """Return 0 for no match and a larger value for a more exact role match."""
    return role_definition_matches(designation, role)


def company_matches(actual: str, requested: str) -> bool:
    if not normalize_text(actual) or not normalize_text(requested):
        return False
    actual_variants = _company_variants(actual)
    requested_variants = _company_variants(requested)
    return bool(actual_variants & requested_variants)


def company_match_strength(actual: str, requested: str) -> int:
    actual_key = normalize_text(actual)
    requested_key = normalize_text(requested)
    if not actual_key or not requested_key:
        return 0
    if actual_key == requested_key:
        return 3
    return 2 if company_matches(actual, requested) else 0


def _company_variants(value: str) -> set[str]:
    key = normalize_text(value)
    tokens = key.split()
    compact = "".join(tokens)
    core_tokens = [token for token in tokens if token not in _COMPANY_NOISE_TOKENS]
    variants = {key, compact}
    if core_tokens:
        core_phrase = " ".join(core_tokens)
        core_compact = "".join(core_tokens)
        if len(core_tokens) > 1 or len(core_tokens[0]) >= 4:
            variants.add(core_phrase)
            variants.add(core_compact)
        variants.update(
            token for token in core_tokens
            if len(token) >= 4 and token not in _COMPANY_NOISE_TOKENS
        )
    return {variant for variant in variants if len(variant.replace(" ", "")) >= 3}


def _role_level(value: str) -> str:
    if re.search(r"\b(?:svp|senior vice president)\b", value):
        return "vp"
    if re.search(r"\b(?:vp|vice president)\b", value):
        return "vp"
    for level in ("chief", "head", "director", "leader", "manager"):
        if term_in_text(value, level):
            return level
    return ""


def _level_matches(text: str, level: str) -> bool:
    if level == "vp":
        return bool(re.search(r"\b(?:s?vp|(?:senior )?vice president)\b", text))
    if level == "leader":
        return bool(re.search(r"\blead(?:er)?\b", text))
    return term_in_text(text, level)


def location_match(candidate: RawCandidate, locations: list[str]) -> str:
    if not locations:
        return "Not requested"
    text = clean_spaces(f"{candidate.title} {candidate.body} {candidate.evidence}")
    structured = re.search(r"\bLocation\s*:\s*([^·•|\n]{2,90})", text, re.IGNORECASE)
    if structured:
        location = clean_spaces(structured.group(1))
        canonical = canonical_location_from_text(location, locations)
        if canonical:
            return canonical
        # A labelled current location is authoritative. Do not accept a
        # requested place that appears later only in employment history or
        # unrelated blended search text.
        return ""
    title_location = canonical_location_from_text(candidate.title, locations)
    if title_location:
        return title_location
    fallback_text = clean_spaces(f"{candidate.title} {candidate.body}")[:600]
    fallback_location = canonical_location_from_text(fallback_text, locations)
    if not fallback_location:
        return ""
    location_offset = _first_location_offset(fallback_text, locations)
    preceding_text = normalize_text(fallback_text)[:location_offset]
    if re.search(
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+\d{4}\b",
        preceding_text,
    ):
        return ""
    return fallback_location


def location_match_tier(candidate: RawCandidate, locations: list[str]) -> tuple[str, str]:
    """Grade the candidate's location against the request.

    Returns ``(tier, label)`` where tier is one of ``exact``, ``fuzzy``,
    ``region``, ``city_mention``, ``unknown`` or ``out``. Only ``out`` — a known
    current location in a clearly different place — is a real location rejection;
    the rest are location-relevant and kept. The authoritative ``Location:`` field
    is respected so a historical mention never upgrades someone who is currently
    elsewhere (that is what distinguishes ``region``/``fuzzy`` from ``out``).
    """
    if not locations:
        return "exact", "Not requested"
    exact = location_match(candidate, locations)
    if exact:
        return "exact", exact
    text = clean_spaces(f"{candidate.title} {candidate.body} {candidate.evidence}")
    structured = re.search(r"\bLocation\s*:\s*([^·•|\n]{2,90})", text, re.IGNORECASE)
    if structured:
        current = clean_spaces(structured.group(1))
        state = _state_hit(current, locations)
        if state:
            return "region", f"Region: {state}"
        if _fuzzy_location_hit(current, locations):
            return "fuzzy", f"~{current}"
        return "out", f"Outside: {current}"
    # No authoritative current-location field. An unguarded prose match would
    # already have been returned by location_match (exact), so anything found here
    # is a weaker, possibly historical signal — kept, but flagged by its tier.
    state = _state_hit(text, locations)
    if state:
        return "region", f"Region: {state}"
    if _fuzzy_location_hit(candidate.title, locations):
        return "fuzzy", f"~{clean_spaces(candidate.title)[:60]}"
    if canonical_location_from_text(text, locations):
        return "city_mention", "Location mentioned"
    return "unknown", "Location unknown"


def _state_hit(text: str, locations: list[str]) -> str:
    for location in locations:
        for state in location_state_tokens(location):
            if term_in_text(text, state):
                return state
    return ""


def _fuzzy_location_hit(value: str, locations: list[str]) -> bool:
    target = normalize_text(value)
    if len(target) < 4:
        return False
    for location in locations:
        for variant in resolve_location(location).terms:
            variant_key = normalize_text(variant)
            if len(variant_key) < 4:
                continue
            if (
                max(fuzz.ratio(target, variant_key), fuzz.token_set_ratio(target, variant_key))
                >= _FUZZY_LOCATION_THRESHOLD
            ):
                return True
    return False


def _first_location_offset(text: str, locations: list[str]) -> int:
    normalized = normalize_text(text)
    offsets = [
        normalized.find(normalize_text(term))
        for location in locations
        for term in resolve_location(location).terms
        if normalize_text(term) and normalized.find(normalize_text(term)) >= 0
    ]
    return min(offsets) if offsets else len(normalized)


def canonical_location(location: str) -> str:
    return canonical_location_from_text(location, [location]) or clean_spaces(location)


def industry_matches(
    candidate: RawCandidate,
    industries: list[str],
    company_names: list[str],
    company_evidence: str = "",
) -> bool:
    if not industries:
        return True
    evidence = clean_spaces(f"{candidate.company} {candidate.designation} {candidate.evidence} {company_evidence}")
    return any(
        any_term_in_text(
            evidence,
            _INDUSTRY_EVIDENCE_TERMS.get(normalize_text(industry), [industry]),
        )
        for industry in industries
    )


def candidate_filter_reason(
    candidate: RawCandidate,
    *,
    roles: list[str],
    locations: list[str],
    industries: list[str],
    company_names: list[str],
    company_evidence: str = "",
    business_model: str = "Any",
    require_target_company: bool = False,
    include_terms: list[str] | None = None,
    exclude_terms: list[str] | None = None,
) -> str:
    """Return the first failed user-visible filter, or an empty string."""
    evidence = clean_spaces(
        f"{candidate.name} {candidate.designation} {candidate.company} "
        f"{candidate.title} {candidate.body} {candidate.evidence} {company_evidence}"
    )
    if exclude_terms and any_term_in_text(evidence, exclude_terms):
        return "excluded_terms"
    if include_terms and not all(term_in_text(evidence, term) for term in include_terms):
        return "required_terms"
    if not candidate_role_matches(candidate, roles):
        return "role"
    if require_target_company and company_names and not any(
        company_matches(candidate.company, company) for company in company_names
    ):
        return "target_company"
    # Only a clearly different *current* location is a location rejection. Near
    # matches (same state, fuzzy spelling, bare-city mention, unknown) are kept.
    if location_match_tier(candidate, locations)[0] == "out":
        return "location"
    if not industry_matches(candidate, industries, company_names, company_evidence):
        return "industry_company"
    if not business_model_matches(candidate, company_evidence, business_model):
        return "business_model"
    return ""


def business_model_matches(candidate: RawCandidate, company_evidence: str, business_model: str) -> bool:
    desired = normalize_text(business_model)
    if desired in {"", "any"}:
        return True
    evidence = clean_spaces(f"{candidate.company} {candidate.evidence} {company_evidence}")
    if desired in {"b2b only", "b2b"}:
        return any_term_in_text(evidence, _B2B_TERMS)
    if desired in {"b2c only", "b2c"}:
        return any_term_in_text(evidence, ["consumer", "customers", "users", "retail"])
    return True


def confidence_score(
    candidate: RawCandidate,
    roles: list[str],
    locations: list[str],
    industries: list[str],
    company_names: list[str],
    company_evidence: str,
    business_model: str = "Any",
) -> int:
    # A clean identity with a verified requested role and location should clear
    # the default confidence gate even when industry/company filters were not set.
    score = 60
    if roles and candidate_role_matches(candidate, roles):
        score += 15
    if company_names and any(company_matches(candidate.company, company) for company in company_names):
        score += 12
    if locations:
        tier, _ = location_match_tier(candidate, locations)
        score += LOCATION_TIER_WEIGHTS.get(tier, 0)
    if industries and industry_matches(candidate, industries, [], company_evidence):
        score += 8
    if len(candidate.sources_seen) > 1:
        score += 5
    if company_evidence:
        score += 3
    if normalize_text(business_model) not in {"", "any"}:
        score += 4
    return min(99, score)


def candidate_role_matches(candidate: RawCandidate, roles: list[str]) -> bool:
    """Match the current structured title when a search card provides one."""
    current_title = _structured_current_title(candidate)
    if current_title:
        return role_matches(current_title, roles)
    if (
        normalize_text(candidate.designation)
        and normalize_text(candidate.designation) == normalize_text(candidate.company)
    ):
        return False
    # Without a structured card, the result headline is safer than prose in the
    # body: body snippets routinely contain old positions and unrelated people.
    if clean_spaces(candidate.title) and not role_matches(candidate.title, roles):
        return False
    return role_matches(candidate.designation, roles)


def _structured_current_title(candidate: RawCandidate) -> str:
    text = clean_spaces(f"{candidate.body} {candidate.evidence}")
    match = re.search(r"\bTitle\s*:\s*([^·•|\n]{2,100})", text, re.IGNORECASE)
    return clean_spaces(match.group(1)) if match else ""


def _clean_identity(candidate: RawCandidate) -> bool:
    name = clean_spaces(candidate.name)
    designation = clean_spaces(candidate.designation)
    company = clean_spaces(candidate.company)
    name_key = normalize_text(name)
    company_key = normalize_text(company)
    designation_key = normalize_text(designation)
    if name_key in _INVALID_NAMES or not name_key:
        return False
    if len(name_key.split()) < 2 or len(name_key.split()) > 6:
        return False
    if re.search(r"\d|@", name):
        return False
    if not designation_key or len(designation_key.split()) > 18:
        return False
    if any(marker in designation.lower() for marker in _BAD_DESIGNATION_MARKERS):
        return False
    # Allow company to be Unknown/empty — the target_company gate handles this constraint.
    if company_key and len(company_key.split()) > 10:
        return False
    if any(marker in company.lower() for marker in _BAD_COMPANY_MARKERS):
        return False
    return True


def _reject(
    candidate: RawCandidate,
    reason: str,
    *,
    reviewable: bool = False,
    location_tier: str = "",
) -> RejectedCandidate:
    return RejectedCandidate(
        name=clean_spaces(candidate.name),
        designation=clean_spaces(candidate.designation),
        company=clean_spaces(candidate.company),
        linkedin_url=normalize_linkedin_url(candidate.linkedin_url) or candidate.linkedin_url,
        reason=reason,
        source=", ".join(sorted(candidate.sources_seen)) or candidate.source,
        evidence=clean_spaces(candidate.evidence)[:900],
        reviewable=reviewable,
        location_tier=location_tier,
    )


def _independent_source_count(sources: set[str]) -> int:
    return len(independent_source_families(sources))
