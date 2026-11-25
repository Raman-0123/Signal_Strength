from speedy_scraper.models import RawCandidate
from speedy_scraper.validator import (
    candidate_filter_reason,
    company_matches,
    location_match_tier,
    role_match_strength,
    role_matches,
    validate_candidate,
)


def _candidate(**overrides):
    data = {
        "name": "Rohit Chatter",
        "designation": "Chief Data and AI Officer",
        "company": "Angel One",
        "linkedin_url": "https://www.linkedin.com/in/rohit-chatter-525b62/",
        "title": "Rohit Chatter - Chief Data and AI Officer - Angel One",
        "body": "Location: Bengaluru · Angel One is a fintech stock broking and wealth platform.",
        "source": "fixture",
        "query": "q",
        "evidence": "Location: Bengaluru · fintech payments",
    }
    data.update(overrides)
    candidate = RawCandidate(**data)
    candidate.sources_seen = {"fixture"}
    return candidate


def test_validates_clean_fintech_bengaluru_role():
    lead, rejection = validate_candidate(
        _candidate(),
        roles=["CDO", "Chief Data Officer"],
        locations=["Bengaluru", "Bangalore"],
        industries=["FinTech", "Payments"],
        company_names=["Angel One"],
        existing_urls=set(),
    )
    assert rejection is None
    assert lead is not None
    assert lead.location == "Bengaluru"


def test_role_and_location_only_can_clear_standard_confidence_gate():
    lead, rejection = validate_candidate(
        _candidate(
            name="Brendan Lee",
            designation="Global CIO",
            company="Dyson",
            title="Brendan Lee - Global CIO",
            body="Location: Singapore · Title: Global CIO · Company: Dyson",
            evidence="Global CIO at Dyson in Singapore",
        ),
        roles=["CIO"],
        locations=["Singapore"],
        industries=[],
        company_names=[],
        existing_urls=set(),
        minimum_confidence=80,
    )

    assert rejection is None
    assert lead is not None
    assert lead.confidence >= 80


def test_rejects_malformed_name_and_long_designation():
    lead, rejection = validate_candidate(
        _candidate(
            name="New CIO",
            designation="Additionally responsible for driving growth engagement talent team management and technical learning and development initiatives across CDO",
        ),
        roles=["CIO"],
        locations=["Bengaluru"],
        industries=["FinTech"],
        company_names=[],
        existing_urls=set(),
    )
    assert lead is None
    assert rejection is not None
    assert rejection.reason == "incomplete"


def test_role_matching_preserves_requested_function_and_seniority():
    assert role_matches("VP, Customer Success", ["VP Customer Success"])
    assert not role_matches("Talent Partner | GTM, CX, Biz Roles", ["CX"])
    assert not role_matches("Customer Experience Manager", ["VP Customer Experience"])
    assert not role_matches("Chief Digital Officer", ["Chief Data Officer"])
    assert role_matches("Chief Digital Officer", ["CDO"])
    assert role_matches("Co-Founder & CEO", ["Co-founder"])
    assert role_matches("Chief Executive Officer", ["CEO"])
    assert not role_matches("Assistant Chief Information Officer", ["CIO"])
    assert not role_matches("Group CISO & Former CIO", ["CIO"])
    assert role_matches("CIO | formerly at Example Bank", ["CIO"])


def test_company_matching_ignores_legal_suffixes_but_not_mentions():
    assert company_matches("PayU Payments Private Limited", "PayU India")
    assert company_matches("MUFG", "MUFG Bank Singapore")
    assert not company_matches("ABC", "ABC Solutions")
    assert not company_matches("Booking.com", "Razorpay")


def test_generic_senior_titles_match_function_variants_without_downgrading_directors():
    assert role_match_strength("Senior Director of Customer Experience", "Senior Director")
    assert role_matches("Senior Director Technology", ["Senior Director"])
    assert not role_matches("Director of Customer Experience", ["Senior Director"])


def test_generic_roles_do_not_widen_a_specific_functional_brief():
    roles = ["VP Marketing", "VP", "Senior Director"]

    assert role_matches("Vice President of Marketing", roles)
    assert not role_matches("Vice President Product Strategy", roles)


