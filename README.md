# Speedy Scraper [Signal Strength] 

This is a checkpointed lead-research system focused on verified LinkedIn POCs
from public search result pages. The main app can run Google Chrome, DDGS
metasearch, DuckDuckGo browser search, and Bing browser search independently.
No API key is used. The app never logs in to LinkedIn or fetches LinkedIn
profile pages directly.

## What remains active

- Streamlit UI: `streamlit run app.py`
- CLI: `speedy-scraper run --preset bengaluru_fintech_tech_cx`
- Default sources in the main UI: Google browser + DDGS metasearch
- Exports: CSV/XLSX in `exports/`

The previous large implementation was archived under
`archive/20260805_simple_rebuild/`.

## Install

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m playwright install chromium
```

No credentials or search API setup are required. Browser queries use real
result-page offsets; DDGS runs without a browser and paginates through its public
search backends. Google uses a persistent Chrome profile with a 6–9 second request
interval. CAPTCHA images load normally and the worker can wait up to 60 seconds
for you to solve a verification page before saving the failed page for an exact retry.

Python 3.11–3.13 is required. Verify the active environment with
`python --version` before starting the app.

## Run the app

```bash
streamlit run app.py
```

## Cloud Email Campaigns

The **Email Campaigns** page turns `SAFE TO CONTACT` Outreach Intelligence rows,
or a directly uploaded CSV/XLSX, into personalized Gmail messages. Campaigns have
no application-level size limit. They are paced across selected working days and
hours; when Gmail applies a provider quota, unsent recipients stay queued for a
later eligible window.

Campaign state, rendered message snapshots, suppression records, and tracking
events live in PostgreSQL. The included `render.yaml` deploys three paid services
(Streamlit, a FastAPI tracking/OAuth endpoint, and an always-on worker) plus
managed Postgres. This is what allows scheduled work to continue after the local
terminal or laptop is closed. Render free services are intentionally not used for
the worker.

For local development, run everything with one free command:

```bash
python scripts/run_email_stack.py
```

This bootstraps `.env` (auto-generating a `TOKEN_ENCRYPTION_KEY`), applies
migrations, and starts the FastAPI tracking/OAuth server (:8000), the durable
worker, and the Streamlit UI (:8501) together, shutting them all down on Ctrl+C.
If [`cloudflared`](https://github.com/cloudflare/cloudflared) is installed
(`brew install cloudflared`), it also opens a **free** quick tunnel and points
`PUBLIC_API_URL` at the resulting `https://*.trycloudflare.com` address, so open
and click tracking work for real recipients at no cost. Pass `--no-tunnel` to
stay local-only (tracking then only registers opens on this machine). Gmail
OAuth stays on `http://127.0.0.1:8000`, so register only that localhost redirect
with Google. Add your `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` to `.env` before
connecting Gmail.

The quick-tunnel URL changes each run, so it suits active local sending. For
durable scheduling that continues after your laptop is closed, deploy with a free
always-on host (e.g. Neon free Postgres as `DATABASE_URL` plus a Fly.io worker),
using `render.yaml` as the service template. Or start the processes manually:

```bash
alembic upgrade head
uvicorn speedy_scraper.campaign_api:app --reload --port 8000
python -m speedy_scraper.campaign_worker --poll-seconds 5
streamlit run app.py
```

The campaign scheduler also supports a **warmup ramp** (Schedule tab): start at a
low daily volume and increase it each sending day up to the daily target, which
protects deliverability on newer Gmail accounts. The Monitor tab's **Tracking**
sub-tab shows per-recipient opens (including repeat-open counts) and exactly
which links each recipient clicked.

Create a Google OAuth web client whose callback is
`http://127.0.0.1:8000/oauth/gmail/callback` locally and the Render API callback
in production. The Gmail account grants send and read-only scopes; credentials
are encrypted before being stored. Never commit real values from `.env.example`.

Open tracking is explicitly labelled **estimated** because mail clients can
block or prefetch pixels. `SENT` means Gmail accepted the API request, not that
the recipient server guaranteed delivery. Every message includes visible and
one-click unsubscribe controls, and suppression is checked again immediately
before sending.

The main page keeps the search brief intentionally small:

- target roles/personas;
- target locations;
- optional target companies and a strict current-company match;
- optional industry evidence terms;
- explicit Google, DDGS, DuckDuckGo-browser, and Bing-browser provider choices;
- a lead target up to 500 and one to five result pages per query;
- optional required/excluded evidence terms and two-engine corroboration;
- prior CSV/XLSX exports or a public Google Sheet tab for URL deduplication.

