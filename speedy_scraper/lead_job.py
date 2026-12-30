from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any

from speedy_scraper.background_jobs import (
    JobHeartbeat,
    clear_stop,
    read_json,
    stop_requested,
    update_status,
    write_json,
)
from speedy_scraper.config import config_from_mapping
from speedy_scraper.exports import rejections_frame, write_result
from speedy_scraper.lead_quality import (
    company_search_name,
    is_known_company,
    is_missing_company,
    parse_company_page,
    same_company_page,
    tidy_company,
)
from speedy_scraper.linkedin import normalize_linkedin_url
from speedy_scraper.models import (
    RawCandidate,
    RejectedCandidate,
    ScrapeConfig,
    ScrapeResult,
    SearchResult,
    VerifiedLead,
)
from speedy_scraper.parser import (
    candidates_from_results,
    merge_candidates,
    parse_profile_result,
    repair_candidate_fields,
)
from speedy_scraper.pipeline import load_existing_urls, rank_candidates
from speedy_scraper.query import build_queries
from speedy_scraper.sources import (
    DdgsSource,
    SourceError,
    build_sources,
    close_sources,
    configure_google_challenge_wait,
    independent_source_families,
    search_source_page,
)
from speedy_scraper.text import any_term_in_text, clean_spaces
from speedy_scraper.validator import (
    candidate_filter_reason,
    candidate_quality,
    candidate_role_matches,
    location_match_tier,
    validate_candidate,
)

CHECKPOINT_VERSION = 3


