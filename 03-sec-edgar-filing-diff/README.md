# SEC EDGAR Filing Diff: XBRL Financial Deltas, Restatement Detector and 8-K Signals

Monitor public companies straight from the **official SEC EDGAR APIs**. For each ticker or CIK you get **latest vs prior-period revenue, net income, operating cash flow, cash, total assets and shares outstanding** with absolute and percent deltas, a list of **restated prior-period values** (the same XBRL concept and period reported with a different number in a later filing), and filing signals such as **8-K Item 4.02 non-reliance**, Item 4.01 auditor changes and amended 10-K/A or 10-Q/A reports.

Built for investors, equity research, forensic accountants, credit and risk teams, compliance monitoring, fintech apps and AI finance agents.

## What does SEC EDGAR Filing Diff do?

1. **Resolves issuers** from tickers (via SEC `company_tickers.json`) or CIKs in any format (`320193`, `CIK0000320193`).
2. **Reads XBRL company facts** from `data.sec.gov/api/xbrl/companyfacts/CIK##########.json` and filing history from `data.sec.gov/submissions/CIK##########.json`.
3. **Computes headline metric deltas**: annual year over year, quarterly year over year and quarter over quarter for flow metrics; prior reported date and year over year for balance sheet metrics. Values are "as currently reported" (latest filing wins), so comparatives already include any restatement.
4. **Detects restated values**: for every concept + unit + period, compares the value in the original filing with later filings. Changes above your tolerance (default 1%) are listed with original vs latest value, filings, accession numbers and percent change; smaller rounding / precision revisions are counted separately.
5. **Flags filing signals** in your window: `NON_RELIANCE_8K_ITEM_4_02`, `AUDITOR_CHANGE_8K_ITEM_4_01`, `AMENDED_PERIODIC_REPORT`, `TRACKED_METRIC_PRIOR_PERIOD_RESTATED`, `XBRL_PRIOR_PERIOD_VALUE_REVISED`, `EARNINGS_RELEASE_8K_ITEM_2_02`, each with direct EDGAR document links.

## Why use it?

- **Official, free source data**: SEC EDGAR APIs only, with a declared User-Agent and client-side rate limiting well under SEC's 10 requests per second fair-access policy.
- **Restatements are hard to see**: they hide inside comparative columns of later filings. This Actor surfaces them as structured rows.
- **Deterministic math**: every delta is `current.val - prior.val` with both facts (period, form, filed date, accession) attached for audit.
- **Agent-ready**: one compact JSON record per issuer with a `signals` array an agent can branch on.

## How to use

1. Enter tickers or CIKs in **Issuers**.
2. Optionally adjust the restatement lookback (years), minor-revision tolerance and filing-signal window.
3. Run, then export JSON / CSV / Excel or call it from the API, a schedule or an AI agent.

## Input

| Field | Type | Description |
|---|---|---|
| `issuers` | array | Required. Tickers (`AAPL`) or CIKs (`320193`, `CIK0000320193`). |
| `lookback_years` | integer | Restatement scan window by period end (default 3). |
| `restatement_tolerance_pct` | string | Revisions below this percent count as minor (default `1.0`). |
| `scan_all_concepts` | boolean | Scan every us-gaap / dei concept (default) or only the headline metrics. |
| `max_restatements` | integer | Max restated values listed per issuer (default 50). |
| `include_filings` | boolean | Include 8-K and amendment signals (default true). |
| `recent_filings_days` | integer | Signal window in days (default 365). |
| `as_of_date` | string | `YYYY-MM-DD` anchor for reproducible backtests. |
| `user_agent` | string | Your own SEC User-Agent with contact email (optional). |

```json
{"issuers": ["AAPL", "MSFT", "CIK0001318605"], "lookback_years": 3}
```

## Output

