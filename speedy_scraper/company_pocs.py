from __future__ import annotations

import argparse
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd

from speedy_scraper.background_jobs import (
    JobHeartbeat,
    read_json,
    stop_requested,
    update_status,
    write_json,
)
from speedy_scraper.company_profiles import (
    CompanyProfile,
    company_name,
    headline_company,
    profiles_by_name,
    resolve_company,
)
from speedy_scraper.linkedin import linkedin_id, normalize_linkedin_url
from speedy_scraper.models import DEFAULT_SOURCE_NAMES, SearchResult
from speedy_scraper.parser import candidates_from_results, parse_profile_fields
from speedy_scraper.pipeline import load_existing_people_keys, load_existing_urls
from speedy_scraper.sources import (
    SearchSource,
    SourceError,
    build_sources,
    close_sources,
    configure_google_challenge_wait,
)
from speedy_scraper.taxonomy import resolve_location, resolve_role
from speedy_scraper.text import (
    any_term_in_text,
    clean_spaces,
    normalize_text,
    term_in_text,
    unique_terms,
)
from speedy_scraper.validator import (
    company_match_strength,
    company_matches,
    location_match_tier,
    role_match_strength,
    role_matches,
)

# Graded location confidence for the POC finder. Here company+role is the primary
# key and location is a secondary signal, so near/out matches are kept (flagged by
# their label) rather than dropped — unless strict_location is on, which sends any
# non-exact (non-APAC) match to the review queue.
_POC_LOCATION_ADJUSTMENTS = {
    "exact": 6,
    "fuzzy": 4,
    "region": 3,
    "city_mention": 1,
    "unknown": -1,
    "out": -6,
}

COMPLETED_WITH_WARNINGS = "completed_with_warnings"
DEFAULT_RETRY_ATTEMPTS = 2
REVIEWABLE_REASONS = {"designation_mismatch", "location_mismatch", "linkedin_not_found"}
AI_MODE_SOURCE = "google_ai_mode"
MAX_AI_PEOPLE_PER_PROMPT = 8
# Short keyword prompts in the form people type into Google:
#   "<company>" senior marketing lead / CMO / VP / brand head <location> region LinkedIn profiles
# Google's AI answer then lists the people with their profile links. The company
# stays in quotes because a bare lowercase name ("profound") reads as an ordinary
# word. {roles} is filled with the designations selected for the job.
DEFAULT_AI_MODE_TEMPLATES = (
    '"{company}" senior marketing lead / CMO / VP marketing / brand head '
    "{location} region LinkedIn profiles",
    '"{company}" {roles} {location} region LinkedIn profiles',
)
MAX_PROMPT_ROLES = 6
_LOCATION_PHRASE = re.compile(
    r"\s*(?:\b(?:in|for|covering|across)\s+)?(?:the\s+)?\{location\}(?:\s+region)?",
    re.IGNORECASE,
)
_DECISION_MAKER = re.compile(
    r"\b(?:chief\s+\w+\s+officer|ceo|cmo|cto|coo|cro|cfo|cpo|cco|"
    r"co-?\s?founder|founder|president|managing director|general manager|"
    r"country manager|country head|regional head|head of apac|apac head)\b",
    re.IGNORECASE,
)
_SENIORITY = re.compile(
    r"\b(?:chief|svp|evp|vp|vice president|head|director|lead|leader|gm|"
    r"general manager|country manager|managing director|founder|co-?founder|president)\b",
    re.IGNORECASE,
)
_APAC_TERMS = ("apac", "apj", "asia pacific", "asia-pacific", "southeast asia", "south east asia", "sea region", "asean")
_APAC_LOCATIONS = {
    "singapore", "malaysia", "indonesia", "thailand", "vietnam", "philippines",
    "australia", "new zealand", "hong kong", "japan", "south korea", "korea",
    "india", "taiwan", "china",
}
_AI_TITLE_RE = re.compile(r"AI Mode title:\s*([^·|\n]{2,140})")
# "hiring" is deliberately absent: many decision-makers carry a #hiring badge or
# "we're hiring" headline, and profile-only site: filters already drop job posts.
DEFAULT_QUERY_EXCLUDES = ("jobs", "recruiter", "recruitment", "careers")
PROFILE_SITE = "site:linkedin.com/in"
MAX_ROLE_QUERY_TERMS = 4
TASK_DESIGNATION_SEPARATOR = "||"


@dataclass(frozen=True)
class CompanyPoc:
    name: str
    designation: str
    company: str
    linkedin_url: str
    source: str
    confidence: int
    evidence: str
    requested_company: str
    requested_designation: str
    location: str = ""
    location_match: str = ""

    def as_row(self) -> dict[str, object]:
        return {
            "Name": self.name,
            "Designation": self.designation,
            "Company": self.company,
            "LinkedIn ID": linkedin_id(self.linkedin_url),
            "LinkedIn URL": self.linkedin_url,
            "Location": self.location,
            "Location Match": self.location_match,
            "Source": self.source,
            "Confidence": self.confidence,
            "Match Evidence": self.evidence,
            "Requested Company": self.requested_company,
            "Requested Designation": self.requested_designation,
        }


def build_company_poc_tasks(
    companies: list[str],
    designations: list[str],
    locations: list[str] | None = None,
    include_terms: list[str] | None = None,
    exclude_terms: list[str] | None = None,
    query_passes: int = 1,
) -> list[dict[str, str]]:
    base_tasks: list[dict[str, str]] = []
    locs = unique_terms(locations) if locations else [""]
    include_clause = " ".join(f'"{_safe_quote(term)}"' for term in unique_terms(include_terms or []))
    roles = unique_terms(designations)
    for profile in profiles_by_name(unique_terms(companies)).values():
        company = profile.name
        company_clause = _or_clause(profile.query_names)
        excludes = unique_terms([*DEFAULT_QUERY_EXCLUDES, *(exclude_terms or []), *profile.exclude])
        exclude_clause = " ".join(f'-"{_safe_quote(term)}"' for term in excludes)
        # Requested roles first, then one search for this company's own title
        # conventions (e.g. "Managing Director Marketing" at Accenture).
        role_specs = [(role, role, _role_or_clause(role)) for role in roles]
        # Titles already covered by a selected role's synonyms would only repeat a search.
        covered = {
            normalize_text(term) for role in roles for term in resolve_role(role).terms
        }
        company_titles = [
            title for title in profile.titles_for(roles)
            if normalize_text(title) not in covered
        ]
        for start in range(0, len(company_titles), MAX_ROLE_QUERY_TERMS):
            chunk = company_titles[start : start + MAX_ROLE_QUERY_TERMS]
            role_specs.append(
                (
                    " / ".join(chunk),
                    TASK_DESIGNATION_SEPARATOR.join([*chunk, *roles]),
                    _or_clause(chunk),
                )
            )
        for designation, designation_set, role_clause in role_specs:
            for loc in locs:
                loc_clause = f" {_or_clause(location_query_terms(loc))}" if loc else ""
                base_tasks.append(
                    {
                        "company": company,
                        "company_aliases": TASK_DESIGNATION_SEPARATOR.join(profile.aliases),
                        "company_clause": company_clause,
                        "designation": designation,
                        "designations": designation_set,
                        "location": loc,
                        "role_clause": role_clause,
                        "location_clause": loc_clause.strip(),
                        "include_clause": include_clause,
                        "exclude_clause": exclude_clause,
                        "query": clean_spaces(
                            f"{PROFILE_SITE} {company_clause} "
                            f"{role_clause}{loc_clause} {include_clause} {exclude_clause}"
                        ),
                    }
                )
    passes = max(1, min(int(query_passes or 1), 8))
    if passes == 1:
        return base_tasks

    tasks: list[dict[str, str]] = []
    for task in base_tasks:
        for variant_index, query in enumerate(_company_query_variants(task), start=1):
            if variant_index > passes:
                break
            tasks.append({
                **task,
                "query": query,
                "query_variant": str(variant_index),
            })
    return tasks


