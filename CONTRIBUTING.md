# Contributing to Speedy Scraper

Thank you for contributing!

## Development Setup

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"
playwright install chromium
```

## Checks Before Opening a PR

```bash
ruff check .
mypy speedy_scraper
pytest
```

## Guidelines

- Never commit generated files (`exports/`, `data/`, browser profiles, `.DS_Store`, or local spreadsheets).
- Keep configuration schemas generic and documented — put personal target lists in local, untracked inputs.
- Add or update tests in `tests/` for any behavioral change.
- Keep commits focused and descriptive.
