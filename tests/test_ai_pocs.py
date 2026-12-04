from __future__ import annotations

from pathlib import Path

import pandas as pd

from speedy_scraper.ai_pocs import (
    CITED_ONLY,
    FOUND_BY_LOOKUP,
    FOUND_IN_ANSWER,
    LOCATION_FROM_ANSWER,
    LOCATION_FROM_LINKEDIN,
    NOT_FOUND,
    REJECTED_ALREADY_LISTED_NAME,
    REJECTED_COMPANY_UNCONFIRMED,
    REJECTED_FORMER_ROLE,
    REJECTED_IRRELEVANT_ROLE,
    REJECTED_LOCATION_ANSWER_ONLY,
    REJECTED_NAME_MISMATCH,
    REJECTED_NO_LINKEDIN,
    REJECTED_OTHER_COMPANY,
    REJECTED_OUTSIDE_LOCATION,
    AiPoc,
    build_ai_queries,
    build_tasks,
    company_verdict,
    designation_verdict,
    link_matches_person,
    load_ai_answers,
    load_ai_pocs,
    load_rejected_pocs,
    location_from_answer,
    location_matches,
    looks_like_person_name,
    parse_answer_people,
    parse_custom_query,
    refilter_job,
    refine_role_phrase,
    run_ai_poc_job,
    run_location_job,
)
from speedy_scraper.background_jobs import create_job, read_status
from speedy_scraper.models import SearchResult

# The TTK Prestige answer from Google AI Mode (2026-11-27), as page innerText.
TTK_ANSWER = """Anil Gurnani is the top executive overseeing marketing and sales at TTK Prestige's corporate headquarters in Bengaluru, serving as Chief Operating Officer. LinkedIn India · Yashku... +5
Key Bengaluru-Based Marketing & Commercial Leaders
Anil Gurnani (Chief Operating Officer): Based in Bengaluru, he oversees commercial strategy, brand positioning, and sales & marketing execution across TTK Prestige (regularly representing TTK Prestige as its primary marketing spokesperson at industry forums such as CMO's Charcha Bengaluru). TTK Prestige +2
Ankur Agarwal (DGM – Marketing): A long-tenured marketing leader based in Bengaluru, overseeing core brand marketing, offline campaigns, and product marketing initiatives. LinkedIn India · Ankur Aga...
Siddharth Bharadwaj (Transformation Head of Digital Marketing): Based at TTK Prestige's Brigade Road headquarters in Bengaluru. ZoomInfo
Yashkumar Sotta (Head Retail Marketing – Prestige Xclusive Stores): Based in Bengaluru (since December 2024). LinkedIn India · Rachita ... +1
Shashank U (Manager – Performance Marketing): Based in Bengaluru (since June 2026). LinkedIn India · Shashank U
You can view executive profiles on the TTK Prestige Leadership page."""


STRICT_OFF = {"linkedin": False, "location": False, "company": False, "designation": False}


def _link(slug: str, title: str) -> SearchResult:
    return SearchResult(
        title=title, body="", href=f"https://www.linkedin.com/in/{slug}/", source="google_ai_mode", query="q"
    )


class FakeGoogle:
    """AI Mode for plain queries, classic results for site:/follow-up queries."""

    name = "google_ai_mode"

    def __init__(self):
        self.queries: list[str] = []
        self.last_answer_text = ""

    def pop_unlinked_people(self):
        return []

    def search(self, query, *, max_results, headless=True):
        self.queries.append(query)
        if query == "TTK Prestige Ltd senior marketing lead bangalore":
            self.last_answer_text = TTK_ANSWER
            # Citation chips, deliberately attached to the "wrong" bullets.
            return [
                _link("yashkumar-sotta-1a2b", "LinkedIn India · Yashku..."),
                _link("ankuragarwal88", "LinkedIn India · Ankur Aga..."),
                _link("rachita-kumar-55", "Rachita Kumar - Brand Manager - TTK Prestige | LinkedIn"),
                _link("shashank-u-7b", "LinkedIn India · Shashank U"),
            ]
        if '"Anil Gurnani"' in query:
            return [
                SearchResult(
                    title="Anil Gurnani - Chief Operating Officer - TTK Prestige Ltd | LinkedIn",
                    body="Location: Bengaluru · Experience: TTK Prestige",
                    href="https://in.linkedin.com/in/anil-gurnani-0a1/",
                    source=self.name,
                    query=query,
                )
            ]
        if query == "site:linkedin.com/in/ankuragarwal88":
            return [
                SearchResult(
                    title="Ankur Agarwal - DGM Marketing - TTK Prestige | LinkedIn",
                    body="Experience: TTK Prestige · Location: Bangalore Urban, Karnataka, India · 500+ connections",
                    href="https://in.linkedin.com/in/ankuragarwal88",
                    source=self.name,
                    query=query,
                )
            ]
        if query == "site:linkedin.com/in/rachita-kumar-55":
            # Wrong person behind the link → flagged for a name check? No: cited-only
            # rows are named from the link itself, so only location is taken.
            return [
                SearchResult(
                    title="Rachita Kumar - Brand Manager - TTK Prestige | LinkedIn",
                    body="Rachita Kumar. Brand Manager. Mumbai, Maharashtra, India. 300 connections",
                    href="https://www.linkedin.com/in/rachita-kumar-55/",
                    source=self.name,
                    query=query,
                )
            ]
        if '"Siddharth Bharadwaj"' in query:
            # Search returns someone else — a near miss for the Rejected table.
            return [
                SearchResult(
                    title="Siddharth Rao - Digital Marketing Lead - TTK Prestige | LinkedIn",
                    body="Location: Bengaluru · 500+ connections",
                    href="https://www.linkedin.com/in/siddharth-rao-9f/",
                    source=self.name,
                    query=query,
                )
            ]
        return []

    def close(self):
        pass


