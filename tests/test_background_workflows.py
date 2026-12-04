import json
import os
from pathlib import Path

import pytest
from openpyxl import load_workbook

from speedy_scraper.background_jobs import (
    clear_saved_jobs,
    clear_stop,
    create_job,
    delete_saved_job,
    job_is_stale,
    read_status,
    update_status,
)
from speedy_scraper.company_pocs import (
    build_company_poc_tasks,
    company_poc_review_frame,
    load_company_poc_checkpoint,
    run_company_poc_job,
)
from speedy_scraper.lead_job import load_lead_job_checkpoint, run_lead_job
from speedy_scraper.models import SearchPage, SearchResult
from speedy_scraper.sources import SourceError
from speedy_scraper.url_people_job import load_checkpoint_speakers, run_url_people_job


class StopAfterFirstUrlSearch:
    name = "fake"

    def __init__(self, job_dir: Path):
        self.job_dir = job_dir

    def search(self, query, *, max_results, headless=True):
        name = "Asha Rao" if "Asha Rao" in query else "Bina Shah"
        slug = "asha-rao" if name == "Asha Rao" else "bina-shah"
        company = "Razorpay" if name == "Asha Rao" else "PhonePe"
        (self.job_dir / "stop.requested").touch()
        return [
            SearchResult(
                title=f"{name} - CTO - {company} | LinkedIn",
                body=f"{name} is Chief Technology Officer at {company}.",
                href=f"https://www.linkedin.com/in/{slug}/",
                source="fake",
                query=query,
            )
        ]


def test_saved_job_deletion_and_clear_keep_live_workers(tmp_path: Path):
    removable = create_job("lead_harvest", {}, jobs_root=tmp_path)
    assert delete_saved_job(removable, "lead_harvest", jobs_root=tmp_path) is True
    assert not removable.exists()

    completed = create_job("lead_harvest", {}, jobs_root=tmp_path)
    update_status(completed, state="completed")
    live = create_job("lead_harvest", {}, jobs_root=tmp_path)
    update_status(live, state="running", pid=os.getpid())

    deleted, kept = clear_saved_jobs("lead_harvest", jobs_root=tmp_path)

    assert deleted == [completed.name]
    assert kept == [live.name]
    assert not completed.exists()
    assert live.exists()


class ResumeUrlSearch:
    name = "fake"

    def __init__(self):
        self.queries = []

    def search(self, query, *, max_results, headless=True):
        self.queries.append(query)
        return [
            SearchResult(
                title="Bina Shah - CTO - PhonePe | LinkedIn",
                body="Bina Shah is Chief Technology Officer at PhonePe.",
                href="https://www.linkedin.com/in/bina-shah/",
                source="fake",
                query=query,
            )
        ]


def test_url_job_stops_and_resumes_after_checkpoint(tmp_path: Path):
    job_dir = create_job(
        "url_people",
        {"source_url": "https://example.com/people", "sources": ["fake"]},
        jobs_root=tmp_path,
    )
    html = json.dumps(
        {
            "people": [
                {"id": "1", "name": "Asha Rao", "designation": "CTO", "company": "Razorpay"},
                {"id": "2", "name": "Bina Shah", "designation": "CTO", "company": "PhonePe"},
            ]
        }
    )
    first_source = StopAfterFirstUrlSearch(job_dir)
    run_url_people_job(
        job_dir,
        fetcher=lambda _url: html,
        source_builder=lambda _names: [first_source],
    )
    speakers, next_index = load_checkpoint_speakers(job_dir)
    assert read_status(job_dir)["state"] == "paused"
    assert next_index == 1
    assert speakers[0].linkedin_url.endswith("/asha-rao/")

    clear_stop(job_dir)
    resume_source = ResumeUrlSearch()
    run_url_people_job(job_dir, source_builder=lambda _names: [resume_source])
    speakers, next_index = load_checkpoint_speakers(job_dir)
    assert read_status(job_dir)["state"] == "completed"
    assert next_index == 2
    assert len(resume_source.queries) == 1
    assert "Bina Shah" in resume_source.queries[0]
    assert speakers[1].linkedin_url.endswith("/bina-shah/")


def test_url_job_retries_empty_static_page_with_browser_rendered_people(tmp_path: Path):
    job_dir = create_job(
        "url_people",
        {
            "source_url": "https://example.com/event",
            "sources": ["fake"],
            "enrich_missing": False,
        },
        jobs_root=tmp_path,
    )
    rendered_html = """
    <div class="group-content">
      <article>
        <a data-hoverpopup='{"text_1":"Alok Rungta","text_2":"MD &amp; CEO, Generali Central Life Insurance"}'>
          <div class="caption"><h5>Alok Rungta</h5></div>
        </a>
      </article>
    </div>
    """

    speakers = run_url_people_job(
        job_dir,
        fetcher=lambda _url: "<div class='group-content'></div>",
        renderer=lambda _url, *, headless: rendered_html,
        source_builder=lambda _names: [],
    )

    assert [(speaker.name, speaker.company) for speaker in speakers] == [
        ("Alok Rungta", "Generali Central Life Insurance")
    ]
    assert read_status(job_dir)["state"] == "completed"


