from __future__ import annotations

import os
from pathlib import Path

import streamlit as st

from speedy_scraper.ai_pocs import (
    CITED_ONLY,
    COLUMNS,
    DEFAULT_TEMPLATE,
    LOCATION_FROM_LINKEDIN,
    MODULE,
    NOT_FOUND,
    REJECTED_COLUMNS,
    REJECTED_LOCATION_ANSWER_ONLY,
    REJECTED_LOCATION_UNKNOWN,
    SUGGESTED_PHRASES,
    WORKFLOW,
    ai_pocs_frame,
    build_tasks,
    load_ai_answers,
    load_ai_pocs,
    load_rejected_pocs,
    refilter_job,
    rejected_frame,
    strict_settings,
)
from speedy_scraper.background_jobs import (
    create_job,
    launch_job,
    list_jobs,
    read_json,
    read_status,
    request_stop,
    write_json,
)
from speedy_scraper.ui import action_button_css, download_gsheet, is_streamlit_cloud

st.set_page_config(page_title="Google AI POC Finder", layout="wide")
st.markdown(action_button_css(), unsafe_allow_html=True)
cloud_runtime = is_streamlit_cloud()

st.markdown(
    """
    <div style="border:1px solid #d0d7de;border-radius:6px;background:#f6f8fa;padding:20px 24px;margin-bottom:18px;">
      <div style="color:#0969da;font-size:12px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;">Workflow · AI-Assisted Discovery</div>
      <h1 style="margin:4px 0 6px;font-size:28px;font-weight:600;color:#1f2328;">Google AI POC Finder</h1>
      <p style="margin:0;color:#656d76;font-size:14px;">Runs your Google queries, extracts candidates from AI answers, opens LinkedIn results to verify company, city, and role, and exports clean verified POCs.</p>
    </div>
    """,
    unsafe_allow_html=True,
)


def _lines(value: str) -> list[str]:
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def _job_label(config: dict) -> str:
    items = config.get("queries") or config.get("companies") or []
    return ", ".join(items[:3]) + (f" (+{len(items) - 3})" if len(items) > 3 else "")


OWN_QUERIES = "I'll write the Google queries"
COMPANY_LIST = "Company list × roles (template)"
query_mode = st.radio("How do you want to search?", [OWN_QUERIES, COMPANY_LIST], horizontal=True)