def test_queries_are_plain_company_role_location():
    tasks = build_ai_queries(["TTK Prestige Ltd", "Swiggy | Bundl"], ["senior marketing lead", "CMO"], "bangalore")
    assert [t["query"] for t in tasks] == [
        "TTK Prestige Ltd senior marketing lead bangalore",
        "TTK Prestige Ltd CMO bangalore",
        "Swiggy senior marketing lead bangalore",
        "Swiggy CMO bangalore",
    ]


def test_long_answer_bullets_are_parsed():
    people = {p.name: p.title for p in parse_answer_people(TTK_ANSWER)}
    assert people == {
        "Anil Gurnani": "Chief Operating Officer",
        "Ankur Agarwal": "DGM – Marketing",
        "Siddharth Bharadwaj": "Transformation Head of Digital Marketing",
        "Yashkumar Sotta": "Head Retail Marketing – Prestige Xclusive Stores",
        "Shashank U": "Manager – Performance Marketing",
    }


def test_links_match_people_by_name_not_position():
    assert link_matches_person("https://www.linkedin.com/in/ankuragarwal88/", "", "Ankur Agarwal")
    assert link_matches_person("https://www.linkedin.com/in/x-1/", "LinkedIn India · Ankur Aga...", "Ankur Agarwal")
    assert not link_matches_person("https://www.linkedin.com/in/rachita-kumar-55/", "LinkedIn India · Rachita ...", "Yashkumar Sotta")


