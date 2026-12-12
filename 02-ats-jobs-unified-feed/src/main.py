"""ATS Jobs Unified Feed: Greenhouse + Lever + Ashby + Workable official public JSON normalizer.

Reads only the official, public, unauthenticated job-board JSON endpoints that each ATS
publishes for embedding career pages. No HTML scraping, no logins, no rate-limit evasion.
Outputs one normalized, deduplicated, agent-ready record per role with salary band
(native + USD), currency, interval and workplace type (remote / hybrid / onsite / unknown).

Runs three ways:
  * Apify Actor:   python -m src
  * CLI:           python src/main.py --input input.json [--out result.json]
  * Library:       from main import run; run({...}, fetch=my_fetcher)
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

ACTOR_NAME = "ats-jobs-unified-feed"
VERSION = "1.0.0"
PPE_EVENT = "normalized_job_record"
USER_AGENT = "PlayRocketsResearch/1.0 (support@agentcartfix.com) ats-jobs-unified-feed"

ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true&pay_transparency=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "lever_eu": "https://api.eu.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true",
}

# Indicative static FX (USD per 1 unit). Override per run with `fx_rates_to_usd`.
FX_TO_USD = {
    "USD": 1.0, "EUR": 1.08, "GBP": 1.27, "CAD": 0.73, "AUD": 0.66, "NZD": 0.60, "CHF": 1.12,
    "SGD": 0.74, "INR": 0.012, "JPY": 0.0067, "SEK": 0.095, "NOK": 0.093, "DKK": 0.145,
    "PLN": 0.25, "CZK": 0.043, "BRL": 0.18, "MXN": 0.055, "ILS": 0.27, "HKD": 0.128,
}
SYMBOLS = {
    "US$": "USD", "USD": "USD", "CA$": "CAD", "C$": "CAD", "CAD": "CAD", "A$": "AUD", "AUD": "AUD",
    "NZ$": "NZD", "NZD": "NZD", "S$": "SGD", "SGD": "SGD", "£": "GBP", "GBP": "GBP",
    "€": "EUR", "EUR": "EUR", "CHF": "CHF", "₹": "INR", "INR": "INR", "¥": "JPY",
    "JPY": "JPY", "SEK": "SEK", "NOK": "NOK", "DKK": "DKK", "PLN": "PLN", "CZK": "CZK",
    "R$": "BRL", "BRL": "BRL", "MXN": "MXN", "ILS": "ILS", "HKD": "HKD", "$": "USD",
}
_CUR_ALT = "|".join(re.escape(k) for k in sorted(SYMBOLS, key=len, reverse=True))
_DASH = r"(?:-|\u2010|\u2011|\u2012|\u2013|\u2014|\u2212|to|and)"
_SUFFIX = r"[kKmMbB](?![a-zA-Z])"
_N1 = rf"(?P<n1>\d{{1,3}}(?:[,.\u00a0 ]\d{{3}})+|\d+(?:\.\d+)?)\s*(?P<s1>{_SUFFIX})?"
_N2 = rf"(?P<n2>\d{{1,3}}(?:[,.\u00a0 ]\d{{3}})+|\d+(?:\.\d+)?)\s*(?P<s2>{_SUFFIX})?"
SALARY_RE = re.compile(
    rf"(?P<c1>{_CUR_ALT})?\s?{_N1}\s*(?P<c2>[A-Z]{{3}})?\s*{_DASH}\s*(?P<c3>{_CUR_ALT})?\s?{_N2}\s*(?P<c4>[A-Z]{{3}})?"
)
_CONTEXT_RE = re.compile(r"salary|\bbase\b|per hour|an hour|compensation|pay range|pay band|\bpay\b|\bote\b|wage|hourly|annual|per year|per annum|/yr|/year|/hour|/hr|range", re.I)
_HOURLY_RE = re.compile(r"\bper hour\b|/\s?hour|/\s?hr\b|\bhourly\b|an hour", re.I)
_MONTHLY_RE = re.compile(r"\bper month\b|/\s?month|/\s?mo\b|\bmonthly\b", re.I)

INTERVAL_MULT = {"year": 1, "month": 12, "hour": 2080, "week": 52, "day": 260}
WORKPLACE_VALUES = ("remote", "hybrid", "onsite", "unknown")
DASH_CHARS = dict.fromkeys([0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212], "-")  # unicode dashes to ASCII


class NotFound(Exception):
    pass


# ----------------------------------------------------------------------------- http
def http_get_json(url: str, timeout: float = 30.0, retries: int = 3) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(url) from e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(30.0, 1.5 * (2**attempt)))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < retries:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------------- helpers
def clean_text(s: Any) -> str:
    if s is None:
        return ""
    t = html.unescape(html.unescape(str(s)))
    t = re.sub(r"<(br|/p|/li|/h\d|/div)[^>]*>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.translate(DASH_CHARS).replace(" ", " ")
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def iso(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        s = str(value)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return s + "T00:00:00Z"
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError, OverflowError):
        return None


def _num(raw: str, suffix: str | None) -> float | None:
    if suffix and suffix.lower() in ("m", "b"):
        return None  # millions/billions are revenue or volume, never salary
    digits = re.sub(r"[,.  ](?=\d{3}(?:\D|$))", "", raw)
    try:
        v = float(digits)
    except ValueError:
        return None
    return v * 1000 if suffix and suffix.lower() == "k" else v


def parse_salary_text(text: str) -> dict | None:
    """Find salary ranges with explicit currency and nearby pay context. Deterministic."""
    if not text:
        return None
    found: list[dict] = []
    for m in SALARY_RE.finditer(text):
        cur_tok = m.group("c1") or m.group("c3") or m.group("c2") or m.group("c4")
        if not cur_tok or cur_tok not in SYMBOLS:
            continue
        lo, hi = _num(m.group("n1"), m.group("s1")), _num(m.group("n2"), m.group("s2"))
        if lo is None or hi is None or lo <= 0 or hi < lo:
            continue
        before, after = text[max(0, m.start() - 160) : m.start()], text[m.end() : m.end() + 40]
        if not (_CONTEXT_RE.search(before) or _CONTEXT_RE.search(after)):
            continue
        cur = SYMBOLS[cur_tok]
        if cur_tok == "$":
            for code_tok in (m.group("c2"), m.group("c4")):
                if code_tok in SYMBOLS:
                    cur = SYMBOLS[code_tok]
        if _HOURLY_RE.search(after) or (hi < 500 and not _MONTHLY_RE.search(after)):
            interval = "hour"
        elif _MONTHLY_RE.search(after):
            interval = "month"
        else:
            interval = "year"
        annual_lo = lo * INTERVAL_MULT[interval]
        if annual_lo < 5000 or hi * INTERVAL_MULT[interval] > 5_000_000:
            continue
        found.append({"min": lo, "max": hi, "currency": cur, "interval": interval})
    if not found:
        return None
    usd = [f for f in found if f["currency"] == "USD"]
    pool = usd or [f for f in found if f["currency"] == found[0]["currency"]]
    pool = [f for f in pool if f["interval"] == pool[0]["interval"]]
    return {"min": min(f["min"] for f in pool), "max": max(f["max"] for f in pool),
            "currency": pool[0]["currency"], "interval": pool[0]["interval"],
            "ranges_found": len(found), "source": "description_text"}


def infer_workplace(*texts: str) -> str:
    blob = " ".join(t for t in texts if t).lower()
    if re.search(r"\bhybrid\b", blob):
        return "hybrid"
    if re.search(r"\bremote\b|\bwork from home\b|\bwfh\b|\banywhere\b", blob):
        return "remote"
    if re.search(r"\bon-?site\b|\bin-office\b|\bin office\b|\bon site\b", blob):
        return "onsite"
    return "unknown"


def _workplace_from_field(value: Any) -> str | None:
    if not value:
        return None
    v = str(value).lower().replace("-", "").replace("_", "").replace(" ", "")
    return {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "inoffice": "onsite"}.get(v)


# ------------------------------------------------------------------------- adapters
def norm_greenhouse(job: dict, slug: str) -> dict:
    content = clean_text(job.get("content"))
    loc = (job.get("location") or {}).get("name") or ""
    meta_txt = " ".join(
        " ".join(map(str, m.get("value"))) if isinstance(m.get("value"), list) else str(m.get("value") or "")
        for m in (job.get("metadata") or []) if isinstance(m, dict) and re.search(r"location|workplace|remote", str(m.get("name")), re.I)
    )
    salary = None
    for pr in job.get("pay_input_ranges") or []:
        try:
            lo, hi = pr["min_cents"] / 100.0, pr["max_cents"] / 100.0
        except (KeyError, TypeError):
            continue
        cur = str(pr.get("currency_type") or "USD").upper()
        if salary is None or (cur == "USD" and salary["currency"] != "USD"):
            salary = {"min": lo, "max": hi, "currency": cur, "interval": "year", "ranges_found": 1, "source": "ats_pay_range"}
        elif cur == salary["currency"]:
            salary["min"], salary["max"] = min(salary["min"], lo), max(salary["max"], hi)
            salary["ranges_found"] += 1
    salary = salary or parse_salary_text(content)
    return {
        "job_id": str(job.get("id")),
        "title": job.get("title"),
        "company": job.get("company_name"),
        "department": ", ".join(d.get("name", "") for d in job.get("departments") or [] if d.get("name")) or None,
        "location": loc,
        "workplace_raw": None,
        "workplace_text": f"{loc} {job.get('title', '')} {meta_txt}",
        "employment_type": None,
        "posted_at": iso(job.get("first_published")),
        "updated_at": iso(job.get("updated_at")),
        "job_url": job.get("absolute_url"),
        "apply_url": job.get("absolute_url"),
        "description": content,
        "salary": salary,
    }


def norm_lever(job: dict, slug: str) -> dict:
    cats = job.get("categories") or {}
    text = "\n".join(filter(None, [job.get("descriptionPlain"), job.get("additionalPlain")]))
    for lst in job.get("lists") or []:
        text += "\n" + clean_text(lst.get("text")) + "\n" + clean_text(lst.get("content"))
    salary = None
    sr = job.get("salaryRange")
    if isinstance(sr, dict) and sr.get("min") and sr.get("max"):
        interval = {"per-year-salary": "year", "per-month-salary": "month", "per-hour-wage": "hour",
                    "per-week-salary": "week", "per-day-wage": "day"}.get(sr.get("interval"), "year")
        salary = {"min": float(sr["min"]), "max": float(sr["max"]), "currency": str(sr.get("currency") or "USD").upper(),
                  "interval": interval, "ranges_found": 1, "source": "ats_pay_range"}
    salary = salary or parse_salary_text(clean_text(text))
    return {
        "job_id": str(job.get("id")),
        "title": job.get("text"),
        "company": None,
        "department": cats.get("department") or cats.get("team"),
        "location": cats.get("location") or "",
        "locations": cats.get("allLocations"),
        "workplace_raw": job.get("workplaceType"),
        "workplace_text": f"{cats.get('location', '')} {job.get('text', '')}",
        "employment_type": cats.get("commitment"),
        "country": job.get("country"),
        "posted_at": iso(job.get("createdAt")),
        "updated_at": None,
        "job_url": job.get("hostedUrl"),
        "apply_url": job.get("applyUrl"),
        "description": clean_text(text),
        "salary": salary,
    }


def norm_ashby(job: dict, slug: str) -> dict:
    salary = None
    comp = job.get("compensation") or {}
    for c in comp.get("summaryComponents") or []:
        if c.get("compensationType") == "Salary" and c.get("minValue") is not None and c.get("maxValue") is not None:
            iv = str(c.get("interval") or "1 YEAR").upper()
            interval = "hour" if "HOUR" in iv else "month" if "MONTH" in iv else "week" if "WEEK" in iv else "year"
            salary = {"min": float(c["minValue"]), "max": float(c["maxValue"]), "currency": str(c.get("currencyCode") or "USD").upper(),
                      "interval": interval, "ranges_found": 1, "source": "ats_pay_range"}
            break
    desc = clean_text(job.get("descriptionHtml") or job.get("descriptionPlain"))
    salary = salary or parse_salary_text(desc)
    locs = [job.get("location")] + [s.get("location") for s in job.get("secondaryLocations") or []]
    addr = ((job.get("address") or {}).get("postalAddress") or {})
    wr = job.get("workplaceType") or ("Remote" if job.get("isRemote") is True and not job.get("workplaceType") else None)
    return {
        "job_id": str(job.get("id")),
        "title": job.get("title"),
        "company": None,
        "department": job.get("department") or job.get("team"),
        "location": job.get("location") or "",
        "locations": [x for x in locs if x],
        "workplace_raw": wr,
        "workplace_text": f"{job.get('location', '')} {job.get('title', '')}",
        "employment_type": job.get("employmentType"),
        "country": addr.get("addressCountry"),
        "posted_at": iso(job.get("publishedAt")),
        "updated_at": None,
        "job_url": job.get("jobUrl"),
        "apply_url": job.get("applyUrl"),
        "description": desc,
        "salary": salary,
    }


def norm_workable(job: dict, slug: str) -> dict:
    desc = clean_text(job.get("description"))
    loc = ", ".join(x for x in [job.get("city"), job.get("state"), job.get("country")] if x)
    return {
        "job_id": str(job.get("shortcode") or job.get("code") or job.get("url")),
        "title": job.get("title"),
        "company": None,
        "department": job.get("department") or job.get("function"),
        "location": loc,
        "locations": [", ".join(x for x in [l.get("city"), l.get("region"), l.get("country")] if x) for l in job.get("locations") or []],
        "workplace_raw": "remote" if job.get("telecommuting") is True else None,
        "workplace_text": f"{loc} {job.get('title', '')}",
        "employment_type": job.get("employment_type"),
        "country": (job.get("locations") or [{}])[0].get("countryCode") or job.get("country"),
        "posted_at": iso(job.get("published_on") or job.get("created_at")),
        "updated_at": None,
        "job_url": job.get("url") or job.get("shortlink"),
        "apply_url": job.get("application_url"),
        "description": desc,
        "salary": parse_salary_text(desc),
    }


ADAPTERS = {"greenhouse": norm_greenhouse, "lever": norm_lever, "lever_eu": norm_lever,
            "ashby": norm_ashby, "workable": norm_workable}


def extract_jobs(ats: str, payload: Any) -> list[dict]:
    if ats in ("greenhouse", "ashby", "workable"):
        return list((payload or {}).get("jobs") or [])
    return list(payload or [])


# --------------------------------------------------------------------------- sources
_URL_PATTERNS = [
    (re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)"), "greenhouse"),
    (re.compile(r"boards-api\.greenhouse\.io/v1/boards/([\w-]+)"), "greenhouse"),
    (re.compile(r"jobs\.eu\.lever\.co/([\w.-]+)"), "lever_eu"),
    (re.compile(r"jobs\.lever\.co/([\w.-]+)"), "lever"),
    (re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)"), "ashby"),
    (re.compile(r"apply\.workable\.com/([\w-]+)"), "workable"),
]


def parse_source(src: Any) -> dict:
    if isinstance(src, dict):
        ats = str(src.get("ats", "")).lower().strip()
        slug = str(src.get("slug", "")).strip()
        if not ats and src.get("url"):
            return {**parse_source(src["url"]), **{k: v for k, v in src.items() if k == "company_name"}}
        if ats == "lever" and str(src.get("region", "")).lower() == "eu":
            ats = "lever_eu"
        out = {"ats": ats, "slug": slug}
        if src.get("company_name"):
            out["company_name"] = src["company_name"]
    else:
        s = str(src).strip()
        for pat, ats in _URL_PATTERNS:
            m = pat.search(s)
            if m:
                return {"ats": ats, "slug": urllib.parse.unquote(m.group(1))}
        if ":" in s and "//" not in s:
            ats, slug = s.split(":", 1)
            out = {"ats": ats.strip().lower(), "slug": slug.strip()}
        else:
            raise ValueError(f"Cannot parse source {src!r}; use 'greenhouse:stripe' or a board URL")
    if out["ats"] not in ENDPOINTS:
        raise ValueError(f"Unsupported ATS {out['ats']!r}; supported: greenhouse, lever, ashby, workable")
    if not re.fullmatch(r"[\w.%-]{1,100}", out["slug"]):
        raise ValueError(f"Invalid board slug {out['slug']!r}")
    return out


# ------------------------------------------------------------------------------ run
def _norm_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def build_record(raw: dict, ats: str, slug: str, company_name: str | None, fx: dict, include_desc: bool,
                 desc_max: int, fetched_at: str) -> dict:
    wp = _workplace_from_field(raw.get("workplace_raw"))
    wp_src = "ats_field" if wp else None
    if not wp:
        wp = infer_workplace(raw.get("workplace_text", ""))
        wp_src = "text_inferred" if wp != "unknown" else "none"
    sal = raw.get("salary")
    rec = {
        "record_id": hashlib.sha1(f"{ats}:{slug}:{raw['job_id']}".encode()).hexdigest()[:16],
        "ats": "lever" if ats == "lever_eu" else ats,
        "board_slug": slug,
        "company": company_name or raw.get("company") or slug.replace("-", " ").title(),
        "job_id": raw["job_id"],
        "title": clean_text(raw.get("title")),
        "department": clean_text(raw.get("department")) or None,
        "location": clean_text(raw.get("location")),
        "locations": [clean_text(x) for x in (raw.get("locations") or [raw.get("location")]) if x],
        "country": raw.get("country"),
        "workplace_type": wp,
        "workplace_type_source": wp_src,
        "employment_type": raw.get("employment_type"),
        "currency": None,
        "salary_interval": None,
        "salary_min_native": None,
        "salary_max_native": None,
        "min_salary_usd": None,
        "max_salary_usd": None,
        "salary_source": None,
        "salary_fx_converted": False,
        "posted_at": raw.get("posted_at"),
        "updated_at": raw.get("updated_at"),
        "job_url": raw.get("job_url"),
        "apply_url": raw.get("apply_url"),
        "duplicate_job_ids": [],
        "fetched_at": fetched_at,
    }
    if sal:
        mult = INTERVAL_MULT[sal["interval"]]
        rate = fx.get(sal["currency"])
        rec.update({
            "currency": sal["currency"],
            "salary_interval": sal["interval"],
            "salary_min_native": round(sal["min"], 2),
            "salary_max_native": round(sal["max"], 2),
            "salary_source": sal["source"],
            "salary_fx_converted": sal["currency"] != "USD",
        })
        if rate is not None:
            rec["min_salary_usd"] = int(round(sal["min"] * mult * rate))
            rec["max_salary_usd"] = int(round(sal["max"] * mult * rate))
    if include_desc:
        rec["description_text"] = (raw.get("description") or "")[:desc_max]
    return rec


def _passes(rec: dict, f: dict, now: datetime) -> bool:
    title = rec["title"].lower()
    if f["title_keywords"] and not any(k.lower() in title for k in f["title_keywords"]):
        return False
    if any(k.lower() in title for k in f["exclude_title_keywords"]):
        return False
    if f["workplace_types"] and rec["workplace_type"] not in f["workplace_types"]:
        return False
    if f["location_keywords"]:
        locs = " ".join([rec["location"]] + rec["locations"]).lower()
        if not any(k.lower() in locs for k in f["location_keywords"]):
            return False
    if f["require_salary"] and rec["min_salary_usd"] is None:
        return False
    if f["min_salary_usd"] and (rec["max_salary_usd"] is None or rec["max_salary_usd"] < f["min_salary_usd"]):
        return False
    if f["posted_within_days"] and rec["posted_at"]:
        posted = datetime.fromisoformat(rec["posted_at"].replace("Z", "+00:00"))
        if posted < now - timedelta(days=int(f["posted_within_days"])):
            return False
    return True


def run(inp: dict, fetch: Callable[[str], Any] | None = None, now: datetime | None = None) -> dict:
    fetch = fetch or http_get_json  # resolved at call time so tests / replay can patch the module
    now = now or datetime.now(timezone.utc)
    fetched_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    sources = [parse_source(s) for s in (inp.get("sources") or [])]
    if not sources:
        raise ValueError("Provide `sources`, e.g. ['greenhouse:stripe', 'ashby:openai', 'https://jobs.lever.co/palantir']")
    fx = {**FX_TO_USD, **{k.upper(): float(v) for k, v in (inp.get("fx_rates_to_usd") or {}).items()}}
    filters = {
        "title_keywords": inp.get("title_keywords") or [],
        "exclude_title_keywords": inp.get("exclude_title_keywords") or [],
        "workplace_types": [w.lower() for w in inp.get("workplace_types") or []],
        "location_keywords": inp.get("location_keywords") or [],
        "require_salary": bool(inp.get("require_salary", False)),
        "min_salary_usd": inp.get("min_salary_usd"),
        "posted_within_days": inp.get("posted_within_days"),
    }
    bad = [w for w in filters["workplace_types"] if w not in WORKPLACE_VALUES]
    if bad:
        raise ValueError(f"workplace_types must be within {WORKPLACE_VALUES}, got {bad}")
    max_per_board = int(inp.get("max_jobs_per_board") or 0)
    dedupe_scope = inp.get("dedupe_scope", "title_location")
    if dedupe_scope not in ("title_location", "title", "none"):
        raise ValueError("dedupe_scope must be title_location, title or none")
    include_desc = bool(inp.get("include_description", False))
    desc_max = int(inp.get("description_max_chars") or 4000)

    records: list[dict] = []
    boards = []
    seen_boards = set()
    for src in sources:
        key = (src["ats"], src["slug"].lower())
        if key in seen_boards:
            continue
        seen_boards.add(key)
        url = ENDPOINTS[src["ats"]].format(slug=urllib.parse.quote(src["slug"]))
        info = {"ats": src["ats"], "slug": src["slug"], "url": url, "status": "ok", "jobs_fetched": 0, "jobs_emitted": 0}
        try:
            jobs = extract_jobs(src["ats"], fetch(url))
        except NotFound:
            info["status"] = "board_not_found"
            boards.append(info)
            continue
        except Exception as e:  # network or JSON error on one board must not kill the run
            info["status"] = f"error: {type(e).__name__}: {e}"[:300]
            boards.append(info)
            continue
        info["jobs_fetched"] = len(jobs)
        emitted = 0
        for job in jobs:
            if isinstance(job, dict) and job.get("isListed") is False:
                continue
            raw = ADAPTERS[src["ats"]](job, src["slug"])
            rec = build_record(raw, src["ats"], src["slug"], src.get("company_name"), fx, include_desc, desc_max, fetched_at)
            if not _passes(rec, filters, now):
                continue
            records.append(rec)
            emitted += 1
            if max_per_board and emitted >= max_per_board:
                break
        info["jobs_emitted"] = emitted
        boards.append(info)

    # Deterministic dedupe: earliest-sorted record wins, later ones fold into duplicate_job_ids.
    duplicates_removed = 0
    if dedupe_scope != "none":
        records.sort(key=lambda r: (r["company"].lower(), _norm_key(r["title"]), r["location"].lower(), r["ats"], r["job_id"]))
        kept: dict[tuple, dict] = {}
        out = []
        for r in records:
            k = (_norm_key(r["company"]), _norm_key(r["title"]))
            if dedupe_scope == "title_location":
                k += (_norm_key(r["location"]),)
            if k in kept:
                base = kept[k]
                base["duplicate_job_ids"].append(f"{r['ats']}:{r['job_id']}")
                for loc in r["locations"]:
                    if loc not in base["locations"]:
                        base["locations"].append(loc)
                if base["min_salary_usd"] is None and r["min_salary_usd"] is not None:
                    for f in ("currency", "salary_interval", "salary_min_native", "salary_max_native",
                              "min_salary_usd", "max_salary_usd", "salary_source", "salary_fx_converted"):
                        base[f] = r[f]
                duplicates_removed += 1
            else:
                kept[k] = r
                out.append(r)
        records = out

    with_salary = sum(1 for r in records if r["min_salary_usd"] is not None)
    summary = {
        "actor": ACTOR_NAME,
        "version": VERSION,
        "fetched_at": fetched_at,
        "boards": boards,
        "records": len(records),
        "duplicates_removed": duplicates_removed,
        "records_with_salary": with_salary,
        "workplace_breakdown": {w: sum(1 for r in records if r["workplace_type"] == w) for w in WORKPLACE_VALUES},
        "fx_table": "static-indicative (override with fx_rates_to_usd)",
        "chargeable_events": {PPE_EVENT: len(records)},
    }
    return {"records": records, "summary": summary}


# ------------------------------------------------------------- PPE billing gate
# Shared verbatim by all fleet Actors (each Actor is its own build context). A charge and a write are
# separate operations, so the charge always comes first and failures leave a receipt for redelivery.
CHARGE_RECEIPT_KEY = "CHARGE_RECEIPT"


class ChargeError(RuntimeError):
    """A billable unit could not be confirmed as charged, so it must not be delivered."""


async def _save_receipt(Actor, receipt: dict) -> None:
    try:
        await Actor.set_value(CHARGE_RECEIPT_KEY, receipt)
    except Exception as e:  # the caller re-raises the original failure either way
        Actor.log.error(f"could not persist charge receipt {receipt.get('status')} for {receipt.get('event')}: {e}")


async def charge_before_push(Actor, event: str, count: int) -> int:
    """Charge `count` billable units of `event` BEFORE they are delivered.

    Returns how many units are paid for. Deliver exactly that many, and stop delivering billable
    items as soon as the return value is below `count` (max-charge cap reached or short charge).
    Runs outside Pay-Per-Event (CLI, local `apify run`, unmonetized runs) bill nothing and return
    `count`. Raises ChargeError when a PPE run has no positive price for `event` or the charge
    cannot be confirmed; nothing may be delivered for that unit.
    """
    if count <= 0:
        return 0
    mgr = Actor.get_charging_manager()
    info = mgr.get_pricing_info()
    if not info.is_pay_per_event:
        return count
    price = info.per_event_prices.get(event)
    if price is None or price <= 0:
        raise ChargeError(f"Pay-Per-Event price for '{event}' is missing; refusing to deliver unbilled results")
    allowed = mgr.calculate_max_event_charge_count_within_limit(event)
    want = count if allowed is None or allowed == float("inf") else min(count, max(0, int(allowed)))
    if want <= 0:
        return 0
    try:
        res = await Actor.charge(event_name=event, count=want)
    except Exception as e:
        await _save_receipt(Actor, {"status": "charge_unconfirmed", "event": event, "count": want,
                                    "error": f"{type(e).__name__}: {e}"[:300]})
        raise ChargeError(f"Charge for {want} x '{event}' failed: {e}") from e
    charged = getattr(res, "charged_count", None)
    if isinstance(charged, bool) or not isinstance(charged, int) or not 0 <= charged <= want:
        await _save_receipt(Actor, {"status": "charge_unconfirmed", "event": event, "count": want, "charged_count": repr(charged)})
        raise ChargeError(f"Charge for {want} x '{event}' returned unconfirmed charged_count={charged!r}")
    if charged < want:
        Actor.log.warning(f"'{event}': requested {want}, charged {charged}; delivering only the {charged} paid units")
    return charged


async def deliver_paid(Actor, event: str, units: int, write, payload) -> None:
    """Run `write()` for units already charged; persist a redelivery receipt if publication fails."""
    try:
        await write()
    except Exception as e:
        await _save_receipt(Actor, {"status": "paid_undelivered", "event": event, "count": units,
                                    "error": f"{type(e).__name__}: {e}"[:300], "payload": payload})
        raise


async def _push_charged(Actor, items: list[dict], event: str, batch: int = 100) -> tuple[int, bool]:
    """Charge each batch, then push exactly the paid items. Returns (pushed, stopped_at_charge_limit)."""
    pushed = 0
    for i in range(0, len(items), batch):
        chunk = items[i : i + batch]
        paid = await charge_before_push(Actor, event, len(chunk))
        if paid:
            part = chunk[:paid]
            await deliver_paid(Actor, event, paid, lambda part=part: Actor.push_data(part), part)
            pushed += paid
        if paid < len(chunk):
            return pushed, True
    return pushed, False


# ---------------------------------------------------------------------------- apify
async def apify_main() -> None:
    from apify import Actor

    async with Actor:
        inp = await Actor.get_input() or {}
        try:
            result = await asyncio.to_thread(run, inp)
        except ValueError as e:
            await Actor.fail(status_message=f"Invalid input: {e}")
            return
        try:
            pushed, stopped = await _push_charged(Actor, result["records"], PPE_EVENT)
        except ChargeError as e:
            await Actor.fail(status_message=str(e))
            return
        result["summary"]["records_pushed"] = pushed
        if stopped:
            result["summary"]["delivery_stopped"] = "charge_limit_reached"
        await Actor.set_value("SUMMARY", result["summary"])
        await Actor.set_status_message(f"{pushed} normalized job records from {len(result['summary']['boards'])} boards")


def cli_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--input", required=True)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    with open(a.input, encoding="utf-8") as fh:
        result = run(json.load(fh))
    text = json.dumps(result, indent=2, ensure_ascii=True)
    if a.out:
        open(a.out, "w", encoding="utf-8").write(text)
        print(json.dumps(result["summary"], indent=2))
    else:
        print(text)
    return 0


def entrypoint() -> None:
    if os.environ.get("APIFY_IS_AT_HOME") or os.environ.get("ACTOR_RUN_ID") or os.environ.get("APIFY_LOCAL_STORAGE_DIR"):
        asyncio.run(apify_main())
    else:
        sys.exit(cli_main())


if __name__ == "__main__":
    entrypoint()