def run_lead_job(job_dir: Path | str, *, source_builder=None) -> ScrapeResult:
    path = Path(job_dir)
    # launch_job marks the process as running before this function starts. Keep
    # startup failures visible instead of leaving the UI on a permanent,
    # checkpoint-less RUNNING status.
    update_status(
        path,
        state="running",
        workflow="lead_harvest",
        job_id=path.name,
        phase="startup",
        message="Worker initializing filter contract",
        processed=0,
        total=0,
    )
    try:
        raw_config = read_json(path / "config.json", default={})
        if not isinstance(raw_config, dict):
            raise ValueError("Invalid lead-harvest job config")
        config = config_from_mapping(raw_config)
        verify_collected_only = bool(raw_config.get("verify_collected_only"))
        if config.require_target_company and not config.company_names:
            raise ValueError("Hard company filtering requires at least one target company")
        if config.minimum_sources > len(independent_source_families(config.sources)):
            raise ValueError("Minimum evidence sources exceed the selected source count")
        queries = build_queries(config)
        if not queries:
            raise ValueError("The selected filters did not produce any search queries")
    except Exception as exc:
        update_status(
            path,
            state="failed",
            workflow="lead_harvest",
            job_id=path.name,
            phase="startup",
            message=f"Worker initialization failed: {exc}",
            processed=0,
            total=0,
            candidates=0,
            matched=0,
            rejected=0,
        )
        raise

    checkpoint_path = path / "checkpoint.json"
    checkpoint = read_json(checkpoint_path, default={})
    if not isinstance(checkpoint, dict):
        checkpoint = {}
    if verify_collected_only:
        raw_config.pop("verify_collected_only", None)
        write_json(path / "config.json", raw_config)

    phase = str(checkpoint.get("phase") or "search")
    query_index = int(checkpoint.get("query_index") or 0)
    source_index = int(checkpoint.get("source_index") or 0)
    page_index = int(checkpoint.get("page_index") or 0)
    validation_index = int(checkpoint.get("validation_index") or 0)
    candidates_by_url = {
        candidate.linkedin_url: candidate
        for candidate in (_raw_candidate_from_data(item) for item in checkpoint.get("candidates", []))
        if candidate.linkedin_url
    }
    leads = [_verified_lead_from_data(item) for item in checkpoint.get("leads", [])]
    rejections = [_rejection_from_data(item) for item in checkpoint.get("rejections", [])]
    source_errors = [str(item) for item in checkpoint.get("source_errors", [])]
    failed_searches = [
        dict(item)
        for item in checkpoint.get("failed_searches", [])
        if isinstance(item, dict)
    ]
    if raw_config.get("retry_failed_searches"):
        configured_sources = {str(item) for item in config.sources}
        failed_searches[:] = [
            item
            for item in failed_searches
            if str(item.get("source") or "") in configured_sources
            and int(item.get("query_index") or 0) < len(queries)
            and int(item.get("page") or 1) <= config.max_pages_per_query
        ]
        source_errors.clear()
        # A pre-recovery checkpoint did not persist the failed query cursor.
        # Replay from the first known failed query when available; otherwise
        # replay the plan from the beginning while retaining existing leads.
        query_index = min(
            (int(item.get("query_index") or 0) for item in failed_searches),
            default=0,
        )
        source_index = 0
        page_index = 0
        validation_index = 0
        phase = "search"
        checkpoint["disabled_sources"] = []
        checkpoint["exhausted_sources"] = []
        checkpoint["source_failures"] = {}
        write_json(checkpoint_path, checkpoint)
        raw_config["retry_failed_searches"] = False
        write_json(path / "config.json", raw_config)
    metrics: Counter[str] = Counter(
        {str(key): int(value) for key, value in dict(checkpoint.get("metrics") or {}).items()}
    )
    company_evidence_cache = {
        str(key): str(value)
        for key, value in dict(checkpoint.get("company_evidence_cache") or {}).items()
    }
    try:
        dedupe_urls = load_existing_urls(config.existing_files)
    except Exception as exc:
        update_status(
            path,
            state="failed",
            workflow="lead_harvest",
            job_id=path.name,
            phase="startup",
            message=f"Worker initialization failed while loading exclusions: {exc}",
            processed=0,
            total=0,
            candidates=len(candidates_by_url),
            matched=len(leads),
            rejected=len(rejections),
        )
        raise
    existing_urls = set(dedupe_urls)
    existing_urls.update(lead.linkedin_url for lead in leads)
    pool_target = max(
        config.target_count * config.candidate_pool_multiplier,
        config.target_count + 25,
    )

    try:
        if verify_collected_only and phase != "search":
            # Re-apply the (possibly stricter) saved filters to every candidate
            # of a finished job without any new discovery searches.
            clear_stop(path)
            validation_index = _reset_classification(leads, rejections, metrics)
            existing_urls = set(dedupe_urls)
            phase = "verify"
        if phase == "search":
            if verify_collected_only:
                clear_stop(path)
                validation_index = _reset_classification(leads, rejections, metrics)
                existing_urls = set(dedupe_urls)
                phase = "verify"
                result, validation_index = _run_verification_phase(
                    path,
                    checkpoint_path,
                    config,
                    queries,
                    query_index,
                    source_index,
                    validation_index,
                    candidates_by_url,
                    leads,
                    rejections,
                    source_errors,
                    metrics,
                    company_evidence_cache,
                    existing_urls,
                    source_builder=source_builder,
                )
                return _pause_job(
                    path,
                    checkpoint_path,
                    config,
                    queries,
                    "search",
                    query_index,
                    source_index,
                    validation_index,
                    candidates_by_url,
                    result.leads,
                    result.rejections,
                    result.source_errors,
                    Counter(result.metrics),
                    company_evidence_cache,
                    message=(
                        "Classified the collected candidates; resume when you want to "
                        "continue public discovery"
                    ),
                )
            query_index, source_index, page_index = _run_search_phase(
                path,
                checkpoint_path,
                config,
                queries,
                query_index,
                source_index,
                page_index,
                candidates_by_url,
                leads,
                rejections,
                source_errors,
                metrics,
                company_evidence_cache,
                existing_urls,
                pool_target,
                failed_searches,
                source_builder=source_builder,
            )
            if stop_requested(path):
                # "Stop safely" must still apply the user's filters to everything
                # already collected. Preserve the search cursor, clear the stop signal,
                # classify the current batch, and then return to a resumable search pause.
                clear_stop(path)
                validation_index = _reset_classification(leads, rejections, metrics)
                existing_urls = set(dedupe_urls)
                phase = "verify"
                result, validation_index = _run_verification_phase(
                    path,
                    checkpoint_path,
                    config,
                    queries,
                    query_index,
                    source_index,
                    validation_index,
                    candidates_by_url,
                    leads,
                    rejections,
                    source_errors,
                    metrics,
                    company_evidence_cache,
                    existing_urls,
                    source_builder=source_builder,
                )
                return _pause_job(
                    path,
                    checkpoint_path,
                    config,
                    queries,
                    "search",
                    query_index,
                    source_index,
                    validation_index,
                    candidates_by_url,
                    result.leads,
                    result.rejections,
                    result.source_errors,
                    Counter(result.metrics),
                    company_evidence_cache,
                    message=(
                        "Search paused after classifying the candidates collected so far; "
                        "resume to continue discovery"
                    ),
                )
            phase = "consolidate"
            validation_index = _reset_classification(leads, rejections, metrics)
            existing_urls = set(dedupe_urls)
            _save_checkpoint(
                checkpoint_path,
                phase,
                query_index,
                source_index,
                validation_index,
                candidates_by_url,
                leads,
                rejections,
                source_errors,
                metrics,
                company_evidence_cache,
            )
            _lead_status(
                path,
                "running",
                "consolidate",
                "Deduplicating identities and ranking candidate evidence",
                len(candidates_by_url),
                len(candidates_by_url),
                candidates_by_url,
                leads,
                rejections,
            )
            rank_candidates(candidates_by_url.values(), config)
            phase = "verify"

        result, validation_index = _run_verification_phase(
            path,
            checkpoint_path,
            config,
            queries,
            query_index,
            source_index,
            validation_index,
            candidates_by_url,
            leads,
            rejections,
            source_errors,
            metrics,
            company_evidence_cache,
            existing_urls,
            source_builder=source_builder,
        )
        if stop_requested(path):
            return _pause_job(
                path,
                checkpoint_path,
                config,
                queries,
                "verify",
                query_index,
                source_index,
                validation_index,
                candidates_by_url,
                result.leads,
                result.rejections,
                result.source_errors,
                Counter(result.metrics),
                company_evidence_cache,
            )

        metrics["candidates_found"] = len(candidates_by_url)
        metrics["rejected"] = len(rejections)
        result = ScrapeResult(
            leads=leads,
            rejections=rejections,
            metrics=dict(metrics),
            queries=queries,
            source_errors=source_errors,
        )
        csv_path, rejected_csv_path, xlsx_path = _write_exports(
            result, path, config, partial=False
        )
        _save_checkpoint(
            checkpoint_path,
            "completed",
            query_index,
            source_index,
            validation_index,
            candidates_by_url,
            leads,
            rejections,
            source_errors,
            metrics,
            company_evidence_cache,
            failed_searches=failed_searches,
        )
        unresolved_challenge = bool(failed_searches) and any(
            bool(item.get("challenge"))
            or "challenge" in str(item.get("reason") or "").lower()
            for item in failed_searches
        )
        final_state = "completed_with_warnings" if failed_searches else "completed"
        provider_summary = " · ".join(
            f"{source}: {int(metrics.get(f'{source}_results', 0))} results"
            for source in config.sources
        )
        final_message = (
            f"Completed with warnings: {len(leads)} verified leads; "
            f"{len(failed_searches)} searches need recovery"
            if final_state == "completed_with_warnings"
            else f"Completed with {len(leads)} verified leads"
        )
        if provider_summary:
            final_message = f"{final_message} · {provider_summary}"
        update_status(
            path,
            state=final_state,
            phase="export",
            message=final_message,
            processed=validation_index,
            total=len(candidates_by_url),
            candidates=len(candidates_by_url),
            matched=len(leads),
            rejected=len(rejections),
            csv_path=str(csv_path),
            rejected_csv_path=str(rejected_csv_path),
            xlsx_path=str(xlsx_path),
            failed_searches=len(failed_searches),
            captcha_required=unresolved_challenge,
            activity="All selected engines finished",
            current_query="",
            current_source="",
            current_page=0,
        )
        return result
    except Exception as exc:
        metrics["candidates_found"] = len(candidates_by_url)
        metrics["rejected"] = len(rejections)
        _save_checkpoint(
            checkpoint_path,
            phase,
            query_index,
            source_index,
            validation_index,
            candidates_by_url,
            leads,
            rejections,
            source_errors,
            metrics,
            company_evidence_cache,
        )
        update_status(
            path,
            state="failed",
            phase=phase,
            message=str(exc),
            candidates=len(candidates_by_url),
            matched=len(leads),
            rejected=len(rejections),
        )
        raise


