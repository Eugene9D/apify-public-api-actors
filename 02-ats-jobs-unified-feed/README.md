# ATS Jobs Unified Feed: Greenhouse, Lever, Ashby and Workable Jobs API with Salary

Get clean, deduplicated job postings from any company that hires on **Greenhouse, Lever, Ashby or Workable** in one normalized, agent-ready JSON shape, with **salary min / max in USD, currency, pay interval and remote / hybrid / onsite workplace type**. Uses only the **official public job-board JSON APIs** each ATS publishes for career pages. No HTML scraping, no logins, no proxies, no CAPTCHAs.

Ideal for job boards, recruiting and sourcing tools, salary benchmarking, hiring-signal and sales-intelligence feeds, talent market research and AI job-search agents.

## What does ATS Jobs Unified Feed do?

Each ATS exposes jobs differently: Greenhouse nests HTML-escaped content and pay ranges, Lever uses millisecond timestamps and `salaryRange`, Ashby has compensation tiers, Workable has a widget API. This Actor:

1. **Fetches official public endpoints** for the boards you list:
   - Greenhouse `boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true`
   - Lever `api.lever.co/v0/postings/{slug}?mode=json` (EU: `api.eu.lever.co`)
   - Ashby `api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true`
   - Workable `apply.workable.com/api/v1/widget/accounts/{slug}`
2. **Normalizes** every posting into one schema: title, department, location(s), country, employment type, posted date (ISO 8601 UTC), job and apply URLs.
3. **Extracts salary**: structured ATS pay ranges first, then a conservative text parser that requires an explicit currency and nearby pay wording (so "$20M in payment volume" is never read as a salary). Hourly and monthly pay are annualized; non-USD is converted with an overridable FX table.
4. **Classifies workplace type** as `remote`, `hybrid`, `onsite` or `unknown`, and tells you whether that came from the ATS field or was inferred from location text.
5. **Deduplicates** reposted roles (same company + title + location, optionally across ATSs) and keeps the merged job IDs.

## Why use it?

- **ToS-clean data**: only the public JSON APIs that companies publish for embedding their own career pages.
- **One schema across four ATSs**: stop writing four parsers.
- **Salary you can filter on**: `min_salary_usd` / `max_salary_usd` as integers, plus native currency and interval.
- **Honest unknowns**: no salary or workplace type is guessed; missing stays `null` / `unknown`.
- **Fault isolated**: a missing or down board is reported in `SUMMARY` and never fails the run.

## How to use

1. Add company boards to **Job boards**: `greenhouse:stripe`, `ashby:openai`, `lever:palantir`, `workable:huggingface`, or paste board URLs like `https://jobs.lever.co/palantir`.
2. Optional filters: title keywords, excluded keywords, workplace types, location keywords, minimum USD salary, posted within N days.
3. Run and export the dataset as JSON, CSV, Excel, or pull it via API.

Tip: the board slug is the path segment in the company's careers URL, for example `boards.greenhouse.io/stripe` means slug `stripe`.

## Input

| Field | Type | Description |
|---|---|---|
| `sources` | array | Required. `ats:slug` strings or board URLs. |
| `title_keywords` / `exclude_title_keywords` | array | Case-insensitive title filters. |
| `workplace_types` | array | Any of `remote`, `hybrid`, `onsite`, `unknown`. |
| `location_keywords` | array | Keep jobs whose location contains any keyword. |
| `require_salary` | boolean | Only jobs with a disclosed salary. |
| `min_salary_usd` | integer | Annualized max salary must reach this. |
| `posted_within_days` | integer | Freshness filter. |
| `max_jobs_per_board` | integer | 0 = unlimited. |
| `dedupe_scope` | `title_location` / `title` / `none` | `title` merges multi-location reposts into one record with all locations. |
| `include_description` | boolean | Adds plain-text description (truncated to `description_max_chars`). |
| `fx_rates_to_usd` | object | Override FX, e.g. `{"EUR": 1.09}`. |

