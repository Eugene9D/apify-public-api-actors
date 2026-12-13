"""Test suite for the 5-Actor Apify Pay-Per-Event fleet.

Covers, per Actor: packaging (.actor specs, PPE pricing, Dockerfile), the deterministic
engine, CLI entrypoints, the Apify runtime path (with an in-memory fake SDK that enforces
Pay-Per-Event charge limits), and live read-only smoke checks against the official public
APIs (SEC, openFDA, NHTSA, Greenhouse, Ashby, Lever) with automatic fallback to recorded
replay fixtures when the network is unavailable. Set FLEET_OFFLINE=1 to force replay.

Run:  ../bet_a_verifiedfix/.venv/bin/pytest tests/ -q
"""
from __future__ import annotations

import asyncio
import copy
import csv
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import types
from collections import Counter
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACTORS = {
    "01-transcript-quote-to-edl": ("transcript-quote-to-edl", {"verified_transcript_export": 0.5}),
    "02-ats-jobs-unified-feed": ("ats-jobs-unified-feed", {"normalized_job_record": 0.0015}),
    "03-sec-edgar-filing-diff": ("sec-edgar-filing-diff", {"issuer_filing_diff": 0.05}),
    "04-fda-nhtsa-recall-sentinel": ("fda-nhtsa-recall-sentinel", {"recall_safety_alert": 0.002}),
    "05-n8n-structured-output-healer": ("n8n-structured-output-healer", {"structured_output_heal": 0.005, "n8n_replay_pack": 0.25}),
}
LIVE_MODES_PATH = os.path.join(ROOT, "tests", "live_smoke_modes.json")
LIVE_MODES: dict[str, str] = {}


def _load(actor_dir: str, name: str):
    path = os.path.join(ROOT, actor_dir, "src", "main.py")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


T = _load("01-transcript-quote-to-edl", "fleet_a01_transcript")
ATS = _load("02-ats-jobs-unified-feed", "fleet_a02_ats")
SEC = _load("03-sec-edgar-filing-diff", "fleet_a03_sec")
FDA = _load("04-fda-nhtsa-recall-sentinel", "fleet_a04_fda")
HEAL = _load("05-n8n-structured-output-healer", "fleet_a05_heal")

sys.path.insert(0, os.path.join(ROOT, "scripts"))
import refresh_fixtures as RF  # noqa: E402  (shared fixed inputs for replay URLs)


# ============================================================================ helpers
def replay_fetcher(actor_dir: str, not_found_exc=None):
    with open(os.path.join(ROOT, actor_dir, "fixtures", "live_capture.json"), encoding="utf-8") as fh:
        responses = json.load(fh)["responses"]

    def fetch(url: str):
        if url not in responses:
            if not_found_exc:
                raise not_found_exc(url)
            raise AssertionError(f"no replay fixture for {url}")
        return copy.deepcopy(responses[url])

    return fetch


def network_ok(host: str) -> bool:
    if os.environ.get("FLEET_OFFLINE") == "1":
        return False
    try:
        socket.create_connection((host, 443), timeout=5).close()
        return True
    except OSError:
        return False


def live_or_replay(key: str, host: str, live_fn, replay_fn):
    mode = "replay"
    result = None
    if network_ok(host):
        try:
            result = live_fn()
            mode = "live"
        except Exception as e:  # network flake: fall back, but record why
            mode = f"replay (live failed: {type(e).__name__})"
    if result is None:
        result = replay_fn()
    LIVE_MODES[key] = mode
    with open(LIVE_MODES_PATH, "w", encoding="utf-8") as fh:
        json.dump(LIVE_MODES, fh, indent=2, sort_keys=True)
    return result, mode


class FakeChargingManager:
    """Mirrors apify 3.x ChargingManager: None means no limit, prices come from pay_per_event.json."""

    def __init__(self, limits: dict | None, prices: dict | None = None, ppe: bool = True):
        self.limits = limits or {}
        self.prices = dict(prices or {})
        self.ppe = ppe
        self.counts: Counter = Counter()

    def get_pricing_info(self):
        return SimpleNamespace(is_pay_per_event=self.ppe, per_event_prices=dict(self.prices) if self.ppe else {})

    def calculate_max_event_charge_count_within_limit(self, event: str):
        lim = self.limits.get(event)
        return None if lim is None else max(0, lim - self.counts[event])


def ppe_prices(mod) -> dict:
    actor_dir = os.path.dirname(os.path.dirname(os.path.abspath(mod.__file__)))
    ppe = json.load(open(os.path.join(actor_dir, ".actor", "pay_per_event.json")))
    return {k: v["eventPriceUsd"] for k, v in ppe.items()}


class FakeActor:
    """In-memory stand-in for apify.Actor with Pay-Per-Event limit enforcement and an ordered write log.

    Fault knobs: ppe=False (unmonetized run), charge_error (Actor.charge raises), short_by (the
    platform charges fewer units than requested), push_error (dataset write fails after the charge).
    """

    def __init__(self, inp: dict, limits: dict | None = None, prices: dict | None = None, ppe: bool = True,
                 charge_error: Exception | None = None, short_by: int = 0, push_error: Exception | None = None):
        self.inp = inp
        self.dataset: list = []
        self.kv: dict = {}
        self.charges: Counter = Counter()
        self.events: list = []  # ("charge", event, n) / ("push", n) / ("set", key) in call order
        self.failed = None
        self.status = None
        self.raised = None
        self.charge_error, self.short_by, self.push_error = charge_error, short_by, push_error
        self.mgr = FakeChargingManager(limits, prices, ppe)
        self.warnings: list = []
        self.log = SimpleNamespace(warning=lambda m, *a, **k: self.warnings.append(m), info=lambda *a, **k: None,
                                   error=lambda m, *a, **k: self.warnings.append(m))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_input(self):
        return copy.deepcopy(self.inp)

    async def push_data(self, data):
        items = data if isinstance(data, list) else [data]
        if self.push_error:
            raise self.push_error
        self.dataset.extend(items)
        self.events.append(("push", len(items)))

    async def set_value(self, key, value, content_type=None):
        self.kv[key] = value
        self.events.append(("set", key))

    async def charge(self, event_name, count=1):
        if not self.mgr.ppe:
            return SimpleNamespace(event_charge_limit_reached=False, charged_count=0)
        if self.charge_error:
            raise self.charge_error
        allowed = self.mgr.calculate_max_event_charge_count_within_limit(event_name)
        n = count if allowed is None else min(count, allowed)
        n = max(0, n - self.short_by)
        self.charges[event_name] += n
        self.mgr.counts[event_name] += n
        self.events.append(("charge", event_name, n))
        left = self.mgr.calculate_max_event_charge_count_within_limit(event_name)
        return SimpleNamespace(event_charge_limit_reached=left is not None and left <= 0, charged_count=n)

    async def fail(self, status_message=None):
        self.failed = status_message

    async def set_status_message(self, msg):
        self.status = msg

    def get_charging_manager(self):
        return self.mgr


def run_apify(mod, inp: dict, monkeypatch, limits: dict | None = None, allow_raise: bool = False, **faults) -> FakeActor:
    faults.setdefault("prices", ppe_prices(mod))
    actor = FakeActor(inp, limits, **faults)
    monkeypatch.setitem(sys.modules, "apify", types.SimpleNamespace(Actor=actor))
    try:
        asyncio.run(mod.apify_main())
    except Exception as e:  # noqa: BLE001  (surfaced to the test unless it opted in)
        if not allow_raise:
            raise
        actor.raised = e
    return actor


def text_files():
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".pytest_cache", "storage", ".venv")]
        for f in filenames:
            if f.endswith((".py", ".js", ".json", ".md", ".txt", ".sh", ".csv", ".edl")) or f in ("Dockerfile", ".dockerignore"):
                yield os.path.join(dirpath, f)


# ========================================================================= packaging
APIFY_INPUT_TYPES = {"string", "array", "object", "boolean", "integer"}
APIFY_EDITORS = {"textfield", "textarea", "javascript", "python", "select", "stringList", "json", "requestListSources",
                 "pseudoUrls", "globs", "keyValue", "hidden", "number", "checkbox", "datepicker", "fileupload", None}
