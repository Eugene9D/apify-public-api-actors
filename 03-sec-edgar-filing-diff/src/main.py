"""SEC EDGAR Filing Diff: official XBRL company-facts deltas, restatement detector and 8-K signal feed.

Uses only the official SEC JSON APIs (data.sec.gov companyfacts + submissions, and
sec.gov/files/company_tickers.json for ticker lookup) with a declared User-Agent and a
client-side rate limit well under SEC's 10 requests/second fair-access policy.

For each issuer it emits one record with:
  * latest vs prior-period values and deltas for revenue, net income, operating cash flow,
    cash, total assets and shares outstanding (annual YoY, quarterly YoY, sequential);
  * restated prior-period values: the same concept + period reported with a different
    value in a later filing (original vs latest, delta, %), split from minor revisions;
  * filing signals: 8-K Item 4.02 non-reliance, Item 4.01 auditor change, amended
    10-K/A or 10-Q/A, earnings releases.

Runs three ways:
  * Apify Actor:   python -m src
  * CLI:           python src/main.py --input input.json [--out result.json]
  * Library:       from main import run; run({...}, fetch=my_fetcher)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

ACTOR_NAME = "sec-edgar-filing-diff"
VERSION = "1.0.0"
PPE_EVENT = "issuer_filing_diff"
DEFAULT_USER_AGENT = "PlayRocketsResearch/1.0 (support@agentcartfix.com)"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{accn}/{doc}"

METRICS: dict[str, dict] = {
    "revenue": {"kind": "duration", "unit": "USD", "concepts": [
        ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"), ("us-gaap", "Revenues"),
        ("us-gaap", "SalesRevenueNet"), ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
        ("us-gaap", "RevenuesNetOfInterestExpense")]},
    "net_income": {"kind": "duration", "unit": "USD", "concepts": [("us-gaap", "NetIncomeLoss"), ("us-gaap", "ProfitLoss")]},
    "operating_cash_flow": {"kind": "duration", "unit": "USD", "concepts": [
        ("us-gaap", "NetCashProvidedByUsedInOperatingActivities")]},
    "cash": {"kind": "instant", "unit": "USD", "concepts": [
        ("us-gaap", "CashAndCashEquivalentsAtCarryingValue"),
        ("us-gaap", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents")]},
    "total_assets": {"kind": "instant", "unit": "USD", "concepts": [("us-gaap", "Assets")]},
    "shares_outstanding": {"kind": "instant", "unit": "shares", "concepts": [
        ("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding")]},
}

ITEMS_8K = {
    "1.01": "Entry into a Material Definitive Agreement", "1.02": "Termination of a Material Definitive Agreement",
    "1.03": "Bankruptcy or Receivership", "1.05": "Material Cybersecurity Incidents",
    "2.01": "Completion of Acquisition or Disposition of Assets", "2.02": "Results of Operations and Financial Condition",
    "2.03": "Creation of a Direct Financial Obligation", "2.05": "Costs Associated with Exit or Disposal Activities",
    "2.06": "Material Impairments", "3.01": "Notice of Delisting or Failure to Satisfy a Listing Rule",
    "3.02": "Unregistered Sales of Equity Securities", "3.03": "Material Modification to Rights of Security Holders",
    "4.01": "Changes in Registrant's Certifying Accountant",
    "4.02": "Non-Reliance on Previously Issued Financial Statements or a Related Audit Report",
    "5.01": "Changes in Control of Registrant", "5.02": "Departure or Appointment of Directors or Officers",
    "5.03": "Amendments to Articles of Incorporation or Bylaws; Change in Fiscal Year",
    "5.07": "Submission of Matters to a Vote of Security Holders", "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events", "9.01": "Financial Statements and Exhibits",
}


class NotFound(Exception):
    pass


# ----------------------------------------------------------------------------- http
def make_fetcher(user_agent: str = DEFAULT_USER_AGENT, min_interval: float = 0.15, timeout: float = 60.0,
                 retries: int = 3) -> Callable[[str], Any]:
    if "@" not in user_agent:
        raise ValueError("SEC fair-access policy requires a User-Agent with a contact email")
    lock = threading.Lock()
    last = [0.0]

    def fetch(url: str) -> Any:
        req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
        for attempt in range(retries + 1):
            with lock:
                wait = last[0] + min_interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                last[0] = time.monotonic()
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

    return fetch


# --------------------------------------------------------------------------- issuers
def resolve_issuers(raw: list, fetch: Callable[[str], Any]) -> list[dict]:
    out, tickers_needed = [], []
    for item in raw:
        s = str(item).strip().upper()
        m = re.fullmatch(r"(?:CIK)?0*(\d{1,10})", s)
        if m:
            out.append({"input": str(item), "cik": m.group(1).zfill(10)})
        elif re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", s):
            tickers_needed.append((str(item), s))
            out.append({"input": str(item), "cik": None, "ticker": s})
        else:
            raise ValueError(f"Unrecognized issuer {item!r}: use a CIK (320193 / CIK0000320193) or ticker (AAPL)")
    if tickers_needed:
        table = fetch(TICKERS_URL)
        by_ticker = {str(v["ticker"]).upper(): str(v["cik_str"]).zfill(10) for v in table.values()}
        for rec in out:
            if rec.get("cik") is None:
                rec["cik"] = by_ticker.get(rec["ticker"].replace(".", "-")) or by_ticker.get(rec["ticker"])
    seen, uniq = set(), []
    for rec in out:
        key = rec["cik"] or rec["input"]
        if key not in seen:
            seen.add(key)
            uniq.append(rec)
    return uniq


# ----------------------------------------------------------------------------- facts
def _d(s: str) -> date:
    return date.fromisoformat(s)


def _days(f: dict) -> int | None:
    if not f.get("start"):
        return None
    return (_d(f["end"]) - _d(f["start"])).days


def period_class(f: dict) -> str:
    d = _days(f)
    if d is None:
        return "instant"
    if 80 <= d <= 100:
        return "quarter"
    if 350 <= d <= 380:
        return "annual"
    return "other"


def _fact_view(f: dict) -> dict:
    return {k: f.get(k) for k in ("start", "end", "val", "form", "filed", "accn", "fy", "fp") if f.get(k) is not None}


def current_values(facts: list[dict]) -> dict[tuple, dict]:
    """(start, end) -> most recently filed fact for that period (the value as currently reported)."""
    best: dict[tuple, dict] = {}
    for f in facts:
        k = (f.get("start"), f["end"])
        if k not in best or (f.get("filed", ""), f.get("accn", "")) > (best[k].get("filed", ""), best[k].get("accn", "")):
            best[k] = f
    return best


def _find_prior(cur: dict, pool: list[dict], days_back: int, tol: int = 25) -> dict | None:
    target = _d(cur["end"]) - timedelta(days=days_back)
    cands = [f for f in pool if abs((_d(f["end"]) - target).days) <= tol and f["end"] != cur["end"]]
    return min(cands, key=lambda f: abs((_d(f["end"]) - target).days)) if cands else None


def _cmp(basis: str, cur: dict, prior: dict | None) -> dict | None:
    if not prior:
        return None
    delta = cur["val"] - prior["val"]
    pct = round(delta / abs(prior["val"]) * 100, 3) if prior["val"] else None
    return {"basis": basis, "current": _fact_view(cur), "prior": _fact_view(prior), "delta": delta, "delta_pct": pct}


def pick_concept(facts_root: dict, spec: dict) -> tuple[str, str, list[dict]] | None:
    best = None
    for tax, name in spec["concepts"]:
        units = (((facts_root.get(tax) or {}).get(name) or {}).get("units") or {})
        rows = [f for f in units.get(spec["unit"], []) if isinstance(f.get("val"), (int, float)) and f.get("end")]
        if not rows:
            continue
        latest_end = max(f["end"] for f in rows)
        if best is None or latest_end > best[3]:
            best = (tax, name, rows, latest_end)
    return best[:3] if best else None


def compute_metric(facts_root: dict, spec: dict) -> dict | None:
    picked = pick_concept(facts_root, spec)
    if not picked:
        return None
    tax, name, rows = picked
    cur_vals = list(current_values(rows).values())
    out: dict[str, Any] = {"concept": f"{tax}:{name}", "unit": spec["unit"], "kind": spec["kind"], "comparisons": []}
    if spec["kind"] == "instant":
        pool = sorted(cur_vals, key=lambda f: f["end"])
        latest = pool[-1]
        out["latest"] = _fact_view(latest)
        older = [f for f in pool if (_d(latest["end"]) - _d(f["end"])).days >= 60]
        seq = older[-1] if older else None
        out["comparisons"] = [c for c in (_cmp("prior_reported_date", latest, seq), _cmp("year_over_year", latest, _find_prior(latest, pool, 365))) if c]
        return out
    annual = sorted((f for f in cur_vals if period_class(f) == "annual"), key=lambda f: f["end"])
    quarter = sorted((f for f in cur_vals if period_class(f) == "quarter"), key=lambda f: f["end"])
    latest_any = max(annual[-1:] + quarter[-1:], key=lambda f: (f["end"], period_class(f) == "annual"), default=None)
    if latest_any is None:
        return None
    out["latest"] = {**_fact_view(latest_any), "period": period_class(latest_any)}
    comps = []
    if annual:
        comps.append(_cmp("annual_year_over_year", annual[-1], _find_prior(annual[-1], annual, 365)))
    if quarter:
        comps.append(_cmp("quarter_year_over_year", quarter[-1], _find_prior(quarter[-1], quarter, 364)))
        comps.append(_cmp("quarter_sequential", quarter[-1], _find_prior(quarter[-1], quarter, 91)))
    out["comparisons"] = [c for c in comps if c]
    return out


def detect_restatements(facts_root: dict, cutoff: date, tolerance_pct: float, tracked: set[str],
                        scan_all: bool) -> tuple[list[dict], int]:
    """Same concept + unit + period reported with different values across filings."""
    found, minor = [], 0
    for tax, concepts in facts_root.items():
        for name, body in concepts.items():
            cname = f"{tax}:{name}"
            if not scan_all and cname not in tracked:
                continue
            for unit, rows in (body.get("units") or {}).items():
                groups: dict[tuple, list[dict]] = defaultdict(list)
                for f in rows:
                    if f.get("end") and isinstance(f.get("val"), (int, float)) and _d(f["end"]) >= cutoff:
                        groups[(f.get("start"), f["end"])].append(f)
                for (start, end), fs in groups.items():
                    if len({f["val"] for f in fs}) < 2:
                        continue
                    fs.sort(key=lambda f: (f.get("filed", ""), f.get("accn", "")))
                    orig, last = fs[0], fs[-1]
                    if orig["val"] == last["val"]:
                        changed = next(f for f in fs if f["val"] != orig["val"])
                        last = changed
                    delta = last["val"] - orig["val"]
                    pct = round(delta / abs(orig["val"]) * 100, 4) if orig["val"] else None
                    is_minor = pct is not None and abs(pct) < tolerance_pct
                    if is_minor:
                        minor += 1
                        continue
                    found.append({
                        "concept": cname, "unit": unit, "tracked_metric": cname in tracked,
                        "period_start": start, "period_end": end, "period": period_class({"start": start, "end": end}),
                        "original_val": orig["val"], "original_form": orig.get("form"), "original_filed": orig.get("filed"),
                        "original_accn": orig.get("accn"),
                        "restated_val": last["val"], "restated_form": last.get("form"), "restated_filed": last.get("filed"),
                        "restated_accn": last.get("accn"),
                        "delta": delta, "delta_pct": pct, "distinct_values": len({f["val"] for f in fs}),
                        "classification": "RESTATED_OR_RECLASSIFIED",
                    })
    found.sort(key=lambda r: (not r["tracked_metric"], -(abs(r["delta_pct"]) if r["delta_pct"] is not None else 1e9),
                              r["concept"], r["period_end"]))
    return found, minor


# ----------------------------------------------------------------------- submissions
def filing_signals(subs: dict, cik_int: int, since: date) -> dict:
    recent = ((subs.get("filings") or {}).get("recent") or {})
    n = len(recent.get("form") or [])
    col = lambda k: recent.get(k) or [None] * n  # noqa: E731
    forms, dates, accns, items, docs, rdates = (col("form"), col("filingDate"), col("accessionNumber"),
                                                col("items"), col("primaryDocument"), col("reportDate"))
    eight_k, amendments = [], []
    for i in range(n):
        if not dates[i] or _d(dates[i]) < since:
            continue
        url = ARCHIVE_URL.format(cik_int=cik_int, accn=(accns[i] or "").replace("-", ""), doc=docs[i] or "")
        if forms[i] in ("8-K", "8-K/A"):
            codes = [c.strip() for c in (items[i] or "").split(",") if c.strip()]
            eight_k.append({"form": forms[i], "filed": dates[i], "accn": accns[i], "items": codes,
                            "item_descriptions": [ITEMS_8K.get(c, "Other") for c in codes], "url": url})
        elif forms[i] in ("10-K/A", "10-Q/A", "20-F/A", "40-F/A"):
            amendments.append({"form": forms[i], "filed": dates[i], "accn": accns[i], "report_date": rdates[i], "url": url})
    return {"recent_8k": eight_k, "amended_periodic_reports": amendments}


# ------------------------------------------------------------------------------- run
def process_issuer(iss: dict, fetch: Callable[[str], Any], opts: dict, as_of: date) -> dict:
    cik = iss["cik"]
    facts = fetch(COMPANYFACTS_URL.format(cik=cik))
    subs = fetch(SUBMISSIONS_URL.format(cik=cik)) if opts["include_filings"] else {}
    root = facts.get("facts") or {}
    metrics = {k: compute_metric(root, spec) for k, spec in METRICS.items()}
    metrics = {k: v for k, v in metrics.items() if v}
    tracked = {m["concept"] for m in metrics.values()}
    cutoff = as_of - timedelta(days=int(365 * opts["lookback_years"]))
    restatements, minor = detect_restatements(root, cutoff, opts["restatement_tolerance_pct"], tracked, opts["scan_all_concepts"])
    sig = filing_signals(subs, int(cik), as_of - timedelta(days=int(opts["recent_filings_days"]))) if subs else {
        "recent_8k": [], "amended_periodic_reports": []}
    signals = []
    if any("4.02" in f["items"] for f in sig["recent_8k"]):
        signals.append("NON_RELIANCE_8K_ITEM_4_02")
    if any("4.01" in f["items"] for f in sig["recent_8k"]):
        signals.append("AUDITOR_CHANGE_8K_ITEM_4_01")
    if sig["amended_periodic_reports"]:
        signals.append("AMENDED_PERIODIC_REPORT")
    if any(r["tracked_metric"] for r in restatements):
        signals.append("TRACKED_METRIC_PRIOR_PERIOD_RESTATED")
    elif restatements:
        signals.append("XBRL_PRIOR_PERIOD_VALUE_REVISED")
    if any("2.02" in f["items"] for f in sig["recent_8k"]):
        signals.append("EARNINGS_RELEASE_8K_ITEM_2_02")
    return {
        "cik": cik,
        "entity_name": facts.get("entityName") or subs.get("name"),
        "tickers": subs.get("tickers") or ([iss["ticker"]] if iss.get("ticker") else []),
        "exchanges": subs.get("exchanges") or [],
        "sic": subs.get("sic"),
        "sic_description": subs.get("sicDescription"),
        "fiscal_year_end": subs.get("fiscalYearEnd"),
        "metrics": metrics,
        "restatements": restatements[: opts["max_restatements"]],
        "restatement_count": len(restatements),
        "tracked_metric_restatement_count": sum(1 for r in restatements if r["tracked_metric"]),
        "minor_revisions_below_tolerance": minor,
        "recent_8k": sig["recent_8k"][: opts["max_filings"]],
        "amended_periodic_reports": sig["amended_periodic_reports"],
        "signals": signals,
        "source_urls": [COMPANYFACTS_URL.format(cik=cik)] + ([SUBMISSIONS_URL.format(cik=cik)] if subs else []),
        "as_of": as_of.isoformat(),
    }


def run(inp: dict, fetch: Callable[[str], Any] | None = None) -> dict:
    raw = inp.get("issuers") or inp.get("ciks") or []
    if isinstance(raw, (str, int)):
        raw = [raw]
    if not raw:
        raise ValueError("Provide `issuers`: CIKs (320193, CIK0000320193) or tickers (AAPL)")
    opts = {
        "lookback_years": float(inp.get("lookback_years", 3)),
        "restatement_tolerance_pct": float(inp.get("restatement_tolerance_pct", 1.0)),
        "scan_all_concepts": bool(inp.get("scan_all_concepts", True)),
        "max_restatements": int(inp.get("max_restatements", 50)),
        "include_filings": bool(inp.get("include_filings", True)),
        "recent_filings_days": int(inp.get("recent_filings_days", 365)),
        "max_filings": int(inp.get("max_filings", 25)),
    }
    as_of = date.fromisoformat(inp["as_of_date"]) if inp.get("as_of_date") else datetime.now(timezone.utc).date()
    fetch = fetch or make_fetcher(inp.get("user_agent") or DEFAULT_USER_AGENT)
    issuers = resolve_issuers(raw, fetch)
    records, errors = [], []
    for iss in issuers:
        if not iss.get("cik"):
            errors.append({"input": iss["input"], "error": "ticker_not_found"})
            continue
        try:
            records.append(process_issuer(iss, fetch, opts, as_of))
        except NotFound:
            errors.append({"input": iss["input"], "cik": iss["cik"], "error": "no_xbrl_company_facts"})
        except Exception as e:
            errors.append({"input": iss["input"], "cik": iss["cik"], "error": f"{type(e).__name__}: {e}"[:300]})
    summary = {
        "actor": ACTOR_NAME, "version": VERSION, "as_of": as_of.isoformat(),
        "issuers_requested": len(issuers), "issuers_processed": len(records), "errors": errors,
        "issuers_with_restatements": sum(1 for r in records if r["restatement_count"]),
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
        try:  # never deliver an issuer diff before its charge is confirmed
            pushed, stopped = await _push_charged(Actor, result["records"], PPE_EVENT)
        except ChargeError as e:
            await Actor.fail(status_message=str(e))
            return
        result["summary"]["records_pushed"] = pushed
        if stopped:
            result["summary"]["delivery_stopped"] = "charge_limit_reached"
        await Actor.set_value("SUMMARY", result["summary"])
        await Actor.set_status_message(f"{pushed} issuer diffs; {result['summary']['issuers_with_restatements']} with restatements")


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