```json
{
  "sources": ["greenhouse:stripe", "ashby:openai", "https://jobs.lever.co/palantir"],
  "title_keywords": ["engineer"],
  "workplace_types": ["remote", "hybrid"],
  "require_salary": true
}
```

## Output

```json
{
  "record_id": "11e6abec200f3507",
  "ats": "lever",
  "board_slug": "palantir",
  "company": "Palantir",
  "job_id": "ab7e3425-81d5-4705-a7b5-cd60c8a45cdb",
  "title": "Backend Software Engineer - Application Development",
  "department": "Dev",
  "location": "New York, NY",
  "locations": ["New York, NY"],
  "country": "US",
  "workplace_type": "hybrid",
  "workplace_type_source": "ats_field",
  "employment_type": "Full-time",
  "currency": "USD",
  "salary_interval": "year",
  "salary_min_native": 135000.0,
  "salary_max_native": 200000.0,
  "min_salary_usd": 135000,
  "max_salary_usd": 200000,
  "salary_source": "description_text",
  "salary_fx_converted": false,
  "posted_at": "2024-03-11T21:04:42Z",
  "job_url": "https://jobs.lever.co/palantir/ab7e3425-81d5-4705-a7b5-cd60c8a45cdb",
  "apply_url": "https://jobs.lever.co/palantir/ab7e3425-81d5-4705-a7b5-cd60c8a45cdb/apply",
  "duplicate_job_ids": [],
  "fetched_at": "2026-12-12T21:56:12Z"
}
```

`SUMMARY` in the key-value store lists every board with its status (`ok`, `board_not_found`, `error: ...`), fetched vs emitted counts, salary coverage and workplace breakdown.

## Pricing

Pay-Per-Event:

| Event | Price | When |
|---|---|---|
| `normalized_job_record` | $1.50 per 1,000 ($0.0015 each) | Each deduplicated record pushed to your dataset. |

Filtered-out jobs, merged duplicates and failed boards are never charged. A 1,000-job weekly snapshot of 10 companies costs $1.50. Set a maximum charge per run and the Actor stops exactly at your limit.

## MCP and AI agents

Expose this Actor as a tool to Claude, ChatGPT-compatible MCP clients, Cursor or your own agent via the **Apify MCP server**:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com/?actors=__APIFY_USERNAME__/ats-jobs-unified-feed",
      "headers": {"Authorization": "Bearer YOUR_APIFY_TOKEN"}
    }
  }
}
```

Agent prompts that work well: "List remote backend roles paying over $180k at Stripe, OpenAI and Palantir", "Which of these 20 companies are hiring sales engineers this month?", "Build a salary band table for data scientists across these boards". The flat schema with integer USD salary fields keeps agent reasoning simple and token-cheap.

Also works with n8n, Make, Zapier, Google Sheets exports, webhooks and scheduled runs for daily hiring-signal feeds.

## Run locally (free)

```bash
echo '{"sources": ["greenhouse:stripe", "ashby:apify"]}' > in.json
python src/main.py --input in.json --out jobs.json
```

## FAQ

**Is this scraping?** No. It reads the public JSON job-board APIs that Greenhouse, Lever, Ashby and Workable provide so companies can embed their jobs anywhere. Nothing behind a login is accessed.

**Why do some companies show few salaries?** Many companies only show pay on their own website or in specific US states. When the ATS JSON has no structured or textual pay range, salary stays `null` rather than guessed.

**How accurate is FX?** It uses an indicative static table (marked in `SUMMARY`). Pass `fx_rates_to_usd` for your own daily rates; native amounts are always included.

**How do I find a company's slug?** Open their careers page; the slug is in URLs like `boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`, `jobs.ashbyhq.com/<slug>`, `apply.workable.com/<slug>`. You can paste those URLs directly.

**Can I monitor changes?** Schedule the Actor daily and diff on `record_id`, which is stable per ATS job.

## Limitations

- Only companies using these four ATSs are supported; custom career sites are out of scope.
- Workday, iCIMS and SmartRecruiters are not included in this version.