TYPE_CHECK = {"string": str, "array": list, "object": dict, "boolean": bool, "integer": int}


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_package_files_exist(actor_dir):
    for rel in (".actor/actor.json", ".actor/input_schema.json", ".actor/dataset_schema.json", ".actor/pay_per_event.json",
                "Dockerfile", "requirements.txt", "README.md", "src/main.py", "src/__main__.py", "src/__init__.py"):
        assert os.path.isfile(os.path.join(ROOT, actor_dir, rel)), f"{actor_dir}/{rel} missing"


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_actor_json(actor_dir):
    base = os.path.join(ROOT, actor_dir, ".actor")
    spec = json.load(open(os.path.join(base, "actor.json")))
    assert spec["actorSpecification"] == 1
    assert spec["name"] == ACTORS[actor_dir][0]
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", spec["name"])
    assert re.fullmatch(r"\d+\.\d+", spec["version"])
    assert 20 <= len(spec["title"]) <= 100 and 100 <= len(spec["description"]) <= 400
    assert os.path.isfile(os.path.normpath(os.path.join(base, spec["input"])))
    assert os.path.isfile(os.path.normpath(os.path.join(base, spec["storages"]["dataset"])))
    assert os.path.isfile(os.path.normpath(os.path.join(base, spec["dockerfile"])))
    assert os.path.isfile(os.path.normpath(os.path.join(base, spec["readme"])))


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_input_schema(actor_dir):
    sch = json.load(open(os.path.join(ROOT, actor_dir, ".actor", "input_schema.json")))
    assert sch["schemaVersion"] == 1 and sch["type"] == "object" and sch["title"]
    for name, p in sch["properties"].items():
        assert p.get("title"), f"{name} needs a title"
        assert p["type"] in APIFY_INPUT_TYPES, f"{name}: Apify input type {p['type']} not allowed"
        assert p.get("editor") in APIFY_EDITORS, f"{name}: editor {p.get('editor')}"
        if p["type"] in ("array", "object") and p.get("editor") is None:
            pytest.fail(f"{name}: arrays/objects need an editor")
        for key in ("default", "prefill"):
            if key in p:
                assert isinstance(p[key], TYPE_CHECK[p["type"]]), f"{name}.{key} type mismatch"
        if "enum" in p:
            assert p.get("default", p["enum"][0]) in p["enum"]
    for r in sch.get("required", []):
        assert r in sch["properties"]


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_dataset_schema_views_reference_fields(actor_dir):
    ds = json.load(open(os.path.join(ROOT, actor_dir, ".actor", "dataset_schema.json")))
    assert ds["actorSpecification"] == 1
    props = ds["fields"]["properties"]
    assert ds["views"]
    for view in ds["views"].values():
        for f in view["transformation"]["fields"]:
            assert f.split(".")[0] in props, f"view field {f} not declared"
        assert view["display"]["component"] == "table"


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_pay_per_event_pricing(actor_dir):
    ppe = json.load(open(os.path.join(ROOT, actor_dir, ".actor", "pay_per_event.json")))
    assert set(ppe) == set(ACTORS[actor_dir][1])
    for name, ev in ppe.items():
        assert re.fullmatch(r"[a-z][a-z0-9_]+", name)
        assert ev["eventTitle"] and len(ev["eventDescription"]) > 30
        assert ev["eventPriceUsd"] == pytest.approx(ACTORS[actor_dir][1][name])
    src = open(os.path.join(ROOT, actor_dir, "src", "main.py")).read()
    for name in ppe:
        assert f'"{name}"' in src, f"event {name} is never charged in main.py"


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_dockerfile_and_requirements(actor_dir):
    df = open(os.path.join(ROOT, actor_dir, "Dockerfile")).read()
    assert df.startswith("# Apify") and "FROM apify/actor-python:3.12" in df and 'CMD ["python3", "-m", "src"]' in df
    req = open(os.path.join(ROOT, actor_dir, "requirements.txt")).read()
    assert re.search(r"^apify>=2\.7", req, re.M)


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_readme_seo_and_mcp_sections(actor_dir):
    md = open(os.path.join(ROOT, actor_dir, "README.md")).read()
    assert md.startswith("# ")
    for section in ("## What does", "## Input", "## Output", "## Pricing", "## MCP", "## FAQ"):
        assert section in md, f"{actor_dir} README missing {section}"
    assert len(md) > 3000
    for ev, price in ACTORS[actor_dir][1].items():
        assert ev in md


