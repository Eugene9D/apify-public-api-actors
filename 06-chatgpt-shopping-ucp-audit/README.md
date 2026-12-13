# ChatGPT Shopping & Google UCP Storefront Readiness Auditor

Check whether AI shopping agents can actually **find, read and buy** from a storefront. One deterministic pass per domain audits **OAI-SearchBot vs GPTBot robots.txt access**, the **9 required OpenAI ChatGPT Shopping product feed fields**, **GS1 GTIN check digits**, **non-JS raw HTML vs JSON-LD `?variant=` price parity** (exactly how OAI-SearchBot and PerplexityBot read a page) and the **Google / Shopify Universal Commerce Protocol `/.well-known/ucp` manifest**. You get a 0-100 `readiness_score`, 4 sub-scores, exact defects with evidence and a fix for each. No LLM calls, no logins, no browser, no tokens.

Built for Shopify agencies, Google Shopping and feed consultants, ecommerce SEO and GEO (generative engine optimization) teams, AI search visibility tools, marketplace analysts and anyone asking "why is my store missing from ChatGPT Shopping answers?".

## What does the ChatGPT Shopping & UCP Readiness Auditor do?

For every storefront domain you send it runs 4 deterministic checks:

1. **AI search vs training crawler access (`crawler_access`, 25 points).** Parses `/robots.txt` per User-Agent group (RFC 9309: longest match wins, Allow wins ties, `*` and `$` supported) and judges **search / citation bots** (`OAI-SearchBot`, `ChatGPT-User`, `PerplexityBot`, `Claude-SearchBot`, `Googlebot`) separately from **training bots** (`GPTBot`, `ClaudeBot`, `Google-Extended`). It flags the expensive misconfiguration where a store meant to opt out of model training but also blocked `OAI-SearchBot` or `PerplexityBot` (`TRAINING_OPT_OUT_BLOCKS_AI_SEARCH`), a 5xx robots.txt (treated as full disallow), HTTP 403 / 429 on a plain non-JS GET and `X-Robots-Tag: noindex`.
2. **OpenAI 9-field feed spec + GS1 GTIN audit (`openai_9field_gtin`, 35 points).** Reads `/products.json` (Shopify, up to 10 products) plus raw product page JSON-LD (`Product`, `ProductGroup`, `Offer`) with an OpenGraph fallback, and validates per sampled variant: `item_id`, `title` (variant-distinguishing), `description` (plain text, at least 40 chars), `url` (HTTPS `?variant=` deep link), `brand`, `seller_name`, `image_url` (HTTPS), `availability` (`in_stock` / `out_of_stock`) and `price` (numeric + ISO 4217 currency). Every `gtin`, `gtin8`, `gtin12`, `gtin13`, `gtin14` and Shopify `barcode` goes through the official **GS1 Modulo-10 check digit** and is classified `VALID_GS1_GTIN`, `INVALID_GTIN_CHECK_DIGIT` (wrong check digit, wrong length, placeholder, restricted in-store prefix or an internal SKU stuffed into the GTIN field) or `MISSING_GTIN`.
3. **OAI-SearchBot non-JS raw HTML + variant parity (`non_js_variant_parity`, 25 points).** Fetches raw server HTML without running JavaScript and checks whether title, description, price and availability are in the initial HTML or JSON-LD, or whether the page is an empty client-side hydration shell (`__NEXT_DATA__`, empty `<div id="root">`, 0 JSON-LD Offers: `JS_SHELL_BLIND_PDP`). When variants differ in price or stock it re-reads one secondary `/products/<handle>?variant=<id>` URL and reports `VARIANT_PARITY_OK`, `VARIANT_JSONLD_FROZEN_ON_DEFAULT` (JSON-LD stuck on the default sibling price), `VARIANT_OFFER_MISMATCH` or `VARIANT_PAGE_NO_OFFER`.
4. **Google / Shopify UCP + ACP readiness (`ucp_protocol`, 15 points).** Probes `https://<domain>/.well-known/ucp` and `/.well-known/agent-commerce.json`, enforces HTTPS, validates a JSON object with `version`, `services` and `payment_handlers` or the `dev.ucp.shopping.checkout` capability, and computes a **UCP checkout eligibility risk** (`LOW` / `MEDIUM` / `HIGH`) from variant price mismatches, missing shipping schema, missing return policy schema and missing product identifiers.