with st.form("ai_poc_form"):
    left, right = st.columns([3, 2])
    queries_text = companies_text = phrases_text = ""
    template = DEFAULT_TEMPLATE
    if query_mode == OWN_QUERIES:
        queries_text = left.text_area(
            "Google queries — one per line, typed exactly as you'd search",
            placeholder=(
                "TTK Prestige Ltd senior marketing lead bangalore\n"
                "Swiggy head of brand marketing bangalore\n"
                "[Lead School] CMO bangalore"
            ),
            height=190,
            help=(
                "Each line goes to Google as-is. The company, role and city are read from the line "
                "and used to verify each POC (check them with Preview). If the company is guessed "
                "wrong, wrap it in brackets: [Lead School] head of marketing bangalore"
            ),
        )
        right.caption(
            "Each line is checked against **its own** company, role and city. "
            "Lines without a city use the Location below."
        )
    else:
        companies_text = left.text_area(
            "Companies — one per line",
            placeholder="TTK Prestige Ltd\nSwiggy\nHDFC Bank",
            height=170,
        )
        phrases_text = right.text_area(
            "Roles — one per line (each line = one Google query per company)",
            "senior marketing lead",
            height=90,
            help="Ideas: " + ", ".join(SUGGESTED_PHRASES),
        )
        template = right.text_input(
            "Query template",
            DEFAULT_TEMPLATE,
            help="Write the query the way you'd type it, e.g. {company} {role} in {location} linkedin",
        )
    location = right.text_input("Location", placeholder="bangalore")

    with st.expander("Options"):
        o1, o2 = st.columns(2)
        show_browser = o1.checkbox(
            "Show the Chrome window (watch it work / solve a Google check)",
            value=not cloud_runtime,
            disabled=cloud_runtime,
        )
        lookup_source = o1.radio(
            "Follow-up LinkedIn search uses",
            ["google_ai_mode", "ddgs"],
            format_func=lambda v: "Google (same Chrome window)" if v == "google_ai_mode" else "DuckDuckGo (no captcha, weaker)",
        )
        verify_locations = o1.checkbox(
            "Get each POC's location from their LinkedIn (one extra search per person)",
            value=True,
            help="Off = location only when Google's answer mentions it.",
        )
        o1.markdown("**Strict filters** — only these POCs reach the main table (the rest go to *Rejected*):")
        strict_linkedin = o1.checkbox("Has a LinkedIn profile (with the same name)", value=True)
        strict_location = o1.checkbox("LinkedIn location is in the Location above", value=True)
        strict_answer_location = o1.checkbox(
            "…also accept the city from Google's answer when LinkedIn shows none", value=False
        )
        strict_company = o1.checkbox(
            "LinkedIn shows they work at the company (name or alias)", value=True
        )
        strict_designation = o1.checkbox(
            "Designation matches what you searched for (role + seniority, no former roles)", value=True
        )
        retry_no_names = o1.checkbox(
            "If Google's answer names nobody, ask again once for names + LinkedIn profiles", value=True
        )
        contactout_key = o2.text_input(
            "ContactOut API key — fills Email + Phone (optional)",
            type="password",
            help="Not saved to disk. You can also set CONTACTOUT_API_KEY in your environment.",
        )
        exclude_files = o2.file_uploader(
            "Skip people already in these lists",
            type=["csv", "xlsx", "xls"],
            accept_multiple_files=True,
        )
        exclude_sheet = o2.text_input("…or a public Google Sheet URL to skip", "")

    b1, b2 = st.columns([3, 1])
    start = b1.form_submit_button("Find POCs", type="primary", width="stretch")
    preview = b2.form_submit_button("Preview Google queries", width="stretch")

companies = _lines(companies_text)
phrases = _lines(phrases_text)
own_queries = _lines(queries_text)
search_config = {
    "queries": own_queries,
    "companies": companies,
    "phrases": phrases,
    "template": template,
    "location": location,
}

if preview:
    tasks = build_tasks(search_config)
    if not tasks:
        st.warning("Enter at least one query." if query_mode == OWN_QUERIES else "Enter at least one company.")
    else:
        st.caption(
            f"{len(tasks)} Google queries — typed into Google exactly as shown. "
            "Company / Role / City are what each POC will be checked against."
        )
        st.dataframe(
            [
                {"Google query": t["query"], "Company": t["company"], "Role": t["phrase"], "City": t["location"]}
                for t in tasks
            ],
            hide_index=True,
            width="stretch",
        )

if start:
    if not build_tasks(search_config):
        st.error("Enter at least one query." if query_mode == OWN_QUERIES else "Enter at least one company.")
    else:
        job_dir = create_job(
            WORKFLOW,
            {
                **search_config,
                "show_browser": bool(show_browser),
                "lookup_source": lookup_source,
                "verify_locations": bool(verify_locations),
                "strict": {
                    "linkedin": bool(strict_linkedin),
                    "location": bool(strict_location),
                    "answer_location_ok": bool(strict_answer_location),
                    "company": bool(strict_company),
                    "designation": bool(strict_designation),
                },
                "retry_when_no_names": bool(retry_no_names),
                "manual_recovery_seconds": 120 if show_browser else 0,
            },
        ).resolve()
        saved: list[str] = []
        if exclude_files:
            upload_dir = job_dir / "dedupe_inputs"
            upload_dir.mkdir(parents=True, exist_ok=True)
            for upload in exclude_files:
                target = upload_dir / Path(upload.name).name
                target.write_bytes(upload.getbuffer())
                saved.append(str(target))
        saved.extend(download_gsheet(exclude_sheet, job_dir))
        if saved:
            config = read_json(job_dir / "config.json", default={})
            config["exclude_files"] = saved
            write_json(job_dir / "config.json", config)
        if contactout_key.strip():
            # Inherited by the worker process only; never written to the job folder.
            os.environ["CONTACTOUT_API_KEY"] = contactout_key.strip()
        launch_job(job_dir, MODULE)
        st.session_state.ai_poc_job_dir = str(job_dir)
        st.rerun()

