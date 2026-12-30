from __future__ import annotations

import html
import math
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from speedy_scraper.background_jobs import (
    clear_saved_jobs,
    create_job,
    delete_saved_job,
    heartbeat_age_seconds,
    job_is_stale,
    launch_job,
    list_jobs,
    process_is_running,
    read_json,
    read_status,
    request_stop,
    write_json,
)
from speedy_scraper.config import config_from_mapping, load_catalog
from speedy_scraper.exports import leads_frame, rejections_frame
from speedy_scraper.lead_job import load_lead_job_checkpoint
from speedy_scraper.pipeline import load_existing_urls
from speedy_scraper.query import build_queries
from speedy_scraper.sources import independent_source_families
from speedy_scraper.taxonomy import load_location_taxonomy, load_role_taxonomy
from speedy_scraper.ui import (
    action_button_css,
    download_gsheet,
    is_streamlit_cloud,
    prepare_failed_search_retry,
)

cloud_runtime = is_streamlit_cloud()

st.set_page_config(
    page_title="Speedy Scraper · Public Lead Finder",
    page_icon="S",
    layout="wide",
    initial_sidebar_state="expanded",
)
st.markdown(action_button_css(), unsafe_allow_html=True)
st.markdown(
    """
    <style>
    .signal-hero {
        border-bottom:1px solid #e5e7eb;
        padding:0 0 14px;
        margin-bottom:20px;
    }
    .eyebrow,.micro {
        color:#6b7280;
        font-size:12px;
        font-weight:500;
        letter-spacing:.02em;
    }
    .signal-hero h1 {
        margin:2px 0 4px;
        font-size:24px;
        line-height:1.25;
        font-weight:600;
        letter-spacing:-.02em;
        color:#111827;
    }
    .signal-hero p { max-width:700px; color:#6b7280; margin:0; font-size:14px; }
    .google-note {
        display:flex;
        gap:10px;
        align-items:flex-start;
        background:#f3f4f6;
        border:1px solid #e5e7eb;
        border-radius:6px;
        padding:10px 14px;
        margin:0 0 16px;
        font-size:13.5px;
        color:#374151;
    }
    .dedupe-note { color:#6b7280; font-size:13px; margin:-2px 0 8px; }
    .status-card {
        display:flex;
        justify-content:space-between;
        gap:20px;
        align-items:center;
        background:#ffffff;
        border:1px solid #e5e7eb;
        color:#111827;
        padding:12px 16px;
        border-radius:8px;
        margin:12px 0 14px;
    }
    .status-card strong { font-size:14px; font-weight:600; }
    .status-card small { color:#6b7280; }
    .status-dot {
        display:inline-block;
        width:8px;
        height:8px;
        margin-right:8px;
        border-radius:50%;
        background:#16a34a;
    }
    .status-dot.idle { background:#9ca3af; }
    .section-head {
        display:flex;
        justify-content:space-between;
        align-items:center;
        border-bottom:1px solid #e5e7eb;
        margin:24px 0 14px;
        padding-bottom:8px;
    }
    .section-head h2 { margin:0; font-size:18px; font-weight:600; color:#111827; }
    @media (max-width:700px) {
        .status-card { align-items:flex-start; flex-direction:column; }
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def _items(value: str) -> list[str]:
    """Accept comma-separated or line-separated filters and keep their order."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in value.replace(",", "\n").splitlines():
        item = " ".join(raw.split())
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _search_filter_options() -> tuple[list[str], list[str], list[str]]:
    """Return the canonical dropdown choices used by the lead-search brief."""
    role_options = list(load_role_taxonomy().keys())
    location_options = list(load_location_taxonomy().keys())

    industry_values: set[str] = set()
    catalog = load_catalog()
    for preset in (catalog.get("presets") or {}).values():
        if isinstance(preset, dict):
            industry_values.update(
                str(value).strip()
                for value in preset.get("industries") or []
                if str(value).strip()
            )
    return role_options, location_options, sorted(industry_values, key=str.casefold)


def _effective_industries(selected: list[str], available: list[str]) -> list[str]:
    """Treat selecting the entire catalog as an unrestricted industry search."""
    selected_keys = {value.casefold() for value in selected}
    available_keys = {value.casefold() for value in available}
    if available_keys and available_keys.issubset(selected_keys):
        return []
    return selected


def _save_uploads(files: list[object] | None, job_dir: Path) -> list[str]:
    """Persist user-supplied prior exports inside the job's audit directory."""
    saved: list[str] = []
    upload_dir = job_dir / "dedupe_inputs"
    upload_dir.mkdir(parents=True, exist_ok=True)
    for uploaded in files or []:
        target = upload_dir / Path(str(uploaded.name)).name
        target.write_bytes(uploaded.getbuffer())
        saved.append(str(target.resolve()))
    return saved


def _worker_log_tail(job_dir: Path, *, limit: int = 5000) -> str:
    try:
        return (job_dir / "worker.log").read_text(
            encoding="utf-8", errors="replace"
        )[-limit:].strip()
    except OSError:
        return ""


def _prepare_saved_provider_retry(job_dir: Path) -> None:
    """Retry failed cursors without replacing the engines selected by the user."""
    config = read_json(job_dir / "config.json", default={})
    config = config if isinstance(config, dict) else {}
    config["retry_failed_searches"] = True
    write_json(job_dir / "config.json", config)


_LOCATION_PRECISION_LABELS = {
    "exact": "Exact city only",
    "near": "City, same state, or same-country profile",
    "any": "Any — flag only",
}
STRICT_DEFAULTS = {
    "require_named_company": True,
    "reject_fractional_roles": True,
    "location_precision": "exact",
    "minimum_followers": 300,
    "minimum_company_followers": 1000,
    "require_known_company": False,
    "enrich_unknown_companies": True,
    "enrichment_limit": 60,
}
STRICT_REASON_LABELS = {
    "unknown_company": "No current company found",
    "fractional_or_consultant": "Fractional / consultant / advisor / mentor title",
    "location_unconfirmed": "Location not confirmed as the requested city",
    "low_reach": "Low LinkedIn reach (followers)",
    "small_company": "Small company (LinkedIn company page)",
    "not_known_enterprise": "Not in the known-enterprise list",
    "location": "Current location outside the requested area",
}


def _strict_controls(key: str, saved: dict | None = None) -> dict:
    """Strict verification widgets; returns the job-config keys they set."""
    saved = {**STRICT_DEFAULTS, **(saved or {})}
    left, right = st.columns(2, gap="large")
    require_named_company = left.checkbox(
        "Require a named current company",
        value=bool(saved["require_named_company"]),
        key=f"{key}_named",
        help="Profiles whose company stays 'Unknown' after recovery go to the review queue.",
    )
    reject_fractional = left.checkbox(
        "Reject fractional, interim, consultant, advisor & mentor titles",
        value=bool(saved["reject_fractional_roles"]),
        key=f"{key}_fractional",
    )
    require_known = left.checkbox(
        "Only known enterprises",
        value=bool(saved["require_known_company"]),
        key=f"{key}_known",
        help="Keep only companies in config/known_companies.yaml or company_profiles.yaml.",
    )
    enrich = left.checkbox(
        "Look up missing companies and company size (extra searches)",
        value=bool(saved["enrich_unknown_companies"]),
        key=f"{key}_enrich",
        help=(
            "For candidates that already pass title and location: one profile search to name an "
            "'Unknown' company, and one LinkedIn company-page search per company to read its "
            "follower count / employee range. Known enterprises are skipped."
        ),
    )
    precision_options = list(_LOCATION_PRECISION_LABELS)
    precision = right.radio(
        "Location precision",
        precision_options,
        index=precision_options.index(str(saved["location_precision"]))
        if str(saved["location_precision"]) in precision_options
        else 0,
        format_func=lambda value: _LOCATION_PRECISION_LABELS[value],
        key=f"{key}_precision",
        horizontal=False,
    )
    min_followers = right.number_input(
        "Minimum person followers",
        min_value=0,
        max_value=50000,
        value=int(saved["minimum_followers"]),
        step=100,
        key=f"{key}_followers",
        help="Applied only when the follower count is visible in the result. 0 turns it off.",
    )
    min_company_followers = right.number_input(
        "Minimum company-page followers",
        min_value=0,
        max_value=1_000_000,
        value=int(saved["minimum_company_followers"]),
        step=500,
        key=f"{key}_company_followers",
        help=(
            "Needs the company lookup. Companies below this, or with an employee range under "
            "200, are treated as small. Known enterprises are never small. 0 turns it off."
        ),
    )
    return {
        "require_named_company": bool(require_named_company),
        "reject_fractional_roles": bool(reject_fractional),
        "require_known_company": bool(require_known),
        "enrich_unknown_companies": bool(enrich),
        "enrichment_limit": int(saved.get("enrichment_limit") or 60),
        "location_precision": str(precision),
        "minimum_followers": int(min_followers),
        "minimum_company_followers": int(min_company_followers),
    }


def _filter_leads(frame: pd.DataFrame, key: str) -> pd.DataFrame:
    """Interactive filters over the verified leads table."""
    if frame.empty:
        return frame
    flags = sorted(
        {
            flag.strip()
            for value in frame["Quality Flags"].fillna("")
            for flag in str(value).split(",")
            if flag.strip()
        }
    )
    row_a = st.columns([1.2, 1.2, 1.6])
    tiers = row_a[0].multiselect(
        "Company tier",
        sorted(frame["Company Tier"].dropna().unique()),
        key=f"{key}_tier",
        placeholder="All tiers",
    )
    location_tiers = row_a[1].multiselect(
        "Location tier",
        sorted(frame["Location Tier"].dropna().unique()),
        key=f"{key}_loc",
        placeholder="All location tiers",
    )
    hide_flags = row_a[2].multiselect(
        "Hide rows flagged",
        flags,
        key=f"{key}_flags",
        placeholder="Keep every flag",
    )
    row_b = st.columns([1, 1, 1, 1.6])
    min_conf = row_b[0].number_input("Min confidence", 0, 99, 0, key=f"{key}_conf")
    min_people = row_b[1].number_input("Min followers", 0, 1_000_000, 0, step=100, key=f"{key}_pf")
    min_company = row_b[2].number_input(
        "Min company followers", 0, 10_000_000, 0, step=500, key=f"{key}_cf"
    )
    search = row_b[3].text_input(
        "Search name / title / company", key=f"{key}_q", placeholder="e.g. Head of Brand"
    )
    view = frame
    if tiers:
        view = view[view["Company Tier"].isin(tiers)]
    if location_tiers:
        view = view[view["Location Tier"].isin(location_tiers)]
    if hide_flags:
        view = view[
            ~view["Quality Flags"].fillna("").apply(
                lambda value: any(flag in str(value) for flag in hide_flags)
            )
        ]
    if min_conf:
        view = view[view["Confidence"] >= min_conf]
    if min_people:
        followers = pd.to_numeric(view["Followers"], errors="coerce")
        view = view[followers.isna() | (followers >= min_people)]
    if min_company:
        company_followers = pd.to_numeric(view["Company Followers"], errors="coerce")
        view = view[company_followers >= min_company]
    if search.strip():
        needle = search.strip().casefold()
        view = view[
            view[["Name", "Designation", "Company"]]
            .fillna("")
            .apply(lambda row: needle in " ".join(map(str, row)).casefold(), axis=1)
        ]
    return view


def _unreviewed_candidates_frame(checkpoint: dict, result) -> pd.DataFrame:
    """Expose candidates preserved before a failed or paused verification pass."""
    reviewed_urls = {
        item.linkedin_url for item in [*result.leads, *result.rejections]
    }
    rows = []
    for item in checkpoint.get("candidates") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("linkedin_url") or "")
        if not url or url in reviewed_urls:
            continue
        rows.append(
            {
                "Name": str(item.get("name") or ""),
                "Designation": str(item.get("designation") or ""),
                "Company": str(item.get("company") or ""),
                "LinkedIn URL": url,
                "Status": "Awaiting verification",
                "Search Evidence": str(item.get("evidence") or ""),
            }
        )
    return pd.DataFrame(
        rows,
        columns=[
            "Name",
            "Designation",
            "Company",
            "LinkedIn URL",
            "Status",
            "Search Evidence",
        ],
    )