def build_ai_mode_tasks(
    companies: list[str],
    designations: list[str],
    locations: list[str] | None = None,
    templates: list[str] | None = None,
) -> list[dict[str, str]]:
    """One natural-language AI Mode prompt per company × template × location.

    The selected designations are carried for validation only; the prompts
    themselves stay broad so AI Mode can name whoever actually holds the job.
    """
    prompts = unique_terms(templates or []) or list(DEFAULT_AI_MODE_TEMPLATES)
    roles = unique_terms(designations)
    tasks: list[dict[str, str]] = []
    for company in unique_terms([company_name(line) for line in companies]):
        for loc in (unique_terms(locations) if locations else [""]):
            seen: set[str] = set()
            for template in prompts:
                query = render_ai_mode_prompt(template, company, loc, roles)
                if not query or normalize_text(query) in seen:
                    continue
                seen.add(normalize_text(query))
                tasks.append(
                    {
                        "company": company,
                        "designation": " / ".join(roles),
                        "designations": TASK_DESIGNATION_SEPARATOR.join(roles),
                        "location": loc,
                        "role_clause": "",
                        "query": query,
                        "only_source": AI_MODE_SOURCE,
                    }
                )
    return tasks


def render_ai_mode_prompt(
    template: str,
    company: str,
    location: str = "",
    roles: list[str] | None = None,
) -> str:
    """Fill {company}, {location} and {roles} into one AI Mode prompt.

    Without a location the "{location} region" phrase is dropped; without roles
    a {roles} template falls back to the generic senior-marketing wording.
    """
    text = str(template or "")
    if not clean_spaces(location):
        text = _LOCATION_PHRASE.sub("", text)
    role_text = " / ".join(unique_terms(roles or [])[:MAX_PROMPT_ROLES]) or (
        "senior marketing lead / CMO / VP marketing / brand head"
    )
    text = (
        text.replace("{company}", clean_spaces(company))
        .replace("{location}", clean_spaces(location))
        .replace("{roles}", role_text)
    )
    return clean_spaces(text)


def _task_applies(task: dict[str, Any], source_name: str) -> bool:
    """AI Mode prompts go only to AI Mode; ``site:`` queries go everywhere else."""
    only = str(task.get("only_source") or "")
    if only:
        return source_name == only
    return source_name != AI_MODE_SOURCE


def _search_pairs(tasks: list[dict[str, str]], sources: list[SearchSource]) -> list[tuple[int, int]]:
    return [
        (task_index, source_index)
        for task_index, task in enumerate(tasks)
        for source_index, source in enumerate(sources)
        if _task_applies(task, source.name)
    ]


def _pairs_completed(pairs: list[tuple[int, int]], task_index: int, source_index: int) -> int:
    cursor = (task_index, source_index)
    return sum(1 for pair in pairs if pair < cursor)


def _role_or_clause(designation: str) -> str:
    """OR the designation with its closest taxonomy synonyms in one search.

    Google and Bing honour ``OR`` groups, so one request covers "Head of
    Marketing", "Marketing Head", etc. instead of one request per spelling.
    Portable providers collapse the group to its first term (see
    ``sources.portable_query``); validation still checks every synonym.
    """
    terms: list[str] = []
    seen: set[str] = set()
    for term in [designation, *resolve_role(designation).terms]:
        cleaned = _safe_quote(term)
        key = normalize_text(cleaned)
        # Skip separator-only variants ("VP -", "Head – Marketing") that search
        # engines tokenise identically to a spelling already in the group.
        if not key or key in seen or not re.fullmatch(r"[\w&.'/ -]+", cleaned) or cleaned.endswith("-"):
            continue
        seen.add(key)
        terms.append(cleaned)
        if len(terms) >= MAX_ROLE_QUERY_TERMS:
            break
    return _or_clause(terms)


def _or_clause(terms: list[str]) -> str:
    quoted = [f'"{_safe_quote(term)}"' for term in unique_terms(terms) if _safe_quote(term)]
    if len(quoted) <= 1:
        return quoted[0] if quoted else ""
    return "(" + " OR ".join(quoted) + ")"


def location_query_terms(location: str, limit: int = 2) -> list[str]:
    """Short spellings of a location for the query: Bengaluru → Bengaluru, Bangalore.

    Comma/slash forms ("Bengaluru, Karnataka, India") and "Area" forms contain a
    short spelling already, so they only waste query words.
    """
    terms = [
        term for term in resolve_location(location).terms
        if not re.search(r"[,/]", term) and "area" not in term.lower()
    ]
    return unique_terms(terms or [location])[:limit]


def _company_query_variants(task: dict[str, str]) -> list[str]:
    """Create distinct high-signal queries for user-selected search depth."""
    base = str(task.get("query") or "").strip()
    company = _safe_quote(str(task.get("company") or ""))
    location = _safe_quote(str(task.get("location") or ""))
    if not base:
        return []
    company_clause = str(task.get("company_clause") or f'"{company}"')
    role_clause = str(task.get("role_clause") or "")
    filters = f'{task.get("include_clause") or ""} {task.get("exclude_clause") or ""}'
    loc_clause = str(task.get("location_clause") or (f'"{location}"' if location else ""))
    subdomain = resolve_location(location).linkedin_subdomain if location else ""

    candidates = [
        base,
        # LinkedIn serves profiles on country subdomains (sg.linkedin.com/in/...),
        # which is a stronger location signal than a quoted city in the snippet.
        f'site:{subdomain}.linkedin.com/in {company_clause} {role_clause} {filters}'
        if subdomain
        else "",
        f'{PROFILE_SITE} "at {company}" {role_clause} {loc_clause} {filters}',
        f'{PROFILE_SITE} "Experience: {company}" {role_clause} {loc_clause} {filters}',
        f'{PROFILE_SITE} {company_clause} {role_clause} {filters}' if location else "",
        f'{PROFILE_SITE} "Company: {company}" {role_clause} {loc_clause} {filters}',
    ]
    return list(dict.fromkeys(" ".join(value.split()) for value in candidates if value.strip()))


