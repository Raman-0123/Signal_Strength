from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path

import pandas as pd

from speedy_scraper.lead_quality import assess
from speedy_scraper.models import RejectedCandidate, ScrapeConfig, ScrapeResult, VerifiedLead

LEAD_COLUMNS = [
    "Name",
    "Designation",
    "Company",
    "Company Tier",
    "Company Followers",
    "Company Size",
    "Location",
    "Location Tier",
    "Followers",
    "Quality Flags",
    "LinkedIn ID",
    "LinkedIn URL",
    "Source",
    "Confidence",
    "Evidence",
]

REJECTION_COLUMNS = [
    "Name",
    "Designation",
    "Company",
    "LinkedIn URL",
    "Reason",
    "Reviewable",
    "Location Tier",
    "Source",
    "Evidence",
]


def with_quality(lead: VerifiedLead) -> VerifiedLead:
    """Fill quality fields for leads saved before they existed (from evidence)."""
    if lead.company_tier:
        return lead
    quality = assess(
        name=lead.name,
        designation=lead.designation,
        company=lead.company,
        # Saved evidence starts with the result headline ("Name - Title ... LinkedIn").
        title=lead.evidence[:240],
        body=lead.evidence,
    )
    return replace(
        lead,
        company=quality.company,
        company_tier=quality.company_tier,
        followers=quality.followers,
        flags=quality.flag_text,
        company_source=quality.company_source,
    )


def leads_frame(leads: list[VerifiedLead]) -> pd.DataFrame:
    leads = [with_quality(lead) for lead in leads]
    return pd.DataFrame(
        [
            {
                "Name": lead.name,
                "Designation": lead.designation,
                "Company": lead.company,
                "Company Tier": lead.company_tier,
                "Company Followers": lead.company_followers,
                "Company Size": lead.company_size,
                "Location": lead.location,
                "Location Tier": lead.location_tier,
                "Followers": lead.followers,
                "Quality Flags": lead.flags,
                "LinkedIn ID": lead.linkedin_id,
                "LinkedIn URL": lead.linkedin_url,
                "Source": lead.source,
                "Confidence": lead.confidence,
                "Evidence": lead.evidence,
            }
            for lead in leads
        ],
        columns=LEAD_COLUMNS,
    )


def rejections_frame(rejections: list[RejectedCandidate]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Name": item.name,
                "Designation": item.designation,
                "Company": item.company,
                "LinkedIn URL": item.linkedin_url,
                "Reason": item.reason,
                "Reviewable": item.reviewable,
                "Location Tier": item.location_tier,
                "Source": item.source,
                "Evidence": item.evidence,
            }
            for item in rejections
        ],
        columns=REJECTION_COLUMNS,
    )


def write_result(
    result: ScrapeResult,
    output: Path | str,
    *,
    config: ScrapeConfig | None = None,
) -> Path:
    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".csv":
        leads_frame(result.leads).to_csv(path, index=False)
        return path
    if path.suffix.lower() not in {".xlsx", ".xls"}:
        path = path.with_suffix(".xlsx")
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        leads_frame(result.leads).to_excel(writer, sheet_name="Verified Leads", index=False)
        rejections_frame(result.rejections).to_excel(writer, sheet_name="Rejected Candidates", index=False)
        pd.DataFrame([result.metrics]).to_excel(writer, sheet_name="Metrics", index=False)
        pd.DataFrame({"Query": result.queries}).to_excel(writer, sheet_name="Queries", index=False)
        if config is not None:
            rows = []
            for key, value in asdict(config).items():
                if isinstance(value, list):
                    value = "\n".join(str(item) for item in value)
                rows.append({"Parameter": key, "Committed Value": value})
            pd.DataFrame(rows).to_excel(writer, sheet_name="Filter Contract", index=False)
        if result.source_errors:
            pd.DataFrame({"Source Error": result.source_errors}).to_excel(
                writer,
                sheet_name="Source Errors",
                index=False,
            )
    return path