class StopAfterFirstPocSearch:
    name = "fake"

    def __init__(self, job_dir: Path, stop: bool):
        self.job_dir = job_dir
        self.stop = stop
        self.queries = []

    def search(self, query, *, max_results, headless=True):
        self.queries.append(query)
        if "Razorpay" in query:
            name, company, slug = "Asha Rao", "Razorpay", "asha-rao"
        else:
            name, company, slug = "Bina Shah", "PhonePe", "bina-shah"
        if self.stop:
            (self.job_dir / "stop.requested").touch()
        return [
            SearchResult(
                title=f"{name} - Chief Technology Officer - {company} | LinkedIn",
                body=f"{company} CTO profile",
                href=f"https://www.linkedin.com/in/{slug}/",
                source="fake",
                query=query,
            )
        ]


def test_company_poc_job_uses_company_role_pairs_and_resumes(tmp_path: Path):
    tasks = build_company_poc_tasks(["Razorpay", "PhonePe"], ["CTO"])
    assert len(tasks) == 2
    assert all(task["query"].startswith("site:linkedin.com/in ") for task in tasks)

    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Razorpay", "PhonePe"],
            "designations": ["CTO"],
            "sources": ["fake"],
            "target_count": 10,
        },
        jobs_root=tmp_path,
    )
    first = StopAfterFirstPocSearch(job_dir, stop=True)
    pocs = run_company_poc_job(job_dir, source_builder=lambda _names: [first])
    assert read_status(job_dir)["state"] == "paused"
    assert [poc.company for poc in pocs] == ["Razorpay"]

    clear_stop(job_dir)
    second = StopAfterFirstPocSearch(job_dir, stop=False)
    pocs = run_company_poc_job(job_dir, source_builder=lambda _names: [second])
    final_status = read_status(job_dir)
    assert final_status["state"] == "completed"
    assert final_status["searches_completed"] == 2
    assert final_status["searches_total"] == 2
    assert len(second.queries) == 1
    assert "PhonePe" in second.queries[0]
    assert {poc.company for poc in pocs} == {"Razorpay", "PhonePe"}


def test_company_poc_query_passes_expand_search_plan_for_user_selected_depth():
    tasks = build_company_poc_tasks(
        ["Razorpay"],
        ["CTO"],
        ["Singapore"],
        query_passes=3,
    )
    assert len(tasks) == 3
    assert [task["query_variant"] for task in tasks] == ["1", "2", "3"]
    assert len({task["query"] for task in tasks}) == 3


def test_company_poc_query_is_company_scoped_and_excludes_directory_noise():
    task = build_company_poc_tasks(
        ["Example Bank"], ["VP Marketing"], ["Singapore"], include_terms=["payments"]
    )[0]

    assert '"Example Bank"' in task["query"]
    assert '"VP Marketing"' in task["query"]
    assert "intitle:" not in task["query"]
    assert '"Singapore"' in task["query"]
    assert '"payments"' in task["query"]
    assert '-"jobs"' in task["query"]
    assert '-"recruiter"' in task["query"]


def test_company_poc_groups_related_senior_marketing_roles_per_company():
    tasks = build_company_poc_tasks(
        ["Salesforce", "Blackbaud"],
        ["CMO", "Head of Marketing", "VP Marketing", "Director of Marketing"],
        ["Hyderabad"],
    )

    assert len(tasks) == 8
    salesforce = [task for task in tasks if task["company"] == "Salesforce"]
    assert {task["designation"] for task in salesforce} == {
        "CMO",
        "Head of Marketing",
        "VP Marketing",
        "Director of Marketing",
    }
    cmo = next(task for task in salesforce if task["designation"] == "CMO")
    assert '("CMO" OR "Chief Marketing Officer"' in cmo["query"]
    # Separator-only spellings tokenise identically and only waste query words.
    head = next(task for task in salesforce if task["designation"] == "Head of Marketing")
    assert "Head – Marketing" not in head["query"]
    assert "Head, Marketing" not in head["query"]


def test_company_poc_variants_use_linkedin_country_subdomain_for_location():
    tasks = build_company_poc_tasks(["Grab"], ["Head of Events"], ["Singapore"], query_passes=3)

    assert tasks[0]["query"].startswith('site:linkedin.com/in "Grab" ("Head of Events" OR ')
    assert '"Singapore"' in tasks[0]["query"]
    assert tasks[1]["query"].startswith('site:sg.linkedin.com/in "Grab" ')
    assert '"at Grab"' in tasks[2]["query"]
    assert all('-"hiring"' not in task["query"] for task in tasks)