def test_no_em_or_en_dashes_anywhere():
    bad = []
    banned = (chr(0x2014), chr(0x2013))
    for path in text_files():
        with open(path, encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                if any(ch in line for ch in banned):
                    bad.append(f"{os.path.relpath(path, ROOT)}:{n}")
    assert not bad, f"em/en dashes found: {bad[:20]}"


def test_publish_script():
    path = os.path.join(ROOT, "publish_all_apify.sh")
    assert os.path.isfile(path) and os.access(path, os.X_OK)
    sh = open(path).read()
    assert sh.startswith("#!/usr/bin/env bash") and "set -euo pipefail" in sh
    for d in ACTORS:
        assert d in sh
    assert "apify push" in sh and "pytest" in sh
    r = subprocess.run(["bash", "-n", path], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ============================================================ 01 transcript -> EDL
SRT = open(os.path.join(ROOT, "01-transcript-quote-to-edl", "fixtures", "sample_input.json")).read()
SAMPLE01 = json.loads(SRT)


def _v(quotes, **kw):
    inp = {"transcript_text": SAMPLE01["transcript_text"], "quotes": quotes, **kw}
    return T.run(inp)


@pytest.mark.parametrize("raw,expected", [(0, 0.0), (12.5, 12.5), ("12.5", 12.5), ("00:00:01,250", 1.25), ("01:02:03.4", 3723.4),
                                          ("02:03.040", 123.04), ("1:00:00", 3600.0)])
def test_parse_time(raw, expected):
    assert T.parse_time(raw) == pytest.approx(expected)


@pytest.mark.parametrize("bad", ["abc", -1, "-2", True, "1:2:3:4"])
def test_parse_time_rejects(bad):
    with pytest.raises(ValueError):
        T.parse_time(bad)


def test_fmt_tc_and_frames():
    assert T.fmt_tc(3723.4) == "01:02:03,400"
    assert T.fmt_tc(0.0005) == "00:00:00,001" or T.fmt_tc(0.0005) == "00:00:00,000"
    assert T.frames_to_smpte(T.seconds_to_frames(4.5, 30), 30) == "00:00:04:15"
    assert T.seconds_to_frames(9.2, 30, round_up=True) == 276
    assert T.seconds_to_frames(1.0, 25) == 25 and T.seconds_to_frames(1.0, 25, round_up=True) == 25


def test_parse_srt_and_vtt():
    segs = T.parse_subtitles(SAMPLE01["transcript_text"])
    assert len(segs) == 5 and segs[1]["start"] == 4.5 and segs[1]["end"] == 9.2 and segs[0]["id"] == "1"
    vtt = "WEBVTT\n\nNOTE header\n\ncue-a\n00:01.000 --> 00:03.500 align:start\n<v Alice>Hello there, general audience.</v>\n\n00:03.500 --> 00:05.000\nSecond line here\n"
    v = T.parse_subtitles(vtt)
    assert [s["text"] for s in v] == ["Hello there, general audience.", "Second line here"]
    assert v[0]["id"] == "cue-a" and v[0]["start"] == 1.0 and v[1]["end"] == 5.0


def test_sample_verdicts_full_matrix():
    res = T.run(SAMPLE01)
    by = {r["quote_id"]: r for r in res["records"]}
    assert by["hook"]["verdict"] == "VERIFIED_EXACT" and by["hook"]["start_tc"] == "00:00:04,500" and by["hook"]["end_tc"] == "00:00:09,200"
    assert by["hook"]["segment_coverage"] == "full_segments" and by["hook"]["timing_source"] == "segment_boundaries"
    assert by["cross"]["verdict"] == "VERIFIED_EXACT" and by["cross"]["segment_ids"] == ["2", "3"]
    assert by["cross"]["segment_coverage"] == "partial_segments" and by["cross"]["end_tc"] == "00:00:13,000"
    assert by["splice"]["reason"] == "SPLICED_NON_CONTIGUOUS" and len(by["splice"]["fragments"]) >= 2 and by["splice"]["contains_ellipsis"]
    assert by["para"]["reason"] == "PARAPHRASED"
    assert by["fake"]["reason"] == "NOT_IN_TRANSCRIPT"
    assert by["dupe"]["verdict"] == "ABSTAIN_AMBIGUOUS" and len(by["dupe"]["candidate_start_tcs"]) == 2
    assert res["summary"]["verified"] == 2 and res["summary"]["chargeable_events"] == {"verified_transcript_export": 1}


def test_never_invents_offsets():
    """Every emitted timecode must equal a timestamp present in the input; abstentions emit none."""
    res = T.run(SAMPLE01)
    segs = T.parse_subtitles(SAMPLE01["transcript_text"])
    starts, ends = {s["start"] for s in segs}, {s["end"] for s in segs}
    for r in res["records"]:
        if r["verdict"] == "VERIFIED_EXACT":
            assert r["start_seconds"] in starts and r["end_seconds"] in ends
        else:
            assert all(r[k] is None for k in ("start_tc", "end_tc", "start_seconds", "end_seconds", "duration_seconds"))


def test_word_level_timestamps_give_word_exact_cuts():
    segs = [{"start": 0.0, "end": 4.0, "text": "So the key insight is retention beats acquisition.",
             "words": [{"word": w, "start": i * 0.5, "end": i * 0.5 + 0.4} for i, w in
                       enumerate("So the key insight is retention beats acquisition.".split())]}]
    r = T.run({"segments": segs, "quotes": ["retention beats acquisition"]})["records"][0]
    assert r["verdict"] == "VERIFIED_EXACT" and r["timing_source"] == "word_timestamps"
    assert r["start_seconds"] == 2.5 and r["end_seconds"] == 3.9 and r["segment_coverage"] == "word_exact"


def test_normalization_case_punctuation_fillers_apostrophes():
    segs = [{"start": 10, "end": 15, "text": "Honestly, uh, we DIDN’T expect   the launch to work!"}]
    r = T.run({"segments": segs, "quotes": ["we didn't expect the launch to work"]})["records"][0]
    assert r["verdict"] == "VERIFIED_EXACT" and r["start_tc"] == "00:00:10,000"
    r2 = T.run({"segments": segs, "quotes": ["we didn't expect the launch to work"], "ignore_fillers": False})["records"][0]
    assert r2["verdict"] == "VERIFIED_EXACT"
    r3 = T.run({"segments": segs, "quotes": ["honestly we didn't expect"], "ignore_fillers": False})["records"][0]
    assert r3["verdict"] == "ABSTAIN_UNVERIFIED"


def test_ambiguous_disambiguation_options():
    r = _v([{"id": "d", "text": "Welcome back to the show", "near_seconds": 17}])["records"][0]
    assert r["verdict"] == "VERIFIED_EXACT" and r["start_tc"] == "00:00:16,400" and r["disambiguated_by"] == "near_seconds"
    r = _v(["Welcome back to the show"], ambiguous_policy="first")["records"][0]
    assert r["start_tc"] == "00:00:01,000" and r["disambiguated_by"] == "first_occurrence"


def test_too_short_and_empty_and_no_charge():
    res = _v(["pricing", "...", "   "])
    assert [r["reason"] for r in res["records"]] == ["TOO_SHORT", "EMPTY_QUOTE", "EMPTY_QUOTE"]
    assert res["summary"]["chargeable_events"]["verified_transcript_export"] == 0
    assert res["edl_csv"].count("\n") == 1  # header only


@pytest.mark.parametrize("inp,msg", [({"quotes": ["a b c"]}, "No transcript"), ({"transcript_text": SAMPLE01["transcript_text"]}, "No quotes"),
                                     ({"segments": [{"start": 5, "end": 1, "text": "x"}], "quotes": ["x y z"]}, "ends before"),
                                     ({"segments": [{"start": 0, "end": 1, "text": "x"}], "quotes": ["x"], "ambiguous_policy": "random"}, "ambiguous_policy")])
def test_01_input_validation(inp, msg):
    with pytest.raises(ValueError, match=msg):
        T.run(inp)


def test_cmx3600_and_csv_exports():
    res = T.run(SAMPLE01)
    edl = res["edl_cmx3600"].splitlines()
    assert edl[0] == "TITLE: Verified Quotes" and edl[1] == "FCM: NON-DROP FRAME"
    events = [l for l in edl if re.match(r"^\d{3}  ", l)]
    assert len(events) == 2
    tc = r"\d{2}:\d{2}:\d{2}:\d{2}"
    prev_out = "00:00:00:00"
    for ev in events:
        m = re.fullmatch(rf"(\d{{3}})  AX       AA/V  C        ({tc}) ({tc}) ({tc}) ({tc})", ev)
        assert m, ev
        assert m.group(2) < m.group(3) and m.group(4) < m.group(5)
        assert m.group(4) == prev_out  # record timeline is contiguous, never overlapping
        prev_out = m.group(5)
    assert "* FROM CLIP NAME: episode_042.mp4" in edl
    rows = list(csv.DictReader(io.StringIO(res["edl_csv"])))
    assert [r["Quote ID"] for r in rows] == ["hook", "cross"] and rows[0]["Start TC"] == "00:00:04,500"


def test_01_cli_and_module_entrypoint(tmp_path):
    actor = os.path.join(ROOT, "01-transcript-quote-to-edl")
    inp = os.path.join(actor, "fixtures", "sample_input.json")
    out, edl = tmp_path / "out.json", tmp_path / "q.edl"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APIFY", "ACTOR_"))}
    r = subprocess.run([sys.executable, "src/main.py", "--input", inp, "--out", str(out), "--edl", str(edl)],
                       cwd=actor, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert json.loads(out.read_text())["summary"]["verified"] == 2 and edl.read_text().startswith("TITLE:")
    r = subprocess.run([sys.executable, "-m", "src", "--input", inp], cwd=actor, capture_output=True, text=True, env=env)
    assert r.returncode == 0 and json.loads(r.stdout)["summary"]["quotes_total"] == 6


def test_01_apify_runtime_charges_once(monkeypatch):
    a = run_apify(T, SAMPLE01, monkeypatch)
    assert len(a.dataset) == 6 and a.charges["verified_transcript_export"] == 1
    assert a.kv["EDL.edl"].startswith("TITLE:") and "Quote ID" in a.kv["EDL.csv"] and a.kv["SUMMARY"]["verified"] == 2
    b = run_apify(T, {**SAMPLE01, "quotes": ["totally invented sentence here"]}, monkeypatch)
    assert b.charges["verified_transcript_export"] == 0
    c = run_apify(T, {"quotes": ["x"]}, monkeypatch)
    assert c.failed and "No transcript" in c.failed
    broke = run_apify(T, SAMPLE01, monkeypatch, limits={"verified_transcript_export": 0})
    assert broke.failed and "max charge" in broke.failed and not broke.dataset and "EDL.edl" not in broke.kv  # no free export
    free = run_apify(T, {**SAMPLE01, "quotes": ["totally invented sentence here"]}, monkeypatch, limits={"verified_transcript_export": 0})
    assert not free.failed and len(free.dataset) == 1  # all-abstain runs need no budget


# ============================================================ 02 ATS unified feed
@pytest.mark.parametrize("src,ats,slug", [
    ("greenhouse:stripe", "greenhouse", "stripe"), ("https://boards.greenhouse.io/cloudflare", "greenhouse", "cloudflare"),
    ("https://job-boards.greenhouse.io/anthropic/jobs/123", "greenhouse", "anthropic"),
    ("https://jobs.lever.co/palantir/abc-123", "lever", "palantir"), ("https://jobs.eu.lever.co/acme", "lever_eu", "acme"),
    ("https://jobs.ashbyhq.com/openai", "ashby", "openai"), ("https://apply.workable.com/huggingface/", "workable", "huggingface"),
    ({"ats": "Lever", "slug": "acme", "region": "eu"}, "lever_eu", "acme"), ({"url": "https://jobs.ashbyhq.com/apify", "company_name": "Apify"}, "ashby", "apify"),
])
def test_parse_source(src, ats, slug):
    out = ATS.parse_source(src)
    assert out["ats"] == ats and out["slug"] == slug


@pytest.mark.parametrize("bad", ["monster:acme", "nonsense", {"ats": "greenhouse", "slug": "../../etc"}, "greenhouse:a b"])
def test_parse_source_rejects(bad):
    with pytest.raises(ValueError):
        ATS.parse_source(bad)


@pytest.mark.parametrize("text,expect", [
    ("The base salary range for this role is $135,000 - $200,000/year.", (135000, 200000, "USD", "year")),
    ("Salary: £50,000 to £65,000 per annum", (50000, 65000, "GBP", "year")),
    ("Compensation: €70.000 - €90.000", (70000, 90000, "EUR", "year")),
    ("pay range USD 120,000 - 150,000", (120000, 150000, "USD", "year")),
    ("Hourly pay: $45 - $60 per hour", (45, 60, "USD", "hour")),
    ("Base salary between $207K and $285K", (207000, 285000, "USD", "year")),
    ("Salary CA$140,000 - CA$180,000 CAD", (140000, 180000, "CAD", "year")),
    ("NYC range $150,000 - $190,000; SF range $160,000 - $210,000", (150000, 210000, "USD", "year")),
])
def test_salary_text_parser(text, expect):
    s = ATS.parse_salary_text(text)
    assert (s["min"], s["max"], s["currency"], s["interval"]) == expect


@pytest.mark.parametrize("text", [
    "businesses processing $20M" + chr(0x2013) + "$50M in annual payment volume",   # millions: volume, not pay
    "we grew from 2020 - 2024 across 30 - 40 countries",               # no currency
    "a $100B market opportunity",                                       # single amount
    "Raised $5,000 - $10,000 for charity at our hackathon",             # no pay context
    "",
])
def test_salary_text_parser_rejects_false_positives(text):
    assert ATS.parse_salary_text(text) is None


def _gh_job(**kw):
    base = {"id": 1, "title": "Software Engineer", "company_name": "Acme", "location": {"name": "Remote - US"},
            "absolute_url": "https://example.com/1", "first_published": "2026-12-01T10:00:00-05:00", "updated_at": "2026-12-02T00:00:00Z",
            "content": "&lt;p&gt;Great job.&lt;/p&gt;", "departments": [{"name": "Eng"}], "metadata": None}
    base.update(kw)
    return base


def test_adapters_normalize_salary_and_workplace():
    fx = ATS.FX_TO_USD
    gh = ATS.norm_greenhouse(_gh_job(pay_input_ranges=[{"min_cents": 15000000, "max_cents": 20000000, "currency_type": "USD"}]), "acme")
    rec = ATS.build_record(gh, "greenhouse", "acme", None, fx, False, 100, "now")
    assert (rec["min_salary_usd"], rec["max_salary_usd"], rec["salary_source"]) == (150000, 200000, "ats_pay_range")
    assert rec["workplace_type"] == "remote" and rec["workplace_type_source"] == "text_inferred" and rec["posted_at"] == "2026-12-01T15:00:00Z"
    lv = ATS.norm_lever({"id": "x", "text": "Support Agent", "categories": {"location": "Austin, TX", "commitment": "Part-time"},
                         "workplaceType": "onsite", "createdAt": 1764547200000,
                         "salaryRange": {"min": 20, "max": 25, "currency": "USD", "interval": "per-hour-wage"}}, "acme")
    rec = ATS.build_record(lv, "lever", "acme", "Acme Inc", fx, False, 100, "now")
    assert rec["min_salary_usd"] == 41600 and rec["max_salary_usd"] == 52000 and rec["salary_interval"] == "hour"
    assert rec["workplace_type"] == "onsite" and rec["company"] == "Acme Inc"
    ab = ATS.norm_ashby({"id": "y", "title": "Data Scientist", "location": "Berlin", "workplaceType": "Hybrid", "isListed": True,
                         "compensation": {"summaryComponents": [{"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "EUR",
                                                                  "minValue": 80000, "maxValue": 100000}]}}, "acme")
    rec = ATS.build_record(ab, "ashby", "acme", None, {**fx, "EUR": 1.1}, False, 100, "now")
    assert rec["min_salary_usd"] == 88000 and rec["currency"] == "EUR" and rec["salary_fx_converted"] and rec["workplace_type"] == "hybrid"
    wk = ATS.norm_workable({"shortcode": "AB1", "title": "ML Engineer", "telecommuting": True, "city": "Paris", "country": "France",
                            "published_on": "2026-05-29", "locations": [{"countryCode": "FR", "city": "Paris"}]}, "hf")
    rec = ATS.build_record(wk, "workable", "hf", None, fx, True, 50, "now")
    assert rec["workplace_type"] == "remote" and rec["country"] == "FR" and rec["posted_at"] == "2026-05-29T00:00:00Z" and "description_text" in rec


def _fake_boards(url):
    if "greenhouse" in url and "/acme/" in url:
        return {"jobs": [_gh_job(id=1), _gh_job(id=2), _gh_job(id=3, title="Sales Lead", location={"name": "Hybrid - London"}),
                         _gh_job(id=4, location={"name": "New York"}, first_published="2020-01-01T00:00:00Z")]}
    if "ashbyhq" in url and "acme" in url:
        return {"jobs": [{"id": "z", "title": "Software Engineer", "location": "Remote - US", "workplaceType": "Remote", "isListed": True},
                         {"id": "hidden", "title": "Secret", "location": "X", "isListed": False}]}
    if "boom" in url:
        raise TimeoutError("simulated outage")
    raise ATS.NotFound(url)


def test_dedupe_filters_and_board_isolation():
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    res = ATS.run({"sources": ["greenhouse:acme", "ashby:acme", "greenhouse:missing", "lever:boom", "greenhouse:acme"]}, fetch=_fake_boards, now=now)
    st = {(b["ats"], b["slug"]): b["status"] for b in res["summary"]["boards"]}
    assert st[("greenhouse", "missing")] == "board_not_found" and st[("lever", "boom")].startswith("error: TimeoutError")
    assert len(res["summary"]["boards"]) == 4  # repeated source fetched once
    titles = sorted((r["title"], r["location"]) for r in res["records"])
    # gh 1+2 identical (title+location) merge; ashby "Software Engineer / Remote - US" merges too (cross-ATS); hidden skipped
    assert ("Software Engineer", "Remote - US") in titles and len(res["records"]) == 3
    merged = next(r for r in res["records"] if r["location"] == "Remote - US")
    assert len(merged["duplicate_job_ids"]) == 2 and res["summary"]["duplicates_removed"] == 2
    res2 = ATS.run({"sources": ["greenhouse:acme"], "dedupe_scope": "title"}, fetch=_fake_boards, now=now)
    se = [r for r in res2["records"] if r["title"] == "Software Engineer"]
    assert len(se) == 1 and set(se[0]["locations"]) == {"Remote - US", "New York"}
    res3 = ATS.run({"sources": ["greenhouse:acme"], "workplace_types": ["hybrid"]}, fetch=_fake_boards, now=now)
    assert [r["title"] for r in res3["records"]] == ["Sales Lead"]
    res4 = ATS.run({"sources": ["greenhouse:acme"], "posted_within_days": 30, "dedupe_scope": "none"}, fetch=_fake_boards, now=now)
    assert len(res4["records"]) == 3
    res5 = ATS.run({"sources": ["greenhouse:acme"], "title_keywords": ["sales"], "exclude_title_keywords": ["lead"]}, fetch=_fake_boards, now=now)
    assert res5["records"] == []
    assert ATS.run({"sources": ["greenhouse:acme"], "require_salary": True}, fetch=_fake_boards, now=now)["records"] == []
    with pytest.raises(ValueError):
        ATS.run({"sources": ["greenhouse:acme"], "workplace_types": ["moon"]}, fetch=_fake_boards)
    with pytest.raises(ValueError):
        ATS.run({"sources": []})


def _check_ats_records(res, expect_ats):
    recs = res["records"]
    assert recs, "no records"
    assert {r["ats"] for r in recs} >= set(expect_ats)
    assert len({r["record_id"] for r in recs}) == len(recs)
    for r in recs:
        assert r["title"] and r["job_id"] and r["workplace_type"] in ATS.WORKPLACE_VALUES
        if r["min_salary_usd"] is not None:
            assert 5000 <= r["min_salary_usd"] <= r["max_salary_usd"] <= 5_000_000 and r["currency"]
        assert chr(0x2014) not in r["title"] and chr(0x2013) not in r["title"]
    assert res["summary"]["chargeable_events"]["normalized_job_record"] == len(recs)


def test_02_replay_fixture_all_four_ats():
    res = ATS.run(RF.ATS_INPUT, fetch=replay_fetcher("02-ats-jobs-unified-feed"))
    _check_ats_records(res, ["greenhouse", "ashby", "lever", "workable"])
    assert all(b["status"] == "ok" for b in res["summary"]["boards"])
    assert res["summary"]["records_with_salary"] >= 3  # Lever + Ashby comp captured in fixture


def test_02_live_smoke_two_real_public_boards():
    inp = {"sources": ["greenhouse:stripe", "ashby:apify", "lever:palantir"]}
    res, mode = live_or_replay("ats_greenhouse_ashby_lever", "boards-api.greenhouse.io", lambda: ATS.run(inp),
                               lambda: ATS.run(inp, fetch=replay_fetcher("02-ats-jobs-unified-feed")))
    assert all(b["status"] == "ok" for b in res["summary"]["boards"]), res["summary"]["boards"]
    _check_ats_records(res, ["greenhouse", "ashby", "lever"])
    assert any(r["min_salary_usd"] for r in res["records"] if r["ats"] == "lever"), "Palantir publishes pay ranges"


def test_02_apify_runtime_respects_charge_limit(monkeypatch):
    monkeypatch.setattr(ATS, "http_get_json", replay_fetcher("02-ats-jobs-unified-feed"))
    a = run_apify(ATS, RF.ATS_INPUT, monkeypatch)
    assert len(a.dataset) == a.charges["normalized_job_record"] == a.kv["SUMMARY"]["records"] > 0
    b = run_apify(ATS, RF.ATS_INPUT, monkeypatch, limits={"normalized_job_record": 5})
    assert len(b.dataset) == 5 and b.charges["normalized_job_record"] == 5
    c = run_apify(ATS, {"sources": ["bogus"]}, monkeypatch)
    assert c.failed and not c.dataset


# ============================================================ 03 SEC EDGAR diff
def _synthetic_facts():
    f = lambda s, e, v, filed, form="10-K", accn=None: {"start": s, "end": e, "val": v, "filed": filed, "form": form,  # noqa: E731
                                                          "accn": accn or f"0000000001-{filed[2:4]}-000001", "fy": int(e[:4]), "fp": "FY"}
    return {"cik": 1, "entityName": "Synthetic Corp", "facts": {
        "us-gaap": {
            "Revenues": {"units": {"USD": [
                f("2023-01-01", "2023-12-31", 1000, "2024-02-15"),
                f("2023-01-01", "2023-12-31", 900, "2025-02-15"),       # restated -10%
                f("2024-01-01", "2024-12-31", 1200, "2025-02-15"),
                f("2024-10-01", "2024-12-31", 330, "2025-02-15"),
                f("2025-01-01", "2025-03-31", 310, "2025-05-01", "10-Q"),
                f("2025-04-01", "2025-06-30", 340, "2025-08-01", "10-Q"),
                f("2024-04-01", "2024-06-30", 300, "2024-08-01", "10-Q"),
            ]}},
            "Assets": {"units": {"USD": [
                {"end": "2024-12-31", "val": 5000, "filed": "2025-02-15", "form": "10-K", "accn": "a1"},
                {"end": "2024-12-31", "val": 5004, "filed": "2025-05-01", "form": "10-Q", "accn": "a2"},   # 0.08%: minor
                {"end": "2025-06-30", "val": 5500, "filed": "2025-08-01", "form": "10-Q", "accn": "a3"},
                {"end": "2024-06-30", "val": 4800, "filed": "2024-08-01", "form": "10-Q", "accn": "a4"},
            ]}},
        },
        "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
            {"end": "2025-07-20", "val": 100, "filed": "2025-08-01", "form": "10-Q", "accn": "s1"},
            {"end": "2025-04-20", "val": 104, "filed": "2025-05-01", "form": "10-Q", "accn": "s0"},
        ]}}},
    }}