def run_company_poc_job(
    job_dir: Path | str,
    *,
    source_builder=None,
) -> list[CompanyPoc]:
    path = Path(job_dir)
    config = read_json(path / "config.json", default={})
    if not isinstance(config, dict):
        raise ValueError("Invalid company POC job config")
    checkpoint_path = path / "checkpoint.json"
    checkpoint = read_json(checkpoint_path, default={})
    requested_sources = _strings(config.get("sources")) or list(DEFAULT_SOURCE_NAMES)
    site_tasks = build_company_poc_tasks(
        _strings(config.get("companies")),
        _strings(config.get("designations")),
        _strings(config.get("locations")),
        _strings(config.get("include_terms")),
        _strings(config.get("exclude_terms")),
        int(config.get("query_passes") or 1),
    )
    ai_tasks = (
        build_ai_mode_tasks(
            _strings(config.get("companies")),
            _strings(config.get("designations")),
            _strings(config.get("locations")),
            _strings(config.get("ai_mode_templates")),
        )
        if AI_MODE_SOURCE in requested_sources and site_tasks
        else []
    )
    # AI Mode prompts run first: they name the people who actually hold the
    # job, which the strict site: queries frequently miss.
    tasks = [*ai_tasks, *site_tasks]
    if not tasks:
        raise ValueError("Enter at least one company and one designation")
    strict_location = bool(config.get("strict_location"))
    sources: list[SearchSource] = configure_google_challenge_wait(
        (source_builder or build_sources)(requested_sources),
        int(config.get("google_manual_challenge_seconds") or 0),
    )
    pairs = _search_pairs(tasks, sources)
    resolved_ai_names: set[str] = set()
    ai_resolver = _pick_ai_resolver(sources)
    target_count = max(1, int(config.get("target_count") or 100))
    max_results = max(1, int(config.get("max_results_per_search") or 20))
    headless = bool(config.get("browser_headless", True))
    pocs = (
        filter_company_pocs(
            [_poc_from_data(item) for item in checkpoint.get("pocs", [])],
            profiles_by_name(_strings(config.get("companies"))),
        )
        if checkpoint
        else []
    )
    rejections = list(checkpoint.get("rejections", [])) if checkpoint else []
    errors = list(checkpoint.get("errors", [])) if checkpoint else []
    source_errors = list(
        (checkpoint.get("source_errors") or checkpoint.get("errors") or [])
    ) if checkpoint else []
    task_index = int(checkpoint.get("task_index") or 0) if checkpoint else 0
    source_index = int(checkpoint.get("source_index") or 0) if checkpoint else 0
    retry_queue = [
        dict(item) for item in checkpoint.get("retry_queue", [])
        if isinstance(item, dict)
    ] if checkpoint else []
    retry_queue = _coalesce_retry_queue(retry_queue)
    if config.get("retry_failed_searches") and not retry_queue and source_errors:
        # Migrate pre-v2 completed jobs that only stored provider errors. Their
        # exact failed cursor was not persisted, so replay each task once through
        # the current fallback policy instead of silently doing nothing.
        failed_source = str(source_errors[0]).split(":", 1)[0].strip() or "google_browser"
        for index, task in enumerate(tasks):
            retry_queue = _upsert_retry(
                retry_queue,
                task_index=index,
                task=task,
                failed_source=failed_source,
                reason="Migrated from a pre-recovery checkpoint",
                challenge="challenge" in " ".join(source_errors).lower(),
            )
    if config.get("retry_failed_searches") and retry_queue:
        # A targeted recovery is allowed to revisit the provider that previously
        # failed; the user may have solved its CAPTCHA or the provider may have
        # recovered since the original attempt.
        for item in retry_queue:
            item["attempted_sources"] = []
            item["attempts"] = 0
        config["retry_failed_searches"] = False
        write_json(path / "config.json", config)
    retry_attempts = max(1, int(config.get("retry_attempts") or DEFAULT_RETRY_ATTEMPTS))
    include_terms = _strings(config.get("include_terms"))
    exclude_terms = _strings(config.get("exclude_terms"))
    provider_outcomes = _provider_outcomes(
        checkpoint.get("provider_outcomes") if checkpoint else None,
        [source.name for source in sources],
    )
    existing_files = [Path(item) for item in _strings(config.get("existing_files"))]
    existing_urls = load_existing_urls(existing_files)
    existing_people = load_existing_people_keys(existing_files)
    seen = {poc.linkedin_url for poc in pocs if poc.linkedin_url} | existing_urls
    seen_people = {f"{normalize_text(poc.name)}|{normalize_text(poc.company)}" for poc in pocs}
    seen_people |= existing_people
    captcha_required = bool(checkpoint.get("captcha_required")) if checkpoint else False
    disabled_sources: set[str] = set()
    successful_task_keys: set[tuple[int, str]] = set()
    try:
        _write_poc_status(
            path,
            "running",
            pocs,
            task_index,
            len(tasks),
            "POC search running",
            searches_completed=_pairs_completed(pairs, task_index, source_index),
            searches_total=len(pairs),
            provider_outcomes=provider_outcomes,
            retry_count=sum(int(item.get("attempts") or 0) for item in retry_queue),
            failed_searches=len(retry_queue),
        )
        while task_index < len(tasks) and len(pocs) < target_count:
            if stop_requested(path):
                _save_poc_checkpoint(
                    checkpoint_path,
                    pocs,
                    rejections,
                    errors,
                    task_index,
                    source_index,
                    retry_queue=retry_queue,
                    provider_outcomes=provider_outcomes,
                    source_errors=source_errors,
                    captcha_required=captcha_required,
                )
                csv_path, xlsx_path = write_company_poc_exports(
                    pocs, rejections, path / "Company_Designation_POCs_partial"
                )
                _write_poc_status(
                    path,
                    "paused",
                    pocs,
                    task_index,
                    len(tasks),
                    "Paused safely; completed searches will not repeat",
                    csv_path=str(csv_path),
                    xlsx_path=str(xlsx_path),
                )
                return pocs

            task = tasks[task_index]
            source = sources[source_index]
            if not _task_applies(task, source.name):
                source_index += 1
                if source_index >= len(sources):
                    source_index = 0
                    task_index += 1
                continue
            searches_completed = _pairs_completed(pairs, task_index, source_index)
            _write_poc_status(
                path,
                "running",
                pocs,
                task_index,
                len(tasks),
                f"Searching {task['company']} · {task['designation']} · {source.name}",
                searches_completed=searches_completed,
                searches_total=len(pairs),
                current_company=task["company"],
                current_designation=task["designation"],
                current_source=source.name,
                current_query=task["query"],
                provider_outcomes=provider_outcomes,
                retry_count=sum(int(item.get("attempts") or 0) for item in retry_queue),
                failed_searches=len(retry_queue),
            )
            task_key = _retry_key(task_index, task)
            if source.name in disabled_sources:
                # A challenged browser provider is disabled for the rest of this
                # run. Do not repeatedly hit the same blocked session for every
                # company/role pair; retain one company-scoped recovery item.
                if task_key not in successful_task_keys:
                    retry_queue = _upsert_retry(
                        retry_queue,
                        task_index=task_index,
                        task=task,
                        failed_source=source.name,
                        reason=f"{source.name} was disabled after a provider challenge",
                        challenge=True,
                    )
                source_index += 1
                if source_index >= len(sources):
                    source_index = 0
                    task_index += 1
                _save_poc_checkpoint(
                    checkpoint_path,
                    pocs,
                    rejections,
                    errors,
                    task_index,
                    source_index,
                    retry_queue=retry_queue,
                    provider_outcomes=provider_outcomes,
                    source_errors=source_errors,
                    captcha_required=captcha_required,
                )
                continue
            try:
                results = []
                with JobHeartbeat(
                    path,
                    activity="Public search request in progress",
                    current_company=task["company"],
                    current_designation=task["designation"],
                    current_source=source.name,
                ):
                    results = source.search(
                        task["query"], max_results=max_results, headless=headless
                    )
                _record_provider_outcome(
                    provider_outcomes,
                    source.name,
                    result_count=len(results),
                    empty=not results,
                )
                resolved, unresolved, resolve_error = _resolve_ai_mode_people(
                    path,
                    source,
                    ai_resolver or source,
                    task,
                    resolved_ai_names,
                    max_results=max_results,
                    headless=headless,
                )
                results = [*results, *resolved]
                _record_unresolved_people(rejections, unresolved, task, source.name)
                if resolve_error is not None:
                    message = f"{source.name}: {resolve_error}"
                    for bucket in (errors, source_errors):
                        if message not in bucket:
                            bucket.append(message)
                    captcha_required = captcha_required or resolve_error.challenge
                    if resolve_error.disable_source:
                        disabled_sources.add(source.name)
                if results or resolved or unresolved:
                    successful_task_keys.add(task_key)
                    retry_queue = _remove_retry_for_task(retry_queue, task_key)
            except SourceError as exc:
                message = f"{source.name}: {exc}"
                if message not in errors:
                    errors.append(message)
                if message not in source_errors:
                    source_errors.append(message)
                results = []
                captcha_required = captcha_required or exc.challenge
                if exc.disable_source:
                    disabled_sources.add(source.name)
                _record_provider_outcome(
                    provider_outcomes,
                    source.name,
                    attempt=True,
                    error=True,
                    challenge=exc.challenge,
                )
                if task_key not in successful_task_keys:
                    retry_queue = _upsert_retry(
                        retry_queue,
                        task_index=task_index,
                        task=task,
                        failed_source=source.name,
                        reason=str(exc),
                        challenge=exc.challenge,
                    )
                update_status(
                    path,
                    source_errors=source_errors,
                    captcha_required=captcha_required,
                    captcha_source=source.name,
                    fallback_recommended=True,
                    provider_outcomes=provider_outcomes,
                    failed_searches=len(retry_queue),
                )
            _consume_results(
                results,
                task,
                pocs,
                rejections,
                seen,
                seen_people,
                include_terms=include_terms,
                exclude_terms=exclude_terms,
                strict_location=strict_location,
            )

            source_index += 1
            if source_index >= len(sources):
                source_index = 0
                task_index += 1
            _save_poc_checkpoint(
                checkpoint_path,
                pocs,
                rejections,
                errors,
                task_index,
                source_index,
                retry_queue=retry_queue,
                provider_outcomes=provider_outcomes,
                source_errors=source_errors,
                captcha_required=captcha_required,
            )
            _write_poc_status(
                path,
                "running",
                pocs,
                task_index,
                len(tasks),
                f"Found {len(pocs)} POCs · completed {task_index}/{len(tasks)} query groups",
                searches_completed=_pairs_completed(pairs, task_index, source_index),
                searches_total=len(pairs),
                current_company=task["company"],
                current_designation=task["designation"],
                current_source=source.name,
                captcha_required=captcha_required,
                captcha_source=source.name if captcha_required else "",
                provider_outcomes=provider_outcomes,
                retry_count=sum(int(item.get("attempts") or 0) for item in retry_queue),
                failed_searches=len(retry_queue),
                source_errors=source_errors,
            )

        retry_queue, captcha_required = _retry_failed_searches(
            path,
            tasks,
            sources,
            pocs,
            rejections,
            seen,
            seen_people,
            retry_queue,
            provider_outcomes,
            errors,
            source_errors,
            captcha_required,
            max_results=max_results,
            headless=headless,
            max_attempts=retry_attempts,
            checkpoint_path=checkpoint_path,
            include_terms=include_terms,
            exclude_terms=exclude_terms,
            strict_location=strict_location,
        )

        csv_path, xlsx_path = write_company_poc_exports(
            pocs, rejections, path / "Company_Designation_POCs"
        )
        final_state = COMPLETED_WITH_WARNINGS if retry_queue or errors else "completed"
        final_message = (
            f"Completed with warnings: {len(pocs)} matched POCs; "
            f"{len(retry_queue)} searches still need recovery"
            if final_state == COMPLETED_WITH_WARNINGS
            else f"Completed with {len(pocs)} matched POCs"
        )
        _save_poc_checkpoint(
            checkpoint_path,
            pocs,
            rejections,
            errors,
            task_index,
            source_index,
            retry_queue=retry_queue,
            provider_outcomes=provider_outcomes,
            source_errors=source_errors,
            captcha_required=captcha_required,
            warning_state=final_state,
        )
        _write_poc_status(
            path,
            final_state,
            pocs,
            task_index,
            len(tasks),
            final_message,
            csv_path=str(csv_path),
            xlsx_path=str(xlsx_path),
            provider_outcomes=provider_outcomes,
            retry_count=sum(int(item.get("attempts") or 0) for item in retry_queue),
            failed_searches=len(retry_queue),
            source_errors=source_errors,
            captcha_required=captcha_required,
            manual_recovery_available=bool(captcha_required),
            cloud_manual_recovery=False,
            fallback_recommended=bool(source_errors),
        )
        return pocs
    except Exception as exc:
        _save_poc_checkpoint(
            checkpoint_path,
            pocs,
            rejections,
            errors,
            task_index,
            source_index,
            retry_queue=retry_queue,
            provider_outcomes=provider_outcomes,
            source_errors=source_errors,
            captcha_required=captcha_required,
        )
        _write_poc_status(path, "failed", pocs, task_index, len(tasks), str(exc))
        raise
    finally:
        close_sources(sources)


