"""FDA + NHTSA Recall Sentinel: official openFDA enforcement + NHTSA recall feed, normalized alerts.

Queries only official public government APIs:
  * openFDA  https://api.fda.gov/{food|drug|device}/enforcement.json
  * NHTSA    https://api.nhtsa.gov/recalls/recallsByVehicle
and normalizes them into one deterministic alert shape: severity (CRITICAL / HIGH /
MODERATE / LOW / UNCLASSIFIED), FDA class, firm, product, reason, lot / UPC / NDC codes,
expiration dates, distribution, ISO dates, source URL and a ready-to-post Markdown block.

Runs three ways:
  * Apify Actor:   python -m src
  * CLI:           python src/main.py --input input.json [--out result.json] [--md alerts.md]
  * Library:       from main import run; run({...}, fetch=my_fetcher)
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

ACTOR_NAME = "fda-nhtsa-recall-sentinel"
VERSION = "1.0.0"
PPE_EVENT = "recall_safety_alert"
USER_AGENT = "PlayRocketsResearch/1.0 (support@agentcartfix.com) recall-sentinel"
FDA_URL = "https://api.fda.gov/{category}/enforcement.json"
NHTSA_URL = "https://api.nhtsa.gov/recalls/recallsByVehicle"
NHTSA_PUBLIC_URL = "https://www.nhtsa.gov/recalls?nhtsaId={campaign}"
FDA_CATEGORIES = ("food", "drug", "device")
FDA_PAGE_MAX = 1000
FDA_SKIP_MAX = 25000

SEVERITY = {
    "Class I": ("CRITICAL", 1, "Reasonable probability that use of or exposure to the product will cause serious adverse health consequences or death."),
    "Class II": ("MODERATE", 3, "Use of or exposure to the product may cause temporary or medically reversible adverse health consequences."),
    "Class III": ("LOW", 4, "Use of or exposure to the product is not likely to cause adverse health consequences."),
}
DASH_CHARS = dict.fromkeys([0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212], "-")  # unicode dashes to ASCII

_UPC_LABELED = re.compile(r"(?:UPC|U\.P\.C\.|GTIN|EAN|bar\s?code)\s*(?:#|no\.?|code|codes|number|numbers)?\s*[:#]?\s*((?:\d[\s-]?){10,13}\d)", re.I)
_UPC_SPACED = re.compile(r"(?<![\d-])(\d\s\d{5}\s\d{5}\s\d)(?![\d-])")
_NDC = re.compile(r"(?<![\d-])(\d{4,5}-\d{3,4}-\d{1,2})(?![\d-])")
_LOT_LABEL = re.compile(r"\b(?:lots|lot|batches|batch)\b\.?\s*(?:#|numbers|number|nos\.?|no\.?|codes|code)?\s*[:#]?\s*", re.I)
_LOT_TOKEN = re.compile(r"^[A-Z0-9][A-Z0-9\-/.]{2,24}$", re.I)
_EXP = re.compile(r"\b(?:exp(?:iration|iry)?\.?\s*(?:date)?|best\s+by|use\s+by|sell\s+by|bb)\s*[:#]?\s*"
                  r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}-\d{1,2}-\d{2,4}|[A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s+\d{4}|[A-Z][a-z]{2,8}\.?\s+\d{4})", re.I)


class NotFound(Exception):
    pass


# ------------------------------------------------------------------------------ http
def http_get_json(url: str, timeout: float = 45.0, retries: int = 3) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(url) from e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(60.0, 2.0 * (2**attempt)))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < retries:
                time.sleep(2.0 * (2**attempt))
                continue
            raise
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------------- helpers
def clean(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "").translate(DASH_CHARS)).strip()


def ymd_to_iso(s: Any) -> str | None:
    s = str(s or "").strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    return None


def dmy_to_iso(s: Any) -> str | None:
    """NHTSA ReportReceivedDate is DD/MM/YYYY."""
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(s or "").strip())
    if not m:
        return ymd_to_iso(s)
    d, mo, y = map(int, m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def extract_codes(*texts: str) -> dict:
    blob = " \n ".join(t for t in texts if t)
    upcs: list[str] = []
    for m in _UPC_LABELED.finditer(blob):
        digits = re.sub(r"\D", "", m.group(1))
        if 11 <= len(digits) <= 14 and digits not in upcs:
            upcs.append(digits)
    for m in _UPC_SPACED.finditer(blob):
        digits = re.sub(r"\D", "", m.group(1))
        if digits not in upcs:
            upcs.append(digits)
    ndcs = list(dict.fromkeys(_NDC.findall(blob)))
    lots: list[str] = []
    for m in _LOT_LABEL.finditer(blob):
        tail = blob[m.end() : m.end() + 400]
        for tok in re.split(r"[,;]\s*|\s+and\s+|\s+&\s+|\s+", tail):
            tok = tok.strip().strip(".:()")
            if not tok:
                continue
            if re.match(r"(?i)exp|best|use|sell|upc|ndc|size|count|item|product|code", tok):
                break
            if _LOT_TOKEN.match(tok) and re.search(r"\d", tok) and tok not in lots and tok not in ndcs:
                lots.append(tok)
            elif not re.search(r"\d", tok):
                break
            if len(lots) >= 100:
                break
    exps = list(dict.fromkeys(m.group(1) for m in _EXP.finditer(blob)))
    return {"lot_codes": lots[:100], "upc_codes": upcs[:50], "ndc_codes": ndcs[:50], "expiration_dates": exps[:50]}


def _md(a: dict) -> str:
    head = f"### [{a['severity']}] {a['classification'] or 'Recall'} {a['category']} recall: {a['firm']}"
    lines = [head, f"- Product: {a['product'][:400]}", f"- Reason: {a['reason'][:400]}"]
    if a["lot_codes"]:
        lines.append(f"- Lots: {', '.join(a['lot_codes'][:20])}")
    if a["upc_codes"]:
        lines.append(f"- UPC: {', '.join(a['upc_codes'][:10])}")
    if a["ndc_codes"]:
        lines.append(f"- NDC: {', '.join(a['ndc_codes'][:10])}")
    lines.append(f"- ID: {a['alert_id']} | Reported: {a['report_date'] or 'n/a'} | Status: {a['status'] or 'n/a'}")
    if a["distribution"]:
        lines.append(f"- Distribution: {a['distribution'][:300]}")
    if a.get("remedy"):
        lines.append(f"- Remedy: {a['remedy'][:300]}")
    lines.append(f"- Source: {a['source_url']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- openFDA
def build_fda_query(date_field: str, start: date, end: date, classifications: list[str], keywords: list[str]) -> str:
    parts = [f"{date_field}:[{start.strftime('%Y%m%d')} TO {end.strftime('%Y%m%d')}]"]
    if classifications:
        parts.append("(" + " ".join(f'classification:"{c}"' for c in classifications) + ")")
    if keywords:
        ors = []
        for kw in keywords:
            kw = re.sub(r'["\\]', "", kw).strip()
            if kw:
                ors += [f'product_description:"{kw}"', f'recalling_firm:"{kw}"', f'reason_for_recall:"{kw}"']
        if ors:
            parts.append("(" + " ".join(ors) + ")")
    return " AND ".join(parts)


def fda_url(category: str, search: str, limit: int, skip: int, api_key: str | None, date_field: str) -> str:
    q = urllib.parse.quote(search, safe=':[]"()').replace("%20", "+")
    url = f"{FDA_URL.format(category=category)}?search={q}&limit={limit}&skip={skip}&sort={date_field}:desc"
    if api_key:
        url += f"&api_key={urllib.parse.quote(api_key)}"
    return url


def normalize_fda(r: dict, category: str) -> dict:
    cls = clean(r.get("classification"))
    sev, rank, meaning = SEVERITY.get(cls, ("UNCLASSIFIED", 5, "Not yet classified by FDA."))
    codes = extract_codes(r.get("code_info", ""), r.get("more_code_info", ""), r.get("product_description", ""))
    rid = clean(r.get("recall_number")) or "FDA-" + hashlib.sha1(json.dumps(r, sort_keys=True).encode()).hexdigest()[:12]
    a = {
        "alert_id": rid,
        "source": f"openfda_{category}_enforcement",
        "agency": "FDA",
        "category": category,
        "severity": sev,
        "severity_rank": rank,
        "severity_meaning": meaning,
        "classification": cls or None,
        "status": clean(r.get("status")) or None,
        "firm": clean(r.get("recalling_firm")),
        "product": clean(r.get("product_description")),
        "product_quantity": clean(r.get("product_quantity")) or None,
        "reason": clean(r.get("reason_for_recall")),
        **codes,
        "code_info_raw": clean(" ".join(filter(None, [r.get("code_info"), r.get("more_code_info")]))) or None,
        "distribution": clean(r.get("distribution_pattern")),
        "voluntary_mandated": clean(r.get("voluntary_mandated")) or None,
        "firm_city": clean(r.get("city")) or None,
        "firm_state": clean(r.get("state")) or None,
        "firm_country": clean(r.get("country")) or None,
        "event_id": clean(r.get("event_id")) or None,
        "recall_initiation_date": ymd_to_iso(r.get("recall_initiation_date")),
        "classification_date": ymd_to_iso(r.get("center_classification_date")),
        "report_date": ymd_to_iso(r.get("report_date")),
        "termination_date": ymd_to_iso(r.get("termination_date")),
        "source_url": f"{FDA_URL.format(category=category)}?search=recall_number:%22{urllib.parse.quote(rid)}%22",
        "vehicle": None,
    }
    a["markdown"] = _md(a)
    return a


def fetch_fda(category: str, search: str, max_records: int, api_key: str | None, date_field: str,
              fetch: Callable[[str], Any]) -> tuple[list[dict], int | None, list[str]]:
    rows: list[dict] = []
    total = None
    urls = []
    skip = 0
    while len(rows) < max_records and skip <= FDA_SKIP_MAX:
        limit = min(FDA_PAGE_MAX, max_records - len(rows))
        url = fda_url(category, search, limit, skip, api_key, date_field)
        urls.append(url)
        try:
            data = fetch(url)
        except NotFound:  # openFDA answers 404 NOT_FOUND for an empty result set
            break
        page = data.get("results") or []
        total = ((data.get("meta") or {}).get("results") or {}).get("total", total)
        rows += page
        skip += len(page)
        if len(page) < limit or (total is not None and skip >= total):
            break
    return rows, total, urls


# ----------------------------------------------------------------------------- NHTSA
def normalize_nhtsa(r: dict, vehicle: dict) -> dict:
    park = bool(r.get("parkIt")) or bool(r.get("parkOutSide"))
    campaign = clean(r.get("NHTSACampaignNumber"))
    summary = clean(r.get("Summary"))
    a = {
        "alert_id": f"NHTSA-{campaign}",
        "source": "nhtsa_recalls_by_vehicle",
        "agency": "NHTSA",
        "category": "vehicle",
        "severity": "CRITICAL" if park else "HIGH",
        "severity_rank": 1 if park else 2,
        "severity_meaning": ("NHTSA park-it / park-outside advisory: do not drive or park outdoors until repaired."
                             if park else "Federal motor vehicle safety recall: safety risk until remedy applied."),
        "classification": "Park It / Park Outside" if park else "Safety Recall",
        "status": None,
        "firm": clean(r.get("Manufacturer")),
        "product": clean(f"{r.get('ModelYear', vehicle.get('model_year', ''))} {r.get('Make', vehicle.get('make', ''))} {r.get('Model', vehicle.get('model', ''))}: {r.get('Component', '')}"),
        "product_quantity": None,
        "reason": clean(f"{summary} Consequence: {clean(r.get('Consequence'))}") if r.get("Consequence") else summary,
        "lot_codes": [], "upc_codes": [], "ndc_codes": [], "expiration_dates": [],
        "code_info_raw": None,
        "distribution": "",
        "voluntary_mandated": None,
        "firm_city": None, "firm_state": None, "firm_country": None, "event_id": None,
        "recall_initiation_date": None,
        "classification_date": None,
        "report_date": dmy_to_iso(r.get("ReportReceivedDate")),
        "termination_date": None,
        "source_url": NHTSA_PUBLIC_URL.format(campaign=urllib.parse.quote(campaign)),
        "remedy": clean(r.get("Remedy")),
        "component": clean(r.get("Component")),
        "over_the_air_update": bool(r.get("overTheAirUpdate")),
        "park_it": bool(r.get("parkIt")),
        "park_outside": bool(r.get("parkOutSide")),
        "vehicle": {"make": vehicle.get("make"), "model": vehicle.get("model"), "model_year": vehicle.get("model_year")},
    }
    a["markdown"] = _md(a)
    return a


# ------------------------------------------------------------------------------- run
def run(inp: dict, fetch: Callable[[str], Any] | None = None, today: date | None = None) -> dict:
    fetch = fetch or http_get_json  # resolved at call time so tests / replay can patch the module
    today = today or datetime.now(timezone.utc).date()
    if not inp.get("vehicles") and inp.get("fda_categories") == []:
        raise ValueError("Nothing to query: enable at least one fda_category or add vehicles")
    cats = [c.lower() for c in inp.get("fda_categories", list(FDA_CATEGORIES))]
    bad = [c for c in cats if c not in FDA_CATEGORIES]
    if bad:
        raise ValueError(f"fda_categories must be within {FDA_CATEGORIES}, got {bad}")
    days_back = int(inp.get("days_back", 30))
    date_to = date.fromisoformat(inp["date_to"]) if inp.get("date_to") else today
    date_from = date.fromisoformat(inp["date_from"]) if inp.get("date_from") else date_to - timedelta(days=days_back)
    if date_from > date_to:
        raise ValueError("date_from is after date_to")
    date_field = inp.get("date_field", "report_date")
    if date_field not in ("report_date", "recall_initiation_date", "center_classification_date"):
        raise ValueError("date_field must be report_date, recall_initiation_date or center_classification_date")
    classes = inp.get("classifications") or []
    bad = [c for c in classes if c not in SEVERITY]
    if bad:
        raise ValueError(f"classifications must be within {list(SEVERITY)}, got {bad}")
    keywords = [k for k in inp.get("keywords") or [] if str(k).strip()]
    max_per_cat = max(1, min(int(inp.get("max_records_per_category", 100)), FDA_SKIP_MAX))
    vehicles = inp.get("vehicles") or []
    vehicle_window = bool(inp.get("apply_date_window_to_vehicles", False))
    min_rank = {"CRITICAL": 1, "HIGH": 2, "MODERATE": 3, "LOW": 4, "UNCLASSIFIED": 5}.get(
        str(inp.get("min_severity", "UNCLASSIFIED")).upper(), 5)

    alerts: dict[str, dict] = {}
    sources = []
    search = build_fda_query(date_field, date_from, date_to, classes, keywords)
    for cat in cats:
        info = {"source": f"openfda_{cat}_enforcement", "status": "ok", "fetched": 0, "total_available": None}
        try:
            rows, total, urls = fetch_fda(cat, search, max_per_cat, inp.get("openfda_api_key"), date_field, fetch)
            info.update({"fetched": len(rows), "total_available": total, "first_url": urls[0] if urls else None})
            for r in rows:
                a = normalize_fda(r, cat)
                alerts.setdefault(a["alert_id"], a)
        except Exception as e:
            info["status"] = f"error: {type(e).__name__}: {e}"[:300]
        sources.append(info)
    for v in vehicles:
        make, model, year = str(v.get("make", "")).strip(), str(v.get("model", "")).strip(), str(v.get("model_year", "")).strip()
        if not (make and model and re.fullmatch(r"\d{4}", year)):
            raise ValueError(f"vehicle needs make, model and 4-digit model_year: {v}")
        url = f"{NHTSA_URL}?{urllib.parse.urlencode({'make': make, 'model': model, 'modelYear': year})}"
        info = {"source": "nhtsa_recalls_by_vehicle", "vehicle": f"{year} {make} {model}", "status": "ok", "fetched": 0, "url": url}
        try:
            data = fetch(url)
            rows = data.get("results") or []
            info["fetched"] = len(rows)
            for r in rows:
                a = normalize_nhtsa(r, {"make": make, "model": model, "model_year": year})
                if vehicle_window and a["report_date"] and not (date_from.isoformat() <= a["report_date"] <= date_to.isoformat()):
                    continue
                alerts.setdefault(a["alert_id"], a)
        except NotFound:
            info["status"] = "no_recalls"
        except Exception as e:
            info["status"] = f"error: {type(e).__name__}: {e}"[:300]
        sources.append(info)

    out = [a for a in alerts.values() if a["severity_rank"] <= min_rank]
    # Deterministic order: most severe first, newest report first within a severity, then id.
    out = sorted(out, key=lambda a: (a["severity_rank"], -int((a["report_date"] or "0000-00-00").replace("-", "")), a["alert_id"]))
    counts = _severity_counts(out)
    summary = {
        "actor": ACTOR_NAME, "version": VERSION,
        "window": {"date_field": date_field, "from": date_from.isoformat(), "to": date_to.isoformat()},
        "openfda_search": search, "sources": sources, "alerts": len(out), "severity_counts": counts,
        "chargeable_events": {PPE_EVENT: len(out)},
        "disclaimer": "Data from openFDA and NHTSA public APIs. openFDA results are unvalidated; do not rely on them for medical decisions.",
    }
    return {"records": out, "summary": summary, "markdown": build_digest(out, date_from.isoformat(), date_to.isoformat())}


def _severity_counts(alerts: list[dict]) -> dict[str, int]:
    return {s: sum(1 for a in alerts if a["severity"] == s) for s in ("CRITICAL", "HIGH", "MODERATE", "LOW", "UNCLASSIFIED")}


def build_digest(alerts: list[dict], date_from: str, date_to: str) -> str:
    counts = _severity_counts(alerts)
    md = [f"# Recall Sentinel digest {date_from} to {date_to}", "",
          f"Alerts: {len(alerts)} | " + " | ".join(f"{k}: {v}" for k, v in counts.items()), ""]
    md += [a["markdown"] + "\n" for a in alerts]
    return "\n".join(md)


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


# ----------------------------------------------------------------------------- apify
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
        # The digest repeats alert content, so it only ever covers the alerts that were paid for.
        w = result["summary"]["window"]
        digest = result["markdown"] if pushed == len(result["records"]) else build_digest(result["records"][:pushed], w["from"], w["to"])
        await Actor.set_value("ALERTS.md", digest, content_type="text/markdown")
        c = result["summary"]["severity_counts"]
        await Actor.set_status_message(f"{pushed} alerts (CRITICAL {c['CRITICAL']}, HIGH {c['HIGH']}, MODERATE {c['MODERATE']})")


def cli_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--input", required=True)
    ap.add_argument("--out")
    ap.add_argument("--md", help="Write the Markdown digest here")
    a = ap.parse_args(argv)
    with open(a.input, encoding="utf-8") as fh:
        result = run(json.load(fh))
    if a.md:
        open(a.md, "w", encoding="utf-8").write(result["markdown"])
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