## Why use it?

- **Deterministic and explainable**: the same HTTP responses always give the same score. Every defect has a `code`, `severity`, `evidence` string and a concrete `fix`.
- **Catches silent drops**: invalid GTINs and frozen `?variant=` prices are the classic reasons items quietly disappear from ChatGPT Shopping and Google Merchant Center.
- **Sees what agents see**: raw non-JS HTML, the way OAI-SearchBot, ChatGPT-User and PerplexityBot fetch it, not a rendered browser view.
- **Polite and safe**: public `http` / `https` hostnames only; private, loopback, link-local, carrier-grade NAT and cloud metadata addresses (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, `fc00::/7`), `localhost`, `.local` and `.internal` are refused on every redirect hop. Each request is capped at 10 s and 2 MB, at most 5 raw product pages and 16 requests are made per domain, and the auditor honors robots.txt for its own `AgentCartFixBot` token.

## How to use

1. Add storefront domains or URLs (up to 25 per run).
2. Choose how many products to audit per domain (1-10, default 3) and whether to test a secondary `?variant=` URL.
3. Run. Sort the dataset by `readiness_score`, open `blocking_defects` for evidence and fixes, and read `SUMMARY` for run totals.

## Input

| Field | Type | Description |
|---|---|---|
| `domains` | array | Required. Storefront domains or URLs, max 25. Invalid or private hosts are listed in `SUMMARY.rejected_inputs` and never charged. |
| `maxProductsPerDomain` | integer | 1-10, default 3. Products read from `/products.json` (2 variants each) for the 9-field and GTIN audit. |
| `checkVariantParity` | boolean | Default true. Re-read one secondary `?variant=` URL without JavaScript. |

```json
{
  "domains": ["gymshark.com", "allbirds.com", "https://www.aloyoga.com"],
  "maxProductsPerDomain": 3,
  "checkVariantParity": true
}
```

## Output

One dataset item per audited domain:

```json
{
  "domain": "allbirds.com",
  "readiness_score": 86,
  "grade": "A",
  "crawler_access": 25,
  "openai_9field_gtin": 27,
  "non_js_variant_parity": 25,
  "ucp_protocol": 9,
  "critical_defects": 0,
  "top_defect": "UCP_CHECKOUT_ELIGIBILITY_RISK_HIGH",
  "oai_searchbot": "allowed",
  "gptbot": "allowed",
  "gtin_valid": 0,
  "gtin_invalid": 0,
  "gtin_missing": 6,
  "variant_parity_status": "VARIANT_PARITY_OK",
  "ucp_manifest_status": "UCP_MANIFEST_VALID",
  "ucp_checkout_risk": "HIGH",
  "blocking_defects": [
    {"code": "MISSING_GTIN", "severity": "medium", "check": "openai_9field_gtin",
     "evidence": "6/6 sampled variants have no gtin / barcode ...",
     "fix": "Fill the Shopify barcode field with the GS1 GTIN (8, 12, 13 or 14 digits) and emit it as JSON-LD gtin."}
  ],
  "sampled_variants": [{"variant_id": "40259210575952", "fields_passed": 9, "missing_fields": [], "gtin_status": "MISSING_GTIN"}],
  "crawler_matrix": [{"bot": "OAI-SearchBot", "category": "search", "verdict": "allowed", "matched_group": "wildcard"}],
  "summary": "allbirds.com: B2A readiness 86/100 (grade A). ..."
}
```

Also included: `defect_codes`, `chatgpt_user`, `perplexitybot`, `googlebot`, `google_extended`, `non_js` (per-page raw HTML facts and the `?variant=` parity record), `ucp` (manifest, ACP status, eligibility reasons), `requests` (every URL fetched with its HTTP status), `base_url`, `engine_version` and `audited_at`. The key-value store `SUMMARY` record lists audited, rejected and unreachable domains, the average score and the billable event count.