def test_company_match_does_not_bypass_an_industry_filter():
    lead, rejection = validate_candidate(
        _candidate(
            company="Angel One",
            body="Location: Bengaluru · consumer fashion marketplace.",
            evidence="Location: Bengaluru · consumer fashion marketplace.",
        ),
        roles=["Chief Data Officer"],
        locations=["Bengaluru"],
        industries=["FinTech"],
        company_names=["Angel One"],
        existing_urls=set(),
    )

    assert lead is None
    assert rejection is not None
    assert rejection.reason == "industry_company"


def test_it_industry_does_not_match_the_english_pronoun_it():
    lead, rejection = validate_candidate(
        _candidate(
            company="Example Retail",
            body="Location: Bengaluru · It operates a consumer fashion marketplace.",
            evidence="Location: Bengaluru · It operates a consumer fashion marketplace.",
        ),
        roles=["Chief Data Officer"],
        locations=["Bengaluru"],
        industries=["IT"],
        company_names=[],
        existing_urls=set(),
    )

    assert lead is None
    assert rejection is not None
    assert rejection.reason == "industry_company"


def test_required_and_excluded_terms_are_enforced_on_candidate_evidence():
    candidate = _candidate(evidence="Location: Bengaluru · fintech payments · former CDO")

    assert candidate_filter_reason(
        candidate,
        roles=["Chief Data Officer"],
        locations=["Bengaluru"],
        industries=["FinTech"],
        company_names=[],
        include_terms=["payments", "enterprise"],
    ) == "required_terms"
    assert candidate_filter_reason(
        candidate,
        roles=["Chief Data Officer"],
        locations=["Bengaluru"],
        industries=["FinTech"],
        company_names=[],
        exclude_terms=["former"],
    ) == "excluded_terms"


def test_location_taxonomy_accepts_alias_and_returns_canonical_location():
    lead, rejection = validate_candidate(
        _candidate(body="Location: Bangalore, Karnataka, India · fintech payments"),
        roles=["Chief Data Officer"],
        locations=["Bengaluru"],
        industries=["FinTech"],
        company_names=["Angel One"],
        existing_urls=set(),
    )

    assert rejection is None
    assert lead is not None
    assert lead.location == "Bengaluru"


def test_strict_filter_contract_enforces_target_company_and_source_count():
    lead, rejection = validate_candidate(
        _candidate(company="Booking.com", title="Rohit Chatter - Chief Data Officer - Booking.com"),
        roles=["Chief Data Officer"],
        locations=["Bengaluru"],
        industries=["FinTech"],
        company_names=["Angel One"],
        existing_urls=set(),
        require_target_company=True,
        minimum_confidence=85,
    )
    assert lead is None
    assert rejection is not None
    assert rejection.reason == "target_company"

    candidate = _candidate()
    lead, rejection = validate_candidate(
        candidate,
        roles=["Chief Data Officer"],
        locations=["Bengaluru"],
        industries=["FinTech"],
        company_names=["Angel One"],
        existing_urls=set(),
        require_target_company=True,
        minimum_sources=2,
    )
    assert lead is None
    assert rejection is not None
    assert rejection.reason == "source_count"


def test_rejects_incidental_cio_mention_when_structured_current_title_differs():
    lead, rejection = validate_candidate(
        _candidate(
            name="Nerissa Yu",
            designation="CHIEF INFORMATION OFFICER ASSOCIATION",
            company="MedTech Innovator Asia Pacific",
            title="Nerissa Yu - Program manager",
            body=(
                "Location: Singapore · Title: Program Manager · "
                "Company: MedTech Innovator Asia Pacific · attended ASEAN CHIEF "
                "INFORMATION OFFICER ASSOCIATION event"
            ),
            evidence="Singapore · program manager · CIO association event",
        ),
        roles=["CIO"],
        locations=["Singapore"],
        industries=[],
        company_names=[],
        existing_urls=set(),
    )

    assert lead is None
    assert rejection is not None
    assert rejection.reason == "role"