st.markdown(
    """
    <div class="signal-hero">
      <div class="eyebrow">Signal / multi-engine lead finder</div>
      <h1>Search less.<br>Find the right people.</h1>
      <p>Run focused public searches through Google, DDGS, or DuckDuckGo and keep only personal LinkedIn profiles that pass every selected filter.</p>
    </div>
    """,
    unsafe_allow_html=True,
)

previous_jobs = list_jobs("lead_harvest")
if "lead_job_dir" not in st.session_state:
    st.session_state.lead_job_dir = str(previous_jobs[0].resolve()) if previous_jobs else ""

st.markdown(
    '<div class="section-head"><h2>Search brief</h2><span class="micro">Only the filters that matter</span></div>',
    unsafe_allow_html=True,
)
st.markdown(
    """
    <div class="google-note"><strong>Choose the search engines.</strong><span>DDGS runs without a browser. Hosted browser searches run headlessly on the server. Visible windows and manual verification are available when running locally.</span></div>
    """,
    unsafe_allow_html=True,
)

with st.form("public_lead_search", clear_on_submit=False):
    left, right = st.columns(2, gap="large")
    role_options, location_options, industry_options = _search_filter_options()
    selected_roles = left.multiselect(
        "Current job title",
        options=role_options,
        placeholder="For example: CIO",
        accept_new_options=True,
        help="Only a candidate's current public title is matched. Historical role mentions do not count.",
    )
    companies_text = right.text_area(
        "Companies (optional)",
        height=112,
        placeholder="Razorpay\nPhonePe\nCRED",
        help="Leave blank to discover people across all matching companies.",
    )
    selected_locations = left.multiselect(
        "Current location",
        options=location_options,
        placeholder="For example: Singapore",
        accept_new_options=True,
        help="The candidate's current public location must match. Past employment locations do not count.",
    )
    selected_industries = right.multiselect(
        "Required company industry (optional)",
        options=industry_options,
        placeholder="Leave blank if any industry is acceptable",
        accept_new_options=True,
        help=(
            "If selected, at least one industry must be supported by the profile or company evidence. "
            "Selecting every industry is treated as Any industry."
        ),
    )

    source_labels = {
        "google_browser": "Google browser (legacy; may reject automation)",
        "ddgs": "DDGS metasearch",
        "duckduckgo_browser": "DuckDuckGo browser",
        "bing_browser": "Bing browser",
    }
    search_sources = st.multiselect(
        "Public search engines",
        options=list(source_labels),
        default=["ddgs"],
        format_func=lambda value: source_labels[value],
        help=(
            "DDGS uses provider-friendly public-web queries and validates returned LinkedIn URLs. "
            "Google browser is retained only for legacy jobs and can reject automated requests."
        ),
    )

    settings_left, settings_middle, settings_right = st.columns([1, 1, 1.5])
    target_count = settings_left.number_input(
        "Lead target", min_value=1, max_value=500, value=50, step=10,
        help="The final count depends on how many public results pass every filter.",
    )
    search_pages = settings_middle.select_slider(
        "Depth / query",
        options=[1, 2, 3, 4, 5],
        value=2,
        help="Each step requests up to 10 more results per query and selected engine.",
    )
    strict_company = settings_right.checkbox(
        "Current company must match",
        value=True,
        help="Applied only when company names are entered.",
    )

    browser_selected = any(source.endswith("_browser") for source in search_sources)
    browser_left, browser_right = st.columns(2)
    show_browser = browser_left.checkbox(
        "Show browser windows",
        value=not cloud_runtime,
        disabled=cloud_runtime or not browser_selected,
        help="Local only: hosted servers cannot display a Chrome window.",
    )
    if cloud_runtime:
        st.caption("Hosted mode: headless execution is enforced automatically. Prefer DDGS for fast free searches.")
    corroborate = browser_right.checkbox(
        "Require two-engine confirmation",
        value=False,
        disabled=len(independent_source_families(search_sources)) < 2,
        help="Improves precision but returns only profiles found by two selected engines.",
    )

    with st.expander("Accuracy rules", expanded=False):
        accuracy_left, accuracy_right = st.columns(2, gap="large")
        include_terms_text = accuracy_left.text_area(
            "Required evidence terms — one per line",
            height=90,
            placeholder="B2B\npayments",
            help="Every term must appear in the candidate's own result evidence.",
        )
        exclude_terms_text = accuracy_right.text_area(
            "Reject evidence terms — one per line",
            height=90,
            placeholder="former\nconsultant",
            help="A candidate is rejected if any term appears in their result evidence.",
        )

    with st.expander("Strict verification", expanded=True):
        st.caption(
            "Leads that pass title and location but fail a strict check are not lost: "
            "they go to the review queue with the reason."
        )
        strict_settings = _strict_controls("form_strict")

    with st.expander("Remove duplicates", expanded=False):
        st.markdown(
            '<div class="dedupe-note">Add previous exports or a public Google Sheet. Every personal LinkedIn URL already present will be skipped.</div>',
            unsafe_allow_html=True,
        )
        dedupe_left, dedupe_right = st.columns(2, gap="large")
        dedupe_files = dedupe_left.file_uploader(
            "Upload previous CSV / Excel files",
            type=["csv", "xlsx"],
            accept_multiple_files=True,
            help="Every sheet and every column is scanned for LinkedIn profile URLs.",
        )
        gsheet_url = dedupe_right.text_input(
            "Public Google Sheet link",
            placeholder="https://docs.google.com/spreadsheets/d/.../edit#gid=0",
            help="The tab identified by gid must be publicly readable.",
        )

    with st.container(key="lead-run-action"):
        submitted = st.form_submit_button(
            "Find verified leads",
            type="primary",
            width="stretch",
        )