def test_period_classes_and_metric_deltas():
    root = _synthetic_facts()["facts"]
    assert SEC.period_class({"start": "2024-01-01", "end": "2024-12-31"}) == "annual"
    assert SEC.period_class({"start": "2024-04-01", "end": "2024-06-30"}) == "quarter"
    assert SEC.period_class({"start": "2024-01-01", "end": "2024-06-30"}) == "other"
    rev = SEC.compute_metric(root, SEC.METRICS["revenue"])
    comps = {c["basis"]: c for c in rev["comparisons"]}
    a = comps["annual_year_over_year"]
    assert a["current"]["val"] == 1200 and a["prior"]["val"] == 900  # prior uses the restated (latest filed) value
    assert a["delta"] == 300 and a["delta_pct"] == pytest.approx(33.333)
    q = comps["quarter_year_over_year"]
    assert q["current"]["end"] == "2025-06-30" and q["prior"]["end"] == "2024-06-30" and q["delta"] == 40
    s = comps["quarter_sequential"]
    assert s["prior"]["end"] == "2025-03-31" and s["delta"] == 30
    shares = SEC.compute_metric(root, SEC.METRICS["shares_outstanding"])
    assert shares["latest"]["val"] == 100 and shares["comparisons"][0]["delta"] == -4


def test_restatement_detection_and_tolerance():
    root = _synthetic_facts()["facts"]
    found, minor = SEC.detect_restatements(root, date(2022, 1, 1), 1.0, {"us-gaap:Revenues"}, True)
    assert minor == 1 and len(found) == 1
    r = found[0]
    assert r["concept"] == "us-gaap:Revenues" and r["original_val"] == 1000 and r["restated_val"] == 900
    assert r["delta"] == -100 and r["delta_pct"] == -10.0 and r["tracked_metric"] and r["original_filed"] < r["restated_filed"]
    found_strict, minor_strict = SEC.detect_restatements(root, date(2022, 1, 1), 0.01, set(), True)
    assert len(found_strict) == 2 and minor_strict == 0
    assert SEC.detect_restatements(root, date(2025, 1, 1), 1.0, set(), True) == ([], 0)


def test_filing_signals_and_process_issuer():
    subs = {"name": "Synthetic Corp", "tickers": ["SYN"], "filings": {"recent": {
        "form": ["8-K", "10-K/A", "8-K", "4"], "filingDate": ["2025-09-01", "2025-08-15", "2020-01-01", "2025-09-02"],
        "accessionNumber": ["0001-25-1", "0001-25-2", "0001-20-1", "0001-25-3"], "items": ["4.02,9.01", "", "2.02", ""],
        "primaryDocument": ["a.htm", "b.htm", "c.htm", "d.xml"], "reportDate": ["", "2024-12-31", "", ""]}}}
    facts = _synthetic_facts()

    def fetch(url):
        return copy.deepcopy(facts if "companyfacts" in url else subs)

    rec = SEC.process_issuer({"input": "1", "cik": "0000000001"}, fetch,
                             {"include_filings": True, "lookback_years": 3, "restatement_tolerance_pct": 1.0, "scan_all_concepts": True,
                              "max_restatements": 10, "recent_filings_days": 365, "max_filings": 10}, date(2025, 9, 30))
    assert rec["signals"] == ["NON_RELIANCE_8K_ITEM_4_02", "AMENDED_PERIODIC_REPORT", "TRACKED_METRIC_PRIOR_PERIOD_RESTATED"]
    assert rec["recent_8k"][0]["item_descriptions"][0].startswith("Non-Reliance")
    assert rec["recent_8k"][0]["url"] == "https://www.sec.gov/Archives/edgar/data/1/0001251/a.htm"
    assert rec["amended_periodic_reports"][0]["form"] == "10-K/A" and rec["tracked_metric_restatement_count"] == 1


