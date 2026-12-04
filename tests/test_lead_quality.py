"""Strict verification + company recovery, using rows from a real Bengaluru run."""

from __future__ import annotations

from pathlib import Path

from speedy_scraper.config import config_from_mapping
from speedy_scraper.lead_job import CompanyEnricher
from speedy_scraper.lead_quality import (
    FLAG_CONSULTANT,
    FLAG_FOUNDER,
    FLAG_FRACTIONAL,
    FLAG_LOW_REACH,
    FLAG_SMALL_COMPANY,
    TIER_KNOWN,
    TIER_UNKNOWN,
    assess,
    follower_count,
    is_known_company,
    parse_company_page,
    recover_company,
)
from speedy_scraper.models import RawCandidate, SearchResult
from speedy_scraper.validator import location_match_tier, validate_candidate

ROLES = ["CMO", "Head of Marketing", "VP Marketing", "Director of Marketing"]
STRICT = {
    "require_named_company": True,
    "reject_fractional_roles": True,
    "location_precision": "exact",
    "minimum_followers": 300,
}


def _cand(name, designation, company, title, body, slug="someone"):
    return RawCandidate(
        name=name,
        designation=designation,
        company=company,
        linkedin_url=f"https://www.linkedin.com/in/{slug}/",
        title=title,
        body=body,
        source="google_browser",
        query="q",
        evidence=f"{title} {body}",
        sources_seen={"google_browser"},
    )


def _validate(candidate, **strict):
    return validate_candidate(
        candidate,
        roles=ROLES,
        locations=["Bengaluru"],
        industries=[],
        company_names=[],
        existing_urls=set(),
        minimum_confidence=80,
        **strict,
    )


SOWMYA = _cand(
    "Sowmya Krishnamurthy",
    "CMO, Co-Founder Director",
    "Unknown",
    "Sowmya Krishnamurthy - CMO, Co-Founder Director LinkedIn · Sowmya Krishnamurthy 690+ followers",
    "LinkedIn · Sowmya Krishnamurthy 690+ followers CMO , Co-Founder Director - Meluha Energy | "
    "Co-Founder - AgreyDesignTech ... I hold a dual MBA in Marketing. Read more",
)
DIVYANSHI = _cand(
    "Divyanshi SHUKLA",
    "Business Marketing Head-India : Cloud",
    "Unknown",
    "Divyanshi SHUKLA - Business Marketing Head-India : Cloud LinkedIn · Divyanshi SHUKLA 3.4K+ followers",
    "Divyanshi SHUKLA. Business Marketing Head -India : Cloud ; Software; CyberSecurity; AI I "
    "Ex Hero Motocorp I Ex WPP. Redington Limited ... Read more",
)
ROHIT = _cand(
    "Rohit Thakur",
    "Chief Marketing Officer - Fractional",
    "Cyberlence",
    "Rohit Thakur - Chief Marketing Officer at Cyberlence LinkedIn · Rohit Thakur 2.6K+ followers",
    "Location: Bengaluru, Karnataka, India · Title: Chief Marketing Officer - Fractional · "
    "Company: Cyberlence",
)
SONAM = _cand(
    "Sonam Chaudhary",
    "Chief Marketing Officer",
    "Brain Point",
    "Sonam Chaudhary - Chief Marketing Officer Brain Point LinkedIn · Sonam Chaudhary 90+ followers",
    "Location: Bengaluru, Karnataka, India · Title: Chief Marketing Officer · Company: Brain Point",
)
MATT = _cand(
    "Matt Kaufman",
    "Global Marketing Leader & CMO",
    "Unknown",
    "Matt Kaufman - Global Marketing Leader & CMO - LinkedIn",
    "Global Marketing Leader & CMO · With 25+ years of marketing experience ... "
    "Matt Kaufman - Global Marketing Leader & CMO - LinkedIn au.linkedin.com/in/matthewjtkaufman",
)
SURYA = _cand(
    "Surya Narayanan",
    "Fractional CMO",
    "Mentor",
    "Surya Narayanan - Fractional CMO - Mentor | Data-Driven",
    "LinkedIn · Surya Narayanan 10.4K+ followers Fractional CMO - Mentor | Data-Driven Growth",
)
BLENDED = _cand(
    "Arpitha R.",
    "CMO",
    "Thincnext",
    "Arpitha R. - CMO at Thincnext",
    "CMO at Thincnext · Experienced Chief Marketing Officer. Today's top 378 Cmo jobs in Bengaluru. "
    "Leverage your professional network, and get hired. IT Manager at ITC Limited · Experience: ITC "
    "Limited · Location: Bengaluru · 474 connections on LinkedIn. View Debojyoti Banerjee's profile "
    "on LinkedIn, a professional community of 1 billion members.",
)