# ------------------------------------------------------------------ job picker
jobs = list_jobs(WORKFLOW)
if "ai_poc_job_dir" not in st.session_state:
    st.session_state.ai_poc_job_dir = str(jobs[0].resolve()) if jobs else ""
if jobs:
    labels = {str(job.resolve()): job.name for job in jobs}
    current = st.session_state.ai_poc_job_dir
    options = list(labels)
    if current and current not in labels:
        options.insert(0, current)
        labels[current] = Path(current).name
    picked = st.selectbox(
        "Job",
        options,
        index=options.index(current) if current in options else 0,
        format_func=lambda key: f"{labels[key]} · " + _job_label(read_json(Path(key) / "config.json", default={})),
    )
    st.session_state.ai_poc_job_dir = picked


def strict_controls(job_dir: Path) -> None:
    """Change the strict filters for a saved job and re-sort it — no new searches."""
    config = read_json(job_dir / "config.json", default={})
    current = strict_settings(config)
    with st.expander(
        "Strict filters for this job"
        + (f" — {len(config.get('queries') or [])} own queries" if config.get("queries") else
           f" — location: {config.get('location') or '(none)'} · roles: {', '.join(config.get('phrases') or []) or '(default)'}")
    ):
        k = job_dir.name
        s1, s2 = st.columns(2)
        new = {
            "linkedin": s1.checkbox("Has a LinkedIn profile (same name)", current["linkedin"], key=f"sl_{k}"),
            "location": s1.checkbox("LinkedIn location is in the job's city", current["location"], key=f"sc_{k}"),
            "answer_location_ok": s2.checkbox(
                "Accept the city from Google's answer if LinkedIn shows none",
                current["answer_location_ok"],
                key=f"sa_{k}",
            ),
            "company": s1.checkbox(
                "LinkedIn shows the company", current.get("company", True), key=f"sco_{k}"
            ),
            "designation": s2.checkbox(
                "Designation matches the searched roles", current["designation"], key=f"sd_{k}"
            ),
        }
        if st.button("Apply to this job", key=f"apply_{k}"):
            kept, rejected = refilter_job(job_dir, new)
            st.success(f"{kept} POCs pass · {rejected} in Rejected")


