# Speedy Scraper

[![CI](https://github.com/OWNER/Speedy-Scraper/actions/workflows/ci.yml/badge.svg)](https://github.com/OWNER/Speedy-Scraper/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-1f883d.svg)](LICENSE)

Multi-source public-search lead & POC finder with LinkedIn URL verification, background job checkpointing, deduplication, and clean CSV/Excel exports.

> **No static data committed.** Job runs, browser profiles, caches, and exported spreadsheets stay strictly local (gitignored under `exports/` and `data/`).

---

## Features

- **Public Lead Finder (`app.py`)** — Discover decision-makers by role, location, industry, and optional company filters across multiple public search providers with confidence scoring.
- **URL → LinkedIn Finder (`pages/1_URL_LinkedIn_Finder.py`)** — Extract people from event/speaker/team directory URLs (including paginated pages) and match them to verified personal LinkedIn profiles.
- **Google AI POC Finder (`pages/2_Google_AI_POC_Finder.py`)** — Run natural-language or templated POC queries, inspect Google AI answers, and verify candidates against LinkedIn headlines, roles, companies, and locations.
- **Outreach Intelligence (`pages/3_Outreach_Intelligence.py`)** — Deduplicate new prospects against prior CSV/XLSX/Google Sheet outreach history with fuzzy matching, status mapping, and a human-in-the-loop review queue.
- **Classic POC Finder (`pages/4_Classic_POC_Finder.py`)** — Targeted `site:linkedin.com/in` company + designation search with company aliases, look-alike exclusions, provider fallback, and reviewable near-matches.
- **Resilient background workers** — Checkpoint/resume support, safe stop signals, live heartbeat tracking, and per-provider health telemetry.

---

## Quick Start

### 1. Install

```bash
git clone https://github.com/OWNER/Speedy-Scraper.git
cd Speedy-Scraper

python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
playwright install chromium
```

### 2. Run the Streamlit app

```bash
streamlit run app.py
```

The app opens at `http://localhost:8501` with sidebar navigation across all five tools.

### 3. Optional CLI

```bash
speedy-scraper --help
```

---

## Project Structure

```text
Speedy-Scraper/
├── app.py                              # Main Streamlit entry point (Public Lead Finder)
├── pages/
│   ├── 1_URL_LinkedIn_Finder.py        # Event/page speaker → LinkedIn matcher
│   ├── 2_Google_AI_POC_Finder.py       # AI-assisted POC discovery & verification
│   ├── 3_Outreach_Intelligence.py      # History deduplication & review workflow
│   └── 4_Classic_POC_Finder.py         # Targeted site: company + role finder
├── config/
│   ├── catalog.yaml                    # Search presets & source defaults
│   ├── company_profiles.yaml           # Optional company alias / exclusion rules
│   ├── known_companies.yaml            # Optional known-enterprise list
│   ├── location_taxonomy.yaml          # City / region normalization rules
│   └── role_taxonomy.yaml              # Role synonyms & function families
├── docs/
│   └── xray_queries.md                 # Reference X-Ray query patterns
├── speedy_scraper/                     # Core library & background worker modules
├── tests/                              # Unit & Streamlit AppTest suite
├── .github/workflows/ci.yml            # Ruff, mypy, and pytest CI
├── .streamlit/config.toml              # Light GitHub-inspired theme
├── pyproject.toml
├── requirements.txt
├── CONTRIBUTING.md
└── LICENSE
```

---

## Configuration

All search taxonomies live in `config/` as plain YAML files:

| File | Purpose |
| --- | --- |
| `config/role_taxonomy.yaml` | Role names, synonyms, seniority, and function families |
| `config/location_taxonomy.yaml` | City/region aliases and canonical names |
| `config/company_profiles.yaml` | Optional employer aliases, look-alike exclusions, and company-specific title conventions |
| `config/known_companies.yaml` | Optional list used to flag known enterprises |
| `config/catalog.yaml` | Default source parameters and optional search presets |

Runtime outputs are written locally to `exports/jobs/` and are ignored by Git.

---

## Testing & Linting

```bash
ruff check .
mypy speedy_scraper
pytest
```

---

## Responsible Use

Use Speedy Scraper only with publicly available information and in compliance with applicable laws, terms of service, and outreach regulations. The tool uses conservative request pacing and supports manual browser challenge recovery rather than bypassing access controls.

---

## License

MIT — see [LICENSE](LICENSE).

## Hosted browsers and background jobs

Chromium needs both its browser download and Linux shared libraries. The Docker
build installs both with `python -m playwright install --with-deps chromium`,
then actually launches Chromium to catch installation problems before deployment.
Codespaces runs the same installation and launch check on container creation.
For an existing Codespace, run `sh scripts/setup_codespaces.sh` once, or rebuild it.

### Render

1. Push these files to your GitHub repository.
2. In Render, select **New → Blueprint**, connect the repository, and use `render.yaml`.
3. Review the cost before creating the service: this blueprint requests a **paid
   Standard web service** and a **1 GB persistent disk**. It does not deploy for free.
4. After deployment, open the app URL and start a small browser search. The health
   endpoint is `/_stcore/health`; deployment logs include the Chromium launch check.

The Streamlit app already starts detached job subprocesses. They continue when
you close your browser tab, provided the server remains running. Deploy the app
and workers together as this single service; there is no separate queue consumer
for a Render Background Worker service. The disk at `/app/exports` preserves job
checkpoints, logs, and exports. Browser cookies under `/app/data` are disposable.
After a server restart or redeploy, use the app's Resume/Retry controls for
interrupted jobs; they are **not automatically restarted**. Keep one instance
because job state and process IDs are local to that instance.

Render's free services [sleep after 15 minutes without inbound traffic and lose
local files on restart](https://render.com/docs/free). They cannot provide permanent
background scraping or persistent checkpoints. For a free preview only, change
`plan` to `free` and remove the `disk` block, then download results before leaving.

### Run the same deployment locally

```bash
docker build -t speedy-scraper .
docker run -d --name speedy-scraper --restart unless-stopped \
  -p 8501:8501 -v speedy-exports:/app/exports speedy-scraper
```

Open `http://localhost:8501`. Docker must remain running for background jobs.
`SPEEDY_HEADLESS=1` is set in the image; Render, Codespaces, and Linux hosts without
a display also enforce headless mode, including retries of older saved jobs.

Browser installation does not guarantee search-provider access. Google and other
providers can still return challenges, rate limits, or empty results. Google AI
Mode requires Google access and cannot be replaced by DDGS while preserving AI
answers. Use another provider in the Lead/Classic finder or local manual recovery
when Google blocks a hosted request. Missing libraries are reported separately
from actual challenges.