The main harvest runs outside the Streamlit request in a background process.
It checkpoints after every public search and every candidate verification, so
closing the browser does not stop it. Paused, failed, or stale workers can be
relaunched from the operations ledger without repeating completed work. Job
state and exports live under `exports/jobs/lead_harvest/`.

The Streamlit sidebar has a separate generic URL-ingestion page:

- **URL People LinkedIn Finder**
- Local route: `http://localhost:8501/URL_LinkedIn_Finder`
- Paste any public event/speaker/team/people-list URL
- Click **Start URL People Job**
- Use **Stop after current person** and **Resume from checkpoint** at any time

It auto-detects embedded `speakers`/`people`/`participants` JSON,
JSON-LD `Person` records, and visible personal LinkedIn profile links. It
exports `Name`, `Designation`, `Company`, `Country`, `LinkedIn ID`,
`LinkedIn URL`, `Match Status`, `Confidence`, `Match Evidence`, and `Source URL`.
The extracted list is saved immediately, then enrichment is checkpointed after
each person under `exports/jobs/url_people/`. Closing the page does not stop the
background worker.

The sidebar's **Google AI POC Finder** (`http://localhost:8501/Google_AI_POC_Finder`)
types `<company> <role> <location>` into Google AI Mode (e.g. `TTK Prestige Ltd senior
marketing lead bangalore`), reads the people in the answer, matches each one to their
LinkedIn link by name (or runs follow-up LinkedIn searches), and exports Name,
Designation, Company, LinkedIn, Email and Phone. Email/phone need a ContactOut API key
(`CONTACTOUT_API_KEY` or the Options field). Jobs live under `exports/jobs/ai_pocs/`.

The older `site:`-query finder is kept as **Classic POC Finder**
(`http://localhost:8501/Classic_POC_Finder`). Enter company names and
designations one per line. It searches each exact company-role pair, exports only
evidence-backed personal LinkedIn profiles, and supports the same Stop/Resume
workflow. Its checkpoints live under `exports/jobs/company_pocs/`.

### Singapore FinTech Festival speaker workflow

For the 2026 Singapore FinTech Festival speakers page, use the **URL People
LinkedIn Finder** with:

```text
https://www.fintechfestival.sg/speakers
```

Use Google browser plus DDGS (and Bing browser if Google is challenged). The
page currently exposes a paginated **Load more** link; the URL workflow detects
that pagination, collects every speaker batch, deduplicates the people, and then
searches public result pages for personal LinkedIn `/in/` URLs. It does not log
in to LinkedIn or scrape private profile content.

The query templates and match rules live in
`speedy_scraper/event_speakers.py` (`speaker_queries`, `choose_speaker_match`).
The URL/page controls live in `pages/1_URL_LinkedIn_Finder.py`, and the
checkpointed worker is `speedy_scraper/url_people_job.py`.

Company/role matching is candidate-scoped: a company or designation mentioned
only in a related-result snippet does not count. Expanded roles preserve their
function and seniority (for example, `VP Customer Success` does not match a CX
manager, and `Chief Data Officer` does not match `Chief Digital Officer`).

Any selected provider can fail or present a verification page without silently
changing the provider list. Other explicitly selected providers continue, and the
page cursor is saved after every search unit for exact retry.

## Run from CLI

```bash
speedy-scraper run \
  --preset bengaluru_fintech_tech_cx \
  --target 150 \
  --output exports/bengaluru_fintech_leads.xlsx
```

To use a YAML job:

```yaml
preset: bengaluru_fintech_tech_cx
target_count: 150
business_model: Any
sources: [ddgs]
require_target_company: true
minimum_confidence: 85
minimum_sources: 1
max_queries: 90
max_results_per_query: 30
max_pages_per_query: 3
source_failure_limit: 3
candidate_pool_multiplier: 4
```

```bash
speedy-scraper run --config job.yaml --output exports/leads.xlsx
```

## Validation

A row counts toward the target only when the scraper has:

- a clean personal LinkedIn `/in/` URL;
- a clean person name;
- a non-junk designation and company;
- selected role evidence;
- selected target-company evidence when hard company filtering is enabled;
- selected location evidence;
- selected industry evidence;
- every required evidence term and no excluded evidence term;
- the selected source-count and confidence thresholds.

Rejected candidates carry a reason code. The audit workbook contains verified
leads, rejected candidates, metrics, the exact query plan, the committed filter
contract, and any source errors.