def test_issuer_resolution_and_user_agent_policy():
    tick = {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}, "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "B"}}
    out = SEC.resolve_issuers(["320193", "CIK0000320193", "aapl", "BRK.B", "NOPE"], lambda u: tick)
    assert [o["cik"] for o in out] == ["0000320193", "0001067983", None]
    with pytest.raises(ValueError):
        SEC.resolve_issuers(["not a cik!"], lambda u: tick)
    with pytest.raises(ValueError, match="contact email"):
        SEC.make_fetcher("NoEmailBot/1.0")
    assert "@" in SEC.DEFAULT_USER_AGENT


def _check_apple(rec):
    assert rec["cik"] == "0000320193" and rec["entity_name"] == "Apple Inc."
    for m in ("revenue", "net_income", "cash", "shares_outstanding", "total_assets"):
        assert m in rec["metrics"], m
    rev = rec["metrics"]["revenue"]
    assert rev["latest"]["val"] > 50_000_000_000
    for c in rev["comparisons"]:
        assert c["delta"] == c["current"]["val"] - c["prior"]["val"] and c["current"]["end"] > c["prior"]["end"]
    assert rec["metrics"]["shares_outstanding"]["latest"]["val"] > 10_000_000_000
    for r in rec["restatements"]:
        assert r["original_val"] != r["restated_val"] and abs(r["delta_pct"]) >= 1.0 and r["original_filed"] <= r["restated_filed"]


def test_03_replay_fixture_apple_msft():
    res = SEC.run(RF.SEC_INPUT, fetch=replay_fetcher("03-sec-edgar-filing-diff"))
    assert res["summary"]["issuers_processed"] == 2 and not res["summary"]["errors"]
    _check_apple(res["records"][0])
    assert res["records"][1]["entity_name"].upper().startswith("MICROSOFT")


def test_03_live_smoke_apple():
    inp = {"issuers": ["CIK0000320193"]}
    res, mode = live_or_replay("sec_apple", "data.sec.gov", lambda: SEC.run(inp),
                               lambda: SEC.run({**inp, "as_of_date": "2026-12-12"}, fetch=replay_fetcher("03-sec-edgar-filing-diff")))
    assert res["summary"]["issuers_processed"] == 1
    _check_apple(res["records"][0])


def test_03_apify_runtime(monkeypatch):
    monkeypatch.setattr(SEC, "make_fetcher", lambda *a, **k: replay_fetcher("03-sec-edgar-filing-diff", SEC.NotFound))
    a = run_apify(SEC, RF.SEC_INPUT, monkeypatch)
    assert len(a.dataset) == 2 and a.charges["issuer_filing_diff"] == 2
    b = run_apify(SEC, RF.SEC_INPUT, monkeypatch, limits={"issuer_filing_diff": 1})
    assert len(b.dataset) == 1 and b.charges["issuer_filing_diff"] == 1
    c = run_apify(SEC, {"issuers": []}, monkeypatch)
    assert c.failed


# ============================================================ 04 FDA + NHTSA sentinel
def test_extract_codes():
    c = FDA.extract_codes("Lot Numbers: 24A101, 24A102 and 24B07; Exp Date: 05/2027. UPC 0 12345 67890 5",
                          "Item UPC: 041303012345, NDC 51991-817-01 Best By: Jan 15, 2027")
    assert c["lot_codes"] == ["24A101", "24A102", "24B07"]
    assert c["upc_codes"] == ["012345678905", "041303012345"]
    assert c["ndc_codes"] == ["51991-817-01"]
    assert c["expiration_dates"] == ["05/2027", "Jan 15, 2027"]
    assert FDA.extract_codes("All lots within expiry", "")["lot_codes"] == []


def test_dates_and_severity_mapping():
    assert FDA.dmy_to_iso("10/12/2020") == "2020-12-10" and FDA.dmy_to_iso("31/02/2020") is None
    assert FDA.ymd_to_iso("20261202") == "2026-12-02" and FDA.ymd_to_iso("") is None
    a = FDA.normalize_fda({"recall_number": "F-1-2027", "classification": "Class I", "recalling_firm": "Acme " + chr(0x2013) + " Foods",
                           "product_description": "Peanut butter", "reason_for_recall": "Salmonella", "report_date": "20261201",
                           "code_info": "Lot 123ABC"}, "food")
    assert (a["severity"], a["severity_rank"], a["lot_codes"], a["report_date"]) == ("CRITICAL", 1, ["123ABC"], "2026-12-01")
    assert a["firm"] == "Acme - Foods" and chr(0x2013) not in a["markdown"]
    assert FDA.normalize_fda({"classification": "Class III"}, "drug")["severity"] == "LOW"
    assert FDA.normalize_fda({"classification": "Not Yet Classified"}, "device")["severity"] == "UNCLASSIFIED"
    n = FDA.normalize_nhtsa({"NHTSACampaignNumber": "24V001000", "parkIt": True, "ReportReceivedDate": "05/01/2024",
                             "Manufacturer": "Kia", "Component": "ENGINE", "Summary": "Fire risk.", "Consequence": "Fire."},
                            {"make": "kia", "model": "soul", "model_year": "2020"})
    assert n["severity"] == "CRITICAL" and n["alert_id"] == "NHTSA-24V001000" and n["report_date"] == "2024-01-05" and n["park_it"]


def test_fda_query_builder_and_url():
    q = FDA.build_fda_query("report_date", date(2026, 11, 1), date(2026, 12, 12), ["Class I", "Class II"], ['listeria"', "  "])
    assert q == ('report_date:[20261101 TO 20261212] AND (classification:"Class I" classification:"Class II") AND '
                 '(product_description:"listeria" recalling_firm:"listeria" reason_for_recall:"listeria")')
    url = FDA.fda_url("food", q, 10, 0, "k&y", "report_date")
    assert url.startswith("https://api.fda.gov/food/enforcement.json?search=report_date:[20261101+TO+20261212]+AND+")
    assert url.endswith("&limit=10&skip=0&sort=report_date:desc&api_key=k%26y")


def test_fda_pagination_empty_and_errors():
    pages = []

    def fetch(url):
        pages.append(url)
        if "device" in url:
            raise FDA.NotFound(url)  # openFDA: 404 == no matches
        if "drug" in url:
            raise TimeoutError("down")
        skip = int(re.search(r"skip=(\d+)", url).group(1))
        limit = int(re.search(r"limit=(\d+)", url).group(1))
        n = max(0, min(limit, 2500 - skip))
        return {"meta": {"results": {"total": 2500}}, "results": [
            {"recall_number": f"F-{skip + i}", "classification": "Class II" if i % 2 else "Class I", "report_date": "20261201"} for i in range(n)]}

    res = FDA.run({"date_from": "2026-11-01", "date_to": "2026-12-12", "max_records_per_category": 2200}, fetch=fetch)
    src = {s["source"]: s for s in res["summary"]["sources"]}
    assert src["openfda_food_enforcement"]["fetched"] == 2200 and src["openfda_food_enforcement"]["total_available"] == 2500
    assert src["openfda_device_enforcement"]["fetched"] == 0 and src["openfda_device_enforcement"]["status"] == "ok"
    assert src["openfda_drug_enforcement"]["status"].startswith("error: TimeoutError")
    ranks = [a["severity_rank"] for a in res["records"]]
    assert ranks == sorted(ranks) and res["summary"]["severity_counts"]["CRITICAL"] == 1100
    crit = FDA.run({"date_from": "2026-11-01", "date_to": "2026-12-12", "max_records_per_category": 20, "fda_categories": ["food"],
                    "min_severity": "CRITICAL"}, fetch=fetch)
    assert {a["severity"] for a in crit["records"]} == {"CRITICAL"}


@pytest.mark.parametrize("inp", [{"fda_categories": ["cosmetics"]}, {"classifications": ["Class IV"]},
                                 {"date_from": "2026-12-12", "date_to": "2026-01-01"}, {"date_field": "nope"},
                                 {"fda_categories": [], "vehicles": [{"make": "x", "model": "y", "model_year": "20"}]},
                                 {"fda_categories": []}])
def test_04_input_validation(inp):
    with pytest.raises(ValueError):
        FDA.run(inp, fetch=lambda u: {"results": []})


def _check_alerts(res):
    assert res["records"]
    ids = [a["alert_id"] for a in res["records"]]
    assert len(ids) == len(set(ids))
    for a in res["records"]:
        assert a["severity"] in ("CRITICAL", "HIGH", "MODERATE", "LOW", "UNCLASSIFIED") and a["markdown"].startswith("### [")
        assert a["source_url"].startswith("https://") and (a["report_date"] is None or re.fullmatch(r"\d{4}-\d{2}-\d{2}", a["report_date"]))
    keys = [(a["severity_rank"], -int((a["report_date"] or "0000-00-00").replace("-", "")), a["alert_id"]) for a in res["records"]]
    assert keys == sorted(keys)
    assert res["markdown"].startswith("# Recall Sentinel digest")


def test_04_replay_fixture():
    res = FDA.run(RF.FDA_INPUT, fetch=replay_fetcher("04-fda-nhtsa-recall-sentinel", FDA.NotFound))
    _check_alerts(res)
    assert {a["agency"] for a in res["records"]} == {"FDA", "NHTSA"}
    assert any(a["lot_codes"] or a["ndc_codes"] or a["upc_codes"] for a in res["records"])