def test_unknown_company_is_recovered_from_the_headline_snippet():
    assert recover_company(SOWMYA.name, SOWMYA.designation, SOWMYA.title, SOWMYA.body) == "Meluha Energy"


def test_unknown_company_is_recovered_from_a_legal_name_but_not_a_former_employer():
    company = recover_company(DIVYANSHI.name, DIVYANSHI.designation, DIVYANSHI.title, DIVYANSHI.body)
    assert company == "Redington Limited"
    quality = assess(
        name=DIVYANSHI.name,
        designation=DIVYANSHI.designation,
        company="Unknown",
        title=DIVYANSHI.title,
        body=DIVYANSHI.body,
    )
    assert quality.company_tier == TIER_KNOWN
    assert quality.company_source == "recovered"


def test_role_words_are_not_companies_and_fractional_mentor_is_flagged():
    quality = assess(
        name=SURYA.name, designation=SURYA.designation, company=SURYA.company,
        title=SURYA.title, body=SURYA.body,
    )
    assert quality.company_tier == TIER_UNKNOWN
    assert FLAG_FRACTIONAL in quality.flags
    assert FLAG_CONSULTANT in quality.flags


def test_followers_are_read_for_the_candidate_only():
    assert follower_count("Sonam Chaudhary", SONAM.title) == 90
    assert follower_count("Divyanshi SHUKLA", DIVYANSHI.title) == 3400
    assert follower_count("Someone Else", "A 10 followers · B 20 followers") is None


def test_au_linkedin_domain_is_outside_bengaluru():
    tier, label = location_match_tier(MATT, ["Bengaluru"])
    assert tier == "out"
    assert "au.linkedin.com" in label


def test_another_persons_location_card_and_jobs_page_do_not_count():
    assert location_match_tier(BLENDED, ["Bengaluru"])[0] != "exact"


def test_default_mode_keeps_leads_but_flags_and_names_them():
    lead, _ = _validate(SOWMYA)
    assert lead is not None
    assert lead.company == "Meluha Energy"
    assert FLAG_FOUNDER in lead.flags
    lead, _ = _validate(SONAM)
    assert FLAG_LOW_REACH in lead.flags


def test_strict_mode_sends_weak_leads_to_the_review_queue_with_a_reason():
    expected = {
        "Rohit Thakur": "fractional_or_consultant",
        "Sonam Chaudhary": "low_reach",
        "Sowmya Krishnamurthy": "location_unconfirmed",
        "Surya Narayanan": "fractional_or_consultant",
    }
    for candidate in (ROHIT, SONAM, SOWMYA, SURYA):
        lead, rejection = _validate(candidate, **STRICT)
        assert lead is None, candidate.name
        assert rejection.reason == expected[candidate.name]
        assert rejection.reviewable


def test_strict_mode_rejects_unnamed_company():
    candidate = _cand(
        "Asha Rao",
        "Head of Marketing",
        "Unknown",
        "Asha Rao - Head of Marketing LinkedIn · Asha Rao 2K+ followers",
        "Location: Bengaluru, Karnataka, India · Title: Head of Marketing",
    )
    lead, rejection = _validate(candidate, **STRICT)
    assert lead is None and rejection.reason == "unknown_company"


def test_company_page_snippet_gives_size_and_small_company_gate():
    followers, size = parse_company_page(
        "Brain Point | 412 followers on LinkedIn. IT Services · Company size: 11-50 employees"
    )
    assert (followers, size) == (412, "11-50")
    lead, rejection = validate_candidate(
        SONAM,
        roles=ROLES,
        locations=["Bengaluru"],
        industries=[],
        company_names=[],
        existing_urls=set(),
        company_evidence="Brain Point | 412 followers on LinkedIn · 11-50 employees",
        minimum_company_followers=1000,
    )
    assert lead is None and rejection.reason == "small_company"
    assert FLAG_SMALL_COMPANY  # imported flag stays public


