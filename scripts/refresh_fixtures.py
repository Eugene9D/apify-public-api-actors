"""Re-record offline replay fixtures for actors 02, 03 and 04 from the live official APIs.

Each actor's real `run()` is executed with a recording fetcher; responses are trimmed to
keep the repo small and saved as {url: payload} maps in <actor>/fixtures/live_capture.json.
Tests replay them when the network is unavailable. Usage:

    python scripts/refresh_fixtures.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Fixed inputs shared with tests/test_all_5_actors.py (keep in sync).
ATS_INPUT = {"sources": ["greenhouse:stripe", "ashby:apify", "lever:palantir", "workable:huggingface"],
             "max_jobs_per_board": 0}
SEC_INPUT = {"issuers": ["CIK0000320193", "MSFT"], "as_of_date": "2026-12-12"}
FDA_INPUT = {"date_from": "2026-11-01", "date_to": "2026-12-12", "max_records_per_category": 10,
             "vehicles": [{"make": "honda", "model": "accord", "model_year": 2020}]}


def load(actor_dir: str, name: str):
    path = os.path.join(ROOT, actor_dir, "src", "main.py")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def record(fetch):
    store: dict = {}

    def wrapped(url: str):
        data = fetch(url)
        store[url] = data
        return data

    return wrapped, store


def save(actor_dir: str, store: dict, meta: dict) -> str:
    path = os.path.join(ROOT, actor_dir, "fixtures", "live_capture.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"_meta": meta, "responses": store}, fh, ensure_ascii=True, separators=(",", ":"))
    return f"{path} ({os.path.getsize(path) // 1024} KB)"


def trim_ats(store: dict) -> dict:
    out = {}
    for url, payload in store.items():
        jobs = payload.get("jobs") if isinstance(payload, dict) else payload
        # Keep salary-bearing jobs first so salary parsing stays covered offline.
        def has_pay(j):
            blob = json.dumps(j)
            return "compensation" in blob and "minValue\": 1" in blob or "salary range" in blob.lower() or "pay_input_ranges\": [{" in blob
        ordered = sorted(jobs, key=lambda j: (not has_pay(j),))
        kept = ordered[:8]
        for j in kept:
            for k in ("descriptionHtml", "description", "descriptionPlain", "descriptionBody", "descriptionBodyPlain", "opening", "openingPlain"):
                if isinstance(j.get(k), str) and len(j[k]) > 2500 and k != "content":
                    j[k] = j[k][:2500]
            j.pop("lists", None)
            if "offices" in j:
                for o in j["offices"]:
                    o["child_ids"] = o.get("child_ids", [])[:3]
        out[url] = ({**payload, "jobs": kept} if isinstance(payload, dict) else kept)
    return out


def trim_sec(store: dict, records: list[dict]) -> dict:
    out = {}
    for url, payload in store.items():
        if "companyfacts" in url:
            keep = set()
            rec = next((r for r in records if r["cik"] in url), None)
            if rec:
                keep |= {m["concept"] for m in rec["metrics"].values()}
                keep |= {r["concept"] for r in rec["restatements"][:10]}
            facts = {}
            for tax, concepts in payload["facts"].items():
                for name, body in concepts.items():
                    if f"{tax}:{name}" in keep:
                        units = {u: [f for f in rows if f.get("end", "") >= "2021-01-01"] for u, rows in body["units"].items()}
                        facts.setdefault(tax, {})[name] = {"label": body.get("label"), "units": units}
            out[url] = {"cik": payload["cik"], "entityName": payload["entityName"], "facts": facts}
        elif "submissions" in url:
            recent = payload["filings"]["recent"]
            trimmed = {k: v[:80] for k, v in recent.items()}
            out[url] = {k: payload.get(k) for k in ("cik", "name", "tickers", "exchanges", "sic", "sicDescription", "fiscalYearEnd")}
            out[url]["filings"] = {"recent": trimmed, "files": []}
        elif "company_tickers" in url:
            out[url] = {k: v for k, v in payload.items() if v["ticker"] in ("AAPL", "MSFT", "NVDA", "BRK-B")}
    return out


def main() -> int:
    ats = load("02-ats-jobs-unified-feed", "ats_main")
    f, store = record(ats.http_get_json)
    res = ats.run(ATS_INPUT, fetch=f)
    print("ATS", res["summary"]["records"], save("02-ats-jobs-unified-feed", trim_ats(store), {"input": ATS_INPUT}))

    sec = load("03-sec-edgar-filing-diff", "sec_main")
    f, store = record(sec.make_fetcher())
    res = sec.run(SEC_INPUT, fetch=f)
    print("SEC", res["summary"]["issuers_processed"], save("03-sec-edgar-filing-diff", trim_sec(store, res["records"]), {"input": SEC_INPUT}))

    fda = load("04-fda-nhtsa-recall-sentinel", "fda_main")
    f, store = record(fda.http_get_json)
    res = fda.run(FDA_INPUT, fetch=f)
    print("FDA", res["summary"]["alerts"], save("04-fda-nhtsa-recall-sentinel", store, {"input": FDA_INPUT}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
