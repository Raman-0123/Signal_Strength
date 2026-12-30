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

## Deploy Free on Streamlit Community Cloud

Speedy Scraper runs on the **free** Streamlit Community Cloud tier with zero paid APIs or databases:

1. Push this repo to **GitHub** (make sure `exports/`, `data/`, and `.env` remain gitignored).
2. Go to [share.streamlit.io](https://share.streamlit.io) and sign in with GitHub.
3. Click **New app**, select your repo and branch (`main`), and set:
   - **Main file path:** `app.py`
   - **Python version:** `3.13` (matches `runtime.txt`)
4. Click **Deploy**. Streamlit automatically installs `requirements.txt` and `packages.txt`.

### Free Cloud Scraping Tips
- Use **`ddgs`** (DuckDuckGo / Yahoo / Brave backends) as your default search source on Cloud — it is **free, requires no API keys, and needs no browser window**.
- Cloud workers cannot open a visible Chrome window for manual CAPTCHA recovery; if a browser source is challenged, switch to `ddgs` or run the recovery step locally.
- Streamlit Cloud storage is ephemeral across restarts — **download your CSV / Excel exports** when a job finishes.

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
