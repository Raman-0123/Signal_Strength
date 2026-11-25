# LinkedIn X-ray cheat-sheet — finding POCs, not jobs

A quick reference for hand-typed Google searches that return **people (profiles / POCs)**
rather than job posts or company directory pages.

## The one rule that fixes everything

```
site:linkedin.com/in/
```

This restricts Google to LinkedIn **personal profile** URLs. Job posts live under
`/jobs/` and companies under `/company/`, so they **cannot appear** in the results.

That is why a plain keyword search like the one below pulls job pages — it has no path
filter, so Google matches the role title and the location string against `/jobs/`
listings:

```
LinkedIn "Brand Director" "Greater Kolkata Area"      ← returns /jobs/ pages ✗
```

Fix it by scoping to profiles:

```
site:linkedin.com/in/ ("Brand Director" OR "Head of Brand") "Kolkata"   ← returns people ✓
```

## Do NOT add `-jobs` / `-recruiter` to a `site:.../in/` query

Once you write `site:linkedin.com/in/`, job and company pages are already gone. Adding
`-jobs -careers -recruiter` there does **not** remove job listings — it only removes
**profiles whose text mentions those words**, which can throw away real POCs (a marketing
leader whose headline says "we're hiring", for example). So keep `site:.../in/` queries
clean.

`-recruiter` is useful only when you deliberately want to filter out recruiters' *own
profiles* — and even then it costs you any POC who mentions recruiting. Use sparingly:

```
# optional: skip recruiter profiles themselves (may drop some real POCs)
site:linkedin.com/in/ "Head of Marketing" "Kolkata" -recruiter
```

## One query per location (location-segregated) — the fast, precise shape

Fire **one** OR-grouped query per location instead of many narrow ones. This is both
faster (the throttled browser makes ~15x fewer requests) and more precise (the structured
location label keeps results in-region). This is exactly what the generator now emits by
default.

Template:
```
site:linkedin.com/in/ ( <title> OR <title> OR ... ) ( "<City, State, Country>" OR "Greater <City> Area" )
```

Concrete, per Indian metro (swap the title group for your role):
```
# Kolkata
site:linkedin.com/in/ ("Brand Director" OR "Head of Brand" OR "Head of Brand Marketing" OR "Brand Lead") ("Kolkata, West Bengal, India" OR "Greater Kolkata Area")

# Mumbai
site:linkedin.com/in/ ("Brand Director" OR "Head of Brand" OR "Head of Brand Marketing" OR "Brand Lead") ("Mumbai, Maharashtra, India" OR "Greater Mumbai Area")

# Bengaluru
site:linkedin.com/in/ ("Brand Director" OR "Head of Brand" OR "Head of Brand Marketing" OR "Brand Lead") ("Bengaluru, Karnataka, India" OR "Greater Bengaluru Area")

# Delhi NCR
site:linkedin.com/in/ ("Brand Director" OR "Head of Brand" OR "Head of Brand Marketing" OR "Brand Lead") ("New Delhi, Delhi, India" OR "Delhi, India")
```

## Other useful patterns

```
# POC at a specific company  (anchor the company name — highest signal)
site:linkedin.com/in/ "Jupiter" ("Marketing Director" OR "Head of Marketing") "India"

# Country-subdomain variant  (stronger for India-based profiles)
site:in.linkedin.com/in/ ("Brand Director" OR "Head of Brand") "Kolkata, West Bengal, India"
```

## The soft-hint form (no `site:`) — the only time you DO add `-jobs`

If you intentionally search *without* the path filter (some engines return zero results
for `site:linkedin.com/in/`), job pages come back — so there you *do* need the excludes:

```
LinkedIn ("Brand Director" OR "Head of Brand") "Kolkata" -jobs -careers
```

This is exactly what the scraper's discovery pipeline does automatically: it emits the
strict `site:linkedin.com/in` form, and for weaker providers (DuckDuckGo, Bing) it relaxes
that to the soft `LinkedIn` hint **and keeps the `-jobs -careers -recruitment` excludes**
(see `speedy_scraper/query.py` and `sources.portable_query`).

## Tips that materially improve POC hit-rate

- **OR-group title variants.** Roles are spelled many ways (Director vs Head vs VP). An
  `("A" OR "B" OR "C")` group catches all of them in **one** search instead of several.
- **Use the structured location label for precision, not the bare city.** Prefer
  `("Kolkata, West Bengal, India" OR "Greater Kolkata Area")` over bare `"Kolkata"`. The
  structured labels are LinkedIn's current-location field, so they keep results in-region;
  bare `"Kolkata"` also matches people who merely studied or once worked there — the main
  cause of irrelevant POCs. If you are getting too *few* results for a city, add the bare
  token back as one more OR term to trade precision for recall.
- **Anchor the company when you know it.** Adding `"Jupiter"` / `"Niyo"` / `"Fi Money"`
  ranks the actual POCs far higher than a role+location sweep alone.
- **Quote multi-word titles and locations** so Google treats them as exact phrases.
- **Some cities lack a structured label in the taxonomy** (e.g. Delhi). For those, the
  generator falls back to the bare token; add a precise form manually
  (`"New Delhi, Delhi, India"`) if you need tighter matching.

## How location precision is handled now (graded tiers, not a hard filter)

The query intentionally casts a wide net (precise label **+ bare city + state**, e.g.
`("Kolkata, West Bengal, India" OR "Greater Kolkata Area" OR Kolkata OR "West Bengal")`).
Precision is restored **after** the search, by grading each candidate's location into a
tier instead of a yes/no filter:

| Tier | Meaning | Discovery (Lead Finder) | POC Finder |
|------|---------|-------------------------|------------|
| `exact` | Current-location label matches | accepted | accepted |
| `fuzzy` | Near spelling (`Kolkatta`) | accepted | accepted |
| `region` | Same state (`Howrah`, `West Bengal`) | accepted | accepted |
| `city_mention` | City in prose, current location unclear | accepted | accepted |
| `unknown` | No location signal | accepted | accepted |
| `out` | Current location is a different region | **review** (kept, flagged) | accepted & flagged `Outside …`; `review` only in strict mode |

Every accepted lead carries a **Location Tier** column so you can sort precise → loose, and
`out` people in discovery land in a **"Location review"** table instead of being dropped.
Common alternate city names (Calcutta, Bombay, Madras) are now taxonomy variants, so they
match exactly. To tighten precision, sort/filter by Location Tier; to widen, nothing to do —
near tiers are already kept.
```