def test_04_live_smoke_openfda_and_nhtsa():
    inp = {"days_back": 90, "max_records_per_category": 15, "vehicles": [{"make": "honda", "model": "accord", "model_year": 2020}]}
    res, mode = live_or_replay("fda_nhtsa", "api.fda.gov", lambda: FDA.run(inp),
                               lambda: FDA.run(RF.FDA_INPUT, fetch=replay_fetcher("04-fda-nhtsa-recall-sentinel", FDA.NotFound)))
    assert all(s["status"] == "ok" for s in res["summary"]["sources"]), res["summary"]["sources"]
    _check_alerts(res)
    assert {a["category"] for a in res["records"]} >= {"food", "drug", "device", "vehicle"}


def test_04_apify_runtime(monkeypatch):
    monkeypatch.setattr(FDA, "http_get_json", replay_fetcher("04-fda-nhtsa-recall-sentinel", FDA.NotFound))
    a = run_apify(FDA, RF.FDA_INPUT, monkeypatch)
    assert len(a.dataset) == a.charges["recall_safety_alert"] > 0 and a.kv["ALERTS.md"].startswith("# Recall Sentinel")
    b = run_apify(FDA, RF.FDA_INPUT, monkeypatch, limits={"recall_safety_alert": 3})
    assert len(b.dataset) == 3


# ============================================================ 05 structured output healer
SCHEMA = json.load(open(os.path.join(ROOT, "05-n8n-structured-output-healer", "fixtures", "sample_input.json")))["schema"]
OK = {"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": True}


@pytest.mark.parametrize("text,status,repair", [
    (json.dumps(OK), "VALID_AS_IS", None),
    ("```json\n" + json.dumps(OK) + "\n```", "REPAIRED_VALID", "stripped_markdown_fence"),
    ("```\n" + json.dumps(OK) + "\n```", "REPAIRED_VALID", "stripped_markdown_fence"),
    ("Sure, here you go: " + json.dumps(OK) + " Hope this helps!", "REPAIRED_VALID", "extracted_json_from_prose"),
    (json.dumps(OK) + "\n\nNote: priority inferred.", "REPAIRED_VALID", "trimmed_trailing_text"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true,}', "REPAIRED_VALID", "removed_trailing_commas"),
    ("{'lead_name': 'Ada', 'email': 'ada@example.com', 'priority': 'high', 'is_qualified': true}", "REPAIRED_VALID", "single_quoted_strings"),
    ('{lead_name: "Ada", email: "ada@example.com", priority: "high", is_qualified: true}', "REPAIRED_VALID", "unquoted_keys"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": True}', "REPAIRED_VALID", "python_literals"),
    ('{"lead_name": "Ada" "email": "ada@example.com", "priority": "high", "is_qualified": true}', "REPAIRED_VALID", "inserted_missing_commas"),
    ('{\n // reasoning\n "lead_name": "Ada", /* x */ "email": "ada@example.com", "priority": "high", "is_qualified": true}', "REPAIRED_VALID", "removed_comments"),
    ('{“lead_name”: “Ada”, "email": "ada@example.com", "priority": "high", "is_qualified": true}', "REPAIRED_VALID", "smart_quotes"),
    ('{"lead_name": "Ada\nLovelace", "email": "ada@example.com", "priority": "high", "is_qualified": true}', "REPAIRED_VALID", "escaped_control_characters"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true, "company_size": +5}', "REPAIRED_VALID", "normalized_numbers"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": "TRUE"}', "REPAIRED_VALID", "coerced_string_to_boolean@$.is_qualified"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true, "company_size": "42"}', "REPAIRED_VALID", "coerced_string_to_integer@$.company_size"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true, "company_size": 42.0}', "VALID_AS_IS", None),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true, "deal_value_usd": "1e3"}', "REPAIRED_VALID", "coerced_string_to_number@$.deal_value_usd"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": " High ", "is_qualified": true}', "REPAIRED_VALID", "normalized_enum_case@$.priority"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true, "tags": "[\\"a\\", \\"b\\"]"}', "REPAIRED_VALID", "decoded_stringified_json@$.tags"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true, "next_step": "null"}', "VALID_AS_IS", None),  # string allowed: never guessed to null
    ('{"lead_name": 7, "email": "ada@example.com", "priority": "high", "is_qualified": true}', "REPAIRED_VALID", "coerced_number_to_string@$.lead_name"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true, "reasoning": "x"}', "REPAIRED_VALID", "removed_unknown_property@$.reasoning"),
    (json.dumps({"response": OK}), "REPAIRED_VALID", "unwrapped_wrapper_key:response"),
    (json.dumps([OK]), "REPAIRED_VALID", "unwrapped_single_element_array"),
    (json.dumps(json.dumps(OK)), "REPAIRED_VALID", "decoded_double_encoded_json"),
])
def test_heal_repairs(text, status, repair):
    r = HEAL.heal(text, SCHEMA)
    assert r["status"] == status, (r["status"], r["errors"])
    if repair:
        assert repair in r["repairs"], r["repairs"]
    assert not HEAL.validate(r["data"], SCHEMA, SCHEMA)


@pytest.mark.parametrize("text,status,needle", [
    ('{"lead_name": "Ada", "priority": "high", "is_qualified": true}', "REJECT_SCHEMA_VIOLATION", "$.email"),
    ('{"lead_name": "Ada", "email": "ada@exa', "REJECT_UNPARSEABLE", "truncated"),
    ('{"lead_name": "Ada", "email": "ada@example.com", "priority": "high", "is_qualified": true', "REJECT_UNPARSEABLE", "truncated"),
    ('{"lead_name": "Ada", "email": "a@b.co", "priority": "high", "is_qualified": true, "deal_value_usd": NaN}', "REJECT_UNPARSEABLE", "NaN"),
    ('{"lead_name": Ada, "email": "a@b.co", "priority": "high", "is_qualified": true}', "REJECT_UNPARSEABLE", "bare word"),
    ('{"lead_name": "Ada", "lead_name": "Bob", "email": "a@b.co", "priority": "high", "is_qualified": true}', "REJECT_UNPARSEABLE", "duplicate key"),
    ('{"lead_name": "Ada", "email": "a@b.co", "priority": "high", "is_qualified": true, "company_size": 007}', "REJECT_UNPARSEABLE", "leading zeros"),
    ('{"lead_name": "Ada", "email": "a@b.co", "priority": "urgent", "is_qualified": true}', "REJECT_SCHEMA_VIOLATION", "enum"),
    ('{"lead_name": "Ada", "email": "a@b.co", "priority": "high", "is_qualified": true, "company_size": "42.5"}', "REJECT_SCHEMA_VIOLATION", "type"),
    ('{"lead_name": "Ada", "email": "a@b.co", "priority": "high", "is_qualified": "yes"}', "REJECT_SCHEMA_VIOLATION", "type"),
    ('{"lead_name": "Ada", "email": "not-an-email", "priority": "high", "is_qualified": true}', "REJECT_SCHEMA_VIOLATION", "format"),
    ('{"lead_name": "", "email": "a@b.co", "priority": "high", "is_qualified": true, "company_size": 0}', "REJECT_SCHEMA_VIOLATION", "minLength"),
    ("I could not find that information.", "REJECT_UNPARSEABLE", "bare word"),
    ("   ", "REJECT_UNPARSEABLE", "empty"),
])
def test_heal_rejects_never_invents(text, status, needle):
    r = HEAL.heal(text, SCHEMA)
    assert r["status"] == status and r["data"] is None
    blob = json.dumps(r["errors"]) + json.dumps(r["missing_required"])
    assert needle in blob, blob


def test_heal_wrapper_needs_unambiguous_single_candidate():
    two = {"a": OK, "b": OK}
    assert HEAL.heal(json.dumps(two), SCHEMA)["status"] == "REJECT_SCHEMA_VIOLATION"
    assert HEAL.heal(json.dumps({**OK, "email": "x@y.io"}), SCHEMA, {"drop_unknown_properties": False})["status"] == "VALID_AS_IS"
    strict = HEAL.heal(json.dumps({**OK, "extra": 1}), SCHEMA, {"drop_unknown_properties": False})
    assert strict["status"] == "REJECT_SCHEMA_VIOLATION" and strict["errors"][0]["keyword"] == "additionalProperties"
    nocoerce = HEAL.heal(json.dumps({**OK, "is_qualified": "true"}), SCHEMA, {"coerce_types": False})
    assert nocoerce["status"] == "REJECT_SCHEMA_VIOLATION"


def test_heal_nested_refs_arrays_anyof():
    schema = {"$defs": {"item": {"type": "object", "properties": {"sku": {"type": "string"}, "qty": {"type": "integer", "minimum": 1}},
                                 "required": ["sku", "qty"], "additionalProperties": False}},
              "type": "object", "properties": {"items": {"type": "array", "items": {"$ref": "#/$defs/item"}, "minItems": 1},
                                               "total": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                                               "when": {"type": "string", "format": "date"},
                                               "pair": {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "boolean"}]}},
              "required": ["items"]}
    r = HEAL.heal("{items: [{sku: 'A1', qty: '2', note: 'x'}], total: '19.90', when: '2026-02-28', pair: ['3', 'false']}", schema)
    assert r["status"] == "REPAIRED_VALID"
    assert r["data"] == {"items": [{"sku": "A1", "qty": 2}], "total": 19.9, "when": "2026-02-28", "pair": [3, False]}
    assert "removed_unknown_property@$.items[0].note" in r["repairs"] and "coerced_string_to_integer@$.items[0].qty" in r["repairs"]
    bad = HEAL.heal('{"items": [{"sku": "A1", "qty": 0}], "when": "2026-02-30"}', schema)
    assert bad["status"] == "REJECT_SCHEMA_VIOLATION" and {e["keyword"] for e in bad["errors"]} == {"minimum", "format"}
    arr = HEAL.heal('{"results": [1, "2"]}', {"type": "array", "items": {"type": "integer"}})
    assert arr["status"] == "REPAIRED_VALID" and arr["data"] == [1, 2]


def test_schema_envelopes_unwrapped():
    assert HEAL._load_schema({"name": "lead", "strict": True, "schema": SCHEMA}) == SCHEMA
    assert HEAL._load_schema({"type": "json_schema", "json_schema": {"name": "x", "schema": SCHEMA}}) == SCHEMA
    assert HEAL._load_schema(json.dumps(SCHEMA)) == SCHEMA
    with pytest.raises(ValueError):
        HEAL._load_schema("[1]")