def test_company_poc_review_queue_keeps_only_same_company_senior_function_matches():
    common = {
        "Requested Company": "Salesforce",
        "Requested Designation": "CMO / Head of Marketing / VP Marketing",
        "Reason": "designation_mismatch",
    }
    frame = company_poc_review_frame(
        [
            {
                **common,
                "Name": "Relevant Leader",
                "Designation": "Senior Director, Brand",
                "Company": "Salesforce",
            },
            {
                **common,
                "Name": "Wrong Company",
                "Designation": "VP Marketing",
                "Company": "Blackbaud",
            },
            {
                **common,
                "Name": "Wrong Function",
                "Designation": "Director of Engineering",
                "Company": "Salesforce",
            },
        ]
    )

    assert frame["Name"].tolist() == ["Relevant Leader"]


class WrongRoleSource:
    name = "fake"

    def search(self, query, *, max_results, headless=True):
        return [
            SearchResult(
                title="Balaji Bandlapalli - Principal Engineer II - Razorpay | LinkedIn",
                body="Engineering leader at Razorpay.",
                href="https://www.linkedin.com/in/balajibandlapalli/",
                source="fake",
                query=query,
            )
        ]


def test_company_poc_job_rejects_company_match_with_wrong_designation(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Razorpay"],
            "designations": ["Head of Customer Success"],
            "sources": ["fake"],
            "target_count": 10,
        },
        jobs_root=tmp_path,
    )
    pocs = run_company_poc_job(job_dir, source_builder=lambda _names: [WrongRoleSource()])
    assert pocs == []


class EmptyDdgsSource:
    name = "ddgs"

    def search(self, query, *, max_results, headless=True):
        return []


def test_company_poc_job_respects_a_ddgs_only_provider_choice(tmp_path: Path):
    requested_names = []
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Razorpay"],
            "designations": ["CTO"],
            "sources": ["ddgs"],
        },
        jobs_root=tmp_path,
    )

    def build(names):
        requested_names.extend(names)
        return [EmptyDdgsSource()]

    run_company_poc_job(job_dir, source_builder=build)

    assert requested_names == ["ddgs"]


class WrongLocationSource:
    name = "fake"

    def search(self, query, *, max_results, headless=True):
        return [
            SearchResult(
                title="Asha Rao - CTO - Razorpay | LinkedIn",
                body="Location: Mumbai · Chief Technology Officer at Razorpay.",
                href="https://www.linkedin.com/in/asha-rao/",
                source=self.name,
                query=query,
            )
        ]


def test_company_poc_job_enforces_location_filter_in_strict_mode(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Razorpay"],
            "designations": ["CTO"],
            "locations": ["Singapore"],
            "sources": ["fake"],
            "strict_location": True,
        },
        jobs_root=tmp_path,
    )

    pocs = run_company_poc_job(
        job_dir,
        source_builder=lambda _names: [WrongLocationSource()],
    )
    _, rejections = load_company_poc_checkpoint(job_dir)

    assert pocs == []
    assert rejections[0]["Reason"] == "location_mismatch"
    assert company_poc_review_frame(rejections)["Name"].tolist() == ["Asha Rao"]


def test_company_poc_job_treats_location_as_soft_signal_by_default(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Razorpay"],
            "designations": ["CTO"],
            "locations": ["Singapore"],
            "sources": ["fake"],
        },
        jobs_root=tmp_path,
    )

    pocs = run_company_poc_job(
        job_dir,
        source_builder=lambda _names: [WrongLocationSource()],
    )

    assert [poc.name for poc in pocs] == ["Asha Rao"]
    assert pocs[0].location == "Mumbai"
    assert pocs[0].location_match == "Outside Singapore"


class BlendedEvidenceSource:
    name = "fake"

    def search(self, query, *, max_results, headless=True):
        return [
            SearchResult(
                title="Balaji Bandlapalli - Principal Engineer II - Razorpay | LinkedIn",
                body=(
                    "Engineering leader at Razorpay. Related result: Jane Doe is the "
                    "Chief Information Officer at another company."
                ),
                href="https://www.linkedin.com/in/balajibandlapalli/",
                source="fake",
                query=query,
            ),
            SearchResult(
                title="Khanjan Desaai - Payments Product - Booking.com | LinkedIn",
                body="Previously built a product at Razorpay. Related profiles include CX leaders.",
                href="https://www.linkedin.com/in/khanjandesai8/",
                source="fake",
                query=query,
            ),
        ]


def test_company_poc_job_rejects_role_or_company_found_only_in_blended_evidence(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Razorpay"],
            "designations": ["CIO"],
            "sources": ["fake"],
            "target_count": 10,
        },
        jobs_root=tmp_path,
    )

    pocs = run_company_poc_job(job_dir, source_builder=lambda _names: [BlendedEvidenceSource()])

    assert pocs == []


class ChallengeDdgsSource:
    name = "ddgs"

    def search(self, query, *, max_results, headless=True):
        raise SourceError("DDG challenge", disable_source=True, challenge=True)


class SuccessfulGoogleSource:
    name = "google_browser"

    def search(self, query, *, max_results, headless=True):
        return [
            SearchResult(
                title="Meera Iyer - Senior Director of Customer Experience - MUFG | LinkedIn",
                body="Meera Iyer is a Senior Director of Customer Experience at MUFG in Singapore.",
                href="https://www.linkedin.com/in/meera-iyer/",
                source="google_browser",
                query=query,
            )
        ]