if submitted:
    roles = _items("\n".join(str(item) for item in selected_roles))
    locations = _items("\n".join(str(item) for item in selected_locations))
    companies = _items(companies_text)
    industries = _effective_industries(
        _items("\n".join(str(item) for item in selected_industries)),
        industry_options,
    )
    include_terms = _items(include_terms_text)
    exclude_terms = _items(exclude_terms_text)
    errors: list[str] = []
    if not roles:
        errors.append("Add at least one job title.")
    if not locations and not companies:
        errors.append("Add a location or at least one company to keep searches focused.")
    if not search_sources:
        errors.append("Select at least one public search engine.")
    non_industry_terms = [
        industry
        for industry in industries
        if industry.casefold() in {"hiring", "recruiter", "recruiting", "recruitment"}
    ]
    if non_industry_terms:
        errors.append(
            f"{', '.join(non_industry_terms)} is not an industry. Remove it from Industry "
            "keywords; use Required evidence terms only when that wording must appear."
        )
    if errors:
        for message in errors:
            st.error(message)
    else:
        # Scale larger targets while keeping the total provider-request plan bounded.
        max_search_requests = 150
        provider_count = max(1, len(search_sources))
        max_query_budget = max_search_requests // (int(search_pages) * provider_count)
        automatic_query_budget = min(
            max_query_budget,
            max(12, math.ceil(int(target_count) / (int(search_pages) * 2.5))),
        )
        config = {
            "ui_version": "multi_source_v2",
            "target_count": int(target_count),
            "business_model": "Any",
            "roles": roles,
            "locations": locations,
            "industries": industries,
            "company_names": companies,
            "sources": search_sources,
            "max_queries": automatic_query_budget,
            "max_results_per_query": int(search_pages) * 10,
            "max_pages_per_query": int(search_pages),
            "source_failure_limit": 2,
            "candidate_pool_multiplier": 2,
            "browser_headless": cloud_runtime or not bool(show_browser and browser_selected),
            "google_manual_challenge_seconds": (
                60 if (not cloud_runtime and show_browser and "google_browser" in search_sources) else 0
            ),
            "require_target_company": bool(companies and strict_company),
            "minimum_confidence": 80,
            "minimum_sources": 2 if corroborate else 1,
            "query_mode": "Strict",
            "include_terms": include_terms,
            "exclude_terms": exclude_terms,
            "existing_files": [],
            **strict_settings,
        }
        full_plan_config = {**config, "max_queries": max_query_budget}
        full_plan_size = len(build_queries(config_from_mapping(full_plan_config)))
        config["max_queries"] = min(
            max_query_budget,
            max(automatic_query_budget, full_plan_size),
        )
        job_dir = create_job("lead_harvest", config).resolve()
        sheet_files = download_gsheet(gsheet_url, job_dir)
        existing_files = _save_uploads(dedupe_files, job_dir) + sheet_files
        config["existing_files"] = existing_files
        config["existing_url_count"] = len(
            load_existing_urls([Path(value) for value in existing_files])
        )
        write_json(job_dir / "config.json", config)
        if gsheet_url.strip() and not sheet_files:
            st.warning(
                "The search was not started because the Google Sheet could not be loaded. "
                "Make the selected tab public or remove the link, then submit again."
            )
        else:
            launch_job(job_dir, "speedy_scraper.lead_job")
            st.session_state.lead_job_dir = str(job_dir)
            st.rerun()