def test_rejects_historical_singapore_when_structured_current_location_differs():
    lead, rejection = validate_candidate(
        _candidate(
            name="Adrian Garcia",
            designation="Chief Information Officer",
            company="Boena Lodges",
            title="Adrian Garcia - CIO at Boena",
            body=(
                "Location: Costa Rica · Title: Chief Information Officer · "
                "Company: Boena Lodges · formerly based in Singapore"
            ),
            evidence="Chief Information Officer · Singapore",
        ),
        roles=["CIO"],
        locations=["Singapore"],
        industries=[],
        company_names=[],
        existing_urls=set(),
    )

    assert lead is None
    assert rejection is not None
    assert rejection.reason == "location"


def test_unstructured_city_mention_is_accepted_for_review_as_city_mention():
    # Policy: a bare-city mention with no authoritative current-location field is
    # location-relevant, so it is accepted (not dropped) and flagged `city_mention`
    # for review — unlike an authoritative *different* current location (below),
    # which is tier `out` and rejected as "location".
    lead, rejection = validate_candidate(
        _candidate(
            name="Adrian Garcia",
            designation="Chief Information Officer",
            company="Boena Lodges",
            title="Adrian Garcia - CIO at Boena",
            body=(
                "Chief Information Officer. Boena Lodges. Dec 2023 - Present. "
                "Singapore, Singapore. Guest Lecturer. Stanford University."
            ),
            evidence="Chief Information Officer · Singapore",
        ),
        roles=["CIO"],
        locations=["Singapore"],
        industries=[],
        company_names=[],
        existing_urls=set(),
    )

    assert rejection is None
    assert lead is not None
    assert lead.location_tier == "city_mention"


def test_rejects_company_name_misparsed_as_current_role():
    lead, rejection = validate_candidate(
        _candidate(
            name="Aik Lim Low",
            designation="CIO Academy Asia",
            company="CIO Academy Asia",
            title="Aik Lim Low - CIO Academy Asia",
            body="Experience: CIO Academy Asia · Location: Singapore",
            evidence="CIO Academy Asia · Singapore",
        ),
        roles=["CIO"],
        locations=["Singapore"],
        industries=[],
        company_names=[],
        existing_urls=set(),
    )

    assert lead is None
    assert rejection is not None
    assert rejection.reason == "role"


def test_location_tier_region_for_same_state_city():
    tier, _ = location_match_tier(
        _candidate(body="Location: Howrah, West Bengal, India · fintech", evidence=""),
        ["Kolkata"],
    )
    assert tier == "region"


def test_location_tier_fuzzy_for_near_spelling():
    tier, _ = location_match_tier(
        _candidate(body="Location: Kolkatta · fintech", evidence=""),
        ["Kolkata"],
    )
    assert tier == "fuzzy"


def test_location_tier_out_for_different_region():
    tier, _ = location_match_tier(
        _candidate(body="Location: Pune, Maharashtra, India · fintech", evidence=""),
        ["Kolkata"],
    )
    assert tier == "out"


def test_location_tier_unknown_when_no_signal():
    tier, _ = location_match_tier(
        _candidate(body="Seasoned leader in technology.", evidence="technology"),
        ["Kolkata"],
    )
    assert tier == "unknown"


def test_out_of_region_candidate_is_a_reviewable_location_rejection():
    lead, rejection = validate_candidate(
        _candidate(body="Location: Pune, Maharashtra, India · fintech", evidence=""),
        roles=["CDO", "Chief Data Officer"],
        locations=["Kolkata"],
        industries=[],
        company_names=[],
        existing_urls=set(),
    )
    assert lead is None
    assert rejection is not None
    assert rejection.reason == "location"
    assert rejection.reviewable is True
    assert rejection.location_tier == "out"


def test_region_near_match_is_accepted_and_flagged():
    lead, rejection = validate_candidate(
        _candidate(body="Location: Howrah, West Bengal, India · fintech", evidence=""),
        roles=["CDO", "Chief Data Officer"],
        locations=["Kolkata"],
        industries=[],
        company_names=[],
        existing_urls=set(),
        minimum_confidence=85,
    )
    assert rejection is None
    assert lead is not None
    assert lead.location_tier == "region"