def _provider_outcomes(value: object, source_names: list[str]) -> dict[str, dict[str, int]]:
    raw = value if isinstance(value, dict) else {}
    outcomes: dict[str, dict[str, int]] = {}
    for name in unique_terms(source_names):
        raw_existing = raw.get(name)
        existing: dict[str, Any] = raw_existing if isinstance(raw_existing, dict) else {}
        outcomes[name] = {
            "attempts": int(existing.get("attempts") or 0),
            "successful_searches": int(existing.get("successful_searches") or 0),
            "empty_searches": int(existing.get("empty_searches") or 0),
            "errors": int(existing.get("errors") or 0),
            "challenges": int(existing.get("challenges") or 0),
            "results": int(existing.get("results") or 0),
        }
    return outcomes


def _record_provider_outcome(
    outcomes: dict[str, dict[str, int]],
    source_name: str,
    *,
    attempt: bool = False,
    result_count: int | None = None,
    empty: bool = False,
    error: bool = False,
    challenge: bool = False,
) -> None:
    bucket = outcomes.setdefault(
        source_name,
        {
            "attempts": 0,
            "successful_searches": 0,
            "empty_searches": 0,
            "errors": 0,
            "challenges": 0,
            "results": 0,
        },
    )
    if attempt or result_count is not None:
        bucket["attempts"] += 1
    if result_count is not None:
        bucket["results"] += max(0, int(result_count))
        if result_count:
            bucket["successful_searches"] += 1
    if empty:
        bucket["empty_searches"] += 1
    if error:
        bucket["errors"] += 1
    if challenge:
        bucket["challenges"] += 1


def _upsert_retry(
    queue: list[dict[str, Any]],
    *,
    task_index: int,
    task: dict[str, str],
    failed_source: str,
    reason: str,
    challenge: bool,
) -> list[dict[str, Any]]:
    key = _retry_key(task_index, task)
    for item in queue:
        item_key = _retry_key(int(item.get("task_index") or 0), item)
        if item_key == key:
            item["reason"] = reason
            item["challenge"] = bool(item.get("challenge") or challenge)
            attempted = [str(value) for value in item.get("attempted_sources") or []]
            if failed_source not in attempted:
                attempted.append(failed_source)
            item["attempted_sources"] = attempted
            failed_sources = [str(value) for value in item.get("failed_sources") or []]
            if failed_source not in failed_sources:
                failed_sources.append(failed_source)
            item["failed_sources"] = failed_sources
            item["failed_source"] = failed_source
            return queue
    queue.append(
        {
            "task_index": int(task_index),
            "company": str(task.get("company") or ""),
            "company_aliases": str(task.get("company_aliases") or ""),
            "designation": str(task.get("designation") or ""),
            "designations": str(task.get("designations") or ""),
            "location": str(task.get("location") or ""),
            "role_clause": str(task.get("role_clause") or ""),
            "query": str(task.get("query") or ""),
            "only_source": str(task.get("only_source") or ""),
            "failed_source": failed_source,
            "failed_sources": [failed_source],
            "attempted_sources": [failed_source],
            "attempts": 0,
            "reason": reason,
            "challenge": bool(challenge),
        }
    )
    return queue


