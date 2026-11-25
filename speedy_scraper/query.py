from __future__ import annotations

from itertools import product

from speedy_scraper.models import ScrapeConfig
from speedy_scraper.taxonomy import (
    location_query_groups,
    location_state_tokens,
    resolve_role,
    role_query_groups,
)
from speedy_scraper.text import normalize_text, quote_term, unique_terms

# Emit a profile-scoped X-ray so strong providers (e.g. the Google browser
# source, which sends the raw query) return LinkedIn *people* pages instead of
# ``/jobs/`` and ``/company/`` directory pages.  This mirrors the POC finder's
# ``company_pocs.PROFILE_SITE``.  Providers that choke on the path filter
# (DuckDuckGo, Bing) are handled downstream: ``sources.portable_query`` and
# ``sources._ddgs_query_variants`` relax ``site:linkedin.com/in`` back to a soft
# ``LinkedIn`` hint for them.  Defined locally (not imported from
# ``company_pocs``) to avoid pulling that module's heavy deps / a circular import.
PROFILE_SITE = "site:linkedin.com/in"

# Excludes that matter only on the *downgraded* path: once ``PROFILE_SITE`` is
# relaxed to a soft ``LinkedIn`` hint for weak providers, ``/jobs/`` and careers
# pages can reappear, so suppress those page types.  ``recruiter`` and ``hiring``
# are deliberately absent -- they match legitimate decision-maker profiles.
DISCOVERY_EXCLUDES = ("jobs", "careers", "recruitment")

# In the default (non-strict) plan each query is segregated by location: one
# OR-grouped query per location instead of a separate single-term query per role
# synonym and per location variant.  This collapses ~15 narrow requests per
# location into ~1, so the throttled browser finishes far faster, and only the
# precise LinkedIn location labels are used (the bare city token is dropped) so
# far fewer out-of-area profiles match.  ``MAX_ROLE_TERMS`` caps the OR group so
# the query stays within provider length limits.
MAX_ROLE_TERMS = 6

# Default-mode location OR-group is broadened for recall: precise labels first,
# then the bare city and the state token, so people the graded matcher will tier
# as region/city_mention are actually returned to be graded. Precision is
# preserved downstream by the location tier, not by narrowing the query.
MAX_LOCATION_TERMS = 5

_INDUSTRY_QUERY_TERMS = {
    "bfsi": ["BFSI", "banking", "financial services"],
    "banking": ["bank", "banking", "financial services"],
    "nbfc": ["NBFC", "non-banking financial company", "lending"],
    "services": ["services", "consulting", "IT services"],
    "gcc": ["GCC", "global capability center", "global capability centre"],
    "hr tech": ["HR Tech", "HR technology", "HR software"],
    "it": ["information technology", "IT services", "software technology"],
    "saas": ["SaaS", "software as a service"],
}


def build_queries(config: ScrapeConfig) -> list[str]:
    """Build a bounded mix of broad discovery and industry-focused queries.

    Role and location remain present throughout the plan. Short core queries improve
    recall, while alternating industry queries gather stronger evidence for validation.
    """
    specific_roles = [
        role
        for role in config.roles
        if resolve_role(role).function not in {"generic_vp", "generic_director"}
    ]
    strict_titles = normalize_text(config.query_mode) == "strict"
    if strict_titles:
        # Strict mode anchors one exact title per request (no OR), so every role
        # synonym and location variant becomes its own single-term query.
        role_groups = _single_term_groups(role_query_groups(specific_roles or config.roles)) or [[]]
        location_groups = _single_term_groups(location_query_groups(config.locations)) or [[]]
        industry_groups = _single_term_groups(_industry_query_groups(config.industries))
    else:
        # Default: one OR-grouped query per location (see MAX_ROLE_TERMS note).
        role_terms = _merged_role_terms(specific_roles or config.roles)
        role_groups = _chunk_terms(role_terms, MAX_ROLE_TERMS) or [[]]
        location_groups = location_query_groups(config.locations) or [[]]
        industry_groups = _industry_query_groups(config.industries)
    companies = unique_terms(config.company_names)
    business_clause = _business_model_clause(config.business_model)
    modifiers = _query_modifiers(config)

    core_discovery = _query_matrix(
        role_groups=role_groups,
        location_groups=location_groups,
        industry_groups=[[]],
        companies=[""],
        business_clause=business_clause,
        modifiers=modifiers,
        strict_titles=strict_titles,
    )
    industry_discovery = _query_matrix(
        role_groups=role_groups,
        location_groups=location_groups,
        industry_groups=industry_groups,
        companies=[""],
        business_clause=business_clause,
        modifiers=modifiers,
        strict_titles=strict_titles,
    ) if industry_groups else []
    discovery = _weave([(core_discovery, 1), (industry_discovery, 1)])

    core_company_scoped = _query_matrix(
        role_groups=role_groups,
        location_groups=location_groups,
        industry_groups=[[]],
        companies=companies,
        business_clause=business_clause,
        modifiers=modifiers,
        strict_titles=strict_titles,
    )
    industry_company_scoped = _query_matrix(
        role_groups=role_groups,
        location_groups=location_groups,
        industry_groups=industry_groups,
        companies=companies,
        business_clause=business_clause,
        modifiers=modifiers,
        strict_titles=strict_titles,
    ) if companies and industry_groups else []
    company_scoped = _weave([(core_company_scoped, 1), (industry_company_scoped, 1)])

    if config.require_target_company and company_scoped:
        ordered = company_scoped
    elif company_scoped:
        # Treat optional companies as strong search hints while retaining discovery.
        ordered = _weave([(company_scoped, 2), (discovery, 1)])
    else:
        ordered = discovery
    return _dedupe(ordered)[: config.max_queries]