def test_job_reproduces_the_manual_flow(tmp_path: Path):
    exclude = tmp_path / "already_contacted.csv"
    pd.DataFrame([{"Name": "Shashank U", "Company": "TTK Prestige Ltd"}]).to_csv(exclude, index=False)
    job_dir = create_job(
        "ai_pocs",
        {
            "companies": ["TTK Prestige Ltd"],
            "phrases": ["senior marketing lead"],
            "location": "bangalore",
            "exclude_files": [str(exclude)],
            "strict": STRICT_OFF,
        },
        jobs_root=tmp_path,
    )
    fake = FakeGoogle()
    contacts = {"https://www.linkedin.com/in/ankuragarwal88/": ("ankur@ttkprestige.com", "+919800000000")}

    pocs = run_ai_poc_job(
        job_dir,
        source_builder=lambda _names: [fake],
        enricher=lambda url: contacts.get(url, ("", "")),
    )

    by_name = {poc.name: poc for poc in pocs}
    assert fake.queries[0] == "TTK Prestige Ltd senior marketing lead bangalore"
    assert by_name["Ankur Agarwal"].linkedin_url == "https://www.linkedin.com/in/ankuragarwal88/"
    assert by_name["Ankur Agarwal"].found_via == FOUND_IN_ANSWER
    assert (by_name["Ankur Agarwal"].email, by_name["Ankur Agarwal"].phone) == ("ankur@ttkprestige.com", "+919800000000")
    assert by_name["Yashkumar Sotta"].linkedin_url == "https://www.linkedin.com/in/yashkumar-sotta-1a2b/"
    assert by_name["Anil Gurnani"].found_via == FOUND_BY_LOOKUP
    assert by_name["Anil Gurnani"].linkedin_url == "https://www.linkedin.com/in/anil-gurnani-0a1/"
    assert by_name["Anil Gurnani"].company_check == "Matches"
    assert by_name["Anil Gurnani"].location == "Bengaluru"
    assert by_name["Siddharth Bharadwaj"].found_via == NOT_FOUND
    assert by_name["Rachita Kumar"].found_via == CITED_ONLY
    assert by_name["Rachita Kumar"].designation == ""
    assert "Shashank U" not in by_name  # already in the exclude list
    status = read_status(job_dir)
    assert status["state"] == "completed"
    assert status["excluded"] == 1
    assert load_ai_answers(job_dir)[0]["answer"] == TTK_ANSWER
    exported = pd.read_csv(job_dir / "AI_POCs.csv").fillna("")
    assert list(exported.columns[:6]) == ["Name", "Designation", "Company", "LinkedIn URL", "Email", "Phone"]
    assert len(exported) == 5

    rejected = {r.name: r for r in load_rejected_pocs(job_dir)}
    assert rejected["Shashank U"].reject_reason == REJECTED_ALREADY_LISTED_NAME
    assert rejected["Shashank U"].linkedin_url == "https://www.linkedin.com/in/shashank-u-7b/"
    miss = rejected["Siddharth Rao"]
    assert miss.reject_reason == REJECTED_NAME_MISMATCH
    assert miss.searched_for == "Siddharth Bharadwaj (Transformation Head of Digital Marketing)"
    assert miss.location == "Bengaluru"
    assert miss.company_check == "Matches"
    assert status["rejected"] == 2
    exported_rejected = pd.read_csv(job_dir / "AI_POCs_Rejected.csv").fillna("")
    assert exported_rejected.columns[0] == "Reject Reason"
    assert len(exported_rejected) == 2

    # Location: LinkedIn snippet first, Google's answer line as the fallback.
    assert by_name["Ankur Agarwal"].location == "Bangalore Urban, Karnataka, India"
    assert by_name["Ankur Agarwal"].location_source == LOCATION_FROM_LINKEDIN
    assert (by_name["Rachita Kumar"].location, by_name["Rachita Kumar"].location_source) == (
        "Mumbai, Maharashtra, India", LOCATION_FROM_LINKEDIN
    )
    assert by_name["Anil Gurnani"].location_source == LOCATION_FROM_LINKEDIN
    assert (by_name["Yashkumar Sotta"].location, by_name["Yashkumar Sotta"].location_source) == (
        "Bengaluru", LOCATION_FROM_ANSWER
    )
    assert by_name["Siddharth Bharadwaj"].location == "Bengaluru"  # no LinkedIn, answer says so
    assert "Location Source" in exported.columns


def test_fill_locations_for_a_finished_job(tmp_path: Path):
    job_dir = create_job(
        "ai_pocs",
        {"companies": ["TTK Prestige Ltd"], "phrases": ["senior marketing lead"],
         "location": "bangalore", "verify_locations": False, "strict": STRICT_OFF},
        jobs_root=tmp_path,
    )
    fake = FakeGoogle()
    run_ai_poc_job(job_dir, source_builder=lambda _names: [fake])
    before = {p.name: p for p in load_ai_pocs(job_dir)}
    assert before["Ankur Agarwal"].location_source == LOCATION_FROM_ANSWER
    assert not any(q.startswith("site:linkedin.com/in/ankur") for q in fake.queries)

    run_location_job(job_dir, source_builder=lambda _names: [fake])
    after = {p.name: p for p in load_ai_pocs(job_dir)}
    assert after["Ankur Agarwal"].location == "Bangalore Urban, Karnataka, India"
    assert after["Ankur Agarwal"].location_source == LOCATION_FROM_LINKEDIN
    assert read_status(job_dir)["state"] == "completed"
    assert "Bangalore Urban, Karnataka, India" in pd.read_csv(job_dir / "AI_POCs.csv").fillna("")["Location"].tolist()


def test_location_from_answer_lines():
    assert location_from_answer("Megha Jha — Marketing Director (Gurugram, Haryana)") == "Gurugram"
    assert location_from_answer(
        "Rajesh Dube – Managing Director – Marketing + Communications, Accenture in India (based in Bengaluru)"
    ) == "Bengaluru"
    assert location_from_answer("Location: Bengaluru (Bangalore Urban), Karnataka, India") == "Bengaluru (Bangalore Urban), Karnataka, India"
    assert location_from_answer("Stevi Rex – Associate Vice President, Marketing (Global role).") == ""
    assert location_from_answer("Jane Roe – CMO, based out of Norfolk. Leads brand.") == "Norfolk"