previous_jobs = list_jobs("lead_harvest")
if previous_jobs:
    with st.expander("Open an earlier run", expanded=False):
        selected_job = st.selectbox(
            "Saved run",
            previous_jobs,
            format_func=lambda value: (
                f"{value.name} · {read_status(value).get('state', 'unknown')}"
            ),
            label_visibility="collapsed",
        )
        selected_status = read_status(selected_job)
        selected_live = (
            str(selected_status.get("state") or "") in {"starting", "running", "stopping"}
            and process_is_running(int(selected_status.get("pid") or 0))
        )
        archive_open, archive_delete, archive_clear = st.columns([1, 1, 1])
        if archive_open.button("Open selected", width="stretch"):
            st.session_state.lead_job_dir = str(selected_job.resolve())
            st.rerun()
        with archive_delete.container(key="lead-delete-job-action"):
            if st.button(
                "✕ Delete selected",
                disabled=selected_live,
                help="Stop a live worker before deleting its files.",
                width="stretch",
            ):
                st.session_state.lead_delete_job = str(selected_job.resolve())
                st.rerun()
        with archive_clear.container(key="lead-clear-jobs-action"):
            if st.button("Clear saved runs", width="stretch"):
                st.session_state.lead_confirm_clear_jobs = True
                st.rerun()

        delete_target = st.session_state.get("lead_delete_job")
        if delete_target:
            delete_path = Path(str(delete_target)).resolve()
            st.warning(
                f"Delete **{delete_path.name}** including its checkpoints, logs, and exports?"
            )
            confirm_delete, cancel_delete = st.columns(2)
            with confirm_delete.container(key="lead-confirm-delete-action"):
                if st.button("Confirm delete", type="primary", width="stretch"):
                    removed = delete_saved_job(delete_path, "lead_harvest")
                    if removed and st.session_state.get("lead_job_dir") == str(delete_path):
                        st.session_state.lead_job_dir = ""
                    st.session_state.lead_archive_message = (
                        f"Deleted {delete_path.name}."
                        if removed
                        else "That run is still live and was kept. Stop it before deleting."
                    )
                    st.session_state.pop("lead_delete_job", None)
                    st.rerun()
            if cancel_delete.button("Cancel", width="stretch"):
                st.session_state.pop("lead_delete_job", None)
                st.rerun()

        if st.session_state.get("lead_confirm_clear_jobs"):
            st.warning(
                "Delete every saved Lead Finder run, including its checkpoints, logs, and "
                "exports? Workers that are still live will be kept."
            )
            confirm_clear, cancel_clear = st.columns(2)
            with confirm_clear.container(key="lead-confirm-clear-action"):
                if st.button("Confirm clear saved runs", type="primary", width="stretch"):
                    deleted, kept = clear_saved_jobs("lead_harvest")
                    current_job = str(st.session_state.get("lead_job_dir") or "")
                    if current_job and Path(current_job).name in deleted:
                        st.session_state.lead_job_dir = ""
                    message = f"Deleted {len(deleted)} saved run(s)."
                    if kept:
                        message += f" Kept {len(kept)} live run(s)."
                    st.session_state.lead_archive_message = message
                    st.session_state.pop("lead_confirm_clear_jobs", None)
                    st.rerun()
            if cancel_clear.button("Cancel", width="stretch"):
                st.session_state.pop("lead_confirm_clear_jobs", None)
                st.rerun()

