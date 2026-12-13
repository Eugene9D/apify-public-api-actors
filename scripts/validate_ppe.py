"""Pre-push gate: validate all 7 Pay-Per-Event definitions across the 6-Actor fleet before any deploy.

    python3 scripts/validate_ppe.py [--root FLEET_DIR]

Fails (exit 1, every problem listed) when a .actor/pay_per_event.json is missing, unparseable,
has missing or extra events, a non-positive or non-numeric price, empty title or description, or
when src/main.py does not bill the event through the charge_before_push gate. Exit 0 prints the
price table to configure in Apify Console > Actor > Publication > Monetization.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys

EXPECTED_EVENTS = {
    "01-transcript-quote-to-edl": ("verified_transcript_export",),
    "02-ats-jobs-unified-feed": ("normalized_job_record",),
    "03-sec-edgar-filing-diff": ("issuer_filing_diff",),
    "04-fda-nhtsa-recall-sentinel": ("recall_safety_alert",),
    "05-n8n-structured-output-healer": ("structured_output_heal", "n8n_replay_pack"),
    "06-chatgpt-shopping-ucp-audit": ("storefront_b2a_readiness_audit",),
}
EXPECTED_TOTAL = 7
MAX_SANE_PRICE_USD = 100.0
BANNED_DASHES = (chr(0x2014), chr(0x2013))


def validate(root: str) -> tuple[list[str], list[tuple[str, str, float, str]]]:
    errors: list[str] = []
    rows: list[tuple[str, str, float, str]] = []
    total = sum(len(v) for v in EXPECTED_EVENTS.values())
    if total != EXPECTED_TOTAL:
        errors.append(f"validator expects {EXPECTED_TOTAL} events but lists {total}")
    for actor, expected in EXPECTED_EVENTS.items():
        try:
            with open(os.path.join(root, actor, "src", "main.py"), encoding="utf-8") as fh:
                src = fh.read()
        except FileNotFoundError:
            src = None
            errors.append(f"{actor}: missing src/main.py")
        if src is not None and "charge_before_push(" not in src:
            errors.append(f"{actor}: src/main.py does not bill through charge_before_push")
        path = os.path.join(root, actor, ".actor", "pay_per_event.json")
        try:
            with open(path, encoding="utf-8") as fh:
                ppe = json.load(fh)
        except FileNotFoundError:
            errors.append(f"{actor}: missing .actor/pay_per_event.json")
            continue
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            errors.append(f"{actor}: pay_per_event.json is not valid JSON ({e})")
            continue
        if not isinstance(ppe, dict):
            errors.append(f"{actor}: pay_per_event.json must be an object of events")
            continue
        missing = sorted(set(expected) - set(ppe))
        extra = sorted(set(ppe) - set(expected))
        if missing:
            errors.append(f"{actor}: missing PPE events {missing}")
        if extra:
            errors.append(f"{actor}: unexpected PPE events {extra}")
        for ev in expected:
            spec = ppe.get(ev)
            if spec is None:
                continue
            if not isinstance(spec, dict):
                errors.append(f"{actor}.{ev}: definition must be an object")
                continue
            if not re.fullmatch(r"[a-z][a-z0-9_]+", ev) or ev.startswith("apify"):
                errors.append(f"{actor}.{ev}: invalid event name")
            price = spec.get("eventPriceUsd")
            if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) \
                    or price <= 0 or price > MAX_SANE_PRICE_USD:
                errors.append(f"{actor}.{ev}: eventPriceUsd must be a number in (0, {MAX_SANE_PRICE_USD}], got {price!r}")
                price = None
            title, desc = spec.get("eventTitle"), spec.get("eventDescription")
            if not isinstance(title, str) or not title.strip():
                errors.append(f"{actor}.{ev}: eventTitle is empty")
            if not isinstance(desc, str) or len(desc.strip()) < 30:
                errors.append(f"{actor}.{ev}: eventDescription is missing or shorter than 30 chars")
            if any(ch in f"{title}{desc}" for ch in BANNED_DASHES):
                errors.append(f"{actor}.{ev}: em/en dash in title or description")
            if src is not None and f'"{ev}"' not in src:
                errors.append(f"{actor}.{ev}: event is never referenced in src/main.py")
            if price is not None and isinstance(title, str):
                rows.append((actor, ev, float(price), title))
    if not errors and len(rows) != EXPECTED_TOTAL:
        errors.append(f"expected {EXPECTED_TOTAL} valid PPE events, found {len(rows)}")
    return errors, rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate the fleet's Pay-Per-Event definitions")
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    a = ap.parse_args(argv)
    errors, rows = validate(a.root)
    if errors:
        for e in errors:
            print(f"PPE ERROR: {e}", file=sys.stderr)
        print(f"PPE validation failed: {len(errors)} problem(s); nothing was pushed", file=sys.stderr)
        return 1
    print(f"PPE validation passed: {len(rows)} events")
    for actor, ev, price, title in rows:
        print(f"  {actor:34s} {ev:28s} ${price:<8g} {title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