def test_company_poc_retries_ddg_failure_with_google_and_keeps_warning_telemetry(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["MUFG Bank Singapore"],
            "designations": ["Senior Director"],
            "locations": ["Singapore"],
            "sources": ["ddgs"],
            "retry_attempts": 1,
            "target_count": 10,
        },
        jobs_root=tmp_path,
    )
    pocs = run_company_poc_job(
        job_dir,
        source_builder=lambda _names: [ChallengeDdgsSource(), SuccessfulGoogleSource()],
    )
    status = read_status(job_dir)
    assert len(pocs) == 1
    assert status["state"] == "completed_with_warnings"
    assert status["provider_outcomes"]["ddgs"]["challenges"] >= 1
    assert status["provider_outcomes"]["google_browser"]["results"] >= 1
    assert status["failed_searches"] == 0


class CountingDisabledGoogle:
    name = "google_browser"

    def __init__(self):
        self.calls = 0

    def search(self, query, *, max_results, headless=True):
        self.calls += 1
        raise SourceError("Google challenge", disable_source=True, challenge=True)


class CompanyScopedSuccess:
    name = "ddgs"

    def __init__(self):
        self.calls = 0

    def search(self, query, *, max_results, headless=True):
        self.calls += 1
        company = "Razorpay" if "Razorpay" in query else "PhonePe"
        slug = company.lower()
        return [
            SearchResult(
                title=f"Asha Rao - CTO - {company} | LinkedIn",
                body=f"Asha Rao is Chief Technology Officer at {company}.",
                href=f"https://www.linkedin.com/in/{slug}/",
                source="ddgs",
                query=query,
            )
        ]


def test_disabled_browser_provider_is_not_retried_for_every_company(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Razorpay", "PhonePe"],
            "designations": ["CTO"],
            "sources": ["google_browser", "ddgs"],
            "target_count": 10,
        },
        jobs_root=tmp_path,
    )
    google = CountingDisabledGoogle()
    ddgs = CompanyScopedSuccess()

    run_company_poc_job(job_dir, source_builder=lambda _names: [google, ddgs])

    assert google.calls == 1
    assert ddgs.calls == 2
    assert read_status(job_dir)["failed_searches"] == 0


class AlwaysFailSource:
    def __init__(self, name):
        self.name = name

    def search(self, query, *, max_results, headless=True):
        raise SourceError(f"{self.name} unavailable", disable_source=True)


def test_company_poc_all_provider_failures_finish_with_warnings_and_retry_queue(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["MUFG"],
            "designations": ["Senior Director"],
            "sources": ["google_browser", "ddgs"],
            "retry_attempts": 1,
        },
        jobs_root=tmp_path,
    )
    run_company_poc_job(
        job_dir,
        source_builder=lambda _names: [AlwaysFailSource("google_browser"), AlwaysFailSource("ddgs")],
    )
    status = read_status(job_dir)
    checkpoint = json.loads((job_dir / "checkpoint.json").read_text())
    assert status["state"] == "completed_with_warnings"
    assert status["matched"] == 0
    assert status["failed_searches"] > 0
    assert checkpoint["warning_state"] == "completed_with_warnings"


def test_company_poc_warning_checkpoint_can_retry_same_provider_after_recovery(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["MUFG Bank Singapore"],
            "designations": ["Senior Director"],
            "sources": ["google_browser"],
            "retry_attempts": 1,
        },
        jobs_root=tmp_path,
    )
    run_company_poc_job(
        job_dir,
        source_builder=lambda _names: [AlwaysFailSource("google_browser")],
    )
    config = json.loads((job_dir / "config.json").read_text())
    config["retry_failed_searches"] = True
    config["browser_headless"] = False
    (job_dir / "config.json").write_text(json.dumps(config))
    pocs = run_company_poc_job(
        job_dir,
        source_builder=lambda _names: [SuccessfulGoogleSource()],
    )
    status = read_status(job_dir)
    assert len(pocs) == 1
    assert status["failed_searches"] == 0


def test_company_poc_migrates_old_error_only_checkpoint_for_retry(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["MUFG Bank Singapore"],
            "designations": ["Senior Director"],
            "sources": ["google_browser"],
            "retry_attempts": 1,
            "retry_failed_searches": True,
        },
        jobs_root=tmp_path,
    )
    (job_dir / "checkpoint.json").write_text(
        json.dumps(
            {
                "version": 1,
                "task_index": 1,
                "source_index": 0,
                "pocs": [],
                "rejections": [],
                "errors": ["google_browser: old challenge"],
            }
        )
    )
    pocs = run_company_poc_job(
        job_dir,
        source_builder=lambda _names: [SuccessfulGoogleSource()],
    )
    assert len(pocs) == 1


def test_job_without_a_live_pid_becomes_recoverable():
    assert job_is_stale(
        {
            "state": "running",
            "pid": 0,
            "updated_at": "2020-01-01T00:00:00+00:00",
        }
    )