Illustrative values above come from a live read; scores change whenever a store changes its robots.txt, theme or catalog.

## Pricing

Pay-Per-Event:

| Event | Price | When |
|---|---|---|
| `storefront_b2a_readiness_audit` | $0.05 per audited domain | Each storefront successfully audited and pushed to your dataset. |

Invalid inputs, private hosts and unreachable storefronts are never charged. Auditing 20 client stores costs $1.00. Each audit is charged right before its result is written, so a maximum charge per run stops the Actor at your limit after at most one extra audit is computed (and that one is not delivered or billed).

## MCP and AI agents

Expose this Actor as a tool to Claude, ChatGPT-compatible MCP clients, Cursor or your own agent via the **Apify MCP server**:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com?tools=playrockets/chatgpt-shopping-ucp-audit",
      "headers": {"Authorization": "Bearer YOUR_APIFY_TOKEN"}
    }
  }
}
```

Agent prompts that work well: "Audit these 10 Shopify stores for ChatGPT Shopping readiness and rank them", "Does gymshark.com block OAI-SearchBot or only GPTBot?", "Which of my client stores have invalid GTINs or frozen ?variant= prices?", "Is allbirds.com publishing a valid /.well-known/ucp manifest?". The flat integer sub-scores and stable defect codes keep agent reasoning simple and token-cheap.

Also works with n8n, Make, Zapier, Google Sheets exports, webhooks and scheduled weekly runs to catch robots.txt or theme regressions.

## Run locally (free)

```bash
echo '{"domains": ["allbirds.com"], "maxProductsPerDomain": 3}' > in.json
python src/main.py --input in.json --out audit.json
```

The same engine powers the free live preflight at https://agentcartfix.com/agency#b2a-check and the `POST /v1/b2a-readiness` JSON API.

## FAQ

**Is this scraping?** It is a passive, read-only audit of public pages and public JSON (`robots.txt`, `/products.json`, a few product pages, `/.well-known` manifests) with an honest `AgentCartFixBot` User-Agent, a polite delay between requests and robots.txt honored for its own token. Nothing behind a login, cart or checkout is touched.

**Why separate search bots from training bots?** Blocking `GPTBot`, `ClaudeBot` or `Google-Extended` only opts out of model training. Blocking `OAI-SearchBot`, `ChatGPT-User` or `PerplexityBot` removes the store from ChatGPT Shopping and AI answer citations. Many stores block both by accident with one shared robots.txt group.

**Does it pretend to be OAI-SearchBot?** No. It fetches the same raw, non-JavaScript HTML an AI search bot receives, but identifies itself honestly. If a WAF blocks non-browser clients, the audit reports `NON_JS_GET_BLOCKED` and advises allowlisting the verified bot IP ranges.

**What counts as an invalid GTIN?** Anything that fails the GS1 Modulo-10 check digit, is not 8, 12, 13 or 14 digits, is a repeated-digit placeholder, uses a restricted in-store prefix, or is an internal SKU (letters, dashes) typed into the barcode field.

**My store is headless (Next.js / Hydrogen). Will it work?** Yes. If `/products.json` is unavailable the auditor discovers product links on the home page and audits their JSON-LD and OpenGraph. If the bare domain hands off to a checkout subdomain, the `www` storefront is audited and `base_url_note` explains why.

**What does UCP checkout risk HIGH mean?** The store may publish a UCP manifest, but variant price mismatches or missing shipping, return policy or product identifier schema are likely to disqualify agent-native checkout until fixed.

## Limitations

- A sample, not a full crawl: up to 10 catalog products and 5 raw product pages per domain.
- Bot-specific IP allowlists cannot be observed from outside; a 403 to a non-JS client is reported as a risk, not proof that OAI-SearchBot is blocked.
- UCP and ACP are young protocols; manifest key checks follow the published shapes and will be updated as the specs evolve.
- Not legal advice and not a guarantee of placement on any shopping surface.
