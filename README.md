# CopyCongress

Self-hosted insider + congressional trade tracker. Python 3.9+, stdlib only.

Live site: GitHub Pages serves `docs/`. A daily GitHub Action (`.github/workflows/update.yml`)
pulls new filings, commits `data/trades.db`, and exports `docs/data/*.json`.

## From your phone
GitHub app → this repo → Actions → **Update data** → Run workflow (set `days`, e.g. 5 for a backfill).

## Secrets (Settings → Secrets and variables → Actions)
- `SEC_USER_AGENT`: e.g. `Your Name you@email.com` (SEC asks for a contact; strongly recommended)
- `CONGRESS_API_URL`: optional; any JSON API returning `politician, chamber, ticker, type,
  amountMin, amountMax, transactionDate, disclosureDate` (e.g. Eulerpool free tier, key in URL)

## Run locally
```
python ingest.py insiders --days 2 && python ingest.py house-index && python ingest.py export
python -m http.server -d docs     # http://localhost:8000
```

## Next steps
- Parse House PTR PDFs + Senate eFD to drop the third-party congress dependency
- Price data for performance since each trade
- Per-politician pages, alerts, MCP server