archive_message = st.session_state.pop("lead_archive_message", None)
if archive_message:
    st.success(str(archive_message))

st.markdown(
    '<div class="section-head"><h2>Live results</h2><span class="micro">Checkpointed after every provider page</span></div>',
    unsafe_allow_html=True,
)


@st.fragment(run_every="2s")
def job_monitor() -> None:
    raw_path = str(st.session_state.get("lead_job_dir") or "")
    if not raw_path:
        st.info("Enter a search brief above to start your first public lead run.")
        return

    job_dir = Path(raw_path)
    status = read_status(job_dir)
    state = str(status.get("state") or "unknown")
    phase = str(status.get("phase") or "search")
    stale = job_is_stale(status)
    result, checkpoint = load_lead_job_checkpoint(job_dir)
    job_config = read_json(job_dir / "config.json", default={})
    if not isinstance(job_config, dict):
        job_config = {}

    active = state in {"starting", "running", "stopping"}
    heartbeat_age = heartbeat_age_seconds(status)
    live = active and not stale and (heartbeat_age is None or heartbeat_age <= 8)
    configured_sources = [str(item) for item in job_config.get("sources") or []]
    current_source = str(status.get("current_source") or "")
    current_source_label = source_labels.get(current_source, current_source or "search provider")
    detail = str(status.get("message") or "Preparing search providers")
    current_page = status.get("current_page")
    if current_page:
        detail = f"{current_source_label} · page {current_page} · {detail}"
    label = "PUBLIC SEARCH RUNNING" if live else (
        "RECOVERY NEEDED" if stale else state.replace("_", " ").upper()
    )
    st.markdown(
        f"""
        <div class="status-card">
          <div><span class="status-dot {'idle' if not live else ''}"></span><strong>{html.escape(label)}</strong></div>
          <small>{html.escape(detail)}</small>
        </div>
        """,
        unsafe_allow_html=True,
    )

    processed = int(status.get("processed") or 0)
    total = int(status.get("total") or 0)
    if active and total:
        st.progress(
            min(processed / total, 1.0),
            text=f"{phase.title()} · {processed} of {total}",
        )

    errors = [str(item) for item in result.source_errors]
    challenged = bool(status.get("captcha_required")) or any(
        "challenge" in item.lower() or "unusual traffic" in item.lower()
        for item in errors
    )
    challenge_source = str(status.get("captcha_source") or "")
    ip_changed = any("public ip changed" in item.lower() for item in errors)
    recovery_action_rendered = False
    if ip_changed:
        st.error(
            "Google detected two public IP addresses in this browser session. Turn off your "
            "VPN/proxy or iCloud Private Relay, keep one network connection active, then retry. "
            "This CAPTCHA cannot be completed reliably while the IP is changing."
        )
        if not active:
            recovery_action_rendered = True
            with st.container(key="lead-network-retry-action"):
                if st.button("Retry after fixing the network", width="stretch"):
                    prepare_failed_search_retry(job_dir, local_manual=True)
                    request_stop(job_dir)
                    launch_job(job_dir, "speedy_scraper.lead_job")
                    st.rerun(scope="fragment")
    elif challenged and active:
        st.warning(
            f"{source_labels.get(challenge_source, challenge_source or 'A search provider')} "
            "needs verification. Complete it in the open browser window if available; "
            "the other selected providers continue independently."
        )
    elif challenged:
        st.error(f"{source_labels.get(challenge_source, challenge_source or 'A search provider')} did not release its verification page in time.")
        recovery_action_rendered = True
        with st.container(key="lead-challenge-retry-action"):
            google_recovery = challenge_source == "google_browser" or (
                not challenge_source and "google_browser" in configured_sources
            )
            retry_label = (
                "Retry the failed Google page in Chrome"
                if google_recovery
                else "Retry failed searches with selected engines"
            )
            if st.button(retry_label, width="stretch"):
                if google_recovery:
                    prepare_failed_search_retry(job_dir, local_manual=True)
                else:
                    _prepare_saved_provider_retry(job_dir)
                request_stop(job_dir)
                launch_job(job_dir, "speedy_scraper.lead_job")
                st.rerun(scope="fragment")

    if stale:
        st.warning("The worker stopped responding. Its last completed provider page is saved.")

    collected_count = len(checkpoint.get("candidates") or [])
    reviewed_count = len(result.leads) + len(result.rejections)
    can_verify_collected = (
        not active and phase == "search" and collected_count > reviewed_count
    )
    controls_a, controls_b, controls_c, controls_meta = st.columns([1, 1, 1, 2])
    if active and not stale:
        with controls_a.container(key="lead-stop-action"):
            if st.button("Stop safely", disabled=state == "stopping", width="stretch"):
                request_stop(job_dir)
                st.rerun(scope="fragment")
    elif (state in {"paused", "failed"} or stale) and not recovery_action_rendered:
        with controls_a.container(key="lead-resume-action"):
            if st.button("Resume selected engines", width="stretch"):
                launch_job(job_dir, "speedy_scraper.lead_job")
                st.rerun(scope="fragment")
    if can_verify_collected:
        with controls_b.container(key="lead-verify-collected-action"):
            if st.button(
                f"Verify {collected_count - reviewed_count} collected",
                width="stretch",
            ):
                verify_config = read_json(job_dir / "config.json", default={})
                verify_config = verify_config if isinstance(verify_config, dict) else {}
                verify_config["verify_collected_only"] = True
                write_json(job_dir / "config.json", verify_config)
                launch_job(job_dir, "speedy_scraper.lead_job")
                st.rerun(scope="fragment")
    with controls_c.container(key="lead-refresh-action"):
        st.button("Refresh", width="stretch")
    controls_meta.caption(
        f"Run {job_dir.name} · {datetime.now().strftime('%H:%M:%S')} · "
        f"{len(configured_sources) or 1} engine(s) · checkpoint v{checkpoint.get('version', '—')}"
    )

    metric_a, metric_b, metric_c, metric_d = st.columns(4)
    metric_a.metric(
        "Search candidates",
        int(status.get("candidates") or result.metrics.get("candidates_found", 0)),
    )
    metric_b.metric("Verified leads", len(result.leads))
    metric_c.metric("Filtered out", len(result.rejections))
    metric_d.metric("Duplicates skipped", int(result.metrics.get("duplicates", 0)))

    existing_url_count = int(job_config.get("existing_url_count") or 0)
    if existing_url_count:
        st.caption(
            f"Checking every result against {existing_url_count:,} prior LinkedIn URLs."
        )

    if result.queries:
        with st.expander(f"Focused query plan ({len(result.queries)})", expanded=False):
            st.caption(
                "Every query anchors the requested current title and location. Industry clauses are added only when you selected an industry."
            )
            st.code("\n".join(result.queries), language="text")

    if not active and checkpoint.get("candidates"):
        with st.expander(
            "Re-verify this run with strict settings (no new discovery searches)",
            expanded=False,
        ):
            st.caption(
                "Re-applies title, location and the strict checks below to every collected "
                "candidate. Company lookups (if ticked) are the only searches it makes."
            )
            reverify_settings = _strict_controls(
                f"reverify_{job_dir.name}",
                {key: job_config[key] for key in STRICT_DEFAULTS if key in job_config},
            )
            if st.button(
                "Re-verify all collected candidates",
                key=f"reverify_button_{job_dir.name}",
                type="primary",
                width="stretch",
            ):
                verify_config = read_json(job_dir / "config.json", default={})
                verify_config = verify_config if isinstance(verify_config, dict) else {}
                verify_config.update(reverify_settings)
                verify_config["verify_collected_only"] = True
                write_json(job_dir / "config.json", verify_config)
                launch_job(job_dir, "speedy_scraper.lead_job")
                st.rerun(scope="fragment")

    if result.leads:
        all_leads = leads_frame(result.leads)
        with st.expander("Filter verified leads", expanded=True):
            visible_leads = _filter_leads(all_leads, f"filter_{job_dir.name}")
            st.caption(f"Showing {len(visible_leads)} of {len(all_leads)} verified leads")
        st.dataframe(visible_leads, width="stretch", hide_index=True)
        if len(visible_leads) != len(all_leads):
            st.download_button(
                "Download filtered leads (CSV)",
                visible_leads.to_csv(index=False).encode("utf-8"),
                f"Filtered_Leads_{job_dir.name}.csv",
                "text/csv",
                width="stretch",
                key=f"filtered_download_{job_dir.name}",
            )
    elif not active:
        st.info("No public result has passed every selected filter yet.")
    else:
        st.caption("Verified leads will appear here while the selected engines search.")

    reviewable_rejections = [item for item in result.rejections if getattr(item, "reviewable", False)]
    if reviewable_rejections:
        review_frame = rejections_frame(reviewable_rejections)
        review_frame.insert(
            4,
            "Why held back",
            review_frame["Reason"].map(lambda value: STRICT_REASON_LABELS.get(str(value), str(value))),
        )
        with st.expander(
            f"Review queue — title matched, failed a location or strict check ({len(reviewable_rejections)})",
            expanded=not result.leads,
        ):
            st.caption(
                "These people matched the requested title but failed the location check or one of "
                "the strict checks. They are kept for manual review rather than dropped — see "
                "'Why held back'."
            )
            st.dataframe(review_frame, width="stretch", hide_index=True)
            st.download_button(
                "Download location review (CSV)",
                review_frame.to_csv(index=False).encode("utf-8"),
                f"Location_Review_{job_dir.name}.csv",
                "text/csv",
                width="stretch",
            )

    if result.rejections:
        rejected_frame = rejections_frame(result.rejections)
        with st.expander(
            f"Audit only — rejected search results ({len(result.rejections)})",
            expanded=not result.leads and not reviewable_rejections,
        ):
            st.caption(
                "These rows are not leads. They were found by a search engine but failed the current title, current location, industry, or data-quality checks."
            )
            st.dataframe(rejected_frame, width="stretch", hide_index=True)
            st.download_button(
                "Download rejection audit (CSV)",
                rejected_frame.to_csv(index=False).encode("utf-8"),
                f"Rejected_Candidates_{job_dir.name}.csv",
                "text/csv",
                width="stretch",
            )

    unreviewed_frame = _unreviewed_candidates_frame(checkpoint, result)
    if not unreviewed_frame.empty:
        with st.expander(
            f"Awaiting verification ({len(unreviewed_frame)})",
            expanded=state in {"failed", "paused"},
        ):
            st.caption(
                "Public search found these profiles, but the run stopped before the accuracy filters "
                "could classify them as verified or rejected."
            )
            st.dataframe(unreviewed_frame, width="stretch", hide_index=True)
            st.download_button(
                "Download unreviewed candidates (CSV)",
                unreviewed_frame.to_csv(index=False).encode("utf-8"),
                f"Unreviewed_Candidates_{job_dir.name}.csv",
                "text/csv",
                width="stretch",
            )

    csv_path = Path(str(status.get("csv_path") or ""))
    xlsx_path = Path(str(status.get("xlsx_path") or ""))
    if csv_path.is_file() and xlsx_path.is_file():
        download_a, download_b = st.columns(2)
        download_a.download_button(
            "Download leads (CSV)",
            csv_path.read_bytes(),
            csv_path.name,
            "text/csv",
            width="stretch",
        )
        download_b.download_button(
            "Download audit (Excel)",
            xlsx_path.read_bytes(),
            xlsx_path.name,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )

    console_lines: list[str] = [
        f"[{datetime.now().strftime('%H:%M:%S')}] job={job_dir.name} state={state} phase={phase}",
        f"[progress] {processed}/{total} · source={status.get('current_source') or '-'} · "
        f"page={status.get('current_page') or '-'} · candidates={collected_count} · verified={len(result.leads)}",
    ]
    current_query = str(status.get("current_query") or "").strip()
    if current_query:
        console_lines.append(f"[query] {current_query}")
    provider_outcomes = status.get("provider_outcomes") or {}
    if isinstance(provider_outcomes, dict) and provider_outcomes:
        for provider, stats in provider_outcomes.items():
            if isinstance(stats, dict):
                console_lines.append(
                    f"[engine:{provider}] attempts={stats.get('attempts', 0)} "
                    f"results={stats.get('results', 0)} empty={stats.get('empty_searches', 0)} "
                    f"errors={stats.get('errors', 0)} challenges={stats.get('challenges', 0)}"
                )
    if errors:
        console_lines.append(f"--- warnings / source errors ({len(errors)}) ---")
        for err in errors:
            console_lines.append(f"[WARN] {err}")
    failed_searches = checkpoint.get("failed_searches") or []
    if isinstance(failed_searches, list) and failed_searches:
        console_lines.append(f"--- failed searches needing recovery ({len(failed_searches)}) ---")
        for item in failed_searches[:25]:
            if isinstance(item, dict):
                console_lines.append(
                    f"[RETRY] {item.get('source', '?')} · page={item.get('page', '?')} · "
                    f"query={item.get('query', '')} · reason={item.get('reason', '')}"
                )
            else:
                console_lines.append(f"[RETRY] {item}")
    worker_log = _worker_log_tail(job_dir)
    if worker_log:
        console_lines.append("--- worker.log (tail) ---")
        console_lines.append(worker_log)

    with st.expander(
        f"Live console ({len(errors)} warning(s))",
        expanded=active or bool(errors) or state in {"failed", "completed_with_warnings"},
    ):
        st.code("\n".join(console_lines), language="bash")


job_monitor()