def load_lead_job_checkpoint(job_dir: Path | str) -> tuple[ScrapeResult, dict[str, Any]]:
    path = Path(job_dir)
    checkpoint = read_json(path / "checkpoint.json", default={})
    config_data = read_json(path / "config.json", default={})
    if not isinstance(checkpoint, dict):
        checkpoint = {}
    if not isinstance(config_data, dict):
        config_data = {}
    config = config_from_mapping(config_data)
    candidates_by_url = {
        candidate.linkedin_url: candidate
        for candidate in (
            _raw_candidate_from_data(item) for item in checkpoint.get("candidates", [])
        )
        if candidate.linkedin_url
    }
    result = ScrapeResult(
        leads=[
            _verified_lead_from_data(
                item,
                candidate=candidates_by_url.get(str(item.get("linkedin_url") or "")),
            )
            for item in checkpoint.get("leads", [])
        ],
        rejections=[
            _rejection_from_data(
                item,
                candidate=candidates_by_url.get(str(item.get("linkedin_url") or "")),
            )
            for item in checkpoint.get("rejections", [])
        ],
        metrics={
            str(key): int(value)
            for key, value in dict(checkpoint.get("metrics") or {}).items()
        },
        queries=build_queries(config),
        source_errors=[str(item) for item in checkpoint.get("source_errors", [])],
    )
    return result, checkpoint


