# Apify Pay-Per-Event Actor Fleet (Bet S4)

Five ToS-clean, deterministic Apify Actors built on official public APIs or pure local computation. Each one runs three ways: on Apify (SDK runtime with Pay-Per-Event charging), as a CLI, or as a Python library, so everything can be tested locally for $0.

| # | Actor | What it does | PPE event | Price |
|---|---|---|---|---|
| 01 | `transcript-quote-to-edl` | Verifies LLM quotes against a timestamped transcript; exact spans get source-true timecodes + CMX3600 / CSV EDL; paraphrased, spliced or hallucinated quotes abstain with no timecode | `verified_transcript_export` | $0.50 per export |
| 02 | `ats-jobs-unified-feed` | Greenhouse + Lever + Ashby + Workable public job-board JSON to one deduplicated schema with USD salary band and workplace type | `normalized_job_record` | $1.50 / 1,000 |
| 03 | `sec-edgar-filing-diff` | SEC EDGAR XBRL metric deltas, restated prior-period values, 8-K 4.02 / 4.01 / amendment signals | `issuer_filing_diff` | $0.05 per issuer |
| 04 | `fda-nhtsa-recall-sentinel` | openFDA food / drug / device enforcement + NHTSA vehicle recalls to severity-ranked alerts with lot / UPC / NDC codes and a Markdown digest | `recall_safety_alert` | $2.00 / 1,000 |
| 05 | `n8n-structured-output-healer` | Deterministic LLM JSON repair + JSON Schema validation, rejects missing required fields, emits an n8n Code node (JS port, parity tested) + 5 replay fixtures | `structured_output_heal`, `n8n_replay_pack` | $5 / 1,000, $0.25 per pack |

## Layout (per Actor)

```
NN-actor-name/
  .actor/actor.json            Actor spec (name, title, description, storages)
  .actor/input_schema.json     Apify input UI + validation
  .actor/dataset_schema.json   Output fields + Console table views
  .actor/pay_per_event.json    PPE events and prices (local test pricing + Console setup reference)
  Dockerfile                   apify/actor-python:3.12, CMD python3 -m src
  requirements.txt             apify SDK only (engines are stdlib-only)
  README.md                    Apify Store SEO + Apify MCP agent discovery
  src/main.py                  engine + Apify runtime + CLI
  src/__main__.py              Apify runtime on platform, CLI elsewhere
  fixtures/                    sample inputs + recorded live API replays (02, 03, 04)
```

## Test

```bash
../bet_a_verifiedfix/.venv/bin/pytest tests/ -q          # live smoke checks, auto replay fallback
FLEET_OFFLINE=1 ../bet_a_verifiedfix/.venv/bin/pytest tests/ -q   # force replay fixtures
```

`tests/live_smoke_modes.json` records whether each smoke check ran `live` or `replay`.

Real Apify SDK check (isolated venv, real `Actor.charge`, PPE prices from each `pay_per_event.json`, max-charge caps):

```bash
python3 -m venv /tmp/apify_sdk_venv && /tmp/apify_sdk_venv/bin/pip install "apify>=2.7,<4"
/tmp/apify_sdk_venv/bin/python scripts/real_sdk_smoke.py
```

Refresh replay fixtures from the live APIs: `python scripts/refresh_fixtures.py`.

## Publish

```bash
apify login            # or export APIFY_TOKEN
./publish_all_apify.sh # test gate, stage, apify push x5, print PPE pricing checklist
```

Then set each Actor's Pay-Per-Event prices in Console > Publication > Monetization (the script prints the exact table).

## Compliance notes

- 02, 03, 04 call only official, public, unauthenticated JSON APIs; no HTML scraping, logins or anti-bot evasion.
- SEC requests carry a descriptive User-Agent with contact email and are rate limited below 10 req/s.
- openFDA data is labeled unvalidated per its terms; Actor 04 surfaces that disclaimer in `SUMMARY`.
- 01 and 05 never call the network or an LLM.