def test_lead_worker_marks_preflight_errors_failed_instead_of_stuck_running(tmp_path: Path):
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru"],
            "sources": ["google_browser"],
            "require_target_company": True,
            "company_names": [],
        },
        jobs_root=tmp_path,
    )

    with pytest.raises(ValueError, match="Hard company filtering"):
        run_lead_job(job_dir)

    status = read_status(job_dir)
    assert status["state"] == "failed"
    assert status["phase"] == "startup"
    assert "Worker initialization failed" in status["message"]


class StopAfterLeadSearch:
    name = "fake"

    def __init__(self, job_dir: Path, *, stop: bool):
        self.job_dir = job_dir
        self.stop = stop
        self.calls = 0

    def search(self, query, *, max_results, headless=True):
        self.calls += 1
        if self.stop:
            (self.job_dir / "stop.requested").touch()
        return [
            SearchResult(
                title="Asha Rao - Chief Technology Officer - Razorpay | LinkedIn",
                body="Location: Bengaluru · Razorpay payments platform.",
                href="https://www.linkedin.com/in/asha-rao/",
                source="fake",
                query=query,
            )
        ]


class StopAfterWrongLocationLeadSearch:
    name = "fake"

    def __init__(self, job_dir: Path):
        self.job_dir = job_dir

    def search(self, query, *, max_results, headless=True):
        (self.job_dir / "stop.requested").touch()
        return [
            SearchResult(
                title="Asha Rao - Chief Technology Officer - Razorpay | LinkedIn",
                body="Location: Mumbai · Razorpay payments platform.",
                href="https://www.linkedin.com/in/asha-rao/",
                source=self.name,
                query=query,
            )
        ]


class LeadChallengeSource:
    name = "google_browser"

    def search(self, query, *, max_results, headless=True):
        raise SourceError("google challenge", disable_source=True, challenge=True)


class LeadRecoverySource:
    name = "google_browser"

    def search(self, query, *, max_results, headless=True):
        return [
            SearchResult(
                title="Asha Rao - Chief Technology Officer - Razorpay | LinkedIn",
                body="Location: Bengaluru · Razorpay payments platform.",
                href="https://www.linkedin.com/in/asha-rao/",
                source=self.name,
                query=query,
            )
        ]


def test_lead_google_challenge_stops_without_adding_a_fallback(tmp_path: Path):
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru"],
            "company_names": ["Razorpay"],
            "require_target_company": True,
            "sources": ["google_browser"],
            "target_count": 1,
            "max_queries": 1,
        },
        jobs_root=tmp_path,
    )

    result = run_lead_job(job_dir, source_builder=lambda _names: [LeadChallengeSource()])

    status = read_status(job_dir)
    config = json.loads((job_dir / "config.json").read_text())
    assert result.leads == []
    assert status["state"] == "completed_with_warnings"
    assert config["sources"] == ["google_browser"]
    assert status["failed_searches"] == 1
    assert result.metrics["source_searches"] == 1


def test_lead_warning_recovery_replays_completed_checkpoint(tmp_path: Path):
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru"],
            "company_names": ["Razorpay"],
            "require_target_company": True,
            "sources": ["google_browser"],
            "target_count": 1,
            "max_queries": 1,
        },
        jobs_root=tmp_path,
    )

    run_lead_job(job_dir, source_builder=lambda _names: [LeadChallengeSource()])
    first_status = read_status(job_dir)
    assert first_status["state"] == "completed_with_warnings"
    assert first_status["failed_searches"] == 1

    config = json.loads((job_dir / "config.json").read_text())
    config["retry_failed_searches"] = True
    config["browser_headless"] = False
    config["google_manual_challenge_seconds"] = 1
    (job_dir / "config.json").write_text(json.dumps(config))

    result = run_lead_job(job_dir, source_builder=lambda _names: [LeadRecoverySource()])

    final_status = read_status(job_dir)
    assert [lead.name for lead in result.leads] == ["Asha Rao"]
    assert final_status["state"] == "completed"
    assert final_status["failed_searches"] == 0
    assert result.source_errors == []


def test_main_lead_job_checkpoints_search_and_resumes_into_verification(tmp_path: Path):
    dedupe_path = tmp_path / "existing.csv"
    dedupe_path.write_text(
        "Name,LinkedIn URL\n"
        "Existing Person,https://www.linkedin.com/in/existing-person/\n"
        "Malformed Value,https://[2001:db8::1\n"
        "IP Value,192.0.2.10\n",
        encoding="utf-8",
    )
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru"],
            "industries": [],
            "company_names": ["Razorpay"],
            "require_target_company": True,
            "minimum_confidence": 80,
            "sources": ["fake"],
            "target_count": 1,
            "max_queries": 1,
            "existing_files": [str(dedupe_path)],
        },
        jobs_root=tmp_path,
    )
    first = StopAfterLeadSearch(job_dir, stop=True)

    run_lead_job(job_dir, source_builder=lambda _names: [first])

    assert read_status(job_dir)["state"] == "paused"
    result, checkpoint = load_lead_job_checkpoint(job_dir)
    assert checkpoint["phase"] == "search"
    assert checkpoint["query_index"] == 1
    assert [lead.name for lead in result.leads] == ["Asha Rao"]
    assert result.leads[0].location == "Bengaluru"

    clear_stop(job_dir)
    second = StopAfterLeadSearch(job_dir, stop=False)
    result = run_lead_job(job_dir, source_builder=lambda _names: [second])

    assert second.calls == 0
    final_status = read_status(job_dir)
    assert final_status["state"] == "completed"
    assert [lead.name for lead in result.leads] == ["Asha Rao"]
    workbook = load_workbook(final_status["xlsx_path"], read_only=True)
    assert "Filter Contract" in workbook.sheetnames


