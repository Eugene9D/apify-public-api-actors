"""Actor 06 chatgpt-shopping-ucp-audit: packaging, shared-engine parity with AgentCartFix, input validation and the
Pay-Per-Event billing gate (audit, charge one event, then push). Offline by default; one optional live smoke check.

Run:  ../bet_a_verifiedfix/.venv/bin/pytest tests/test_06_chatgpt_shopping_ucp.py -q
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import types
from collections import Counter
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACTOR_DIR = "06-chatgpt-shopping-ucp-audit"
BASE = os.path.join(ROOT, ACTOR_DIR)
EVENT = "storefront_b2a_readiness_audit"
ENGINE_SRC = os.path.join(os.path.dirname(ROOT), "bet_a_verifiedfix", "b2a_readiness.py")
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def _load():
    spec = importlib.util.spec_from_file_location("fleet_a06_b2a", os.path.join(BASE, "src", "main.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fleet_a06_b2a"] = mod
    spec.loader.exec_module(mod)
    return mod


M = _load()


def _json(rel: str):
    with open(os.path.join(BASE, rel), encoding="utf-8") as fh:
        return json.load(fh)


# ============================================================================ fixture storefronts
def _ld(obj) -> str:
    return f'<script type="application/ld+json">{json.dumps(obj)}</script>'


def store_routes(host: str, frozen: bool = False) -> dict:
    base = f"https://{host}"
    offers = [{"@type": "Offer", "price": "40.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock",
               "url": f"{base}/products/hoodie?variant=1", "sku": "HD-M"},
              {"@type": "Offer", "price": "45.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock",
               "url": f"{base}/products/hoodie?variant=2", "sku": "HD-XL"}]
    if frozen:
        offers = {"@type": "Offer", "price": "40.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}
    pdp = ("<html><head>" + _ld({"@context": "https://schema.org", "@type": "Product", "name": "Loop Hoodie",
                                  "description": "Heavyweight brushed fleece hoodie with a double-lined hood and kangaroo pocket.",
                                  "offers": offers})
           + '<meta property="og:site_name" content="Loop Supply"></head><body><h1>Loop Hoodie</h1><p>$40.00</p></body></html>')
    catalog = {"products": [{"id": 7, "title": "Loop Hoodie", "handle": "hoodie", "vendor": "Loop",
                             "body_html": "<p>Heavyweight brushed fleece hoodie with a double-lined hood and kangaroo pocket.</p>",
                             "images": [{"src": "https://cdn.shopify.com/s/files/hoodie.jpg"}],
                             "variants": [{"id": 1, "title": "M", "price": "40.00", "sku": "HD-M",
                                           "barcode": "4006381333931", "available": True},
                                          {"id": 2, "title": "XL", "price": "45.00", "sku": "HD-XL",
                                           "barcode": "SKU-HD-XL", "available": True}]}]}
    return {
        f"{base}/robots.txt": (200, {}, "User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nDisallow: /cart\n"),
        f"{base}/": (200, {}, '<html><head><meta property="og:site_name" content="Loop Supply"></head><body>Home</body></html>'),
        f"{base}/products.json?limit=10": (200, {}, json.dumps(catalog)),
        f"{base}/products/hoodie": (200, {}, pdp),
        f"{base}/products/hoodie?variant=2": (200, {}, pdp),
    }


class FakeWeb:
    def __init__(self, dead_hosts=(), frozen_hosts=()):
        self.dead, self.frozen, self.calls = set(dead_hosts), set(frozen_hosts), []

    def __call__(self, url: str):
        self.calls.append(url)
        host = urlsplit(url).hostname
        if host in self.dead:
            return 0, {"x-b2a-error": "no_response"}, ""
        hit = store_routes(host, frozen=host in self.frozen).get(url)
        return hit if hit else (404, {}, "<html>Not found</html>")


def factory(web: FakeWeb):
    return lambda: web


INPUT = {"domains": ["loop-supply.com", "https://www.Loop-Supply.com/products/hoodie", "orbit-gear.com", "localhost",
                     "LOOP-SUPPLY.com"], "maxProductsPerDomain": 3, "checkVariantParity": True}


# ============================================================================ fake Apify SDK (PPE enforcing)
class FakeChargingManager:
    def __init__(self, limits, prices, ppe):
        self.limits, self.prices, self.ppe, self.counts = limits or {}, dict(prices or {}), ppe, Counter()

    def get_pricing_info(self):
        return SimpleNamespace(is_pay_per_event=self.ppe, per_event_prices=dict(self.prices) if self.ppe else {})

    def calculate_max_event_charge_count_within_limit(self, event):
        lim = self.limits.get(event)
        return None if lim is None else max(0, lim - self.counts[event])


class FakeActor:
    def __init__(self, inp, limits=None, prices=None, ppe=True, charge_error=None, short_by=0, push_error=None):
        self.inp, self.dataset, self.kv, self.charges, self.events = inp, [], {}, Counter(), []
        self.failed = self.status = None
        self.charge_error, self.short_by, self.push_error = charge_error, short_by, push_error
        self.mgr = FakeChargingManager(limits, {EVENT: 0.05} if prices is None else prices, ppe)
        self.warnings = []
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
        n = max(0, (count if allowed is None else min(count, allowed)) - self.short_by)
        self.charges[event_name] += n
        self.mgr.counts[event_name] += n
        self.events.append(("charge", event_name, n))
        return SimpleNamespace(event_charge_limit_reached=False, charged_count=n)

    async def fail(self, status_message=None):
        self.failed = status_message

    async def set_status_message(self, msg):
        self.status = msg

    def get_charging_manager(self):
        return self.mgr


def run_apify(monkeypatch, inp=None, web=None, allow_raise=False, **kw):
    web = web or FakeWeb(dead_hosts={"orbit-gear.com"})
    monkeypatch.setattr(M, "make_fetcher", factory(web))
    actor = FakeActor(copy.deepcopy(INPUT if inp is None else inp), **kw)
    monkeypatch.setitem(sys.modules, "apify", types.SimpleNamespace(Actor=actor))
    try:
        asyncio.run(M.apify_main())
    except Exception as e:  # noqa: BLE001
        if not allow_raise:
            raise
        actor.raised = e
    actor.web = web
    return actor


# ============================================================================ packaging
def test_package_files_exist():
    for rel in (".actor/actor.json", ".actor/input_schema.json", ".actor/dataset_schema.json", ".actor/output_schema.json",
                ".actor/pay_per_event.json", "Dockerfile", "requirements.txt", "README.md", "src/main.py",
                "src/__main__.py", "src/__init__.py", ".dockerignore", "fixtures/sample_input.json"):
        assert os.path.isfile(os.path.join(BASE, rel)), rel


def test_actor_json():
    spec = _json(".actor/actor.json")
    assert spec["actorSpecification"] == 1 and spec["name"] == "chatgpt-shopping-ucp-audit"
    assert spec["title"] == "ChatGPT Shopping & Google UCP Storefront Readiness Auditor"
    assert re.fullmatch(r"\d+\.\d+", spec["version"]) and 100 <= len(spec["description"]) <= 400
    for key in ("input", "dockerfile", "readme", "output"):
        assert os.path.isfile(os.path.normpath(os.path.join(BASE, ".actor", spec[key]))), key
    assert os.path.isfile(os.path.normpath(os.path.join(BASE, ".actor", spec["storages"]["dataset"])))


def test_input_schema():
    sch = _json(".actor/input_schema.json")
    assert sch["schemaVersion"] == 1 and sch["type"] == "object" and sch["required"] == ["domains"]
    d, mp, vp = (sch["properties"][k] for k in ("domains", "maxProductsPerDomain", "checkVariantParity"))
    assert d["type"] == "array" and d["editor"] == "stringList" and d["prefill"] == ["gymshark.com", "allbirds.com"]
    assert d["maxItems"] == M.MAX_DOMAINS == 25
    assert mp["type"] == "integer" and (mp["minimum"], mp["maximum"], mp["default"]) == (1, 10, 3) and mp["editor"] == "number"
    assert vp["type"] == "boolean" and vp["default"] is True and vp["editor"] == "checkbox"
    for name, p in sch["properties"].items():
        assert p["title"] and len(p["description"]) > 30, name
    assert M.parse_input(_json("fixtures/sample_input.json"))["domains"] == ["gymshark.com", "allbirds.com"]


def test_dataset_and_output_schema_match_records():
    ds = _json(".actor/dataset_schema.json")
    props = ds["fields"]["properties"]
    for view in ds["views"].values():
        assert view["display"]["component"] == "table"
        for f in view["transformation"]["fields"]:
            assert f in props and f in view["display"]["properties"], f
    rec = M.run({"domains": ["loop-supply.com"]}, fetcher_factory=factory(FakeWeb()), now=NOW)["records"][0]
    assert set(rec) == set(props), set(rec) ^ set(props)
    out = _json(".actor/output_schema.json")
    assert out["actorOutputSchemaVersion"] == 1 and out["title"]
    assert out["properties"]["audits"]["template"] == "{{links.apiDefaultDatasetUrl}}/items"
    assert out["properties"]["summary"]["template"] == "{{links.apiDefaultKeyValueStoreUrl}}/records/SUMMARY"
    assert all(p["type"] == "string" and p["title"] for p in out["properties"].values())


def test_pay_per_event_pricing():
    ppe = _json(".actor/pay_per_event.json")
    assert list(ppe) == [EVENT] and ppe[EVENT]["eventPriceUsd"] == pytest.approx(0.05)
    assert ppe[EVENT]["eventTitle"] and len(ppe[EVENT]["eventDescription"]) > 30
    assert all(ord(c) < 128 for c in json.dumps(ppe, ensure_ascii=False))
    src = open(os.path.join(BASE, "src", "main.py"), encoding="utf-8").read()
    assert f'"{EVENT}"' in src and M.PPE_EVENT == EVENT


def test_dockerfile_requirements_and_readme():
    df = open(os.path.join(BASE, "Dockerfile")).read()
    assert df.startswith("# Apify") and "FROM apify/actor-python:3.12" in df and 'CMD ["python3", "-m", "src"]' in df
    assert re.search(r"^apify>=2\.7", open(os.path.join(BASE, "requirements.txt")).read(), re.M)
    md = open(os.path.join(BASE, "README.md"), encoding="utf-8").read()
    assert md.startswith("# ChatGPT Shopping & Google UCP Storefront Readiness Auditor") and len(md) > 3000
    for section in ("## What does", "## Input", "## Output", "## Pricing", "## MCP", "## FAQ"):
        assert section in md, section
    for needle in (EVENT, "OAI-SearchBot", "GPTBot", "GS1", "/.well-known/ucp", "?variant=", "maxProductsPerDomain",
                   "checkVariantParity", "mcp.apify.com?tools=playrockets/chatgpt-shopping-ucp-audit"):
        assert needle in md, needle


def test_actor_is_standalone_build_context():
    src = open(os.path.join(BASE, "src", "main.py"), encoding="utf-8").read()
    assert not re.search(r"^\s*(from|import)\s+(b2a_readiness|passive_scanner|shared_kernel|app)\b", src, re.M)
    r = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, 'src'); import main; "
                        "print(main.ACTOR_NAME, main.ENGINE_VERSION)"], cwd=BASE, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.split() == ["chatgpt-shopping-ucp-audit", M.ENGINE_VERSION], r.stderr
    h = subprocess.run([sys.executable, "-m", "src", "--help"], cwd=BASE, capture_output=True, text=True, timeout=60,
                       env={k: v for k, v in os.environ.items() if not k.startswith(("APIFY_", "ACTOR_"))})
    assert h.returncode == 0 and "--input" in h.stdout


# ============================================================================ shared code parity
def _engine_block(text: str) -> str:
    return text[text.index("# ==== BEGIN SHARED B2A ENGINE ===="):text.index("# ==== END SHARED B2A ENGINE ====")]


def _gate_block(src: str) -> str:
    start = src.index("# ------------------------------------------------------------- PPE billing gate")
    end = src.index("        raise\n", src.index("async def deliver_paid")) + len("        raise\n")
    return src[start:end]


def test_engine_shared_verbatim_with_agentcartfix():
    actor_src = open(os.path.join(BASE, "src", "main.py"), encoding="utf-8").read()
    assert _engine_block(actor_src) == _engine_block(open(ENGINE_SRC, encoding="utf-8").read())


def test_billing_gate_identical_to_fleet_and_single_charge_site():
    src = open(os.path.join(BASE, "src", "main.py"), encoding="utf-8").read()
    ref = open(os.path.join(ROOT, "02-ats-jobs-unified-feed", "src", "main.py"), encoding="utf-8").read()
    gate = _gate_block(src)
    assert gate == _gate_block(ref)
    assert src.count("Actor.charge(") == 1 and "Actor.charge(" in gate and "charge skipped" not in src
    rest = src.replace(gate, "")
    assert "calculate_max_event_charge_count_within_limit" not in rest and rest.count("charge_before_push(") >= 1


# ============================================================================ input + engine
@pytest.mark.parametrize("inp,msg", [
    ({}, "domains"), ({"domains": []}, "domains"), ({"domains": "  "}, "domains"),
    ({"domains": [f"s{i}.com" for i in range(26)]}, "at most 25"),
    ({"domains": ["a.com"], "maxProductsPerDomain": 0}, "maxProductsPerDomain"),
    ({"domains": ["a.com"], "maxProductsPerDomain": 11}, "maxProductsPerDomain"),
    ({"domains": ["a.com"], "maxProductsPerDomain": True}, "maxProductsPerDomain"),
    ({"domains": ["a.com"], "checkVariantParity": "yes"}, "checkVariantParity"),
    ({"domains": ["localhost", "10.0.0.1", "metadata.google.internal", "ftp://x.com"]}, "no valid public"),
    ([], "JSON object"),
])
def test_parse_input_rejects(inp, msg):
    with pytest.raises(ValueError, match=msg):
        M.parse_input(inp)


def test_parse_input_dedupes_and_records_rejected():
    opts = M.parse_input(INPUT)
    assert opts["domains"] == ["loop-supply.com", "www.loop-supply.com", "orbit-gear.com"]
    assert [r["input"] for r in opts["rejected"]] == ["localhost"]
    assert M.parse_input({"domains": "a.com, b.com"})["domains"] == ["a.com", "b.com"]


def test_run_library_path_scores_and_flags_defects():
    web = FakeWeb(dead_hosts={"orbit-gear.com"}, frozen_hosts={"www.loop-supply.com"})
    res = M.run(INPUT, fetcher_factory=factory(web), now=NOW)
    recs = {r["domain"]: r for r in res["records"]}
    assert set(recs) == {"loop-supply.com", "www.loop-supply.com"}
    good, frozen = recs["loop-supply.com"], recs["www.loop-supply.com"]
    assert good["variant_parity_status"] == "VARIANT_PARITY_OK" and good["gptbot"] == "blocked"
    assert good["oai_searchbot"] == "allowed" and good["gtin_valid"] == 1 and good["gtin_invalid"] == 1
    assert "INVALID_GTIN_CHECK_DIGIT" in good["defect_codes"] and good["audited_at"] == "2026-12-13T12:00:00Z"
    assert frozen["variant_parity_status"] == "VARIANT_JSONLD_FROZEN_ON_DEFAULT"
    assert frozen["top_defect"] == "VARIANT_JSONLD_FROZEN_ON_DEFAULT" and frozen["readiness_score"] < good["readiness_score"]
    for r in res["records"]:
        assert r["readiness_score"] == r["crawler_access"] + r["openai_9field_gtin"] + r["non_js_variant_parity"] + r["ucp_protocol"]
        assert 0 <= r["readiness_score"] <= 100 and r["ucp_manifest_status"] == "UCP_MANIFEST_MISSING"
    s = res["summary"]
    assert s["failed_domains"] == [{"domain": "orbit-gear.com", "error": "storefront could not be reached"}]
    assert s["domains_audited"] == 2 and s["domains_requested"] == 4 and s["chargeable_events"] == {EVENT: 2}
    again = M.run(INPUT, fetcher_factory=factory(FakeWeb(dead_hosts={"orbit-gear.com"},
                                                         frozen_hosts={"www.loop-supply.com"})), now=NOW)
    assert json.dumps(again, sort_keys=True) == json.dumps(res, sort_keys=True)


def test_cli_main_writes_result(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(M, "make_fetcher", factory(FakeWeb()))
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps({"domains": ["loop-supply.com"]}))
    out = tmp_path / "out.json"
    assert M.cli_main(["--input", str(inp), "--out", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["records"][0]["domain"] == "loop-supply.com" and '"domains_audited": 1' in capsys.readouterr().out


# ============================================================================ PPE billing
def test_charge_confirmed_before_every_push_and_failures_never_billed(monkeypatch):
    a = run_apify(monkeypatch)
    charged = delivered = 0
    for ev in a.events:
        if ev[0] == "charge":
            assert ev[1] == EVENT
            charged += ev[2]
        elif ev[0] == "push":
            delivered += ev[1]
            assert delivered <= charged, "audit pushed before its charge"
    assert delivered == charged == 2 == a.kv["SUMMARY"]["records_pushed"] and not a.failed
    assert [e for e in a.events if e[0] == "charge"] == [("charge", EVENT, 1)] * 2  # one event per audited domain
    assert a.kv["SUMMARY"]["failed_domains"][0]["domain"] == "orbit-gear.com"
    assert "CHARGE_RECEIPT" not in a.kv and "delivery_stopped" not in a.kv["SUMMARY"]
    assert "2 storefront B2A readiness audits" in a.status and "1 unreachable" in a.status


def test_charge_error_is_not_swallowed_and_delivers_nothing(monkeypatch):
    a = run_apify(monkeypatch, charge_error=ConnectionError("charge API down"))
    assert a.failed and "charge API down" in a.failed and not a.dataset
    assert a.kv["CHARGE_RECEIPT"]["status"] == "charge_unconfirmed" and a.kv["CHARGE_RECEIPT"]["event"] == EVENT


def test_short_charge_stops_without_free_delivery(monkeypatch):
    a = run_apify(monkeypatch, short_by=1)
    assert a.dataset == [] and a.kv["SUMMARY"]["records_pushed"] == 0
    assert a.kv["SUMMARY"]["delivery_stopped"] == "charge_limit_reached"
    assert any("requested" in w and "charged" in w for w in a.warnings)


def test_max_charge_cap_stops_crawling_after_one_extra_audit(monkeypatch):
    web = FakeWeb()
    inp = {"domains": [f"store{i}.com" for i in range(5)]}
    a = run_apify(monkeypatch, inp=inp, web=web, limits={EVENT: 2})
    assert len(a.dataset) == a.charges[EVENT] == 2 and a.kv["SUMMARY"]["delivery_stopped"] == "charge_limit_reached"
    audited = {urlsplit(u).hostname for u in web.calls}
    assert audited == {"store0.com", "store1.com", "store2.com"}  # store2 audited, refused at charge, never pushed


def test_missing_price_fails_fast(monkeypatch):
    a = run_apify(monkeypatch, prices={})
    assert a.failed and "price" in a.failed and EVENT in a.failed and not a.dataset and not a.charges


def test_non_ppe_run_delivers_everything_free(monkeypatch):
    paid = run_apify(monkeypatch)
    free = run_apify(monkeypatch, ppe=False)
    assert not free.charges and not free.failed and "CHARGE_RECEIPT" not in free.kv
    strip = [{k: v for k, v in r.items() if k != "audited_at"} for r in free.dataset]
    assert strip == [{k: v for k, v in r.items() if k != "audited_at"} for r in paid.dataset]


def test_push_failure_after_charge_persists_redelivery_receipt(monkeypatch):
    a = run_apify(monkeypatch, allow_raise=True, push_error=OSError("dataset write failed"))
    assert isinstance(a.raised, OSError)
    r = a.kv["CHARGE_RECEIPT"]
    assert r["status"] == "paid_undelivered" and r["event"] == EVENT and r["count"] == 1 and r["payload"]


def test_invalid_input_fails_without_charging(monkeypatch):
    a = run_apify(monkeypatch, inp={"domains": ["127.0.0.1"]})
    assert a.failed.startswith("Invalid input") and not a.charges and not a.dataset


# ============================================================================ optional live smoke
def _online(host: str) -> bool:
    if os.environ.get("FLEET_OFFLINE") == "1":
        return False
    try:
        socket.create_connection((host, 443), timeout=3).close()
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _online("www.allbirds.com"), reason="offline (or FLEET_OFFLINE=1)")
def test_06_live_smoke_one_public_storefront():
    res = M.run({"domains": ["allbirds.com"], "maxProductsPerDomain": 1, "checkVariantParity": False})
    if not res["records"]:
        pytest.skip(f"storefront unreachable from this network: {res['summary']['failed_domains']}")
    r = res["records"][0]
    assert 0 <= r["readiness_score"] <= 100 and r["grade"] in "ABCDF"
    assert {row["bot"] for row in r["crawler_matrix"]} >= {"OAI-SearchBot", "GPTBot", "Googlebot"}
    assert len([u for u in r["requests"] if "/products/" in u["url"]]) <= 5 and len(r["requests"]) <= 16