def _query_matrix(
    *,
    role_groups: list[list[str]],
    location_groups: list[list[str]],
    industry_groups: list[list[str]],
    companies: list[str],
    business_clause: str,
    modifiers: str,
    strict_titles: bool,
) -> list[str]:
    if not companies:
        return []
    dimensions = (companies, role_groups, location_groups, industry_groups)
    indexed = list(product(*(range(len(values)) for values in dimensions)))
    # Cycle through every value in the largest dimension first. This prevents a
    # bounded plan from spending its whole budget on the first role or industry.
    coverage = [
        tuple(index % len(values) for values in dimensions)
        for index in range(max(len(values) for values in dimensions))
    ]
    combinations = _dedupe_indexes(
        [*coverage, *sorted(indexed, key=lambda indexes: (sum(indexes), max(indexes), indexes))]
    )
    queries: list[str] = []
    for company_index, role_index, location_index, industry_index in combinations:
        queries.append(
            _join(
                PROFILE_SITE,
                quote_term(companies[company_index]),
                _role_clause(role_groups[role_index], strict_titles=strict_titles),
                _location_clause(location_groups[location_index], strict_titles=strict_titles),
                _industry_clause(industry_groups[industry_index], strict_titles=strict_titles),
                business_clause,
                modifiers,
            )
        )
    return queries


def _or_clause(terms: list[str], *, strict: bool) -> str:
    """One quoted phrase in strict mode, else an ``("A" OR "B" ...)`` group.

    An OR group lets a single request cover every synonym/variant at once, which
    is what keeps the default plan to one query per location.  Weak providers that
    cannot parse the group are handled by ``sources.portable_query``, which keeps
    only the first term.
    """
    cleaned = unique_terms(terms)
    if not cleaned:
        return ""
    if strict or len(cleaned) == 1:
        return quote_term(cleaned[0])
    return "(" + " OR ".join(quote_term(term) for term in cleaned) + ")"


def _role_clause(terms: list[str], *, strict_titles: bool) -> str:
    return _or_clause(terms, strict=strict_titles)


def _location_clause(group: list[str], *, strict_titles: bool) -> str:
    """Build the location OR-group for a location.

    Strict mode keeps one precise label (no OR). Default mode ORs precise labels +
    bare city + state token (capped), so region/city near-matches are returned for
    the graded matcher to tier; precision is preserved by that tier, not the query.
    """
    variants = unique_terms(group)
    precise = _precise_location_variants(variants)
    if strict_titles:
        return _or_clause((precise or variants)[:1], strict=True)
    bare = [variant for variant in variants if variant not in precise]
    states = sorted(location_state_tokens(group[0])) if group else []
    ordered = unique_terms([*precise, *bare, *states])[:MAX_LOCATION_TERMS]
    return _or_clause(ordered, strict=False)


def _precise_location_variants(variants: list[str]) -> list[str]:
    precise = [
        variant
        for variant in variants
        if ("," in variant)
        or variant.lower().startswith("greater ")
        or variant.lower().endswith(" area")
    ]
    # Fall back to the raw variants when a location has no structured label.
    return precise or variants


def _industry_clause(terms: list[str], *, strict_titles: bool) -> str:
    return _or_clause(terms, strict=strict_titles)


def _merged_role_terms(roles: list[str]) -> list[str]:
    """Flatten every role's synonym groups into one ordered, de-duplicated list."""
    return unique_terms([term for group in role_query_groups(roles) for term in group])


def _chunk_terms(terms: list[str], size: int) -> list[list[str]]:
    cleaned = unique_terms(terms)
    step = max(1, size)
    return [cleaned[index : index + step] for index in range(0, len(cleaned), step)]


def _industry_query_groups(industries: list[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    for industry in unique_terms(industries):
        groups.append(
            unique_terms(_INDUSTRY_QUERY_TERMS.get(normalize_text(industry), [industry]))
        )
    return groups


def _business_model_clause(value: str) -> str:
    key = normalize_text(value)
    if key in {"b2b", "b2b only"}:
        return "B2B"
    if key in {"b2c", "b2c only"}:
        return "B2C"
    return ""


def _single_term_groups(groups: list[list[str]]) -> list[list[str]]:
    return [[term] for group in groups for term in unique_terms(group)]


def _query_modifiers(config: ScrapeConfig) -> str:
    include = " ".join(quote_term(term) for term in unique_terms(config.include_terms))
    positive_terms = {
        normalize_text(term)
        for term in [*config.roles, *config.locations, *config.industries, *config.include_terms]
    }
    # Append the default page-type excludes, but keep the self-exclusion guard so a
    # term the user asked for (as a role/location/industry/include) is never negated.
    candidate_excludes = unique_terms([*config.exclude_terms, *DISCOVERY_EXCLUDES])
    excludes = [
        term
        for term in candidate_excludes
        if normalize_text(term) not in positive_terms
    ]
    exclude = " ".join(f"-{quote_term(term)}" for term in excludes)
    return " ".join(part for part in (include, exclude) if part)


def _join(*parts: str) -> str:
    return " ".join(part for part in parts if part)


def _weave(weighted_stages: list[tuple[list[str], int]]) -> list[str]:
    indexes = [0] * len(weighted_stages)
    result: list[str] = []
    while any(indexes[index] < len(stage) for index, (stage, _weight) in enumerate(weighted_stages)):
        for index, (stage, weight) in enumerate(weighted_stages):
            end = min(len(stage), indexes[index] + max(1, weight))
            result.extend(stage[indexes[index] : end])
            indexes[index] = end
    return result


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        cleaned = " ".join(value.split())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _dedupe_indexes(values: list[tuple[int, ...]]) -> list[tuple[int, ...]]:
    return list(dict.fromkeys(values))