def _retry_key(task_index: int, task: dict[str, Any]) -> tuple[int, str]:
    return int(task_index), str(task.get("query") or "")


def _coalesce_retry_queue(queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge legacy provider-scoped entries into one company-scoped retry item."""
    merged: dict[tuple[int, str], dict[str, Any]] = {}
    order: list[tuple[int, str]] = []
    for raw in queue:
        item = dict(raw)
        key = _retry_key(int(item.get("task_index") or 0), item)
        current = merged.get(key)
        if current is None:
            item["attempted_sources"] = [
                str(value) for value in item.get("attempted_sources") or [] if str(value)
            ]
            failed_sources = [
                str(value) for value in item.get("failed_sources") or [] if str(value)
            ]
            if item.get("failed_source") and str(item["failed_source"]) not in failed_sources:
                failed_sources.append(str(item["failed_source"]))
            item["failed_sources"] = failed_sources
            merged[key] = item
            order.append(key)
            continue
        attempted = [str(value) for value in current.get("attempted_sources") or []]
        for value in item.get("attempted_sources") or []:
            if str(value) and str(value) not in attempted:
                attempted.append(str(value))
        failed_sources = [str(value) for value in current.get("failed_sources") or []]
        for value in [*(item.get("failed_sources") or []), item.get("failed_source")]:
            if str(value) and str(value) not in failed_sources:
                failed_sources.append(str(value))
        current["attempted_sources"] = attempted
        current["failed_sources"] = failed_sources
        current["failed_source"] = str(item.get("failed_source") or current.get("failed_source") or "")
        current["reason"] = str(item.get("reason") or current.get("reason") or "")
        current["challenge"] = bool(current.get("challenge") or item.get("challenge"))
        current["attempts"] = max(int(current.get("attempts") or 0), int(item.get("attempts") or 0))
    return [merged[key] for key in order]


def _remove_retry_for_task(
    queue: list[dict[str, Any]], key: tuple[int, str]
) -> list[dict[str, Any]]:
    return [
        item for item in queue
        if _retry_key(int(item.get("task_index") or 0), item) != key
    ]


def _consume_results(
    results: list,
    task: dict[str, str],
    pocs: list[CompanyPoc],
    rejections: list[dict[str, Any]],
    seen: set[str],
    seen_people: set[str],
    *,
    include_terms: list[str] | None = None,
    exclude_terms: list[str] | None = None,
    strict_location: bool = False,
) -> None:
    rejected_urls = {
        str(item.get("LinkedIn URL") or "")
        for item in rejections
        if isinstance(item, dict)
    }
    for candidate in candidates_from_results(results):
        canonical = normalize_linkedin_url(candidate.linkedin_url)
        identity = f"{normalize_text(candidate.name)}|{normalize_text(candidate.company)}"
        if not canonical or canonical in seen or identity in seen_people:
            continue
        poc, reason = _match_candidate(
            candidate,
            task["company"],
            _task_designations(task),
            location=task.get("location", ""),
            include_terms=include_terms or [],
            exclude_terms=exclude_terms or [],
            strict_location=strict_location,
            profile=_task_profile(task),
        )
        if poc:
            pocs.append(poc)
            seen.add(canonical)
            seen_people.add(f"{normalize_text(poc.name)}|{normalize_text(poc.company)}")
            continue
        if canonical in rejected_urls:
            continue
        rejected_urls.add(canonical)
        rejections.append(
            {
                "Name": candidate.name,
                "Designation": candidate.designation,
                "Company": candidate.company,
                "LinkedIn URL": canonical,
                "Source": candidate.source,
                "Evidence": clean_spaces(f"{candidate.title} {candidate.body}")[:700],
                "Requested Company": task["company"],
                "Requested Designation": task["designation"],
                "Reason": reason,
                "Reviewable": _reviewable_rejection(candidate, task, reason),
            }
        )


def _pick_ai_resolver(sources: list[SearchSource]) -> SearchSource | None:
    """Pick a non-AI-Mode source to look up profile URLs for named people.

    Prefer a real Google browser (richest ``site:`` results), then ddgs, then
    any other provider. Returns ``None`` when only AI Mode is selected, in which
    case the AI Mode tab itself resolves lookups via a classic results page.
    """
    order = {"google_browser": 0, "ddgs": 1, "bing_browser": 2, "duckduckgo_browser": 3}
    candidates = [source for source in sources if source.name != AI_MODE_SOURCE]
    if not candidates:
        return None
    return min(candidates, key=lambda source: order.get(source.name, 9))


def _resolve_ai_mode_people(
    path: Path,
    source: SearchSource,
    resolver: SearchSource,
    task: dict[str, str],
    resolved_names: set[str],
    *,
    max_results: int,
    headless: bool,
) -> tuple[list[SearchResult], list[Any], SourceError | None]:
    """Find the LinkedIn profile of each person AI Mode named without a link.

    Returns profile results annotated with the AI Mode title, the people whose
    profile could not be found, and the provider error that stopped the
    lookups (if any) so the AI answer already collected is never discarded.
    """
    pop = getattr(source, "pop_unlinked_people", None)
    if not callable(pop):
        return [], [], None
    people = list(pop() or [])[:MAX_AI_PEOPLE_PER_PROMPT]
    company = str(task.get("company") or "")
    resolved: list[SearchResult] = []
    unresolved: list[Any] = []
    for index, person in enumerate(people):
        key = f"{normalize_text(person.name)}|{normalize_text(company)}"
        if key in resolved_names:
            continue
        resolved_names.add(key)
        best: SearchResult | None = None
        for query in person_lookup_queries(person.name, company, person.title, task.get("location", "")):
            try:
                with JobHeartbeat(
                    path,
                    activity=f"Finding LinkedIn profile for {person.name}",
                    current_company=company,
                    current_designation=person.title,
                    current_source=resolver.name,
                ):
                    hits = resolver.search(query, max_results=min(max_results, 5), headless=headless)
            except SourceError as exc:
                unresolved.extend(people[index:])
                return resolved, unresolved, exc
            matches = [
                hit for hit in hits
                if normalize_linkedin_url(hit.href) and _same_person(person.name, hit.title)
            ]
            if matches:
                best = matches[0]
                break
        if best is None:
            unresolved.append(person)
            continue
        resolved.append(
            replace(
                best,
                body=clean_spaces(f"{best.body} · AI Mode title: {person.title}"),
            )
        )
    return resolved, unresolved, None


def person_lookup_queries(name: str, company: str, title: str = "", location: str = "") -> list[str]:
    """Follow-up searches for one person the AI answer named, strictest first.

    1. ``site:linkedin.com/in "Name" "Company"`` — the profile itself.
    2. ``"Name" "Company" <title> LinkedIn`` — no site filter, for profiles
       whose snippet doesn't repeat the company the way AI Mode spelled it.
    3. ``site:linkedin.com/in "Name" <location>`` — when the company name on
       the profile differs (rebrand, parent group, abbreviation).
    Only hits that are linkedin.com/in profiles of the same person are kept.
    """
    person = _safe_quote(name)
    org = _safe_quote(company)
    if not person:
        return []
    short_title = clean_spaces(re.split(r"[,(|·]", _safe_quote(title or ""), maxsplit=1)[0])[:60]
    loc = _safe_quote(location)
    queries = [
        f'{PROFILE_SITE} "{person}" "{org}"' if org else f'{PROFILE_SITE} "{person}"',
        f'"{person}" "{org}" {short_title} LinkedIn' if org else "",
        f'{PROFILE_SITE} "{person}" {_or_clause(location_query_terms(loc))}' if loc else "",
    ]
    return list(dict.fromkeys(clean_spaces(query) for query in queries if query.strip()))


def _same_person(name: str, result_title: str) -> bool:
    tokens = [token for token in normalize_text(name).split() if len(token) > 1]
    if len(tokens) < 2:
        return False
    head = normalize_text(re.split(r"\s+[-–—|]\s+", str(result_title or ""), maxsplit=1)[0])
    head_tokens = set(head.split())
    return tokens[0] in head_tokens and tokens[-1] in head_tokens


def _record_unresolved_people(
    rejections: list[dict[str, Any]],
    people: list[Any],
    task: dict[str, str],
    source_name: str,
) -> None:
    """Keep AI Mode names without a findable profile visible in the review queue."""
    existing = {
        (normalize_text(str(item.get("Name") or "")), normalize_text(str(item.get("Company") or "")))
        for item in rejections
        if isinstance(item, dict)
    }
    for person in people:
        key = (normalize_text(person.name), normalize_text(task["company"]))
        if key in existing:
            continue
        existing.add(key)
        rejections.append(
            {
                "Name": person.name,
                "Designation": person.title,
                "Company": task["company"],
                "LinkedIn URL": "",
                "Source": source_name,
                "Evidence": clean_spaces(f"AI Mode: {person.context}")[:700],
                "Requested Company": task["company"],
                "Requested Designation": task["designation"],
                "Reason": "linkedin_not_found",
                "Reviewable": True,
            }
        )


def _retry_failed_searches(
    path: Path,
    tasks: list[dict[str, str]],
    sources: list[SearchSource],
    pocs: list[CompanyPoc],
    rejections: list[dict[str, Any]],
    seen: set[str],
    seen_people: set[str],
    queue: list[dict[str, Any]],
    provider_outcomes: dict[str, dict[str, int]],
    errors: list[str],
    source_errors: list[str],
    captcha_required: bool,
    *,
    max_results: int,
    headless: bool,
    max_attempts: int,
    checkpoint_path: Path,
    include_terms: list[str],
    exclude_terms: list[str],
    strict_location: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    source_by_name = {source.name: source for source in sources}
    remaining: list[dict[str, Any]] = []
    for item in queue:
        task = {
            "company": str(item.get("company") or ""),
            "company_aliases": str(item.get("company_aliases") or ""),
            "designation": str(item.get("designation") or ""),
            "designations": str(item.get("designations") or ""),
            "location": str(item.get("location") or ""),
            "role_clause": str(item.get("role_clause") or ""),
            "query": str(item.get("query") or ""),
            "only_source": str(item.get("only_source") or ""),
        }
        attempted = [str(value) for value in item.get("attempted_sources") or []]
        attempts = int(item.get("attempts") or 0)
        while attempts < max_attempts:
            fallback = next(
                (
                    source for source in sources
                    if source.name not in attempted
                    and _task_applies(task, source.name)
                    and source.name in source_by_name
                ),
                None,
            )
            if fallback is None:
                break
            attempted.append(fallback.name)
            attempts += 1
            _write_poc_status(
                path,
                "running",
                pocs,
                int(item.get("task_index") or 0),
                len(tasks),
                f"Retrying {task['company']} · {task['designation']} with {fallback.name}",
                current_company=task["company"],
                current_designation=task["designation"],
                current_source=fallback.name,
                current_query=task["query"],
                provider_outcomes=provider_outcomes,
                retry_count=attempts,
                failed_searches=len(queue),
            )
            try:
                with JobHeartbeat(
                    path,
                    activity="Retrying a failed public search",
                    current_company=task["company"],
                    current_designation=task["designation"],
                    current_source=fallback.name,
                ):
                    results = fallback.search(task["query"], max_results=max_results, headless=headless)
                    resolved, unresolved, _resolve_error = _resolve_ai_mode_people(
                        path,
                        fallback,
                        fallback,
                        task,
                        set(),
                        max_results=max_results,
                        headless=headless,
                    )
                    results = [*results, *resolved]
                    _record_unresolved_people(rejections, unresolved, task, fallback.name)
                _record_provider_outcome(
                    provider_outcomes,
                    fallback.name,
                    result_count=len(results),
                    empty=not results,
                )
                _consume_results(
                    results,
                    task,
                    pocs,
                    rejections,
                    seen,
                    seen_people,
                    include_terms=include_terms,
                    exclude_terms=exclude_terms,
                    strict_location=strict_location,
                )
                if results:
                    item["resolved_by"] = fallback.name
                    item["attempts"] = attempts
                    break
            except SourceError as exc:
                message = f"{fallback.name}: {exc}"
                if message not in errors:
                    errors.append(message)
                if message not in source_errors:
                    source_errors.append(message)
                captcha_required = captcha_required or exc.challenge
                item["reason"] = str(exc)
                _record_provider_outcome(
                    provider_outcomes,
                    fallback.name,
                    attempt=True,
                    error=True,
                    challenge=exc.challenge,
                )
                item["challenge"] = bool(item.get("challenge") or exc.challenge)
            item["attempted_sources"] = attempted
            item["attempts"] = attempts
            _save_poc_checkpoint(
                checkpoint_path,
                pocs,
                rejections,
                errors,
                len(tasks),
                0,
                retry_queue=queue,
                provider_outcomes=provider_outcomes,
                source_errors=source_errors,
                captcha_required=captcha_required,
            )
        if not item.get("resolved_by"):
            item["attempted_sources"] = attempted
            item["attempts"] = attempts
            remaining.append(item)
    return remaining, captcha_required


def load_company_poc_checkpoint(job_dir: Path | str) -> tuple[list[CompanyPoc], list[dict[str, str]]]:
    value = read_json(Path(job_dir) / "checkpoint.json", default={})
    if not isinstance(value, dict):
        return [], []
    config = read_json(Path(job_dir) / "config.json", default={})
    companies = _strings(config.get("companies")) if isinstance(config, dict) else []
    pocs = filter_company_pocs(
        [_poc_from_data(item) for item in value.get("pocs", [])],
        profiles_by_name(companies),
    )
    return pocs, list(value.get("rejections", []))


def filter_company_pocs(
    pocs: list[CompanyPoc],
    profiles: dict[str, CompanyProfile] | None = None,
) -> list[CompanyPoc]:
    profiles = profiles or {}

    def company_ok(poc: CompanyPoc) -> bool:
        profile = profiles.get(normalize_text(poc.requested_company)) or resolve_company(
            poc.requested_company
        )
        return company_matches(poc.company, poc.requested_company) or bool(
            company_profile_strength(poc.company, profile)
        )

    filtered = [
        poc for poc in pocs
        if company_ok(poc)
        and (
            role_matches(poc.designation, [poc.requested_designation])
            or _best_role([poc.designation], [poc.requested_designation])[0]
        )
    ]
    unique: dict[str, CompanyPoc] = {}
    for poc in filtered:
        key = normalize_linkedin_url(poc.linkedin_url) or f"{normalize_text(poc.name)}|{normalize_text(poc.company)}"
        current = unique.get(key)
        if current is None or poc.confidence > current.confidence:
            unique[key] = poc
    return list(unique.values())


def company_pocs_frame(pocs: list[CompanyPoc]) -> pd.DataFrame:
    columns = [
        "Name",
        "Designation",
        "Company",
        "LinkedIn ID",
        "LinkedIn URL",
        "Location",
        "Location Match",
        "Source",
        "Confidence",
        "Match Evidence",
        "Requested Company",
        "Requested Designation",
    ]
    return pd.DataFrame([poc.as_row() for poc in pocs], columns=columns)


def company_poc_review_frame(rejections: list[dict[str, Any]]) -> pd.DataFrame:
    """Return near-matches separately so strict verified output stays clean."""
    columns = [
        "Name",
        "Designation",
        "Company",
        "LinkedIn URL",
        "Source",
        "Evidence",
        "Requested Company",
        "Requested Designation",
        "Reason",
    ]
    rows = [
        {column: item.get(column, "") for column in columns}
        for item in rejections
        if isinstance(item, dict)
        and company_poc_rejection_is_reviewable(item)
    ]
    return pd.DataFrame(rows, columns=columns)


def company_poc_rejection_is_reviewable(item: dict[str, Any]) -> bool:
    """Surface same-company near-matches; wrong companies never reach review."""
    return _reviewable(
        str(item.get("Reason") or ""),
        str(item.get("Company") or ""),
        str(item.get("Requested Company") or ""),
        str(item.get("Designation") or ""),
        _split_requested_designations(str(item.get("Requested Designation") or "")),
    )


def _reviewable_rejection(candidate, task: dict[str, str], reason: str) -> bool:
    return _reviewable(
        reason,
        candidate.company,
        task["company"],
        candidate.designation,
        _task_designations(task),
    )


def _reviewable(
    reason: str,
    company: str,
    requested_company: str,
    designation: str,
    requested_designations: list[str],
) -> bool:
    if reason not in REVIEWABLE_REASONS:
        return False
    if not company_matches(company, requested_company):
        return False
    if _different_company_same_word(company, requested_company):
        return False
    if reason in {"location_mismatch", "linkedin_not_found"}:
        # Role already cleared (or AI Mode named them for this company).
        return True
    return _function_keyword_match(designation, requested_designations)


_FUNCTION_TERMS: dict[str, set[str]] = {
    "marketing": {
        "marketing", "brand", "growth", "gtm", "go-to-market", "demand generation",
        "communications", "content",
    },
    "field_marketing": {"field marketing", "marketing", "events", "field"},
    "experiential_marketing": {"experiential", "marketing", "events", "brand"},
    "events": {"events", "event", "partnerships", "community", "experiential", "field marketing"},
    "growth": {"growth", "marketing", "gtm"},
    "sales": {"sales"},
    "revenue": {"revenue", "commercial"},
    "customer_success": {"customer success", "client success"},
    "customer_experience": {"customer experience", "client experience"},
    "technology": {"technology", "engineering", "technical"},
    "information_technology": {"information", "technology", "it"},
    "finance": {"finance", "financial"},
    "human_resources": {"human resources", "people", "hr"},
    "talent_acquisition": {"talent acquisition", "recruiting"},
    "founder": set(),
    "executive": set(),
}


def _function_keywords(requested_designations: list[str]) -> set[str]:
    functions = {resolve_role(requested).function for requested in requested_designations}
    return {
        keyword
        for function in functions
        for keyword in _FUNCTION_TERMS.get(function, {function.replace("_", " ")})
    }


def _function_keyword_match(text: str, requested_designations: list[str]) -> bool:
    return any(
        term_in_text(text, keyword) for keyword in _function_keywords(requested_designations)
    )


def _senior_functional_near_match(
    candidate_designation: str,
    requested_designations: list[str],
) -> bool:
    if not _SENIORITY.search(candidate_designation or ""):
        return False
    return _function_keyword_match(candidate_designation, requested_designations)


def _best_role(texts: list[str], requested_designations: list[str]) -> tuple[int, str, str]:
    """Return (strength, requested designation, matching text) for the best role.

    3/2: taxonomy match on any role text (parsed title, headline, AI Mode title).
    1: a senior person in a requested function, a decision maker (founder,
       C-suite, MD/GM), or a senior regional (APAC) leader.
    """
    candidates = [clean_spaces(text) for text in texts if clean_spaces(text)]
    best = (0, "", "")
    for text in candidates:
        for requested in requested_designations:
            strength = role_match_strength(text, requested)
            if strength > best[0]:
                best = (strength, requested, text)
    if best[0]:
        return best
    for text in candidates:
        if _senior_functional_near_match(text, requested_designations):
            requested = next(
                (
                    item for item in requested_designations
                    if _function_keyword_match(text, [item])
                ),
                requested_designations[0] if requested_designations else "",
            )
            return 1, requested, text
    for text in candidates:
        if _DECISION_MAKER.search(text):
            return 1, "Decision maker", text
    for text in candidates:
        if _SENIORITY.search(text) and any(term_in_text(text, term) for term in _APAC_TERMS):
            return 1, "Regional leader", text
    return best


def _split_requested_designations(value: str) -> list[str]:
    if TASK_DESIGNATION_SEPARATOR in value:
        return unique_terms(value.split(TASK_DESIGNATION_SEPARATOR))
    return unique_terms(value.split(" / "))


def write_company_poc_exports(
    pocs: list[CompanyPoc], rejections: list[dict[str, str]], output_base: Path | str
) -> tuple[Path, Path]:
    base = Path(output_base)
    base.parent.mkdir(parents=True, exist_ok=True)
    csv_path = base.with_suffix(".csv")
    xlsx_path = base.with_suffix(".xlsx")
    frame = company_pocs_frame(pocs)
    frame.to_csv(csv_path, index=False)
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="Matched POCs", index=False)
        pd.DataFrame(rejections).to_excel(writer, sheet_name="Rejected", index=False)
    return csv_path, xlsx_path


def _match_candidate(
    candidate,
    company: str,
    designation: str | list[str],
    *,
    location: str = "",
    include_terms: list[str] | None = None,
    exclude_terms: list[str] | None = None,
    strict_location: bool = False,
    profile: CompanyProfile | None = None,
) -> tuple[CompanyPoc | None, str]:
    name = clean_spaces(candidate.name)
    if not _valid_name(name):
        return None, "invalid_name"
    match_text = clean_spaces(
        f"{candidate.name} {candidate.designation} {candidate.company} "
        f"{candidate.title} {candidate.body} {candidate.evidence}"
    )
    if exclude_terms and any_term_in_text(match_text, exclude_terms):
        return None, "excluded_terms"
    if include_terms and not all(term_in_text(match_text, term) for term in include_terms):
        return None, "required_terms"
    profile = profile or resolve_company(company)
    parsed_company = clean_spaces(candidate.company)
    if profile.exclude and any_term_in_text(f"{parsed_company} {candidate.title}", list(profile.exclude)):
        return None, "company_mismatch"
    company_strength = company_profile_strength(parsed_company, profile)
    if not company_strength:
        # The parser often leaves the company "Unknown" (or picks up page noise)
        # when the headline itself names the current employer.
        rescued = headline_company(candidate.title or "", profile)
        if not rescued:
            return None, "company_mismatch"
        parsed_company, company_strength = rescued, 1
    requested_designations = (
        unique_terms(designation) if isinstance(designation, list) else [designation]
    )
    parsed_designation = clean_spaces(candidate.designation)
    role_strength, matched_designation, role_text = _best_role(
        _role_texts(candidate, parsed_company),
        requested_designations,
    )
    if not role_strength:
        return None, "designation_mismatch"
    detected_location = _detected_location(candidate)
    location_label = ""
    location_adjustment = 0
    if location:
        tier, tier_label = location_match_tier(candidate, [location])
        if tier == "exact":
            location_label = tier_label
            location_adjustment = 6
        elif _regional_match(match_text, location):
            location_label = "APAC (regional)"
            location_adjustment = 3
        elif strict_location:
            # Strict mode keeps only exact (and APAC) matches; near/out go to the
            # review queue via the reviewable "location_mismatch" reason.
            return None, "location_mismatch"
        elif tier == "out":
            location_label = f"Outside {location}"
            location_adjustment = -6
        else:
            # Near match (fuzzy / region / city_mention / unknown): kept and flagged.
            location_label = tier_label
            location_adjustment = _POC_LOCATION_ADJUSTMENTS.get(tier, 0)
    evidence = clean_spaces(f"{candidate.title} {candidate.body}")[:700]
    confidence = 68 + company_strength * 4 + role_strength * 4 + location_adjustment
    if len(candidate.sources_seen) > 1:
        confidence += 4
    return (
        CompanyPoc(
            name=name,
            designation=role_text or parsed_designation,
            company=parsed_company,
            linkedin_url=normalize_linkedin_url(candidate.linkedin_url),
            source=", ".join(sorted(candidate.sources_seen)) or candidate.source,
            confidence=max(1, min(confidence, 96)),
            evidence=evidence,
            requested_company=company,
            requested_designation=matched_designation,
            location=detected_location,
            location_match=location_label,
        ),
        "",
    )


_COMPANY_SUFFIX_TOKENS = {
    "ai", "app", "co", "com", "company", "corp", "corporation", "global", "group",
    "hq", "inc", "io", "limited", "llc", "ltd", "plc", "pte", "pvt", "private",
    "the", "apac", "asia", "pacific", "sea", "singapore", "sg", "india", "usa", "us",
    "uk", "europe", "emea", "americas",
    # Descriptors a company commonly appends to its own brand on LinkedIn.
    "payments", "payment", "software", "technologies", "technology", "tech", "labs",
    "solutions", "systems", "services", "digital", "platforms", "platform", "fintech",
    "online", "india", "international", "holdings",
}


def company_profile_strength(actual: str, profile: CompanyProfile) -> int:
    """Best match of a parsed employer against the company or any of its aliases."""
    best = 0
    for name in profile.names:
        strength = company_match_strength(actual, name)
        if strength and not _different_company_same_word(actual, name):
            best = max(best, strength)
    return best


def _task_profile(task: dict[str, Any]) -> CompanyProfile:
    aliases = [
        alias for alias in str(task.get("company_aliases") or "").split(TASK_DESIGNATION_SEPARATOR)
        if alias.strip()
    ]
    line = " | ".join([str(task.get("company") or ""), *aliases])
    return resolve_company(line)


def _different_company_same_word(actual: str, requested: str) -> bool:
    """Reject "Profound Capital" / "Profound Networks" for a one-word "Profound".

    Single-word brand names are often ordinary words, so token overlap alone
    matches unrelated firms. Text after punctuation is treated as a tagline
    ("Profound. Building AI for marketers" is still Profound).
    """
    requested_tokens = [
        token for token in normalize_text(requested).split()
        if token not in _COMPANY_SUFFIX_TOKENS
    ]
    if len(requested_tokens) != 1:
        return False
    head = re.split(r"\s*[.|,(·•:;–—]\s*|\s+-\s+", clean_spaces(actual), maxsplit=1)[0]
    actual_tokens = [
        token for token in normalize_text(head).split()
        if token not in _COMPANY_SUFFIX_TOKENS
    ]
    if not actual_tokens:
        return False
    return any(token != requested_tokens[0] for token in actual_tokens)


def _role_texts(candidate, company: str) -> list[str]:
    """Role strings to test, strongest first: parsed title, headline, AI Mode title."""
    texts = [clean_spaces(candidate.designation)]
    headline = parse_profile_fields(candidate.title or "", "")[1]
    texts.append(re.split(r"\s+(?:@|at)\s+", clean_spaces(headline), maxsplit=1)[0])
    texts.extend(match.group(1) for match in _AI_TITLE_RE.finditer(candidate.body or ""))
    company_key = normalize_text(company)
    return [
        text for text in unique_terms(texts)
        if text and normalize_text(text) != company_key
    ]


def _detected_location(candidate) -> str:
    text = clean_spaces(f"{candidate.title} {candidate.body}")
    match = re.search(r"\bLocation\s*:\s*([^·•|\n]{2,90})", text, re.IGNORECASE)
    return clean_spaces(match.group(1)) if match else ""


def _regional_match(text: str, location: str) -> bool:
    if normalize_text(location) not in _APAC_LOCATIONS:
        return False
    return any(term_in_text(text, term) for term in _APAC_TERMS)


def _valid_name(value: str) -> bool:
    key = normalize_text(value)
    return (
        key not in {"", "unknown", "linkedin member", "new cio", "new cto", "new cdo"}
        and 2 <= len(key.split()) <= 8
        and not bool(re.search(r"\d|@", value))
    )


def _task_designations(task: dict[str, str]) -> list[str]:
    serialized = clean_spaces(str(task.get("designations") or ""))
    if serialized:
        return unique_terms(serialized.split(TASK_DESIGNATION_SEPARATOR))
    label = clean_spaces(str(task.get("designation") or ""))
    return unique_terms(label.split(" / "))


def _safe_quote(value: str) -> str:
    return clean_spaces(value).replace('"', "'")


def _save_poc_checkpoint(
    path: Path,
    pocs: list[CompanyPoc],
    rejections: list[dict[str, str]],
    errors: list[str],
    task_index: int,
    source_index: int,
    *,
    retry_queue: list[dict[str, Any]] | None = None,
    provider_outcomes: dict[str, dict[str, int]] | None = None,
    source_errors: list[str] | None = None,
    captcha_required: bool = False,
    warning_state: str = "",
) -> None:
    write_json(
        path,
        {
            "version": 2,
            "task_index": task_index,
            "source_index": source_index,
            "pocs": [asdict(poc) for poc in pocs],
            "rejections": rejections,
            "errors": errors,
            "source_errors": source_errors or errors,
            "retry_queue": retry_queue or [],
            "provider_outcomes": provider_outcomes or {},
            "captcha_required": captcha_required,
            "warning_state": warning_state,
        },
    )


def _write_poc_status(
    path: Path,
    state: str,
    pocs: list[CompanyPoc],
    processed: int,
    total: int,
    message: str,
    **extra: object,
) -> None:
    update_status(
        path,
        state=state,
        workflow="company_pocs",
        job_id=path.name,
        processed=processed,
        total=total,
        matched=len(pocs),
        message=message,
        **extra,
    )


def _poc_from_data(value: dict[str, Any]) -> CompanyPoc:
    return CompanyPoc(
        name=str(value.get("name") or ""),
        designation=str(value.get("designation") or ""),
        company=str(value.get("company") or ""),
        linkedin_url=str(value.get("linkedin_url") or ""),
        source=str(value.get("source") or ""),
        confidence=int(value.get("confidence") or 0),
        evidence=str(value.get("evidence") or ""),
        requested_company=str(value.get("requested_company") or ""),
        requested_designation=str(value.get("requested_designation") or ""),
        location=str(value.get("location") or ""),
        location_match=str(value.get("location_match") or ""),
    )


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [clean_spaces(str(item)) for item in value if clean_spaces(str(item))]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-dir", type=Path, required=True)
    args = parser.parse_args()
    run_company_poc_job(args.job_dir)


if __name__ == "__main__":
    main()