def _run_search_phase(
    path: Path,
    checkpoint_path: Path,
    config: ScrapeConfig,
    queries: list[str],
    query_index: int,
    source_index: int,
    page_index: int,
    candidates_by_url: dict[str, RawCandidate],
    leads: list[VerifiedLead],
    rejections: list[RejectedCandidate],
    source_errors: list[str],
    metrics: Counter[str],
    company_evidence_cache: dict[str, str],
    existing_urls: set[str],
    pool_target: int,
    failed_searches: list[dict[str, Any]],
    *,
    source_builder=None,
) -> tuple[int, int, int]:
    sources = configure_google_challenge_wait(
        (source_builder or build_sources)(config.sources),
        config.google_manual_challenge_seconds,
        challenge_callback=lambda source, query, page, timeout: update_status(
            path,
            state="running",
            phase="search",
            message=f"Google verification required — complete it within {timeout} seconds",
            activity="Waiting for manual Google verification",
            current_source=source,
            current_query=query,
            current_page=page,
            captcha_required=True,
            captcha_source=source,
        ),
    )
    if not sources:
        raise ValueError("Select at least one search source")
    page_budget = min(
        config.max_pages_per_query,
        max(1, (config.max_results_per_query + 9) // 10),
    )
    searches_total = len(queries) * len(sources) * page_budget
    checkpoint = read_json(checkpoint_path, default={})
    checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
    disabled_sources = {str(item) for item in checkpoint.get("disabled_sources") or []}
    exhausted_sources = {str(item) for item in checkpoint.get("exhausted_sources") or []}
    source_failures: Counter[str] = Counter(
        {
            str(key): int(value)
            for key, value in dict(checkpoint.get("source_failures") or {}).items()
        }
    )
    captcha_required = False
    captcha_source = ""
    completed = (query_index * page_budget + page_index) * len(sources) + source_index
    _lead_status(
        path,
        "running",
        "search",
        "Discovering public LinkedIn candidates",
        completed,
        searches_total,
        candidates_by_url,
        leads,
        rejections,
        searches_completed=completed,
        searches_total=searches_total,
    )
    try:
        while (
            query_index < len(queries)
            and _relevant_candidate_count(candidates_by_url.values(), config) < pool_target
            and len(disabled_sources) < len(sources)
        ):
            if stop_requested(path):
                break
            query = queries[query_index]
            source = sources[source_index]
            results: list[SearchResult] = []
            if source.name not in disabled_sources and source.name not in exhausted_sources:
                with JobHeartbeat(
                    path,
                    activity="Public candidate search in progress",
                    current_query=query,
                    current_source=source.name,
                    current_page=page_index + 1,
                ):
                    try:
                        source_limit = min(10, config.max_results_per_query)
                        batch = search_source_page(
                            source,
                            query,
                            page=page_index + 1,
                            max_results=source_limit,
                            headless=config.browser_headless,
                        )
                        results = batch.results
                        failed_searches[:] = [
                            item
                            for item in failed_searches
                            if not (
                                int(item.get("query_index", -1)) == query_index
                                and int(item.get("page", -1)) == page_index + 1
                                and str(item.get("source") or "") == source.name
                            )
                        ]
                        source_failures[source.name] = 0
                        if not batch.has_next:
                            exhausted_sources.add(source.name)
                    except SourceError as exc:
                        message = f"{source.name}: {exc}"
                        if message not in source_errors:
                            source_errors.append(message)
                        if not any(
                            int(item.get("query_index", -1)) == query_index
                            and int(item.get("page", -1)) == page_index + 1
                            and str(item.get("source") or "") == source.name
                            for item in failed_searches
                        ):
                            failed_searches.append(
                                {
                                    "query_index": query_index,
                                    "page": page_index + 1,
                                    "source": source.name,
                                    "query": query,
                                    "reason": str(exc),
                                    "challenge": bool(exc.challenge),
                                }
                            )
                        metrics[f"{source.name}_errors"] += 1
                        source_failures[source.name] += 1
                        if exc.challenge:
                            captcha_required = True
                            captcha_source = source.name
                        if exc.disable_source or source_failures[source.name] >= config.source_failure_limit:
                            disabled_sources.add(source.name)
                            exhausted_sources.add(source.name)
                metrics["source_searches"] += 1
            metrics[f"{source.name}_results"] += len(results)
            for candidate in candidates_from_results(results):
                current = candidates_by_url.get(candidate.linkedin_url)
                if current:
                    merge_candidates(current, candidate)
                elif candidate.linkedin_url in existing_urls:
                    metrics["duplicates"] += 1
                else:
                    candidates_by_url[candidate.linkedin_url] = candidate

            source_index += 1
            if source_index >= len(sources):
                source_index = 0
                if page_index + 1 < page_budget and len(exhausted_sources) < len(sources):
                    page_index += 1
                else:
                    query_index += 1
                    page_index = 0
                    exhausted_sources.clear()
            metrics["candidates_found"] = len(candidates_by_url)
            searches_completed = (
                (query_index * page_budget + page_index) * len(sources) + source_index
            )
            _save_checkpoint(
                checkpoint_path,
                "search",
                query_index,
                source_index,
                0,
                candidates_by_url,
                leads,
                rejections,
                source_errors,
                metrics,
                company_evidence_cache,
                page_index=page_index,
                disabled_sources=disabled_sources,
                exhausted_sources=exhausted_sources,
                source_failures=dict(source_failures),
                failed_searches=failed_searches,
            )
            _lead_status(
                path,
                "running",
                "search",
                f"Collected {len(candidates_by_url)} unique candidates",
                searches_completed,
                searches_total,
                candidates_by_url,
                leads,
                rejections,
                searches_completed=searches_completed,
                searches_total=searches_total,
                current_query=query,
                current_source=source.name,
                current_page=page_index + 1,
                captcha_required=captcha_required,
                captcha_source=captcha_source,
                source_errors=source_errors,
                failed_searches=len(failed_searches),
            )
    finally:
        close_sources(sources)
    return query_index, source_index, page_index


def _run_verification_phase(
    path: Path,
    checkpoint_path: Path,
    config: ScrapeConfig,
    queries: list[str],
    query_index: int,
    source_index: int,
    validation_index: int,
    candidates_by_url: dict[str, RawCandidate],
    leads: list[VerifiedLead],
    rejections: list[RejectedCandidate],
    source_errors: list[str],
    metrics: Counter[str],
    company_evidence_cache: dict[str, str],
    existing_urls: set[str],
    *,
    source_builder=None,
) -> tuple[ScrapeResult, int]:
    enricher = CompanyEnricher(path, config)
    try:
        return _verify_candidates(
            path,
            checkpoint_path,
            config,
            queries,
            query_index,
            source_index,
            validation_index,
            candidates_by_url,
            leads,
            rejections,
            source_errors,
            metrics,
            company_evidence_cache,
            existing_urls,
            enricher,
        )
    finally:
        enricher.close()


def _verify_candidates(
    path: Path,
    checkpoint_path: Path,
    config: ScrapeConfig,
    queries: list[str],
    query_index: int,
    source_index: int,
    validation_index: int,
    candidates_by_url: dict[str, RawCandidate],
    leads: list[VerifiedLead],
    rejections: list[RejectedCandidate],
    source_errors: list[str],
    metrics: Counter[str],
    company_evidence_cache: dict[str, str],
    existing_urls: set[str],
    enricher: CompanyEnricher,
) -> tuple[ScrapeResult, int]:
    ranked = rank_candidates(candidates_by_url.values(), config)
    validation_index = min(validation_index, len(ranked))
    _lead_status(
        path,
        "running",
        "verify",
        "Applying the complete filter contract",
        validation_index,
        len(ranked),
        candidates_by_url,
        leads,
        rejections,
        validation_completed=validation_index,
        validation_total=len(ranked),
    )
    # Review every collected candidate so the audit contains every verified
    # and rejected outcome. The requested lead count controls discovery volume,
    # not whether already-collected candidates disappear from the final audit.
    while validation_index < len(ranked):
        if stop_requested(path):
            break
        candidate = ranked[validation_index]
        company_key = clean_spaces(candidate.company).lower()
        company_evidence = company_evidence_cache.get(company_key, "")
        needs_company_evidence = (
            bool(config.industries)
            and not any_term_in_text(candidate.evidence, config.industries)
            and company_key not in {"", "unknown"}
        )
        if needs_company_evidence and company_key not in company_evidence_cache:
            # Do not make a hidden provider lookup during validation: an industry
            # match must be present in the candidate's own collected result evidence.
            company_evidence_cache[company_key] = ""

        if enricher.enrich(candidate):
            metrics["companies_enriched"] += 1
        company_name = candidate_quality(candidate).company
        company_key = clean_spaces(company_name).lower()
        passes_brief = not candidate_filter_reason(
            candidate,
            roles=config.roles,
            locations=config.locations,
            industries=config.industries,
            company_names=config.company_names,
            business_model=config.business_model,
            require_target_company=config.require_target_company,
            include_terms=config.include_terms,
            exclude_terms=config.exclude_terms,
        )
        if passes_brief and enricher.company_page(company_name, company_evidence_cache):
            metrics["company_pages_found"] += 1
        company_evidence = company_evidence_cache.get(company_key, "")
        lead, rejection = validate_candidate(
            candidate,
            roles=config.roles,
            locations=config.locations,
            industries=config.industries,
            company_names=config.company_names,
            existing_urls=existing_urls,
            company_evidence=company_evidence,
            business_model=config.business_model,
            require_target_company=config.require_target_company,
            minimum_confidence=config.minimum_confidence,
            minimum_sources=config.minimum_sources,
            include_terms=config.include_terms,
            exclude_terms=config.exclude_terms,
            **strict_validation_kwargs(config),
        )
        if lead:
            leads.append(lead)
            existing_urls.add(lead.linkedin_url)
            metrics["verified"] += 1
        elif rejection:
            rejections.append(rejection)
            metrics[f"rejected_{rejection.reason}"] += 1

        validation_index += 1
        metrics["candidates_found"] = len(candidates_by_url)
        metrics["rejected"] = len(rejections)
        _save_checkpoint(
            checkpoint_path,
            "verify",
            query_index,
            source_index,
            validation_index,
            candidates_by_url,
            leads,
            rejections,
            source_errors,
            metrics,
            company_evidence_cache,
        )
        _lead_status(
            path,
            "running",
            "verify",
            f"Verified {len(leads)} leads; reviewed {validation_index}/{len(ranked)} candidates",
            validation_index,
            len(ranked),
            candidates_by_url,
            leads,
            rejections,
            validation_completed=validation_index,
            validation_total=len(ranked),
            current_name=candidate.name,
            current_company=candidate.company,
        )

    return (
        ScrapeResult(
            leads=leads,
            rejections=rejections,
            metrics=dict(metrics),
            queries=queries,
            source_errors=source_errors,
        ),
        validation_index,
    )


def strict_validation_kwargs(config: ScrapeConfig) -> dict[str, Any]:
    return {
        "require_named_company": config.require_named_company,
        "reject_fractional_roles": config.reject_fractional_roles,
        "location_precision": config.location_precision,
        "minimum_followers": config.minimum_followers,
        "require_known_company": config.require_known_company,
        "minimum_company_followers": config.minimum_company_followers,
    }


ENRICH_MARK = "enrich:"
NO_COMPANY_PAGE = "[no LinkedIn company page found]"
LOOKUP_BACKENDS = ("bing", "duckduckgo", "yahoo", "brave")


def _default_lookup_source():
    # A dedicated, browser-free DDGS client: no CAPTCHAs, and company pages are
    # kept (the discovery sources drop everything that is not a /in/ profile).
    return DdgsSource(backends=LOOKUP_BACKENDS, personal_profiles_only=False)


class CompanyEnricher:
    """Extra public lookups for candidates that already pass title + location.

    * ``enrich`` — when the company is still unknown, search
      ``"Name" "Title" linkedin`` and accept only a result with the candidate's
      exact LinkedIn URL; its card names the current company.
    * ``company_page`` — once per company, find its LinkedIn company page and
      keep the snippet ("48,101 followers on LinkedIn · 11-50 employees") as
      company evidence. Known enterprises are skipped.

    At most ``config.enrichment_limit`` lookups per job. Attempts are recorded
    (``queries_seen`` / ``lookup:`` cache keys, both checkpointed) so a resumed
    or re-verified job never repeats them.
    """

    def __init__(self, path: Path, config: ScrapeConfig, lookup_source_factory=None):
        self.path = path
        self.config = config
        self.factory = lookup_source_factory or _default_lookup_source
        self.enabled = bool(config.enrich_unknown_companies and config.enrichment_limit)
        self.source = None
        self.used = 0

    def enrich(self, candidate: RawCandidate) -> bool:
        if not self._budget_left():
            return False
        if any(str(query).startswith(ENRICH_MARK) for query in candidate.queries_seen):
            return False
        if candidate_quality(candidate).company_source != "missing":
            return False
        if not candidate_role_matches(candidate, self.config.roles):
            return False
        if location_match_tier(candidate, self.config.locations)[0] == "out":
            return False
        title = " ".join(clean_spaces(candidate.designation).replace('"', "").split()[:6])
        name = clean_spaces(candidate.name).replace('"', "")
        query = clean_spaces(f'"{name}" "{title}" linkedin' if title else f'"{name}" linkedin')
        candidate.queries_seen.add(ENRICH_MARK + query)
        results = self._search(query, f"Looking up the current company of {name}")
        for result in results:
            if normalize_linkedin_url(result.href) != candidate.linkedin_url:
                continue
            parsed = parse_profile_result(result)
            if parsed is None:
                continue
            candidate.body = clean_spaces(f"{parsed.body} {candidate.body}")[:1800]
            candidate.evidence = clean_spaces(f"{candidate.evidence} {parsed.evidence}")[:1800]
            company = tidy_company(parsed.company)
            if company:
                candidate.company = company
                return True
        return False

    def company_page(self, company: str, cache: dict[str, str]) -> bool:
        key = clean_spaces(company).lower()
        if not self._budget_left():
            return False
        if is_missing_company(company) or is_known_company(company):
            return False
        if cache.get(key) or cache.get(f"lookup:{key}"):
            return False
        cache[f"lookup:{key}"] = "1"
        name = company_search_name(company).replace('"', "")
        snippet = self._company_snippet(f'"{name}" linkedin company', company)
        if snippet and parse_company_page(snippet) == (None, "") and self._budget_left():
            # The page exists but this snippet omitted its size; ask once more.
            extra = self._company_snippet(f'"{name}" linkedin followers employees', company)
            snippet = clean_spaces(f"{snippet} · {extra}") if extra else snippet
        cache[key] = snippet[:900] if snippet else NO_COMPANY_PAGE
        return bool(snippet)

    def _company_snippet(self, query: str, company: str) -> str:
        for result in self._search(query, f"Checking company size of {company}"):
            if "linkedin.com/company" not in str(result.href).lower():
                continue
            if same_company_page(result.title, company):
                return clean_spaces(f"{result.title} · {result.body}")
        return ""

    def _budget_left(self) -> bool:
        return self.enabled and self.used < self.config.enrichment_limit

    def _search(self, query: str, activity: str) -> list[SearchResult]:
        self.used += 1
        if self.source is None:
            self.source = self.factory()
        source = self.source
        if source is None:
            self.enabled = False
            return []
        try:
            with JobHeartbeat(
                self.path,
                activity=activity,
                current_source=getattr(source, "name", "lookup"),
                current_query=query,
            ):
                return list(source.search(query, max_results=8, headless=True))
        except SourceError:
            self.enabled = False
            return []

    def close(self) -> None:
        if self.source is not None:
            close_sources([self.source])
            self.source = None


def _relevant_candidate_count(candidates, config: ScrapeConfig) -> int:
    """Count candidates matching the prompt before confidence/source gates."""
    return sum(
        not candidate_filter_reason(
            candidate,
            roles=config.roles,
            locations=config.locations,
            industries=config.industries,
            company_names=config.company_names,
            business_model=config.business_model,
            require_target_company=config.require_target_company,
            include_terms=config.include_terms,
            exclude_terms=config.exclude_terms,
        )
        and len(independent_source_families(candidate.sources_seen or {candidate.source}))
        >= config.minimum_sources
        for candidate in candidates
    )


def _pause_job(
    path: Path,
    checkpoint_path: Path,
    config: ScrapeConfig,
    queries: list[str],
    phase: str,
    query_index: int,
    source_index: int,
    validation_index: int,
    candidates_by_url: dict[str, RawCandidate],
    leads: list[VerifiedLead],
    rejections: list[RejectedCandidate],
    source_errors: list[str],
    metrics: Counter[str],
    company_evidence_cache: dict[str, str],
    *,
    message: str = "Paused safely after the current unit; relaunch to resume",
) -> ScrapeResult:
    metrics["candidates_found"] = len(candidates_by_url)
    metrics["rejected"] = len(rejections)
    result = ScrapeResult(
        leads=leads,
        rejections=rejections,
        metrics=dict(metrics),
        queries=queries,
        source_errors=source_errors,
    )
    _save_checkpoint(
        checkpoint_path,
        phase,
        query_index,
        source_index,
        validation_index,
        candidates_by_url,
        leads,
        rejections,
        source_errors,
        metrics,
        company_evidence_cache,
    )
    csv_path, rejected_csv_path, xlsx_path = _write_exports(
        result, path, config, partial=True
    )
    update_status(
        path,
        state="paused",
        phase=phase,
        message=message,
        candidates=len(candidates_by_url),
        matched=len(leads),
        rejected=len(rejections),
        csv_path=str(csv_path),
        rejected_csv_path=str(rejected_csv_path),
        xlsx_path=str(xlsx_path),
    )
    return result


def _reset_classification(
    leads: list[VerifiedLead],
    rejections: list[RejectedCandidate],
    metrics: Counter[str],
) -> int:
    """Prepare all collected candidates for a clean, repeatable filter pass."""
    leads.clear()
    rejections.clear()
    for key in list(metrics):
        if key == "verified" or key == "rejected" or key.startswith("rejected_"):
            metrics.pop(key, None)
    return 0


def _write_exports(
    result: ScrapeResult,
    path: Path,
    config: ScrapeConfig,
    *,
    partial: bool,
) -> tuple[Path, Path, Path]:
    suffix = "_partial" if partial else ""
    base = path / f"Verified_Leads{suffix}"
    csv_path = write_result(result, base.with_suffix(".csv"))
    rejected_csv_path = path / f"Rejected_Candidates{suffix}.csv"
    rejections_frame(result.rejections).to_csv(rejected_csv_path, index=False)
    xlsx_path = write_result(result, base.with_suffix(".xlsx"), config=config)
    return csv_path, rejected_csv_path, xlsx_path


def _lead_status(
    path: Path,
    state: str,
    phase: str,
    message: str,
    processed: int,
    total: int,
    candidates_by_url: dict[str, RawCandidate],
    leads: list[VerifiedLead],
    rejections: list[RejectedCandidate],
    **extra: object,
) -> None:
    update_status(
        path,
        state=state,
        workflow="lead_harvest",
        job_id=path.name,
        phase=phase,
        message=message,
        processed=processed,
        total=total,
        candidates=len(candidates_by_url),
        matched=len(leads),
        rejected=len(rejections),
        **extra,
    )


def _save_checkpoint(
    path: Path,
    phase: str,
    query_index: int,
    source_index: int,
    validation_index: int,
    candidates_by_url: dict[str, RawCandidate],
    leads: list[VerifiedLead],
    rejections: list[RejectedCandidate],
    source_errors: list[str],
    metrics: Counter[str],
    company_evidence_cache: dict[str, str],
    *,
    page_index: int | None = None,
    disabled_sources: set[str] | None = None,
    exhausted_sources: set[str] | None = None,
    source_failures: dict[str, int] | None = None,
    failed_searches: list[dict[str, Any]] | None = None,
) -> None:
    previous = read_json(path, default={})
    previous = previous if isinstance(previous, dict) else {}
    write_json(
        path,
        {
            "version": CHECKPOINT_VERSION,
            "phase": phase,
            "query_index": query_index,
            "source_index": source_index,
            "page_index": int(
                previous.get("page_index") or 0 if page_index is None else page_index
            ),
            "validation_index": validation_index,
            "candidates": [_raw_candidate_to_data(item) for item in candidates_by_url.values()],
            "leads": [asdict(item) for item in leads],
            "rejections": [asdict(item) for item in rejections],
            "source_errors": source_errors,
            "failed_searches": (
                failed_searches
                if failed_searches is not None
                else [
                    dict(item)
                    for item in previous.get("failed_searches") or []
                    if isinstance(item, dict)
                ]
            ),
            "metrics": dict(metrics),
            "company_evidence_cache": company_evidence_cache,
            "disabled_sources": sorted(
                disabled_sources
                if disabled_sources is not None
                else {str(item) for item in previous.get("disabled_sources") or []}
            ),
            "exhausted_sources": sorted(
                exhausted_sources
                if exhausted_sources is not None
                else {str(item) for item in previous.get("exhausted_sources") or []}
            ),
            "source_failures": (
                source_failures
                if source_failures is not None
                else dict(previous.get("source_failures") or {})
            ),
        },
    )


def _raw_candidate_to_data(candidate: RawCandidate) -> dict[str, object]:
    value = asdict(candidate)
    value["sources_seen"] = sorted(candidate.sources_seen)
    value["queries_seen"] = sorted(candidate.queries_seen)
    return value


def _raw_candidate_from_data(value: dict[str, Any]) -> RawCandidate:
    return repair_candidate_fields(RawCandidate(
        name=str(value.get("name") or ""),
        designation=str(value.get("designation") or ""),
        company=str(value.get("company") or ""),
        linkedin_url=str(value.get("linkedin_url") or ""),
        title=str(value.get("title") or ""),
        body=str(value.get("body") or ""),
        source=str(value.get("source") or ""),
        query=str(value.get("query") or ""),
        evidence=str(value.get("evidence") or ""),
        sources_seen={str(item) for item in value.get("sources_seen") or []},
        queries_seen={str(item) for item in value.get("queries_seen") or []},
    ))


def _verified_lead_from_data(
    value: dict[str, Any],
    *,
    candidate: RawCandidate | None = None,
) -> VerifiedLead:
    company = str(value.get("company") or "")
    if _missing_field(company) and candidate is not None and not _missing_field(candidate.company):
        company = candidate.company
    return VerifiedLead(
        name=str(value.get("name") or ""),
        designation=str(value.get("designation") or ""),
        company=company,
        location=str(value.get("location") or ""),
        linkedin_id=str(value.get("linkedin_id") or ""),
        linkedin_url=str(value.get("linkedin_url") or ""),
        source=str(value.get("source") or ""),
        confidence=int(value.get("confidence") or 0),
        evidence=str(value.get("evidence") or ""),
        location_tier=str(value.get("location_tier") or ""),
        company_tier=str(value.get("company_tier") or ""),
        followers=(int(value["followers"]) if value.get("followers") is not None else None),
        flags=str(value.get("flags") or ""),
        company_source=str(value.get("company_source") or ""),
        company_followers=(
            int(value["company_followers"]) if value.get("company_followers") is not None else None
        ),
        company_size=str(value.get("company_size") or ""),
    )


def _rejection_from_data(
    value: dict[str, Any],
    *,
    candidate: RawCandidate | None = None,
) -> RejectedCandidate:
    company = str(value.get("company") or "")
    if _missing_field(company) and candidate is not None and not _missing_field(candidate.company):
        company = candidate.company
    return RejectedCandidate(
        name=str(value.get("name") or ""),
        designation=str(value.get("designation") or ""),
        company=company,
        linkedin_url=str(value.get("linkedin_url") or ""),
        reason=str(value.get("reason") or ""),
        source=str(value.get("source") or ""),
        evidence=str(value.get("evidence") or ""),
        reviewable=bool(value.get("reviewable") or False),
        location_tier=str(value.get("location_tier") or ""),
    )


def _missing_field(value: str) -> bool:
    return clean_spaces(value).lower() in {"", "unknown", "none", "n/a", "na"}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-dir", type=Path, required=True)
    args = parser.parse_args()
    run_lead_job(args.job_dir)


if __name__ == "__main__":
    main()