def test_strict_filters_keep_only_city_role_and_linkedin(tmp_path: Path):
    job_dir = create_job(
        "ai_pocs",
        {"companies": ["TTK Prestige Ltd"], "phrases": ["senior marketing lead"], "location": "bangalore"},
        jobs_root=tmp_path,
    )
    fake = FakeGoogle()
    kept = {p.name for p in run_ai_poc_job(job_dir, source_builder=lambda _names: [fake])}
    # Ankur: DGM – Marketing, LinkedIn says Bangalore Urban → the only clean POC.
    assert kept == {"Ankur Agarwal"}
    reasons = {r.name: r.reject_reason for r in load_rejected_pocs(job_dir)}
    assert reasons["Siddharth Bharadwaj"] == REJECTED_NO_LINKEDIN
    assert reasons["Rachita Kumar"] == REJECTED_OUTSIDE_LOCATION  # LinkedIn: Mumbai
    assert reasons["Yashkumar Sotta"] == REJECTED_LOCATION_ANSWER_ONLY
    assert reasons["Anil Gurnani"] == REJECTED_IRRELEVANT_ROLE  # COO, not marketing
    assert len(pd.read_csv(job_dir / "AI_POCs.csv")) == 1

    # Loosen the location rule on the saved job: no new searches needed.
    searches = len(fake.queries)
    kept_count, _ = refilter_job(job_dir, {"answer_location_ok": True})
    assert len(fake.queries) == searches
    names = {p.name for p in load_ai_pocs(job_dir)}
    assert "Rachita Kumar" not in names
    # City now accepted from the answer, but LinkedIn never confirmed the employer.
    reasons = {r.name: r.reject_reason for r in load_rejected_pocs(job_dir)}
    assert reasons["Yashkumar Sotta"] == REJECTED_COMPANY_UNCONFIRMED
    refilter_job(job_dir, {"answer_location_ok": True, "company": False})
    assert "Yashkumar Sotta" in {p.name for p in load_ai_pocs(job_dir)}
    assert kept_count == len(names)


def test_strict_rules_on_real_answers():
    phrases = ["senior marketing lead, head", "senior marketing manager"]
    assert designation_verdict("Senior Marketing Manager", "", phrases) == ""
    assert designation_verdict("Marketing Director, India", "", phrases) == ""
    assert designation_verdict("Brand Marketing Lead (Consumer)", "", phrases) == ""
    assert designation_verdict("Project Lead @ Genpact", "", phrases) == REJECTED_IRRELEVANT_ROLE
    assert designation_verdict("Former Head of B2B Marketing, Lenovo India", "", phrases) == REJECTED_FORMER_ROLE
    assert designation_verdict("Marketing Executive", "", phrases) == REJECTED_IRRELEVANT_ROLE
    assert designation_verdict("Marketing Manager", "", ["marketing manager"]) == ""
    assert designation_verdict("", "Jane Roe - Head of Brand - Dell | LinkedIn", phrases) == ""
    for junk in ("Reports To", "At Lenovo", "Official Careers Portal", "Stakeholder Management",
                 "Cross-Functional Collaboration", "Focus : Leads GTM strategy"):
        assert not looks_like_person_name(junk), junk
    for name in ("Sujay M. Singh", "Shashank U", "Nisanth PS", "Venkatesh Murali"):
        assert looks_like_person_name(name), name
    assert location_matches("Bangalore Urban, Karnataka, India", "bangalore")
    assert location_matches("Greater Bengaluru Area", "Bengaluru")
    assert location_matches("Whitefield, Karnataka", "bangalore")
    assert not location_matches("Mumbai Metropolitan Region", "bangalore")
    assert not location_matches("Gurgaon, Haryana, India", "bangalore")


def test_own_queries_are_sent_exactly_and_parsed_for_checks():
    assert parse_custom_query("TTK Prestige Ltd senior marketing lead bangalore") == {
        "query": "TTK Prestige Ltd senior marketing lead bangalore",
        "company": "TTK Prestige Ltd",
        "phrase": "senior marketing lead",
        "location": "bangalore",
    }
    task = parse_custom_query("Microsoft India head of marketing in Bengaluru")
    assert (task["company"], task["phrase"], task["location"]) == ("Microsoft India", "head of marketing", "Bengaluru")
    forced = parse_custom_query("[Lead School] head of marketing bangalore")
    assert forced["query"] == "Lead School head of marketing bangalore"
    assert forced["company"] == "Lead School"
    assert parse_custom_query("HDFC Bank CMO", "Mumbai")["location"] == "Mumbai"  # falls back to the Location box
    tasks = build_tasks({"queries": ["Dell brand head bangalore", "dell brand head bangalore"], "location": ""})
    assert [t["query"] for t in tasks] == ["Dell brand head bangalore"]