def test_fixtures_five_deterministic_and_match_intent():
    inp = json.load(open(os.path.join(ROOT, "05-n8n-structured-output-healer", "fixtures", "sample_input.json")))
    a, b = HEAL.run(inp), HEAL.run(inp)
    assert a["fixtures"] == b["fixtures"] and a["n8n_code_node_js"] == b["n8n_code_node_js"]
    fx = a["fixtures"]
    assert len(fx) == 5 and all(f["matches_intent"] for f in fx)
    assert [f["expected_status"] for f in fx] == ["VALID_AS_IS", "REPAIRED_VALID", "REPAIRED_VALID", "REPAIRED_VALID", "REJECT_SCHEMA_VIOLATION"]
    assert fx[1]["expected_output"] == fx[0]["expected_output"] == fx[2]["expected_output"] == fx[3]["expected_output"]
    assert a["summary"]["status_counts"] == {"VALID_AS_IS": 1, "REPAIRED_VALID": 3, "REJECT_SCHEMA_VIOLATION": 2, "REJECT_UNPARSEABLE": 2}
    no_req = HEAL.build_fixtures({"type": "object", "properties": {"n": {"type": "integer"}}}, HEAL.DEFAULT_OPTS)
    assert no_req[4]["fixture_id"] == "F5_truncated_output" and no_req[4]["expected_status"] == "REJECT_UNPARSEABLE"
    for schema in ({"type": "array", "items": {"type": "number"}, "minItems": 2},
                   {"type": "object", "properties": {"d": {"type": "string", "format": "date-time"}, "e": {"enum": ["X", "Y"]},
                                                       "s": {"type": "string", "minLength": 12}}, "required": ["d", "e", "s"]}):
        assert all(f["matches_intent"] for f in HEAL.build_fixtures(schema, HEAL.DEFAULT_OPTS))


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_n8n_snippet_parity_with_python_engine(tmp_path):
    inp = json.load(open(os.path.join(ROOT, "05-n8n-structured-output-healer", "fixtures", "sample_input.json")))
    res = HEAL.run(inp)
    snippet = tmp_path / "node.js"
    snippet.write_text(res["n8n_code_node_js"])
    extra = ['{"lead_name": "Ada", "email": "a@b.co", "priority": "high", "is_qualified": true, "company_size": 007}',
             "{items: 1, 'x': True,}", json.dumps(json.dumps(OK)), json.dumps([OK]), "```js\n{lead_name: 'A', email: 'a@b.co', priority: 'LOW', is_qualified: 'false'}\n```"]
    cases = ([{"id": o["id"], "text": o["text"]} for o in inp["outputs"]] + [{"id": f["fixture_id"], "text": f["input_text"]} for f in res["fixtures"]]
             + [{"id": f"x{i}", "text": t} for i, t in enumerate(extra)])
    cfile = tmp_path / "cases.json"
    cfile.write_text(json.dumps(cases))
    out = json.loads(subprocess.check_output([NODE, os.path.join(ROOT, "tests", "n8n_snippet_harness.js"), str(snippet), str(cfile)]))
    assert len(out) == len(cases)
    for case, js in zip(cases, out):
        py = HEAL.heal(case["text"], inp["schema"])
        assert js["ok"], js
        j = js["json"]
        assert j["heal_status"] == py["status"], (case["id"], j, py)
        assert j["heal_repairs"] == py["repairs"], case["id"]
        if py["data"] is not None:
            assert {k: v for k, v in j.items() if not k.startswith("heal_")} == py["data"], case["id"]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_n8n_snippet_throw_mode(tmp_path):
    res = HEAL.run({"schema": SCHEMA, "outputs": [], "n8n_on_reject": "throw"})
    snippet = tmp_path / "node.js"
    snippet.write_text(res["n8n_code_node_js"])
    cfile = tmp_path / "cases.json"
    cfile.write_text(json.dumps([{"id": "bad", "text": '{"lead_name": "x"}'}, {"id": "good", "text": json.dumps(OK)}]))
    out = json.loads(subprocess.check_output([NODE, os.path.join(ROOT, "tests", "n8n_snippet_harness.js"), str(snippet), str(cfile)]))
    assert not out[0]["ok"] and out[0]["error"].startswith("REJECT_SCHEMA_VIOLATION")
    assert out[1]["ok"] and out[1]["json"]["heal_status"] == "VALID_AS_IS"