def test_stopped_lead_search_applies_location_filter_before_pausing(tmp_path: Path):
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru", "Whitefield"],
            "industries": ["FinTech"],
            "require_target_company": False,
            "sources": ["fake"],
            "minimum_confidence": 0,
            "target_count": 1,
            "max_queries": 1,
        },
        jobs_root=tmp_path,
    )

    result = run_lead_job(
        job_dir,
        source_builder=lambda _names: [StopAfterWrongLocationLeadSearch(job_dir)],
    )
    status = read_status(job_dir)

    assert status["state"] == "paused"
    assert status["phase"] == "search"
    assert status["matched"] == 0
    assert status["rejected"] == 1
    assert result.leads == []
    assert result.rejections[0].reason == "location"


def test_paused_search_can_verify_checkpoint_without_more_provider_requests(tmp_path: Path):
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru"],
            "industries": [],
            "require_target_company": False,
            "sources": ["fake"],
            "minimum_confidence": 0,
            "target_count": 1,
            "max_queries": 1,
            "verify_collected_only": True,
        },
        jobs_root=tmp_path,
    )
    (job_dir / "checkpoint.json").write_text(
        json.dumps(
            {
                "version": 3,
                "phase": "search",
                "query_index": 0,
                "source_index": 0,
                "page_index": 0,
                "validation_index": 0,
                "candidates": [
                    {
                        "name": "Asha Rao",
                        "designation": "Chief Technology Officer",
                        "company": "Razorpay",
                        "linkedin_url": "https://www.linkedin.com/in/asha-rao/",
                        "title": "Asha Rao - Chief Technology Officer - Razorpay",
                        "body": "Location: Bengaluru · payments technology leader.",
                        "source": "fake",
                        "query": "saved query",
                        "evidence": "Location: Bengaluru · payments technology leader.",
                        "sources_seen": ["fake"],
                        "queries_seen": ["saved query"],
                    }
                ],
                "leads": [],
                "rejections": [],
                "metrics": {"candidates_found": 1},
            }
        ),
        encoding="utf-8",
    )

    result = run_lead_job(
        job_dir,
        source_builder=lambda _names: pytest.fail("verification must not search again"),
    )
    status = read_status(job_dir)
    saved_config = json.loads((job_dir / "config.json").read_text(encoding="utf-8"))

    assert status["state"] == "paused"
    assert status["phase"] == "search"
    assert status["matched"] == 1
    assert [lead.name for lead in result.leads] == ["Asha Rao"]
    assert "verify_collected_only" not in saved_config


class PagedLeadSource:
    name = "paged"

    def __init__(self, job_dir: Path, *, stop_on_first_page: bool):
        self.job_dir = job_dir
        self.stop_on_first_page = stop_on_first_page
        self.pages = []

    def search_page(self, query, *, page, max_results, headless=True):
        self.pages.append(page)
        if page == 1:
            name, company, slug = "Asha Rao", "Razorpay", "asha-rao"
            if self.stop_on_first_page:
                (self.job_dir / "stop.requested").touch()
        else:
            name, company, slug = "Bina Shah", "PhonePe", "bina-shah"
        return SearchPage(
            results=[
                SearchResult(
                    title=f"{name} - Chief Technology Officer - {company} | LinkedIn",
                    body=f"Location: Bengaluru · {company} payments platform.",
                    href=f"https://www.linkedin.com/in/{slug}/",
                    source=self.name,
                    query=query,
                )
            ],
            page=page,
            has_next=page == 1,
        )


def test_main_lead_job_resumes_at_exact_result_page(tmp_path: Path):
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru"],
            "industries": [],
            "company_names": [],
            "require_target_company": False,
            "minimum_confidence": 0,
            "sources": ["paged"],
            "target_count": 2,
            "max_queries": 1,
            "max_results_per_query": 20,
            "max_pages_per_query": 2,
        },
        jobs_root=tmp_path,
    )
    first = PagedLeadSource(job_dir, stop_on_first_page=True)

    run_lead_job(job_dir, source_builder=lambda _names: [first])

    _result, checkpoint = load_lead_job_checkpoint(job_dir)
    assert read_status(job_dir)["state"] == "paused"
    assert first.pages == [1]
    assert checkpoint["query_index"] == 0
    assert checkpoint["page_index"] == 1

    clear_stop(job_dir)
    second = PagedLeadSource(job_dir, stop_on_first_page=False)
    result = run_lead_job(job_dir, source_builder=lambda _names: [second])

    assert second.pages == [2]
    assert {lead.name for lead in result.leads} == {"Asha Rao", "Bina Shah"}