def test_template_mode_tidies_role_phrases():
    assert refine_role_phrase("senior marketing leaders/heads") == "senior marketing leaders or heads"
    assert refine_role_phrase("senior marketing lead, head") == "senior marketing lead or head"
    tasks = build_tasks({
        "companies": ["Swiggy"], "phrases": ["head of marketing"], "location": "bangalore",
        "template": "{company} {role} in {location}",
    })
    assert tasks[0]["query"] == "Swiggy head of marketing in bangalore"


def test_asks_again_when_google_names_nobody(tmp_path: Path):
    class Vague(FakeGoogle):
        def search(self, query, *, max_results, headless=True):
            if query == "Acme brand head bangalore":
                self.queries.append(query)
                self.last_answer_text = "Acme has a large marketing presence in Bengaluru."
                return []
            if query == "Acme brand head bangalore names and LinkedIn profiles":
                self.queries.append(query)
                self.last_answer_text = "Priya Nair (Head of Brand): Based in Bengaluru."
                return [_link("priya-nair-1", "Priya Nair - Head of Brand - Acme | LinkedIn")]
            return super().search(query, max_results=max_results, headless=headless)

    job_dir = create_job(
        "ai_pocs",
        {"queries": ["Acme brand head bangalore"], "strict": STRICT_OFF, "verify_locations": False},
        jobs_root=tmp_path,
    )
    fake = Vague()
    pocs = run_ai_poc_job(job_dir, source_builder=lambda _names: [fake])
    assert fake.queries[:2] == ["Acme brand head bangalore", "Acme brand head bangalore names and LinkedIn profiles"]
    assert [p.name for p in pocs] == ["Priya Nair"]


def test_company_must_show_on_linkedin():
    def poc(headline, snippet=""):
        return AiPoc(name="A B", designation="Head of Marketing", company="Dell",
                     linkedin_url="https://www.linkedin.com/in/a-b/", linkedin_headline=headline,
                     linkedin_snippet=snippet)
    assert company_verdict(poc("A B - Head of Marketing - Dell Technologies"), "Dell") == ""
    assert company_verdict(poc("A B - Head of Marketing", "Experience: Dell · Location: Bengaluru"), "Dell") == ""
    assert company_verdict(poc("A B - Head of Marketing - HP"), "Dell") == REJECTED_OTHER_COMPANY
    assert company_verdict(poc("A B - CMO at Acme | ex-Dell"), "Dell") == REJECTED_OTHER_COMPANY
    assert company_verdict(poc(""), "Dell") == REJECTED_COMPANY_UNCONFIRMED
    # Aliases from company_profiles.yaml count ("Walmart Global Tech India" → Walmart Global Tech).
    assert company_verdict(poc("A B - Director - Walmart Global Tech India"), "Walmart Global Tech") == ""


def test_location_lookup_tries_name_plus_city(tmp_path: Path):
    class CityOnly(FakeGoogle):
        def search(self, query, *, max_results, headless=True):
            if query.startswith('site:linkedin.com/in "Ankur Agarwal" ("bangalore"') or query.startswith(
                'site:linkedin.com/in "Ankur Agarwal" ("Bengaluru"'
            ):
                self.queries.append(query)
                return [SearchResult(
                    title="Ankur Agarwal - DGM Marketing - TTK Prestige | LinkedIn",
                    body="Location: Bengaluru · 500+ connections",
                    href="https://www.linkedin.com/in/ankuragarwal88/", source=self.name, query=query,
                )]
            if query == "site:linkedin.com/in/ankuragarwal88":
                self.queries.append(query)
                return []
            return super().search(query, max_results=max_results, headless=headless)

    job_dir = create_job(
        "ai_pocs",
        {"companies": ["TTK Prestige Ltd"], "phrases": ["senior marketing lead"], "location": "bangalore"},
        jobs_root=tmp_path,
    )
    fake = CityOnly()
    kept = {p.name: p for p in run_ai_poc_job(job_dir, source_builder=lambda _names: [fake])}
    assert kept["Ankur Agarwal"].location == "Bengaluru"
