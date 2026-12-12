"""Run every Actor through the REAL Apify Python SDK locally, with Pay-Per-Event pricing
loaded from each .actor/pay_per_event.json and an optional max-total-charge cap.

Needs a Python env with `apify` installed (kept out of the shared test venv), e.g.:
    python3 -m venv /tmp/apify_sdk_venv && /tmp/apify_sdk_venv/bin/pip install "apify>=2.7,<4"
    /tmp/apify_sdk_venv/bin/python scripts/real_sdk_smoke.py --out /tmp/real_sdk_smoke.json

Actors 02-04 call the live public APIs here (read-only). Prints and writes a JSON report.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CASES = [
    # (actor dir, input, max_total_charge_usd or None, expectation)
    ("01-transcript-quote-to-edl", "fixtures/sample_input.json", None, {"verified_transcript_export": 1}),
    ("02-ats-jobs-unified-feed", {"sources": ["ashby:apify", "greenhouse:stripe"]}, "0.0075", {"normalized_job_record": 5}),
    ("03-sec-edgar-filing-diff", {"issuers": ["AAPL", "MSFT"]}, "0.05", {"issuer_filing_diff": 1}),
    ("04-fda-nhtsa-recall-sentinel", {"fda_categories": ["food"], "days_back": 30, "max_records_per_category": 20}, None, None),
    ("05-n8n-structured-output-healer", "fixtures/sample_input.json", None, {"structured_output_heal": 8, "n8n_replay_pack": 1}),
]


def pricing_env(actor: str) -> str:
    events = json.load(open(os.path.join(ROOT, actor, ".actor", "pay_per_event.json")))
    # On the platform an unpriced synthetic dataset-item event costs $0, but the SDK prices unknown
    # events at $1 locally, which would make push_data drop every item under a max-charge cap.
    events["apify-default-dataset-item"] = {"eventTitle": "Dataset item (unpriced)", "eventPriceUsd": 0}
    return json.dumps({"pricingModel": "PAY_PER_EVENT", "pricingPerEvent": {"actorChargeEvents": events}})


def run_case(actor: str, inp, cap: str | None) -> dict:
    storage = tempfile.mkdtemp(prefix=f"sdk_{actor[:2]}_")
    os.makedirs(os.path.join(storage, "key_value_stores", "default"))
    if isinstance(inp, str):
        shutil.copy(os.path.join(ROOT, actor, inp), os.path.join(storage, "key_value_stores", "default", "INPUT.json"))
    else:
        json.dump(inp, open(os.path.join(storage, "key_value_stores", "default", "INPUT.json"), "w"))
    # Counts must be a NON-empty map: the SDK turns an empty {} into None and then silently ignores
    # the env pricing (every event would fall back to the $1 "unknown event" local price).
    zero_counts = json.dumps({ev: 0 for ev in json.load(open(os.path.join(ROOT, actor, ".actor", "pay_per_event.json")))})
    env = {**os.environ, "APIFY_LOCAL_STORAGE_DIR": storage, "ACTOR_TEST_PAY_PER_EVENT": "true", "APIFY_PURGE_ON_START": "false",
           "APIFY_ACTOR_PRICING_INFO": pricing_env(actor), "APIFY_CHARGED_ACTOR_EVENT_COUNTS": zero_counts}
    if cap:
        env["ACTOR_MAX_TOTAL_CHARGE_USD"] = cap
    p = subprocess.run([sys.executable, "-m", "src"], cwd=os.path.join(ROOT, actor), env=env, capture_output=True, text=True, timeout=600)
    items = [json.load(open(f)) for f in sorted(glob.glob(os.path.join(storage, "datasets", "default", "0*.json")))]
    charges: dict[str, int] = {}
    for f in sorted(glob.glob(os.path.join(storage, "datasets", "charging-log", "0*.json"))):
        row = json.load(open(f))
        charges[row["event_name"]] = charges.get(row["event_name"], 0) + row["charged_count"]
    kv = sorted(os.path.basename(f) for f in glob.glob(os.path.join(storage, "key_value_stores", "default", "*")) if "__metadata__" not in f)
    shutil.rmtree(storage, ignore_errors=True)
    return {"exit_code": p.returncode, "dataset_items": len(items), "charges": charges, "kv_keys": kv,
            "stderr_tail": p.stderr.strip().splitlines()[-3:]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    a = ap.parse_args()
    import apify  # noqa: F401  (fail fast if the SDK is missing)
    report, ok = {"sdk_version": getattr(apify, "__version__", "unknown"), "cases": {}}, True
    for actor, inp, cap, expect in CASES:
        r = run_case(actor, inp, cap)
        custom = {k: v for k, v in r["charges"].items() if not k.startswith("apify-")}
        passed = r["exit_code"] == 0 and r["dataset_items"] > 0
        if expect is not None:
            passed = passed and custom == expect
        else:
            passed = passed and len(custom) == 1 and list(custom.values())[0] == r["dataset_items"]
        if cap:  # capped runs: every delivered item is paid for and nothing beyond the cap is delivered
            passed = passed and r["dataset_items"] == sum(custom.values())
        r.update({"max_total_charge_usd": cap, "custom_event_charges": custom, "passed": bool(passed)})
        report["cases"][actor] = r
        ok = ok and passed
        print(f"{'PASS' if passed else 'FAIL'} {actor}: items={r['dataset_items']} charges={custom} cap={cap}")
    report["all_passed"] = ok
    if a.out:
        json.dump(report, open(a.out, "w"), indent=2)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