class MixedLeadQualitySource:
    name = "fake"

    def search(self, query, *, max_results, headless=True):
        return [
            SearchResult(
                title="Asha Rao - Chief Technology Officer - Razorpay | LinkedIn",
                body="Location: Bengaluru · payments technology leader.",
                href="https://www.linkedin.com/in/asha-rao/",
                source=self.name,
                query=query,
            ),
            SearchResult(
                title="Bina Shah - Product Manager - PhonePe | LinkedIn",
                body="Location: Bengaluru · payments product manager.",
                href="https://www.linkedin.com/in/bina-shah/",
                source=self.name,
                query=query,
            ),
        ]


def test_lead_job_classifies_all_collected_candidates_after_target_is_met(tmp_path: Path):
    job_dir = create_job(
        "lead_harvest",
        {
            "roles": ["CTO"],
            "locations": ["Bengaluru"],
            "industries": [],
            "company_names": [],
            "require_target_company": False,
            "minimum_confidence": 0,
            "sources": ["fake"],
            "target_count": 1,
            "max_queries": 1,
        },
        jobs_root=tmp_path,
    )

    result = run_lead_job(
        job_dir,
        source_builder=lambda _names: [MixedLeadQualitySource()],
    )
    status = read_status(job_dir)

    assert [lead.name for lead in result.leads] == ["Asha Rao"]
    assert [item.name for item in result.rejections] == ["Bina Shah"]
    rejected_csv = Path(status["rejected_csv_path"])
    assert rejected_csv.is_file()
    assert "Bina Shah" in rejected_csv.read_text(encoding="utf-8")


# --- Google AI Mode + relaxed matching (job 20261105T095140Z_1da3b4d9 replay) ---

from speedy_scraper.company_pocs import (  # noqa: E402
    DEFAULT_AI_MODE_TEMPLATES,
    _match_candidate,
    build_ai_mode_tasks,
    render_ai_mode_prompt,
)
from speedy_scraper.parser import parse_profile_result  # noqa: E402
from speedy_scraper.sources import AiModePerson  # noqa: E402

PROFOUND_ROLES = [
    "VP Marketing", "Head of Marketing", "Director of Marketing", "Head of Field Marketing",
    "Head of Experiential Marketing", "Co-founder", "CEO", "CMO", "Events Manager",
    "Head of Events",
]


def _candidate(title: str, body: str, slug: str = "someone"):
    return parse_profile_result(
        SearchResult(
            title=title,
            body=body,
            href=f"https://www.linkedin.com/in/{slug}/",
            source="google_browser",
            query="q",
        )
    )


def test_ai_mode_tasks_are_one_prompt_per_company_template_and_location():
    tasks = build_ai_mode_tasks(["Profound", "Grab"], PROFOUND_ROLES, ["Singapore"])

    assert len(tasks) == 2 * len(DEFAULT_AI_MODE_TEMPLATES)
    assert all(task["only_source"] == "google_ai_mode" for task in tasks)
    assert '"Profound"' in tasks[0]["query"]
    assert "Singapore region" in tasks[0]["query"]
    assert "{" not in tasks[0]["query"]
    assert tasks[0]["designations"].split("||") == PROFOUND_ROLES


def test_ai_mode_prompts_use_short_keyword_format_with_selected_roles():
    tasks = build_ai_mode_tasks(["Swiggy"], ["CMO", "Brand Head"], ["Bengaluru"])
    assert [task["query"] for task in tasks] == [
        '"Swiggy" senior marketing lead / CMO / VP marketing / brand head '
        "Bengaluru region LinkedIn profiles",
        '"Swiggy" CMO / Brand Head Bengaluru region LinkedIn profiles',
    ]


def test_person_lookup_queries_go_strict_to_loose():
    from speedy_scraper.company_pocs import person_lookup_queries

    assert person_lookup_queries("Asha Rao", "Swiggy", "VP Marketing, Food", "") == [
        'site:linkedin.com/in "Asha Rao" "Swiggy"',
        '"Asha Rao" "Swiggy" VP Marketing LinkedIn',
    ]


def test_ai_mode_prompt_drops_location_phrase_when_no_location():
    prompt = render_ai_mode_prompt(DEFAULT_AI_MODE_TEMPLATES[0], "Profound", "")
    assert "region" not in prompt
    assert "{location}" not in prompt
    assert '"Profound"' in prompt


def test_us_based_co_founder_is_a_decision_maker_poc():
    candidate = _candidate(
        "James Cadwallader - Co-Founder, CEO at Profound | LinkedIn",
        "Location: New York, New York, United States · Title: Co-Founder, CEO · Company: Profound",
    )
    poc, reason = _match_candidate(candidate, "profound", PROFOUND_ROLES, location="Singapore")
    assert reason == ""
    assert poc.location_match == "Outside Singapore"