```json
{
  "cik": "0000320193",
  "entity_name": "Apple Inc.",
  "tickers": ["AAPL"],
  "metrics": {
    "revenue": {
      "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
      "unit": "USD",
      "latest": {"start": "2025-09-28", "end": "2026-09-26", "val": 478834000000, "form": "10-K", "filed": "2026-11-03", "period": "annual"},
      "comparisons": [
        {"basis": "annual_year_over_year", "current": {"end": "2026-09-26", "val": 478834000000}, "prior": {"end": "2025-09-27", "val": 416161000000}, "delta": 62673000000, "delta_pct": 15.06}
      ]
    },
    "shares_outstanding": {"concept": "dei:EntityCommonStockSharesOutstanding", "latest": {"end": "2026-10-23", "val": 14532182000}}
  },
  "restatements": [
    {"concept": "us-gaap:OtherAssetsMiscellaneousNoncurrent", "period_end": "2025-09-27", "original_val": 62950000000, "original_filed": "2025-10-31", "restated_val": 51857000000, "restated_filed": "2026-11-03", "delta_pct": -17.6219, "classification": "RESTATED_OR_RECLASSIFIED"}
  ],
  "restatement_count": 5,
  "minor_revisions_below_tolerance": 13,
  "recent_8k": [{"form": "8-K", "filed": "2026-11-02", "items": ["2.02", "9.01"], "item_descriptions": ["Results of Operations and Financial Condition", "Financial Statements and Exhibits"], "url": "https://www.sec.gov/Archives/edgar/data/320193/000032019326000024/aapl-20261102.htm"}],
  "signals": ["XBRL_PRIOR_PERIOD_VALUE_REVISED", "EARNINGS_RELEASE_8K_ITEM_2_02"]
}
```

Real output for Apple as of 2026-12-12, trimmed for length. Run the Actor for current figures.

## Pricing

Pay-Per-Event:

| Event | Price | When |
|---|---|---|
| `issuer_filing_diff` | $0.05 per issuer | Each issuer successfully processed. |

Unknown tickers and issuers without XBRL data are not charged. Watching the 30 Dow components daily costs $1.50 per run.

## MCP and AI agents

Give your finance agent a verified EDGAR tool through the **Apify MCP server**:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com/?actors=__APIFY_USERNAME__/sec-edgar-filing-diff",
      "headers": {"Authorization": "Bearer YOUR_APIFY_TOKEN"}
    }
  }
}
```

Example agent tasks: "Did any of my 40 holdings restate prior revenue or file an 8-K 4.02 this year?", "Compare Apple and Microsoft revenue growth YoY with sources", "Alert me when a portfolio company files an amended 10-K". Every number comes with its filing accession so the agent can cite it.

## Run locally (free)

```bash
echo '{"issuers": ["AAPL"]}' > in.json
python src/main.py --input in.json --out aapl.json
```

## FAQ

**Is a "restatement" here always an accounting restatement?** No. A changed prior-period value can be a true restatement, a reclassification, or a change in presentation. That is why rows are labeled `RESTATED_OR_RECLASSIFIED`; pair them with `NON_RELIANCE_8K_ITEM_4_02` and amended filings for the strongest signal.

**Why doesn't Q4 have a quarterly delta?** Many filers report Q4 only inside the annual 10-K, so EDGAR has no standalone Q4 fact. Annual comparisons cover it.

**Foreign private issuers (20-F, IFRS)?** Headline metrics use us-gaap and dei taxonomies; IFRS concepts are scanned for restatements when `scan_all_concepts` is on, but metric mapping is US GAAP first.

**Does it respect SEC rate limits?** Yes: a descriptive User-Agent with contact email, sequential requests with a minimum interval, and exponential backoff on 429 / 5xx.

**Is this investment advice?** No. It is structured public data for your own analysis.

## Limitations

- XBRL quality depends on each filer's tagging; unusual custom concepts are not mapped to headline metrics.
- Only filings in the SEC submissions "recent" block (about the latest 1,000) are scanned for signals.
