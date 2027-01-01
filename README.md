# Top4 Leads — Web3 Funding Lead Cleaning & Verification Toolkit

**Live page:** [https://rogzd7dev.github.io/top4-leads/](https://rogzd7dev.github.io/top4-leads/) (pricing and Base Network USDC payment details)

A pure-Python (standard library only) toolkit that takes a raw list of newly
funded Web3 projects and turns it into a verified, graded lead pack: public
HTTP liveness checks, public contact extraction, de-duplication, and a
three-layer L1/L2/L3 grading with ready-to-sell sample/paid pack splits.

No paid APIs, no third-party dependencies, no logins. It only visits URLs
given in the input list, plus same-domain contact pages linked directly from
a project's homepage (one level deep). Requests are serial with a polite
delay and an honestly identifying user agent.

## Contents

| File | Purpose |
| --- | --- |
| `clean_leads.py` | Main pipeline: liveness checks, contact extraction, de-dup, L1/L2/L3 grading, exports |
| `enrich.py` | Optional cross-checks against the DefiLlama and GitHub public APIs (trace-only, never changes grades) |
| `split_tracks.py` | Split a cleaned CSV into per-track packs |
| `preview.py` | Render a self-contained static HTML sample page from a cleaned CSV |
| `tests/` | Unit tests (local fixtures/mocks only, no real network) |
| `site/` | Product landing page (static HTML) |

## Quick start

```bash
python3 clean_leads.py leads.csv --out-dir out
python3 clean_leads.py leads.json --out-dir out --delay 1.0 --timeout 10 --retries 2

# optional cross-check columns (DefiLlama protocol registry + GitHub commits in the last 7 days)
python3 clean_leads.py leads.csv --out-dir out --enrich

# split a cleaned file into per-track packs
python3 split_tracks.py out/cleaned.csv --out-dir packs

# build a static HTML sample page
python3 preview.py out/free_sample_10.csv --out preview.html
```

Requires Python 3.12+. No installation step and no dependencies.

## Input format

UTF-8 CSV or JSON (a JSON array of objects, or `{"leads": [...]}`). The accepted
field names are listed in `FIELD_ALIASES` in `clean_leads.py`; missing fields
are tolerated, and an input in which no row has a recognized name or website is
refused. Recognized fields include
project name, track/sector, round, website, public X, public Telegram and
funding-source URL(s). URL fields may contain several URLs separated by
semicolons or whitespace; each is checked and traced individually. Funding
sources may also be given as separate primary/supplementary columns, which are
unioned.

## Grading

Each layer has three states — pass / unverified / fail — and every verdict
carries its evidence and fetch timestamp.

- **L1** — the website returns HTTP 200 and at least one funding source is
  reachable. Website fetches are tiered: certainly dead (HTTP 404/410, DNS
  still failing after retries, syntactically invalid address) vs.
  blocked/unverified (HTTP 403, timeouts and other transport errors — never
  counted as dead). Token-issuance status is marked only on strong evidence
  (contract address format, market/DEX links, explicit "no token yet"
  wording); otherwise it stays unverified.
- **L2** — public activity within the last 7 days, proven only by structured
  dates on public pages (`<time datetime>`, published or modified dates in
  `<meta>` tags, JSON-LD `datePublished` or `dateModified`). Dates in the
  future are ignored. No verifiable date means "unverified — manual
  review", never a guess.
- **L3** — a public BD contact point exists: a mailto / X / Telegram link on
  the site's public pages (homepage plus its directly linked contact pages),
  or a list-provided public X/TG link that passes its liveness check. X and
  Telegram links found on a page pass a strict check: the host must be
  x.com, twitter.com, t.me or telegram.me (or a subdomain), and the link must
  name an account, so share buttons do not count.

Overall grade: **A** = L1+L3 pass and L2 pass; **B** = L1+L3 pass, L2 not
passed; **C** = other surviving rows; **D** = certainly dead websites
(excluded from all packs). De-duplication groups by normalized website domain
+ project name and keeps the most complete row, tracing merged row numbers.

## Outputs (`--out-dir`)

- `cleaned.csv` — full results (original fields plus per-URL statuses, final
  URLs, contacts, token status, L1/L2/L3 verdicts and notes, grade, fetch
  time, merged row numbers)
- `report.md` — human-readable report sorted by grade
- `free_sample_10.csv` — the first 10 surviving leads (sample pack)
- `paid_pack_40.csv` — the next 40 (paid pack)

`split_tracks.py` groups a cleaned CSV by track (track names are normalized
by removing all whitespace for grouping) and writes the same four files per
track. A CSV cell that a spreadsheet would run as a formula (it starts with
`=`, `+`, `-` or `@`) is written with a leading apostrophe. `preview.py` renders any cleaned subset into a single self-contained
HTML page (inline CSS, no external resources, all text HTML-escaped).

## Tests

```bash
python3 -m unittest discover -s tests
```

51 tests, all against local fixtures and mocks.

## License

MIT License. Copyright (c) 2026 Contributors.

See [LICENSE](LICENSE) for the full license text.

## Links & Contact

- **Hosted Cloud Actors (Apify Store)**: https://apify.com/bespoken
- **Updates & Direct Contact (X)**: https://x.com/amberintel
- **GitHub Profile**: https://github.com/rogzd7dev