def test_gtm_leader_headline_rescues_a_weak_parsed_designation():
    candidate = _candidate(
        "Charlie Demuth - GTM Leader @ Profound | LinkedIn",
        "Location: New York · Title: Manager, Enterprise Sales · Company: Profound",
    )
    poc, reason = _match_candidate(candidate, "profound", PROFOUND_ROLES, location="Singapore")
    assert reason == ""
    assert poc.designation == "GTM Leader"


def test_apac_marketing_leader_counts_as_regional_location_match():
    candidate = _candidate(
        "Jane Tan - Head of Marketing, APAC - Profound | LinkedIn",
        "Location: Sydney, Australia · Title: Head of Marketing, APAC · Company: Profound",
    )
    poc, _ = _match_candidate(
        candidate, "profound", PROFOUND_ROLES, location="Singapore", strict_location=True
    )
    assert poc is not None
    assert poc.location_match == "APAC (regional)"


def test_same_company_function_without_seniority_goes_to_review_not_output():
    candidate = _candidate(
        "Benjamin Grosse - Applied AI for Marketers @ Profound | LinkedIn",
        "Location: United States · Title: Partnerships + Growth · Company: Profound",
    )
    poc, reason = _match_candidate(candidate, "profound", PROFOUND_ROLES)
    assert poc is None and reason == "designation_mismatch"
    frame = company_poc_review_frame(
        [{
            "Name": "Benjamin Grosse",
            "Designation": "Partnerships + Growth",
            "Company": "Profound",
            "Requested Company": "profound",
            "Requested Designation": " / ".join(PROFOUND_ROLES),
            "Reason": reason,
        }]
    )
    assert frame["Name"].tolist() == ["Benjamin Grosse"]


def test_other_companies_with_similar_names_stay_rejected():
    for title, body in (
        (
            "Harris Lim - Head of Marketing | F&B Wholesale Trade | LinkedIn",
            "Location: Singapore · Title: Head of Marketing · Company: Makoto-Ya Singapore",
        ),
        (
            "Kexin Liu - Founding Managing Partner @ Profound Capital | LinkedIn",
            "Title: Founding Managing Partner · Company: Profound Capital",
        ),
        (
            "Blake Sitney - Founder and CEO at Profound Networks, LLC | LinkedIn",
            "Title: Founder and CEO · Company: Profound Networks, LLC",
        ),
    ):
        poc, reason = _match_candidate(_candidate(title, body), "profound", PROFOUND_ROLES)
        assert poc is None, title
        assert reason == "company_mismatch", title


class FakeAiModeSource:
    name = "google_ai_mode"

    def __init__(self):
        self.queries = []
        self._people = []

    def pop_unlinked_people(self):
        people, self._people = self._people, []
        return people

    def search(self, query, *, max_results, headless=True):
        self.queries.append(query)
        if "LinkedIn profiles" not in query:
            if '"Hannah Hughes"' in query:
                return [
                    SearchResult(
                        title="Hannah Hughes - Chief Marketing Officer - Profound | LinkedIn",
                        body="Location: New York · Title: CMO · Company: Profound",
                        href="https://www.linkedin.com/in/hannah-hughes/",
                        source=self.name,
                        query=query,
                    )
                ]
            return []
        self._people = [
            AiModePerson("Hannah Hughes", "Chief Marketing Officer (Global)", "Hannah Hughes – CMO"),
            AiModePerson("Marla Davies", "Head of Content & Customer Advocacy", "Marla Davies – Head"),
        ]
        return []


def test_ai_mode_job_resolves_named_people_to_linkedin_profiles(tmp_path: Path):
    job_dir = create_job(
        "company_pocs",
        {
            "companies": ["Profound"],
            "designations": PROFOUND_ROLES,
            "locations": ["Singapore"],
            "sources": ["google_ai_mode"],
            "ai_mode_templates": [DEFAULT_AI_MODE_TEMPLATES[0]],
        },
        jobs_root=tmp_path,
    )
    fake = FakeAiModeSource()

    pocs = run_company_poc_job(job_dir, source_builder=lambda _names: [fake])
    _, rejections = load_company_poc_checkpoint(job_dir)
    status = read_status(job_dir)

    assert [poc.linkedin_url for poc in pocs] == ["https://www.linkedin.com/in/hannah-hughes/"]
    # site: tasks never run on the AI Mode source; only the prompt + lookups do:
    # Hannah resolves on the first lookup, Marla exhausts all 3 follow-ups.
    assert len(fake.queries) == 1 + 1 + 3
    assert fake.queries[2] == 'site:linkedin.com/in "Marla Davies" "Profound"'
    assert fake.queries[3] == '"Marla Davies" "Profound" Head of Content & Customer Advocacy LinkedIn'
    assert fake.queries[4].startswith('site:linkedin.com/in "Marla Davies" ("Singapore"')
    assert status["searches_total"] == 1
    unresolved = [row for row in rejections if row["Reason"] == "linkedin_not_found"]
    assert [row["Name"] for row in unresolved] == ["Marla Davies"]
    assert "Marla Davies" in company_poc_review_frame(rejections)["Name"].tolist()