@st.fragment(run_every="3s")
def render_job() -> None:
    job_text = st.session_state.get("ai_poc_job_dir", "")
    if not job_text:
        st.info("Enter companies and click **Find POCs**.")
        return
    job_dir = Path(job_text)
    status = read_status(job_dir)
    state = str(status.get("state") or "")
    running = state in {"queued", "starting", "running", "stopping"}

    c1, c2, c3, c4 = st.columns([2, 1, 1, 1])
    c1.markdown(f"**{state or 'unknown'}** — {status.get('message', '')}")
    c2.metric("Google queries", f"{status.get('processed', 0)}/{status.get('total', 0)}")
    c3.metric("POCs", status.get("found", 0))
    if running and c4.button("Stop", width="stretch"):
        request_stop(job_dir)
    if status.get("enrichment_error"):
        st.warning(f"Email/phone lookup: {status['enrichment_error']}")
    if state == "failed":
        st.error(status.get("message", "Job failed"))

    if status.get("location_error"):
        st.warning(status["location_error"])

    pocs = load_ai_pocs(job_dir)
    missing_place = [
        poc for poc in pocs
        if poc.linkedin_url
        and poc.location_source != LOCATION_FROM_LINKEDIN
        and not (poc.location and not poc.location_source)  # older jobs: LinkedIn location, no tag
    ] + [
        r for r in load_rejected_pocs(job_dir)
        if r.linkedin_url
        and r.reject_reason in {REJECTED_LOCATION_UNKNOWN, REJECTED_LOCATION_ANSWER_ONLY}
    ]
    if not running and (pocs or missing_place):
        strict_controls(job_dir)
    if missing_place and not running:
        f1, f2 = st.columns([3, 1])
        f1.caption(
            f"{len(missing_place)} people don't have a location from LinkedIn yet. "
            "Look them up (no new Google AI questions); anyone who turns out to be in the "
            "city moves into the main table."
        )
        if f2.button("Fill locations", width="stretch"):
            config = read_json(job_dir / "config.json", default={})
            config["mode"] = "locations"
            write_json(job_dir / "config.json", config)
            launch_job(job_dir, MODULE)
            st.rerun()

    frame = ai_pocs_frame(pocs)
    if not frame.empty:
        view = st.radio("Show", ["All", "Needs a check"], horizontal=True, key="ai_poc_filter")
        if view == "Needs a check":
            frame = frame[
                frame["Found Via"].isin([NOT_FOUND, CITED_ONLY])
                | frame["Company Check"].str.startswith("Check")
            ]
        st.dataframe(
            frame,
            hide_index=True,
            width="stretch",
            column_order=COLUMNS,
            column_config={"LinkedIn URL": st.column_config.LinkColumn("LinkedIn URL")},
        )
        d1, d2 = st.columns(2)
        csv_path, xlsx_path = job_dir / "AI_POCs.csv", job_dir / "AI_POCs.xlsx"
        if csv_path.is_file():
            d1.download_button("Download CSV", csv_path.read_bytes(), "AI_POCs.csv", width="stretch")
        if xlsx_path.is_file():
            d2.download_button("Download Excel", xlsx_path.read_bytes(), "AI_POCs.xlsx", width="stretch")

    rejected = rejected_frame(load_rejected_pocs(job_dir))
    if not rejected.empty:
        st.subheader(f"Rejected profiles ({len(rejected)})")
        st.caption(
            "Kept out of the table above. **Already in your lists** = matched a file you asked to skip. "
            "**Name didn't match** = a LinkedIn profile the follow-up search returned for the person in "
            "*Searched For*, but under a different name. It may still be the right person or a relevant contact. "
            "Check them and reach out if they fit."
        )
        reasons = sorted(rejected["Reject Reason"].unique())
        picked_reasons = st.multiselect(
            "Reasons", reasons, default=reasons, key="ai_poc_reject_filter"
        )
        rejected = rejected[rejected["Reject Reason"].isin(picked_reasons)]
        st.dataframe(
            rejected,
            hide_index=True,
            width="stretch",
            column_order=REJECTED_COLUMNS,
            column_config={"LinkedIn URL": st.column_config.LinkColumn("LinkedIn URL")},
        )
        r1, r2 = st.columns(2)
        rcsv, rxlsx = job_dir / "AI_POCs_Rejected.csv", job_dir / "AI_POCs_Rejected.xlsx"
        if rcsv.is_file():
            r1.download_button(
                "Download rejected CSV", rcsv.read_bytes(), "AI_POCs_Rejected.csv", width="stretch"
            )
        if rxlsx.is_file():
            r2.download_button(
                "Download rejected Excel", rxlsx.read_bytes(), "AI_POCs_Rejected.xlsx", width="stretch"
            )
        elif running:
            r1.caption("Rejected downloads appear when the job finishes.")

    answers = load_ai_answers(job_dir)
    if answers:
        st.subheader("What Google said")
        for item in reversed(answers):
            people = item.get("people") or []
            label = f"{item.get('query')} — {len(people)} people"
            with st.expander(label + (" ⚠️" if item.get("error") else "")):
                if item.get("error"):
                    st.error(item["error"])
                st.text(item.get("answer") or "(no answer)")
                if item.get("links"):
                    st.caption("LinkedIn links in the answer: " + " · ".join(item["links"]))


render_job()
