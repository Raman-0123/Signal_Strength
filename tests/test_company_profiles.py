from __future__ import annotations

from speedy_scraper.company_pocs import (
    _match_candidate,
    build_company_poc_tasks,
    filter_company_pocs,
    location_query_terms,
)
from speedy_scraper.company_profiles import (
    CompanyProfile,
    headline_company,
    profiles_by_name,
    resolve_company,
    split_company_line,
)
from speedy_scraper.models import SearchResult
from speedy_scraper.parser import parse_profile_result

MARKETING = ["CMO", "VP Marketing", "Head of Marketing", "Director of Marketing"]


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


def test_inline_aliases_are_split_and_kept_canonical():
    assert split_company_line("Acme Corp | Acme Tech |  ") == ("Acme Corp", ["Acme Tech"])
    profile = resolve_company("Acme Corp | Acme Tech")
    assert profile.name == "Acme Corp"
    assert profile.names == ["Acme Corp", "Acme Tech"]


def test_stored_profile_resolves_from_any_alias_and_keeps_typed_name():
    profile = resolve_company("J.P. Morgan")
    assert profile.name == "J.P. Morgan"
    assert "JPMorgan Chase" in profile.aliases
    assert profile.titles_for(["CMO"])


def test_bengaluru_query_ors_both_spellings_only():
    assert location_query_terms("Bengaluru") == ["Bengaluru", "Bangalore"]
    assert location_query_terms("Bangalore") == ["Bengaluru", "Bangalore"]


def test_company_query_ors_aliases_location_spellings_and_company_excludes():
    tasks = build_company_poc_tasks(["frog"], ["Head of Marketing"], ["Bengaluru"])
    query = tasks[0]["query"]
    assert '("frog" OR "frog design"' in query
    assert '("Bengaluru" OR "Bangalore")' in query
    assert '-"Blue Frog"' in query


def test_company_title_conventions_add_one_search_without_repeating_roles():
    tasks = build_company_poc_tasks(["Accenture"], MARKETING, ["Bengaluru"])
    assert len(tasks) == len(MARKETING) + 1
    extra = tasks[-1]
    assert '"Managing Director Marketing"' in extra["query"]
    assert "Managing Director Marketing" in extra["designations"].split("||")
    # Selected roles stay valid for the extra search's validation.
    assert "CMO" in extra["designations"].split("||")


def test_company_titles_only_apply_to_their_function_family():
    tasks = build_company_poc_tasks(["Accenture"], ["CTO"], ["Bengaluru"])
    assert len(tasks) == 1


def test_unknown_company_without_profile_keeps_plain_query():
    task = build_company_poc_tasks(["Example Bank"], ["VP Marketing"])[0]
    assert task["query"].startswith('site:linkedin.com/in "Example Bank" ')


def test_alias_spelling_counts_as_company_match():
    candidate = _candidate(
        "Asha Rao - Senior Director Marketing - WM Global Technology Services | LinkedIn",
        "Location: Bengaluru, Karnataka, India · Title: Senior Director Marketing · "
        "Company: WM Global Technology Services",
    )
    poc, reason = _match_candidate(
        candidate, "Walmart Global Tech", MARKETING, location="Bengaluru"
    )
    assert poc is not None, reason


def test_headline_names_current_employer_when_company_is_unparsed():
    candidate = _candidate(
        "Carla Zakhem-Hassan - Chief Marketing Officer, JPMorgan Chase | LinkedIn",
        "Leads marketing across the firm.",
    )
    poc, reason = _match_candidate(candidate, "JPMorgan Chase", MARKETING)
    assert poc is not None, reason
    assert poc.company == "JPMorgan Chase"


def test_headline_rescue_skips_former_employers_and_longer_names():
    profile = CompanyProfile(name="Myntra")
    assert headline_company("Chandni G - EVP | Ex Flipkart, Myntra | LinkedIn", profile) == ""
    profound = CompanyProfile(name="Profound")
    assert headline_company("Kexin Liu - Partner @ Profound Capital | LinkedIn", profound) == ""


def test_company_exclude_rejects_look_alike_firm():
    candidate = _candidate(
        "Aashima Bhalla - Head of Marketing - Blue Frog India | LinkedIn",
        "Location: Bengaluru · Title: Head of Marketing · Company: Blue Frog India",
    )
    poc, reason = _match_candidate(candidate, "frog", MARKETING)
    assert poc is None
    assert reason == "company_mismatch"


def test_checkpoint_reload_keeps_inline_alias_matches():
    candidate = _candidate(
        "Ravi K - Head of Marketing - Zeta Payments Labs | LinkedIn",
        "Location: Bengaluru · Title: Head of Marketing · Company: Zeta Payments Labs",
    )
    profiles = profiles_by_name(["Zeta Suite | Zeta Payments Labs"])
    poc, reason = _match_candidate(
        candidate, "Zeta Suite", MARKETING, profile=profiles["zeta suite"]
    )
    assert poc is not None, reason
    assert filter_company_pocs([poc], profiles) == [poc]