def test_known_enterprise_matching_ignores_suffixes_but_not_short_words():
    assert is_known_company("Infosys BPM Limited")
    assert is_known_company("Cisco Systems")
    assert not is_known_company("Brain Point")
    assert not is_known_company("Meta Apps Studio")


class _LookupSource:
    name = "ddgs"

    def __init__(self):
        self.queries = []

    def search(self, query, *, max_results, headless=True):
        self.queries.append(query)
        if "linkedin company" in query and "Meluha" in query:
            return [
                SearchResult(
                    title="Meluha Energy | LinkedIn",
                    body="Meluha Energy | 4 followers on LinkedIn. Clean energy company.",
                    href="https://in.linkedin.com/company/meluha-energy",
                    source="ddgs",
                    query=query,
                )
            ]
        if "linkedin company" in query:
            return []
        return [
            SearchResult(
                title="Asha Rao - Acme Retail | LinkedIn",
                body="Asha Rao Email · rocketreach",
                href="https://rocketreach.co/asha-rao",
                source="ddgs",
                query=query,
            ),
            SearchResult(
                title="Asha Rao - Head of Marketing - Acme Retail | LinkedIn",
                body="Location: Bengaluru, Karnataka, India · Title: Head of Marketing · "
                "Company: Acme Retail. With 20 years of brand building",
                href="https://in.linkedin.com/in/asha-rao",
                source="ddgs",
                query=query,
            ),
        ]


def test_enricher_names_unknown_company_and_reads_company_size(tmp_path: Path):
    config = config_from_mapping(
        {
            "roles": ROLES,
            "locations": ["Bengaluru"],
            "sources": ["google_browser"],
            "enrich_unknown_companies": True,
        }
    )
    source = _LookupSource()
    enricher = CompanyEnricher(tmp_path, config, lambda: source)
    candidate = _cand(
        "Asha Rao",
        "Head of Marketing",
        "Unknown",
        "Asha Rao - Head of Marketing LinkedIn",
        "Bengaluru, Karnataka, India · Head of Marketing",
        slug="asha-rao",
    )
    assert enricher.enrich(candidate)
    assert candidate.company == "Acme Retail"  # only the same profile URL counts; prose trimmed
    assert not enricher.enrich(candidate)  # never repeated for the same candidate

    cache: dict[str, str] = {}
    assert enricher.company_page("Meluha Energy", cache)
    assert "4 followers" in cache["meluha energy"]
    assert not enricher.company_page("Meluha Energy", cache)
    assert not enricher.company_page("Infosys", cache)  # known enterprise skipped
    assert not enricher.company_page("Read more", cache)  # junk name skipped
    assert not enricher.company_page("Isoftive Tech Private Limited", cache)
    assert source.queries[-1] == '"Isoftive Tech" linkedin company'
    # Meluha's page had a follower count, so no second query; Isoftive tried once.
    assert len(source.queries) == 3

    quality = assess(
        name="Sooraj B",
        designation="CMO",
        company="Isoftive Tech Private Limited",
        title="",
        body="",
        company_evidence=cache["isoftive tech private limited"],
    )
    assert "No LinkedIn company page" in quality.flags
    assert FLAG_SMALL_COMPANY not in quality.flags  # no size floor set

    small = assess(
        name="S M",
        designation="CMO",
        company="Meluha Energy",
        title="",
        body="",
        company_evidence=cache["meluha energy"],
        minimum_company_followers=1000,
    )
    assert FLAG_SMALL_COMPANY in small.flags and small.company_followers == 4


def test_company_page_title_must_be_the_same_brand():
    from speedy_scraper.lead_quality import same_company_page

    assert same_company_page("Hexnode | LinkedIn", "Hexnode Endpoint Management & Security Suite")
    assert same_company_page("Brain Point - LinkedIn", "Brain Point")
    assert not same_company_page("Next Inc - LinkedIn", "Next expertinc")
    assert not same_company_page("Brainpoint Labs | LinkedIn", "Brain Point")