def test_05_cli_writes_snippet_and_fixtures(tmp_path):
    actor = os.path.join(ROOT, "05-n8n-structured-output-healer")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("APIFY", "ACTOR_"))}
    r = subprocess.run([sys.executable, "src/main.py", "--input", "fixtures/sample_input.json", "--out", str(tmp_path / "o.json"),
                        "--n8n", str(tmp_path / "n.js"), "--fixtures", str(tmp_path / "f.json")], cwd=actor, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert "const SCHEMA = " in (tmp_path / "n.js").read_text() and len(json.loads((tmp_path / "f.json").read_text())) == 5


def test_05_apify_runtime(monkeypatch):
    inp = json.load(open(os.path.join(ROOT, "05-n8n-structured-output-healer", "fixtures", "sample_input.json")))
    a = run_apify(HEAL, inp, monkeypatch)
    assert len(a.dataset) == 8 and a.charges["structured_output_heal"] == 8 and a.charges["n8n_replay_pack"] == 1
    assert "healLLMOutput" in a.kv["N8N_CODE_NODE.js"] and len(a.kv["REPLAY_FIXTURES"]) == 5
    b = run_apify(HEAL, {**inp, "generate_n8n_pack": False}, monkeypatch, limits={"structured_output_heal": 3})
    assert len(b.dataset) == 3 and b.charges["n8n_replay_pack"] == 0 and "N8N_CODE_NODE.js" not in b.kv
    c = run_apify(HEAL, {"outputs": ["{}"]}, monkeypatch)
    assert c.failed
    d = run_apify(HEAL, inp, monkeypatch, limits={"n8n_replay_pack": 0})
    assert len(d.dataset) == 8 and "N8N_CODE_NODE.js" not in d.kv and d.kv["SUMMARY"]["n8n_pack_skipped"]  # no free pack


# ============================================================ PPE billing gate (all 5 actors)
MODS = {"01-transcript-quote-to-edl": T, "02-ats-jobs-unified-feed": ATS, "03-sec-edgar-filing-diff": SEC,
        "04-fda-nhtsa-recall-sentinel": FDA, "05-n8n-structured-output-healer": HEAL}
MAIN_EVENT = {d: next(iter(ev)) for d, (_, ev) in ACTORS.items()}
CHARGE_KEY = "CHARGE_RECEIPT"
# Key-value records that carry paid content, mapped to the event that pays for them.
BILLABLE_KV = {
    "01-transcript-quote-to-edl": {"EDL.csv": "verified_transcript_export", "EDL.edl": "verified_transcript_export"},
    "04-fda-nhtsa-recall-sentinel": {"ALERTS.md": "recall_safety_alert"},
    "05-n8n-structured-output-healer": {"N8N_CODE_NODE.js": "n8n_replay_pack", "REPLAY_FIXTURES": "n8n_replay_pack"},
}


def _billing_case(actor_dir: str, monkeypatch):
    if actor_dir.startswith("02"):
        monkeypatch.setattr(ATS, "http_get_json", replay_fetcher(actor_dir))
        return ATS, RF.ATS_INPUT
    if actor_dir.startswith("03"):
        monkeypatch.setattr(SEC, "make_fetcher", lambda *a, **k: replay_fetcher(actor_dir, SEC.NotFound))
        return SEC, RF.SEC_INPUT
    if actor_dir.startswith("04"):
        monkeypatch.setattr(FDA, "http_get_json", replay_fetcher(actor_dir, FDA.NotFound))
        return FDA, RF.FDA_INPUT
    inp = json.load(open(os.path.join(ROOT, actor_dir, "fixtures", "sample_input.json")))
    return MODS[actor_dir], inp


def _billable_kv(actor_dir: str, a: FakeActor) -> set:
    return set(BILLABLE_KV.get(actor_dir, {})) & set(a.kv)


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_ppe_charge_confirmed_before_every_billable_write(actor_dir, monkeypatch):
    mod, inp = _billing_case(actor_dir, monkeypatch)
    a = run_apify(mod, inp, monkeypatch)
    event, charged, delivered = MAIN_EVENT[actor_dir], Counter(), 0
    for ev in a.events:
        if ev[0] == "charge":
            charged[ev[1]] += ev[2]
        elif ev[0] == "push":
            delivered += ev[1]
            if actor_dir.startswith("01"):
                assert charged[event] == 1, "transcript export pushed before its charge"
            else:
                assert delivered <= charged[event], f"{delivered} records pushed with only {charged[event]} charged"
        elif ev[0] == "set" and ev[1] in BILLABLE_KV.get(actor_dir, {}):
            assert charged[BILLABLE_KV[actor_dir][ev[1]]] >= 1, f"{ev[1]} written before its charge"
    assert delivered > 0 and not a.failed and CHARGE_KEY not in a.kv
    if not actor_dir.startswith("01"):
        assert delivered == charged[event] == a.kv["SUMMARY"]["records_pushed"]
        assert "delivery_stopped" not in a.kv["SUMMARY"]


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_ppe_charge_error_is_not_swallowed_and_delivers_nothing(actor_dir, monkeypatch):
    mod, inp = _billing_case(actor_dir, monkeypatch)
    a = run_apify(mod, inp, monkeypatch, charge_error=ConnectionError("charge API down"))
    assert a.failed and "charge API down" in a.failed
    assert not a.dataset and not _billable_kv(actor_dir, a)
    assert a.kv[CHARGE_KEY]["status"] == "charge_unconfirmed" and a.kv[CHARGE_KEY]["event"] == MAIN_EVENT[actor_dir]


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_ppe_short_charge_delivers_only_paid_units_and_stops(actor_dir, monkeypatch):
    mod, inp = _billing_case(actor_dir, monkeypatch)
    a = run_apify(mod, inp, monkeypatch, short_by=1)
    if actor_dir.startswith("01"):  # one-unit export charged 0 of 1: nothing handed over
        assert a.failed and "max charge" in a.failed and not a.dataset and not _billable_kv(actor_dir, a)
        return
    event = MAIN_EVENT[actor_dir]
    assert len(a.dataset) == a.charges[event] == a.kv["SUMMARY"]["records_pushed"]
    assert a.kv["SUMMARY"]["delivery_stopped"] == "charge_limit_reached"
    assert any("requested" in w and "charged" in w for w in a.warnings), "short charge must be logged"
    assert [e for e in a.events if e[0] == "charge" and e[1] == event] == [("charge", event, len(a.dataset))]
    if actor_dir.startswith("05"):  # pack charged 0 of 1: pack withheld, not given away
        assert a.charges["n8n_replay_pack"] == 0 and not _billable_kv(actor_dir, a) and a.kv["SUMMARY"]["n8n_pack_skipped"]


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_ppe_missing_price_fails_fast_before_delivery(actor_dir, monkeypatch):
    mod, inp = _billing_case(actor_dir, monkeypatch)
    a = run_apify(mod, inp, monkeypatch, prices={})
    assert a.failed and "price" in a.failed and MAIN_EVENT[actor_dir] in a.failed
    assert not a.dataset and not _billable_kv(actor_dir, a) and not a.charges


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_non_ppe_run_delivers_everything_without_charging(actor_dir, monkeypatch):
    mod, inp = _billing_case(actor_dir, monkeypatch)
    paid = run_apify(mod, inp, monkeypatch)
    mod, inp = _billing_case(actor_dir, monkeypatch)
    free = run_apify(mod, inp, monkeypatch, ppe=False)
    assert not free.failed and not free.charges and CHARGE_KEY not in free.kv
    assert free.dataset == paid.dataset and _billable_kv(actor_dir, free) == _billable_kv(actor_dir, paid)


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
def test_ppe_publish_failure_after_charge_persists_redelivery_receipt(actor_dir, monkeypatch):
    mod, inp = _billing_case(actor_dir, monkeypatch)
    a = run_apify(mod, inp, monkeypatch, allow_raise=True, push_error=OSError("dataset write failed"))
    assert isinstance(a.raised, OSError)
    r = a.kv[CHARGE_KEY]
    assert r["status"] == "paid_undelivered" and r["event"] == MAIN_EVENT[actor_dir]
    assert r["count"] == a.charges[MAIN_EVENT[actor_dir]] > 0 and r["payload"]


@pytest.mark.parametrize("actor_dir", sorted(d for d in ACTORS if not d.startswith("01")))
def test_ppe_cap_reached_mid_batch_stops_delivery(actor_dir):
    mod = MODS[actor_dir]
    a = FakeActor({}, limits={"ev": 150}, prices={"ev": 0.01})
    items = [{"i": i} for i in range(250)]
    pushed, stopped = asyncio.run(mod._push_charged(a, items, "ev"))
    assert (pushed, stopped) == (150, True) and a.dataset == items[:150]
    assert [e for e in a.events if e[0] == "charge"] == [("charge", "ev", 100), ("charge", "ev", 50)]
    b = FakeActor({}, limits=None, prices={"ev": 0.01})
    assert asyncio.run(mod._push_charged(b, items, "ev")) == (250, False) and b.charges["ev"] == 250


def test_04_digest_only_covers_paid_alerts(monkeypatch):
    monkeypatch.setattr(FDA, "http_get_json", replay_fetcher("04-fda-nhtsa-recall-sentinel", FDA.NotFound))
    a = run_apify(FDA, RF.FDA_INPUT, monkeypatch, limits={"recall_safety_alert": 3})
    md = a.kv["ALERTS.md"]
    assert len(a.dataset) == 3 and "Alerts: 3 |" in md
    assert all(r["markdown"] in md for r in a.dataset)
    unpaid = run_apify(FDA, RF.FDA_INPUT, monkeypatch).dataset[3:]
    assert unpaid and not any(r["alert_id"] in md for r in unpaid), "unpaid alert leaked into ALERTS.md"


@pytest.mark.parametrize("actor_dir", sorted(ACTORS))
@pytest.mark.parametrize("bad", [SimpleNamespace(), SimpleNamespace(charged_count=True), SimpleNamespace(charged_count=5),
                                 SimpleNamespace(charged_count=-1), SimpleNamespace(charged_count="1")])
def test_charge_before_push_rejects_unconfirmed_results(actor_dir, bad):
    mod = MODS[actor_dir]
    a = FakeActor({}, prices={"ev": 0.5})

    async def charge(event_name, count=1):
        return bad
    a.charge = charge
    with pytest.raises(mod.ChargeError):
        asyncio.run(mod.charge_before_push(a, "ev", 1))
    assert a.kv[CHARGE_KEY]["status"] == "charge_unconfirmed"
    assert asyncio.run(mod.charge_before_push(FakeActor({}, prices={"ev": 0.5}), "ev", 0)) == 0


def _gate_block(src: str) -> str:
    start = src.index("# ------------------------------------------------------------- PPE billing gate")
    end = src.index("        raise\n", src.index("async def deliver_paid")) + len("        raise\n")
    return src[start:end]


def test_billing_gate_identical_and_no_swallowed_charges():
    srcs = {d: open(os.path.join(ROOT, d, "src", "main.py"), encoding="utf-8").read() for d in ACTORS}
    gates = {d: _gate_block(s) for d, s in srcs.items()}
    assert len(set(gates.values())) == 1, "charge_before_push drifted between actors"
    for d, s in srcs.items():
        assert "charge skipped" not in s, f"{d} still swallows charge errors"
        assert s.count("Actor.charge(") == 1 and "Actor.charge(" in gates[d], f"{d} charges outside the gate"
        rest = s.replace(gates[d], "")
        assert "calculate_max_event_charge_count_within_limit" not in rest, f"{d} has a manual cap check outside the gate"
        assert rest.count("charge_before_push(") >= 1


VALIDATOR = os.path.join(ROOT, "scripts", "validate_ppe.py")


def _fleet_copy(tmp_path) -> str:
    dst = str(tmp_path / "fleet")
    shutil.copytree(ROOT, dst, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "storage", "tests"))
    return dst


def test_validate_ppe_passes_on_fleet():
    r = subprocess.run([sys.executable, VALIDATOR, "--root", ROOT], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "7 events" in r.stdout and all(ev in r.stdout for _, evs in ACTORS.values() for ev in evs)  # 06 adds 1


def _set_ppe(root, actor, mutate):
    path = os.path.join(root, actor, ".actor", "pay_per_event.json")
    data = json.load(open(path))
    data = mutate(data)
    with open(path, "w") as fh:
        fh.write(data if isinstance(data, str) else json.dumps(data))


@pytest.mark.parametrize("actor,mutate,needle", [
    ("05-n8n-structured-output-healer", lambda d: {k: v for k, v in d.items() if k != "n8n_replay_pack"}, "missing PPE events"),
    ("02-ats-jobs-unified-feed", lambda d: {**d, "extra_event": d["normalized_job_record"]}, "unexpected PPE events"),
    ("03-sec-edgar-filing-diff", lambda d: {"issuer_filing_diff": {**d["issuer_filing_diff"], "eventPriceUsd": 0}}, "eventPriceUsd"),
    ("04-fda-nhtsa-recall-sentinel", lambda d: {"recall_safety_alert": {**d["recall_safety_alert"], "eventPriceUsd": "0.002"}}, "eventPriceUsd"),
    ("01-transcript-quote-to-edl", lambda d: {"verified_transcript_export": {**d["verified_transcript_export"], "eventTitle": ""}}, "eventTitle"),
    ("01-transcript-quote-to-edl", lambda d: "{not json", "not valid JSON"),
])
def test_validate_ppe_fails_on_broken_config(tmp_path, actor, mutate, needle):
    root = _fleet_copy(tmp_path)
    _set_ppe(root, actor, mutate)
    r = subprocess.run([sys.executable, VALIDATOR, "--root", root], capture_output=True, text=True)
    assert r.returncode == 1 and needle in r.stderr and actor in r.stderr


def test_validate_ppe_fails_on_missing_file_and_ungated_main(tmp_path):
    root = _fleet_copy(tmp_path)
    os.remove(os.path.join(root, "02-ats-jobs-unified-feed", ".actor", "pay_per_event.json"))
    p = os.path.join(root, "03-sec-edgar-filing-diff", "src", "main.py")
    src = open(p).read()
    open(p, "w").write(src.replace("charge_before_push(", "charge_later("))
    r = subprocess.run([sys.executable, VALIDATOR, "--root", root], capture_output=True, text=True)
    assert r.returncode == 1 and "missing .actor/pay_per_event.json" in r.stderr and "charge_before_push" in r.stderr


def test_publish_script_runs_ppe_gate_before_tests_and_push(tmp_path):
    sh = open(os.path.join(ROOT, "publish_all_apify.sh")).read()
    gate = sh.index("validate_ppe.py")
    assert gate < sh.index('"$PYTEST" -q') and gate < sh.index('&& apify push') and gate < sh.index("apify info >")
    root = _fleet_copy(tmp_path)
    env = {**os.environ, "DRY_RUN": "1", "SKIP_TESTS": "1", "APIFY_USERNAME": "tester"}
    ok = subprocess.run(["bash", os.path.join(root, "publish_all_apify.sh")], capture_output=True, text=True, env=env)
    assert ok.returncode == 0 and "PPE validation passed" in ok.stdout, ok.stderr
    _set_ppe(root, "05-n8n-structured-output-healer", lambda d: {"structured_output_heal": d["structured_output_heal"]})
    bad = subprocess.run(["bash", os.path.join(root, "publish_all_apify.sh"), "01-transcript-quote-to-edl"],
                         capture_output=True, text=True, env=env)
    assert bad.returncode != 0 and "PPE validation failed" in bad.stderr and "DRY_RUN: would run" not in bad.stdout
