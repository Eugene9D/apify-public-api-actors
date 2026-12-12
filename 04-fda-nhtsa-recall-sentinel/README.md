# FDA + NHTSA Recall Sentinel: openFDA Enforcement and Vehicle Recall Alerts API

One feed for **FDA food, drug and medical device recalls** and **NHTSA vehicle safety recalls**, normalized into deterministic alerts with **severity (CRITICAL / HIGH / MODERATE / LOW)**, FDA Class I / II / III, recalling firm, product, reason, **lot codes, UPC and NDC codes, expiration dates**, distribution, ISO dates, a source link and a ready-to-post **Markdown alert**. Data comes only from the official **openFDA** and **NHTSA** public APIs.

Built for food safety and quality teams, pharmacies, retailers and grocers, marketplaces checking listings, insurers, fleets and dealerships, product liability lawyers, journalists and AI compliance agents.

## What does Recall Sentinel do?

1. **Queries openFDA enforcement reports** (`api.fda.gov/{food|drug|device}/enforcement.json`) for your date window, with optional server-side filters for FDA class and keywords (firm, product or reason, for example `salmonella`, `listeria`, `insulin pump`). Paginates up to openFDA's limits.
2. **Queries NHTSA recalls by vehicle** (`api.nhtsa.gov/recalls/recallsByVehicle`) for every make / model / year you list.
3. **Normalizes everything into one alert shape** and maps severity:
   - FDA Class I: `CRITICAL` (serious health consequences or death)
   - NHTSA park-it / park-outside advisories: `CRITICAL`
   - NHTSA safety recalls: `HIGH`
   - FDA Class II: `MODERATE`
   - FDA Class III: `LOW`
   - Not yet classified: `UNCLASSIFIED`
4. **Extracts identifiers** from free-text code fields: lot / batch numbers, UPC / GTIN barcodes (labeled or printed `0 12345 67890 5` style), NDC drug codes and expiration / best-by dates.
5. **Sorts deterministically** (most severe first, newest first) and writes an `ALERTS.md` digest you can paste into Slack, Teams, email or a status page.

## Why use it?

- **Official sources only**: openFDA and NHTSA public APIs, no scraping.
- **Actionable codes**: lots, UPCs and NDCs as arrays you can join against inventory, POS or listing data.
- **One severity scale** across agencies for routing and paging.
- **Fault isolated**: one API hiccup is reported per source in `SUMMARY` and never kills the run.

## How to use

1. Choose **openFDA categories** (food, drug, device) and a window (**Days back** or explicit dates).
2. Optional: restrict to **FDA classes**, add **Keywords**, set **Minimum severity**.
3. Add **Vehicles** as `{"make", "model", "model_year"}` objects for NHTSA.
4. Schedule it daily and connect the dataset or `ALERTS.md` to Slack, email, n8n, Make or Zapier.

## Input

| Field | Type | Description |
|---|---|---|
| `fda_categories` | array | `food`, `drug`, `device` (default all). |
| `days_back` | integer | Window ending today (default 30). |
| `date_from`, `date_to` | string | Explicit `YYYY-MM-DD` window. |
| `date_field` | string | `report_date` (default), `recall_initiation_date` or `center_classification_date`. |
| `classifications` | array | `Class I`, `Class II`, `Class III`. |
| `keywords` | array | Phrase match in product, firm or reason. |
| `max_records_per_category` | integer | Default 100, up to 25,000. |
| `vehicles` | array | `[{"make": "honda", "model": "accord", "model_year": 2020}]`. |
| `apply_date_window_to_vehicles` | boolean | Default false: return every recall for the vehicle. |
| `min_severity` | string | Drop alerts below this level (not charged). |
| `openfda_api_key` | string | Optional free key for higher openFDA quota (stored as a secret). |

```json
{
  "fda_categories": ["food"],
  "days_back": 14,
  "classifications": ["Class I"],
  "keywords": ["listeria", "salmonella"],
  "vehicles": [{"make": "ford", "model": "f-150", "model_year": 2022}]
}
```

## Output

```json
{
  "alert_id": "D-0194-2027",
  "source": "openfda_drug_enforcement",
  "agency": "FDA",
  "category": "drug",
  "severity": "MODERATE",
  "severity_rank": 3,
  "classification": "Class II",
  "status": "Ongoing",
  "firm": "Breckenridge Pharmaceutical, Inc.",
  "product": "Propranolol Hydrochloride, 60 mg, Extended-Release Capsules, USP, 100-count bottles ... NDC: 51991-817-01",
  "reason": "Presence of Foreign Substance: metal contamination identified as austenitic stainless steel",
  "lot_codes": ["PK25110035"],
  "upc_codes": [],
  "ndc_codes": ["51991-817-01"],
  "expiration_dates": ["05/2029"],
  "distribution": "Distributed nationwide within the United States",
  "recall_initiation_date": "2026-11-16",
  "report_date": "2026-12-02",
  "source_url": "https://api.fda.gov/drug/enforcement.json?search=recall_number:%22D-0194-2027%22",
  "markdown": "### [MODERATE] Class II drug recall: Breckenridge Pharmaceutical, Inc. ..."
}
```

NHTSA alerts add `component`, `remedy`, `park_it`, `park_outside`, `over_the_air_update` and the `vehicle` you asked about. Key-value store: `ALERTS.md` digest and `SUMMARY` (per-source status, totals available, severity counts, exact openFDA query).

## Pricing

Pay-Per-Event:

| Event | Price | When |
|---|---|---|
| `recall_safety_alert` | $2.00 per 1,000 ($0.002 each) | Each normalized, deduplicated alert pushed to your dataset. |

Alerts below your minimum severity are never charged. A daily Class I food and drug watch typically costs a few cents per run.

## MCP and AI agents

Add recall lookups to any MCP-capable assistant through the **Apify MCP server**:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com/?actors=__APIFY_USERNAME__/fda-nhtsa-recall-sentinel",
      "headers": {"Authorization": "Bearer YOUR_APIFY_TOKEN"}
    }
  }
}
```

Example agent tasks: "Any Class I food recalls mentioning peanuts in the last 7 days? List lot codes", "Check open recalls for our fleet: 2020 Honda Accord, 2022 Ford F-150", "Does this NDC appear in any drug enforcement report this quarter?". The `severity_rank` integer and code arrays make agent filtering trivial.

## Run locally (free)

```bash
echo '{"fda_categories": ["food"], "days_back": 7}' > in.json
python src/main.py --input in.json --md alerts.md
```

## FAQ

**How fresh is the data?** openFDA enforcement data is typically updated weekly (see `meta.last_updated`); NHTSA recalls are near real time.

**Can I search by UPC or lot number?** Put it in `keywords` for a server-side phrase match, or pull a window and join `upc_codes` / `lot_codes` against your inventory.

**Why does a vehicle return old recalls?** Owners and fleets need every open campaign for a vehicle, so the date window is not applied to vehicles unless you enable `apply_date_window_to_vehicles`.

**Is this medical or legal advice?** No. openFDA states its data is unvalidated; always confirm with the official notice before acting.

**Rate limits?** Without a key openFDA allows about 1,000 requests per day per IP; add a free `openfda_api_key` for heavy schedules.

## Limitations

- Lot / UPC / NDC extraction is pattern based on FDA free text; the raw `code_info_raw` field is always included for review.
- NHTSA lookups need exact make / model spellings as NHTSA uses them.
