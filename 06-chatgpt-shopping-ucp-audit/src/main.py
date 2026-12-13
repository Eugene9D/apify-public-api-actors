"""ChatGPT Shopping & Google UCP Storefront Readiness Auditor (Apify Actor #6, chatgpt-shopping-ucp-audit).

Deterministic, read-only, $0 LLM cost B2A (business-to-agent) audit of public storefronts:
  1. AI search vs training crawler access (robots.txt per User-Agent group + live non-JS GET headers)
  2. OpenAI ChatGPT Shopping 9 required product feed fields per sampled variant + GS1 Modulo-10 GTIN check digits
  3. OAI-SearchBot style raw HTML (no JavaScript) facts + secondary ?variant= JSON-LD price parity
  4. Google / Shopify Universal Commerce Protocol (/.well-known/ucp) + ACP manifest + checkout eligibility risk

Polite and SSRF-safe: public http(s) hostnames only, private / loopback / link-local / metadata ranges refused on
every redirect hop, 10 s and 2 MB caps per request, at most 5 product pages and 16 requests per domain, and the
auditor honors robots.txt for its own AgentCartFixBot token. The engine block is shared verbatim with
AgentCartFix (bet_a_verifiedfix/b2a_readiness.py); a test enforces byte parity.

Runs three ways:
  * Apify Actor:   python -m src
  * CLI:           python src/main.py --input input.json [--out result.json]
  * Library:       from main import run; run({"domains": ["allbirds.com"]}, fetcher_factory=my_factory)
"""
from __future__ import annotations

# ==== BEGIN SHARED B2A ENGINE ====
import html as _html
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

ENGINE_VERSION = "b2a-ucp-1.0"
USER_AGENT = "AgentCartFixBot/1.0 (+https://agentcartfix.com/agent; read-only non-JS B2A readiness audit)"
OWN_ROBOTS_TOKEN = "AgentCartFixBot"

SEARCH_BOTS = ("OAI-SearchBot", "ChatGPT-User", "PerplexityBot", "Claude-SearchBot", "Googlebot")
TRAINING_BOTS = ("GPTBot", "ClaudeBot", "Google-Extended")
BOT_INFO = {
    "OAI-SearchBot": ("OpenAI", "ChatGPT search results and ChatGPT Shopping product citations"),
    "ChatGPT-User": ("OpenAI", "User-initiated ChatGPT page visits and agent actions"),
    "PerplexityBot": ("Perplexity", "Perplexity answers and shopping citations"),
    "Claude-SearchBot": ("Anthropic", "Claude search results"),
    "Googlebot": ("Google", "Google Search, Shopping, AI Overviews and UCP surfaces"),
    "GPTBot": ("OpenAI", "Model training only"),
    "ClaudeBot": ("Anthropic", "Model training only"),
    "Google-Extended": ("Google", "Gemini model training only (no effect on Search)"),
}
SEARCH_BOT_POINTS = {"OAI-SearchBot": 7, "ChatGPT-User": 3, "PerplexityBot": 4, "Claude-SearchBot": 2, "Googlebot": 5}
SEARCH_BOT_SEVERITY = {"OAI-SearchBot": "critical", "Googlebot": "critical", "PerplexityBot": "high",
                       "ChatGPT-User": "high", "Claude-SearchBot": "medium"}
SUBSCORE_MAX = {"crawler_access": 25, "openai_9field_gtin": 35, "non_js_variant_parity": 25, "ucp_protocol": 15}
OPENAI_FIELDS = ("item_id", "title", "description", "url", "brand", "seller_name", "image_url", "availability", "price")
GTIN_KEYS = ("gtin", "gtin8", "gtin12", "gtin13", "gtin14", "barcode")
VALID_AVAILABILITY = ("in_stock", "out_of_stock", "preorder", "backorder")
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
CHECK_ORDER = {"crawler_access": 0, "openai_9field_gtin": 1, "non_js_variant_parity": 2, "ucp_protocol": 3}

MAX_PRODUCTS = 10            # products inspected from /products.json
MAX_PAGE_FETCHES = 5         # raw product pages per audit, the secondary ?variant= URL included
MAX_REQUESTS = 16            # hard request budget per audit, redirect hops included
MAX_TIMEOUT_S = 10.0         # per request
MAX_BODY_BYTES = 2_000_000   # per response
MAX_REDIRECTS = 3
MIN_DESCRIPTION_CHARS = 40

ISO_4217 = frozenset((
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF "
    "CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG "
    "HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA "
    "MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD "
    "RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX "
    "USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG"
).split())

# Fetcher contract: fetch(url) -> (status, lower-cased headers, body text). Status 0 means no response.
Fetcher = Callable[[str], Tuple[int, Dict[str, str], str]]


class B2AError(ValueError):
    """Invalid, unsafe or unreachable audit target."""


# ------------------------------------------------------------------ SSRF guard + polite fetcher
_HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".intranet", ".lan", ".home.arpa", ".corp",
                         ".test", ".invalid", ".example", ".onion")
BLOCKED_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
    "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8", "64:ff9b::/96",
))


def normalize_target(raw: Any) -> str:
    """Reduce a domain or URL to a bare public hostname, or raise B2AError. Never touches the network."""
    if not isinstance(raw, str) or not raw.strip():
        raise B2AError("domain is required")
    value = raw.strip().lower()
    if len(value) > 2048:
        raise B2AError("domain is too long")
    if "://" not in value:
        value = "https://" + value
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise B2AError("not a valid URL") from exc
    if parts.scheme not in ("http", "https"):
        raise B2AError("only http and https storefronts are supported")
    if parts.username or parts.password:
        raise B2AError("credentials in the URL are not allowed")
    if port not in (None, 80, 443):
        raise B2AError("non-standard ports are not allowed")
    host = (parts.hostname or "").rstrip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        raise B2AError("IP address targets are not allowed; use the public storefront hostname")
    if host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIXES):
        raise B2AError("private or reserved hostnames are not allowed")
    if not _HOST_RE.match(host):
        raise B2AError("not a valid public hostname")
    return host


def is_public_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if any(ip.version == net.version and ip in net for net in BLOCKED_NETWORKS):
        return False
    return bool(ip.is_global) and not ip.is_multicast


def assert_public_host(host: str, resolver: Optional[Callable[..., Any]] = None) -> None:
    """Resolve host and refuse it unless every address is public."""
    resolve = resolver or socket.getaddrinfo
    try:
        infos = resolve(host, 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise B2AError(f"cannot resolve host: {host}") from exc
    addrs = {info[4][0] for info in infos}
    if not addrs or not all(is_public_ip(a) for a in addrs):
        raise B2AError("host resolves to a private or reserved address")


def resolve_public_target(host: str, resolver: Optional[Callable[..., Any]] = None) -> str:
    """assert_public_host, falling back to www.<host> when the bare apex has no public DNS."""
    try:
        assert_public_host(host, resolver)
        return host
    except B2AError:
        if host.startswith("www."):
            raise
        alt = "www." + host
        assert_public_host(alt, resolver)
        return alt


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: D401
        return None


class SafeFetcher:
    """GET-only, rate-limited, byte- and time-capped fetcher that re-validates every redirect hop."""

    def __init__(self, min_delay_s: float = 0.3, timeout_s: float = 8.0, max_requests: int = MAX_REQUESTS,
                 max_bytes: int = MAX_BODY_BYTES, resolver: Optional[Callable[..., Any]] = None):
        self.min_delay_s = max(0.0, float(min_delay_s))
        self.timeout_s = max(1.0, min(float(timeout_s), MAX_TIMEOUT_S))
        self.max_requests = max(1, min(int(max_requests), MAX_REQUESTS))
        self.max_bytes = max(1024, min(int(max_bytes), MAX_BODY_BYTES))
        self.resolver = resolver
        self.request_count = 0
        self._last = 0.0
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _get_once(self, url: str) -> Tuple[int, Dict[str, str], str]:
        wait = self.min_delay_s - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        self.request_count += 1
        req = urllib.request.Request(url, method="GET", headers={
            "User-Agent": USER_AGENT, "Accept": "text/html,application/json,text/plain;q=0.9,*/*;q=0.5"})
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                raw = resp.read(self.max_bytes + 1)
                headers = {k.lower(): v for k, v in resp.headers.items()}
                if len(raw) > self.max_bytes:
                    raw, headers["x-b2a-truncated"] = raw[: self.max_bytes], "1"
                return resp.status, headers, raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, ""
        except Exception:  # noqa: BLE001  (timeouts, TLS and socket errors all mean "no response")
            return 0, {"x-b2a-error": "no_response"}, ""

    def __call__(self, url: str) -> Tuple[int, Dict[str, str], str]:
        for _ in range(MAX_REDIRECTS + 1):
            if self.request_count >= self.max_requests:
                return 0, {"x-b2a-error": "request_budget_exhausted"}, ""
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                return 0, {"x-b2a-error": "blocked_scheme"}, ""
            try:
                assert_public_host(normalize_target(f"{parts.scheme}://{parts.netloc}"), self.resolver)
            except B2AError:
                return 0, {"x-b2a-error": "blocked_target"}, ""
            status, headers, body = self._get_once(url)
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                url = urljoin(url, headers["location"])
                continue
            headers["x-b2a-final-url"] = url
            return status, headers, body
        return 0, {"x-b2a-error": "too_many_redirects"}, ""


# ------------------------------------------------------------------ robots.txt (RFC 9309)
def parse_robots(text: str) -> List[Dict[str, Any]]:
    groups: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (s.strip() for s in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if current is None or current["rules"]:
                current = {"agents": [], "rules": []}
                groups.append(current)
            current["agents"].append(value.lower())
        elif key in ("allow", "disallow") and current is not None:
            if value or key == "allow":
                current["rules"].append((key == "allow", value))
    return groups


def robots_rules_for(groups: List[Dict[str, Any]], token: str) -> Tuple[List[Tuple[bool, str]], str]:
    """Rules for a product token: explicit groups merged, else the * groups. Returns (rules, matched)."""
    t = token.lower()
    explicit = [g for g in groups if t in g["agents"]]
    if explicit:
        return [r for g in explicit for r in g["rules"]], "explicit"
    star = [g for g in groups if "*" in g["agents"]]
    if star:
        return [r for g in star for r in g["rules"]], "wildcard"
    return [], "none"


def _robots_pattern(pattern: str) -> "re.Pattern[str]":
    anchored = pattern.endswith("$")
    body = re.escape(pattern[:-1] if anchored else pattern).replace(r"\*", ".*")
    return re.compile(body + ("$" if anchored else ""))


def robots_path_allowed(rules: List[Tuple[bool, str]], path: str) -> bool:
    """Longest match wins, Allow wins a tie, * and $ supported. /robots.txt is always allowed."""
    if path == "/robots.txt":
        return True
    best_len, allowed = -1, True
    for is_allow, pattern in rules:
        if not pattern:
            continue
        if _robots_pattern(pattern).match(path):
            n = len(pattern)
            if n > best_len or (n == best_len and is_allow):
                best_len, allowed = n, is_allow
    return allowed


# ------------------------------------------------------------------ HTML, JSON-LD and OpenGraph
_LD_RE = re.compile(r"<script\b[^>]*type\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script\s*>", re.I | re.S)
_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r"([a-zA-Z:_-]+)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)")
_STRIP_BLOCKS_RE = re.compile(r"<(script|style|template|svg)\b.*?</\1\s*>|<!--.*?-->", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_SHELL_ROOT_RE = re.compile(r"<div\b[^>]*\bid\s*=\s*[\"'](?:root|app|__next|__nuxt|svelte)[\"'][^>]*>\s*</div>", re.I)
_SHELL_MARKERS = ("__NEXT_DATA__", "window.__NUXT__", "window.__remixContext", "ng-version=")
_PRODUCT_HREF_RE = re.compile(r"href\s*=\s*[\"']([^\"'#]*/products?/[a-z0-9][a-z0-9_%.-]{0,200})[\"'?]", re.I)
_SHOPIFY_CURRENCY_RE = re.compile(r"Shopify\.currency\s*=\s*\{[^}]*\"active\"\s*:\s*\"([A-Z]{3})\"")
_CURRENCY_CODE_RE = re.compile(r"\"(?:currencyCode|priceCurrency)\"\s*:\s*\"([A-Z]{3})\"")
_VARIANT_PARAM_RE = re.compile(r"[?&]variant=(\d{1,20})")


def strip_html(value: Any) -> str:
    text = _TAG_RE.sub(" ", _STRIP_BLOCKS_RE.sub(" ", str(value or "")))
    return _WS_RE.sub(" ", _html.unescape(text)).strip()


def visible_text(page_html: str) -> str:
    body = page_html or ""
    m = re.search(r"<body\b[^>]*>(.*)", body, re.I | re.S)
    return strip_html(m.group(1) if m else body)


def _ld_types(node: Dict[str, Any]) -> List[str]:
    t = node.get("@type")
    values = t if isinstance(t, list) else [t]
    return [str(v).rsplit("/", 1)[-1].lower() for v in values if v]


def _walk_ld(node: Any, out: List[Dict[str, Any]], depth: int = 0) -> None:
    if depth > 12:
        return
    if isinstance(node, list):
        for item in node:
            _walk_ld(item, out, depth + 1)
    elif isinstance(node, dict):
        if node.get("@type"):
            out.append(node)
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in node:
                _walk_ld(node[key], out, depth + 1)


def extract_jsonld(page_html: str) -> Tuple[List[Dict[str, Any]], int]:
    """All typed JSON-LD nodes (top level, @graph and lists) plus the count of unparseable blocks."""
    nodes: List[Dict[str, Any]] = []
    invalid = 0
    for block in _LD_RE.findall(page_html or ""):
        raw = block.strip().removeprefix("<!--").removesuffix("-->").strip().rstrip(";")
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            invalid += 1
            continue
        _walk_ld(data, nodes)
    return nodes, invalid


def extract_meta(page_html: str) -> Dict[str, str]:
    """OpenGraph / product / robots meta tags, first value wins, keys lower-cased."""
    out: Dict[str, str] = {}
    for tag in _META_RE.findall(page_html or ""):
        attrs = {k.lower(): v.strip("\"'") for k, v in _ATTR_RE.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or "").lower()
        if key and "content" in attrs and key not in out:
            out[key] = _html.unescape(attrs["content"]).strip()
    return out


def _first(value: Any) -> Any:
    while isinstance(value, list):
        value = value[0] if value else None
    return value


def _text(value: Any) -> str:
    value = _first(value)
    if isinstance(value, dict):
        value = value.get("name") or value.get("@id") or value.get("url") or ""
    return strip_html(value) if value not in (None, "") else ""


def _image(value: Any) -> str:
    value = _first(value)
    if isinstance(value, dict):
        value = value.get("url") or value.get("contentUrl") or value.get("src") or ""
    url = str(value or "").strip()
    return "https:" + url if url.startswith("//") else url


def parse_price(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value == value and value >= 0 else None
    s = str(value).strip().replace(" ", "").replace(" ", "")
    m = re.search(r"\d[\d.,]*", s)
    if not m:
        return None
    num = m.group(0).rstrip(".,")
    if "," in num and "." in num:
        num = num.replace(",", "") if num.rfind(".") > num.rfind(",") else num.replace(".", "").replace(",", ".")
    elif "," in num:
        head, _, tail = num.rpartition(",")
        num = f"{head.replace(',', '')}.{tail}" if len(tail) == 2 else num.replace(",", "")
    try:
        return round(float(num), 2)
    except ValueError:
        return None


def map_availability(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return "in_stock" if value else "out_of_stock"
    t = str(_text(value) if not isinstance(value, str) else value).strip().lower()
    t = t.rsplit("/", 1)[-1].replace("_", "").replace(" ", "").replace("-", "")
    return {"instock": "in_stock", "limitedavailability": "in_stock", "onlineonly": "in_stock",
            "outofstock": "out_of_stock", "soldout": "out_of_stock", "discontinued": "out_of_stock",
            "preorder": "preorder", "presale": "preorder", "backorder": "backorder"}.get(t)


def _has_key(node: Any, keys: Tuple[str, ...], depth: int = 0) -> bool:
    if depth > 10:
        return False
    if isinstance(node, dict):
        return any(k in node and node[k] not in (None, "", [], {}) for k in keys) or \
            any(_has_key(v, keys, depth + 1) for v in node.values())
    if isinstance(node, list):
        return any(_has_key(v, keys, depth + 1) for v in node)
    return False


def _gtin_of(*nodes: Any) -> str:
    for node in nodes:
        if isinstance(node, dict):
            for key in GTIN_KEYS:
                v = _first(node.get(key))
                if v not in (None, "") and not isinstance(v, (dict, bool)):
                    return str(v).strip()
    return ""


def _offer_rows(node: Dict[str, Any], ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = node.get("offers")
    offers = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
    rows: List[Dict[str, Any]] = []
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        if "aggregateoffer" in _ld_types(offer) and offer.get("offers"):
            rows.extend(_offer_rows(offer, ctx))
            continue
        spec = _first(offer.get("priceSpecification"))
        spec = spec if isinstance(spec, dict) else {}
        price = offer.get("price", spec.get("price", offer.get("lowPrice")))
        rows.append({
            "price": parse_price(_first(price)),
            "currency": str(offer.get("priceCurrency") or spec.get("priceCurrency") or "").strip().upper(),
            "availability": map_availability(offer.get("availability")) if offer.get("availability") else None,
            "url": str(_first(offer.get("url")) or ctx.get("url") or ""),
            "sku": str(_first(offer.get("sku")) or ctx.get("sku") or ""),
            "gtin": _gtin_of(offer) or ctx.get("gtin", ""),
            "mpn": str(_first(offer.get("mpn")) or ctx.get("mpn") or ""),
            "name": ctx.get("name", ""),
            "seller": _text(offer.get("seller")),
        })
    return rows


def summarize_jsonld(nodes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Product facts a non-JS agent can read from JSON-LD: Product / ProductGroup / Offer + Organization."""
    products = [n for n in nodes if {"product", "productgroup"} & set(_ld_types(n))]
    orgs = [n for n in nodes if {"organization", "onlinestore", "store", "corporation"} & set(_ld_types(n))]
    offers: List[Dict[str, Any]] = []
    out: Dict[str, Any] = {"has_product": bool(products), "product_group": False, "name": "", "description": "",
                           "brand": "", "image": "", "sku": "", "gtin": "", "mpn": "", "url": "", "offers": offers,
                           "org_name": _text(orgs[0].get("name")) if orgs else ""}
    for p in products:
        ctx = {"name": _text(p.get("name")), "sku": str(_first(p.get("sku")) or ""), "gtin": _gtin_of(p),
               "mpn": str(_first(p.get("mpn")) or ""), "url": str(_first(p.get("url")) or "")}
        for key, value in (("name", ctx["name"]), ("description", _text(p.get("description"))),
                           ("brand", _text(p.get("brand"))), ("image", _image(p.get("image"))),
                           ("sku", ctx["sku"]), ("gtin", ctx["gtin"]), ("mpn", ctx["mpn"]), ("url", ctx["url"])):
            if value and not out[key]:
                out[key] = value
        if "productgroup" in _ld_types(p):
            out["product_group"] = True
            variants = p.get("hasVariant")
            for v in (variants if isinstance(variants, list) else [variants]):
                if isinstance(v, dict):
                    vctx = {"name": _text(v.get("name")) or ctx["name"], "sku": str(_first(v.get("sku")) or ""),
                            "gtin": _gtin_of(v), "mpn": str(_first(v.get("mpn")) or ""),
                            "url": str(_first(v.get("url")) or "")}
                    offers.extend(_offer_rows(v, vctx))
        offers.extend(_offer_rows(p, ctx))
    out["has_shipping"] = _has_key(nodes, ("shippingDetails", "hasShippingService"))
    out["has_returns"] = _has_key(nodes, ("hasMerchantReturnPolicy",))
    return out


def page_currency(page_html: str, meta: Dict[str, str], ld: Dict[str, Any]) -> str:
    for offer in ld.get("offers", []):
        if offer.get("currency") in ISO_4217:
            return offer["currency"]
    for key in ("og:price:currency", "product:price:currency"):
        if meta.get(key, "").upper() in ISO_4217:
            return meta[key].upper()
    for rx in (_SHOPIFY_CURRENCY_RE, _CURRENCY_CODE_RE):
        m = rx.search(page_html or "")
        if m and m.group(1) in ISO_4217:
            return m.group(1)
    return ""


def parse_page(status: int, headers: Dict[str, str], body: str) -> Dict[str, Any]:
    nodes, invalid = extract_jsonld(body)
    ld = summarize_jsonld(nodes)
    meta = extract_meta(body)
    return {"status": status, "headers": headers, "ld": ld, "invalid_jsonld_blocks": invalid, "meta": meta,
            "text": visible_text(body), "currency": page_currency(body, meta, ld), "html": body}


# ------------------------------------------------------------------ GS1 GTIN (Modulo-10)
def gs1_check_digit(body: str) -> int:
    """GS1 Modulo-10 check digit for the digits before the check digit (weights 3,1,3,1 from the right)."""
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10


def classify_gtin(raw: Any) -> Tuple[str, str]:
    """(status, reason): VALID_GS1_GTIN, INVALID_GTIN_CHECK_DIGIT or MISSING_GTIN."""
    value = re.sub(r"[\s-]", "", str(raw or ""))
    if not value:
        return "MISSING_GTIN", "no gtin / barcode value"
    if not value.isdigit():
        return "INVALID_GTIN_CHECK_DIGIT", "non_numeric_value_likely_internal_sku"
    if len(value) not in (8, 12, 13, 14):
        return "INVALID_GTIN_CHECK_DIGIT", f"invalid_length_{len(value)}_digits"
    if len(set(value)) == 1:
        return "INVALID_GTIN_CHECK_DIGIT", "placeholder_repeated_digit"
    if gs1_check_digit(value[:-1]) != int(value[-1]):
        return "INVALID_GTIN_CHECK_DIGIT", f"bad_check_digit_expected_{gs1_check_digit(value[:-1])}"
    padded = value.zfill(14)
    if padded[1] == "2" or padded[1:3] == "04" or (len(value) == 12 and value[0] in "24"):
        return "INVALID_GTIN_CHECK_DIGIT", "restricted_circulation_prefix_not_a_trade_item_gtin"
    return "VALID_GS1_GTIN", f"gtin{len(value)}"


# ------------------------------------------------------------------ Check 1: crawler access
def _x_robots_noindex(headers: Dict[str, str], meta: Dict[str, str]) -> str:
    values = []
    tag = headers.get("x-robots-tag", "")
    if tag:
        values.append(f"X-Robots-Tag: {tag}")
    if meta.get("robots"):
        values.append(f"meta robots: {meta['robots']}")
    for v in values:
        if re.search(r"\b(noindex|none)\b", v.lower()):
            return v[:200]
    return ""


def check_crawler_access(robots: Tuple[int, str], home: Optional[Dict[str, Any]], product_path: str,
                         pages: List[Dict[str, Any]]) -> Dict[str, Any]:
    status, text = robots
    groups = parse_robots(text) if status == 200 else []
    if 500 <= status <= 599:
        robots_state = "server_error_full_disallow"
    elif status == 0:
        robots_state = "unreachable"
    elif status == 200:
        robots_state = "present"
    else:
        robots_state = "absent_allow_all"
    matrix: List[Dict[str, Any]] = []
    for bot in SEARCH_BOTS + TRAINING_BOTS:
        rules, matched = robots_rules_for(groups, bot)
        if robots_state == "server_error_full_disallow":
            home_ok = prod_ok = False
        elif robots_state == "unreachable":
            home_ok = prod_ok = None
        else:
            home_ok, prod_ok = robots_path_allowed(rules, "/"), robots_path_allowed(rules, product_path)
        verdict = ("unknown" if prod_ok is None else "allowed" if home_ok and prod_ok
                   else "blocked" if not home_ok and not prod_ok else "partial")
        matrix.append({"bot": bot, "category": "search" if bot in SEARCH_BOTS else "training",
                       "operator": BOT_INFO[bot][0], "purpose": BOT_INFO[bot][1], "home_allowed": home_ok,
                       "product_allowed": prod_ok, "matched_group": matched, "verdict": verdict})
    by_bot = {row["bot"]: row for row in matrix}
    defects: List[Dict[str, Any]] = []
    score = 0
    blocked_search = [b for b in SEARCH_BOTS if by_bot[b]["verdict"] in ("blocked", "partial")]
    blocked_training = [b for b in TRAINING_BOTS if by_bot[b]["verdict"] in ("blocked", "partial")]
    for bot in SEARCH_BOTS:
        if by_bot[bot]["verdict"] == "allowed":
            score += SEARCH_BOT_POINTS[bot]
    if robots_state == "server_error_full_disallow":
        defects.append(_defect("ROBOTS_TXT_SERVER_ERROR", "critical", "crawler_access",
                               f"/robots.txt returned HTTP {status}; RFC 9309 crawlers treat a 5xx robots.txt as "
                               "full disallow, so every AI search bot stops crawling.",
                               "Serve /robots.txt with HTTP 200 (or 404 for allow-all) from the storefront origin."))
    elif robots_state == "unreachable":
        defects.append(_defect("ROBOTS_TXT_UNREACHABLE", "medium", "crawler_access",
                               "/robots.txt could not be read by a non-JS client, so crawler access is unverified.",
                               "Make /robots.txt reachable to non-browser clients without a JavaScript challenge."))
    oai_pplx = [b for b in blocked_search if b in ("OAI-SearchBot", "PerplexityBot", "ChatGPT-User", "Claude-SearchBot")]
    if oai_pplx and blocked_training and robots_state == "present":
        defects.append(_defect(
            "TRAINING_OPT_OUT_BLOCKS_AI_SEARCH", "critical", "crawler_access",
            f"robots.txt blocks training bots ({', '.join(blocked_training)}) and also blocks AI search bots "
            f"({', '.join(oai_pplx)}) on {product_path}. Search bots power ChatGPT Shopping and Perplexity "
            "citations; blocking them removes the store from AI answers, not just from training.",
            "Keep the Disallow for GPTBot / ClaudeBot / Google-Extended, and add explicit groups: "
            "User-agent: OAI-SearchBot, User-agent: ChatGPT-User, User-agent: PerplexityBot, "
            "User-agent: Claude-SearchBot with Allow: /"))
        rest = [b for b in blocked_search if b not in oai_pplx]
    else:
        rest = blocked_search
    for bot in rest:
        defects.append(_defect(
            "GOOGLEBOT_BLOCKED" if bot == "Googlebot" else "AI_SEARCH_BOT_BLOCKED", SEARCH_BOT_SEVERITY[bot],
            "crawler_access",
            f"robots.txt ({by_bot[bot]['matched_group']} group) {by_bot[bot]['verdict']} {bot} on "
            f"{'/ and ' if by_bot[bot]['home_allowed'] is False else ''}{product_path}: {BOT_INFO[bot][1]} lose access.",
            f"Add 'User-agent: {bot}' with 'Allow: /' (or remove the Disallow that matches it)."))
    non_js_ok, noindex = True, ""
    if home is not None:
        hs = home["status"]
        if hs in (401, 403, 429) or hs >= 500 or hs == 0:
            non_js_ok = False
            defects.append(_defect(
                "NON_JS_GET_BLOCKED", "high", "crawler_access",
                f"A plain non-JS GET of / returned HTTP {hs or 'no response'}. OAI-SearchBot and PerplexityBot "
                "fetch the same raw HTML; unless the WAF allowlists their published IP ranges they are refused too.",
                "Allowlist verified OAI-SearchBot, ChatGPT-User, PerplexityBot and Googlebot IP ranges in the "
                "CDN / WAF bot rules, and serve product HTML without a JavaScript challenge."))
        noindex = _x_robots_noindex(home.get("headers", {}), home.get("meta", {}))
    for page in pages:
        noindex = noindex or _x_robots_noindex(page.get("headers", {}), page.get("meta", {}))
    if noindex:
        defects.append(_defect("X_ROBOTS_NOINDEX", "critical", "crawler_access",
                               f"Storefront responses carry a noindex directive ({noindex}); search and shopping "
                               "surfaces drop noindexed pages.",
                               "Remove noindex from the X-Robots-Tag header / robots meta on home and product pages."))
    score += (2 if non_js_ok and home is not None else 0) + (0 if noindex else 2)
    return {"score": min(score, SUBSCORE_MAX["crawler_access"]), "robots_status": status, "robots_state": robots_state,
            "product_path": product_path, "matrix": matrix, "blocked_search_bots": blocked_search,
            "blocked_training_bots": blocked_training, "non_js_get_ok": non_js_ok, "noindex": noindex,
            "intentional_training_opt_out": bool(blocked_training) and not blocked_search, "defects": defects}


# ------------------------------------------------------------------ Check 2: OpenAI 9 fields + GTIN
FIELD_DEFECTS = {
    "item_id": ("ITEM_ID_MISSING_OR_UNSTABLE", "high", "Expose a stable per-variant id (Shopify variant id or SKU) "
                "in the feed item_id and in JSON-LD Offer sku."),
    "title": ("TITLE_NOT_VARIANT_DISTINGUISHING", "high", "Use '<product title> - <option values>' per variant "
              "(for example 'Crew Tee - Black / M') in the feed title and ProductGroup hasVariant name."),
    "description": ("DESCRIPTION_TOO_SHORT_OR_MISSING", "medium", f"Write a factual plain-text description of at "
                    f"least {MIN_DESCRIPTION_CHARS} characters (materials, fit, use) in the product body."),
    "url": ("VARIANT_URL_NOT_DEEP_LINKED", "high", "Give every variant its own canonical HTTPS deep link "
            "(/products/<handle>?variant=<id>) in the feed url and JSON-LD Offer url."),
    "brand": ("BRAND_MISSING", "medium", "Set the Shopify vendor / JSON-LD brand.name to the real brand."),
    "seller_name": ("SELLER_NAME_MISSING", "medium", "Publish the merchant name as JSON-LD Offer seller.name, an "
                    "Organization node or og:site_name, and set seller_name in the feed."),
    "image_url": ("IMAGE_URL_NOT_HTTPS_OR_MISSING", "high", "Serve a primary product image over HTTPS for every "
                  "variant (variant featured image or product image)."),
    "availability": ("AVAILABILITY_UNMAPPED", "critical", "Map availability to in_stock / out_of_stock (schema.org "
                     "InStock / OutOfStock) for every variant."),
    "price": ("PRICE_OR_CURRENCY_INVALID", "critical", "Publish a numeric price with a 3-letter ISO 4217 currency "
              "(JSON-LD Offer price + priceCurrency) for every variant."),
}


def _field(ok: bool, value: Any, source: str, issue: str = "") -> Dict[str, Any]:
    text = "" if value is None else str(value)
    return {"ok": bool(ok), "value": text[:160], "source": source, "issue": "" if ok else issue}


def _https(url: str) -> bool:
    return url.lower().startswith("https://") and len(url) > 12


def _match_offer(offers: List[Dict[str, Any]], variant_id: str, sku: str, first: bool) -> Optional[Dict[str, Any]]:
    for o in offers:
        m = _VARIANT_PARAM_RE.search(o.get("url") or "")
        if variant_id and m and m.group(1) == variant_id:
            return o
    if sku:
        for o in offers:
            if o.get("sku") and o["sku"] == sku:
                return o
    if first and len(offers) == 1:
        return offers[0]
    return None


def variant_row_from_catalog(base: str, product: Dict[str, Any], variant: Dict[str, Any], index: int,
                             page: Optional[Dict[str, Any]], store: Dict[str, str]) -> Dict[str, Any]:
    ld = (page or {}).get("ld") or {}
    meta = (page or {}).get("meta") or {}
    variants = product.get("variants") or []
    vid = str(variant.get("id") or "")
    sku = str(variant.get("sku") or "").strip()
    offer = _match_offer(ld.get("offers", []), vid, sku, index == 0) or {}
    offer_urls = [o.get("url") for o in ld.get("offers", [])]
    handle = str(product.get("handle") or "")
    multi = len(variants) > 1
    vtitle = str(variant.get("title") or "").strip()
    ptitle = strip_html(product.get("title"))
    distinct = bool(vtitle) and vtitle.lower() != "default title"
    title = f"{ptitle} - {vtitle}" if multi and distinct else ptitle
    desc = strip_html(product.get("body_html")) or ld.get("description", "") or meta.get("og:description", "")
    url = offer.get("url") or (f"{base}/products/{handle}?variant={vid}" if multi else f"{base}/products/{handle}")
    url = urljoin(base + "/", url) if url and not url.startswith("http") else url
    brand = strip_html(product.get("vendor")) or ld.get("brand", "") or meta.get("product:brand", "")
    seller = offer.get("seller") or store.get("seller_name", "")
    fimg = variant.get("featured_image") if isinstance(variant.get("featured_image"), dict) else {}
    images = product.get("images") or []
    img = _image(fimg.get("src") or (images[0].get("src") if images and isinstance(images[0], dict) else "")
                 or ld.get("image") or meta.get("og:image"))
    avail = map_availability(variant["available"]) if isinstance(variant.get("available"), bool) \
        else offer.get("availability")
    price = parse_price(variant.get("price"))
    if price is None:
        price = offer.get("price")
    currency = offer.get("currency") or (page or {}).get("currency") or store.get("currency", "")
    gtin_raw = str(variant.get("barcode") or "").strip() or offer.get("gtin") or (ld.get("gtin") if not multi else "")
    gstatus, greason = classify_gtin(gtin_raw)
    fields = {
        "item_id": _field(bool(re.fullmatch(r"[A-Za-z0-9._:/-]{1,150}", vid or sku)), vid or sku, "products.json",
                          "no stable variant id or sku"),
        "title": _field(bool(ptitle) and (not multi or distinct), title, "products.json",
                        "multi-variant product without option values in the title"),
        "description": _field(len(desc) >= MIN_DESCRIPTION_CHARS, desc[:80], "products.json body_html",
                              f"plain-text description is {len(desc)} chars (< {MIN_DESCRIPTION_CHARS})"),
        "url": _field(_https(url) and (not multi or "variant=" in url or (
                          bool(urlsplit(url).query) and offer_urls.count(offer.get("url")) == 1)), url,
                      "json-ld offer" if offer.get("url") else "derived ?variant= deep link",
                      "not an HTTPS ?variant= deep link"),
        "brand": _field(bool(brand), brand, "products.json vendor" if product.get("vendor") else "json-ld brand",
                        "no vendor / brand"),
        "seller_name": _field(bool(seller), seller, "json-ld offer seller" if offer.get("seller") else store.get(
            "seller_source", "none"), "no seller.name, Organization or og:site_name"),
        "image_url": _field(_https(img), img, "products.json image" if (fimg or images) else "json-ld / og:image",
                            "missing or non-HTTPS image"),
        "availability": _field(avail in VALID_AVAILABILITY, avail or "", "products.json available"
                               if isinstance(variant.get("available"), bool) else "json-ld offer", "unmapped availability"),
        "price": _field(price is not None and currency in ISO_4217, f"{price} {currency}".strip() if price is not None
                        else "", "products.json + page currency", "missing numeric price or ISO 4217 currency"),
    }
    return _row(handle, vid, title, url, price, currency, avail, gtin_raw, gstatus, greason, fields)


def variant_rows_from_page(base: str, page: Dict[str, Any], store: Dict[str, str], page_url: str) -> List[Dict[str, Any]]:
    """Non-Shopify fallback: one row per JSON-LD Offer (or one OpenGraph row) on a raw product page."""
    ld, meta = page["ld"], page["meta"]
    offers = ld.get("offers") or []
    rows: List[Dict[str, Any]] = []
    candidates = offers or ([{"price": parse_price(meta.get("product:price:amount") or meta.get("og:price:amount")),
                              "currency": (meta.get("product:price:currency") or meta.get("og:price:currency") or "").upper(),
                              "availability": map_availability(meta.get("product:availability") or ""), "url": "",
                              "sku": meta.get("product:retailer_item_id", ""), "gtin": "", "name": "", "seller": ""}]
                            if (meta.get("og:title") or ld.get("name")) else [])
    multi = len(candidates) > 1
    names = [o.get("name") for o in candidates]
    skus = [o.get("sku") or ld.get("sku") or "" for o in candidates]
    picks = candidates[:1] + [next((o for o in candidates[1:] if o.get("price") != candidates[0].get("price")),
                                   candidates[1] if multi else None)]
    for o in [p for p in picks if p is not None]:
        title = o.get("name") or ld.get("name") or meta.get("og:title", "")
        desc = ld.get("description") or meta.get("og:description", "")
        url = o.get("url") or ld.get("url") or meta.get("og:url") or page_url
        url = urljoin(page_url, url)
        brand = ld.get("brand") or meta.get("product:brand", "")
        seller = o.get("seller") or store.get("seller_name", "")
        img = _image(ld.get("image") or meta.get("og:image"))
        currency = o.get("currency") or page.get("currency") or store.get("currency", "")
        item_id = o.get("sku") or ld.get("sku") or ""
        gtin_raw = o.get("gtin") or ld.get("gtin") or ""
        gstatus, greason = classify_gtin(gtin_raw)
        fields = {
            "item_id": _field(bool(re.fullmatch(r"[A-Za-z0-9._:/-]{1,150}", item_id)) and skus.count(item_id) == 1,
                              item_id, "json-ld sku", "no sku, or one sku shared by several offers"),
            "title": _field(bool(title) and (not multi or names.count(title) == 1), title, "json-ld name",
                            "offers share one title"),
            "description": _field(len(desc) >= MIN_DESCRIPTION_CHARS, desc[:80], "json-ld / og:description",
                                  f"plain-text description is {len(desc)} chars (< {MIN_DESCRIPTION_CHARS})"),
            "url": _field(_https(url) and (not multi or "variant=" in url or url != page_url), url, "json-ld offer url",
                          "offers share the base product URL"),
            "brand": _field(bool(brand), brand, "json-ld brand", "no brand"),
            "seller_name": _field(bool(seller), seller, store.get("seller_source", "none"), "no seller name"),
            "image_url": _field(_https(img), img, "json-ld / og:image", "missing or non-HTTPS image"),
            "availability": _field(o.get("availability") in VALID_AVAILABILITY, o.get("availability") or "",
                                   "json-ld offer", "unmapped availability"),
            "price": _field(o.get("price") is not None and currency in ISO_4217,
                            f"{o.get('price')} {currency}".strip() if o.get("price") is not None else "",
                            "json-ld offer", "missing numeric price or ISO 4217 currency"),
        }
        m = _VARIANT_PARAM_RE.search(url)
        rows.append(_row(urlsplit(page_url).path, m.group(1) if m else item_id, title, url, o.get("price"), currency,
                         o.get("availability"), gtin_raw, gstatus, greason, fields))
    return rows


def _row(handle: str, vid: str, title: str, url: str, price: Any, currency: str, avail: Any, gtin: str,
         gstatus: str, greason: str, fields: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    missing = [f for f in OPENAI_FIELDS if not fields[f]["ok"]]
    return {"product": handle, "variant_id": vid, "title": title[:160], "url": url[:300], "price": price,
            "currency": currency, "availability": avail or "", "gtin": str(gtin)[:40], "gtin_status": gstatus,
            "gtin_reason": greason, "fields_passed": len(OPENAI_FIELDS) - len(missing), "missing_fields": missing,
            "fields": fields}


def check_openai_feed(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    defects: List[Dict[str, Any]] = []
    if not rows:
        defects.append(_defect("NO_PRODUCT_DATA_EXPOSED", "critical", "openai_9field_gtin",
                               "No /products.json catalog and no product JSON-LD or OpenGraph data reached a non-JS "
                               "client, so none of the 9 OpenAI feed fields can be read.",
                               "Server-render Product JSON-LD on product pages and keep /products.json reachable."))
        return {"score": 0, "rows": 0, "field_pass": {f: "0/0" for f in OPENAI_FIELDS},
                "gtin_counts": {"VALID_GS1_GTIN": 0, "INVALID_GTIN_CHECK_DIGIT": 0, "MISSING_GTIN": 0},
                "defects": defects}
    n = len(rows)
    field_ok = {f: sum(1 for r in rows if r["fields"][f]["ok"]) for f in OPENAI_FIELDS}
    for f in OPENAI_FIELDS:
        bad = [r for r in rows if not r["fields"][f]["ok"]]
        if bad:
            code, sev, fix = FIELD_DEFECTS[f]
            ex = "; ".join(f"{r['product'] or r['variant_id']} v{r['variant_id']}: {r['fields'][f]['issue']}"
                           for r in bad[:3])
            defects.append(_defect(code, sev, "openai_9field_gtin",
                                   f"OpenAI required field '{f}' fails on {len(bad)}/{n} sampled variants ({ex}).", fix))
    counts = {s: sum(1 for r in rows if r["gtin_status"] == s)
              for s in ("VALID_GS1_GTIN", "INVALID_GTIN_CHECK_DIGIT", "MISSING_GTIN")}
    invalid = [r for r in rows if r["gtin_status"] == "INVALID_GTIN_CHECK_DIGIT"]
    if invalid:
        ex = "; ".join(f"v{r['variant_id']} '{r['gtin']}' ({r['gtin_reason']})" for r in invalid[:3])
        defects.append(_defect(
            "INVALID_GTIN_CHECK_DIGIT", "high", "openai_9field_gtin",
            f"{len(invalid)}/{n} sampled variants carry a GTIN / barcode that fails GS1 validation ({ex}). ChatGPT "
            "Shopping and Google Merchant Center silently drop or disapprove items with invalid GTINs.",
            "Replace internal SKUs in the barcode field with the real GS1 GTIN from the manufacturer, or leave it empty "
            "and set identifier_exists = no for custom goods."))
    if counts["MISSING_GTIN"]:
        defects.append(_defect(
            "MISSING_GTIN", "medium", "openai_9field_gtin",
            f"{counts['MISSING_GTIN']}/{n} sampled variants have no gtin / barcode, which weakens product matching "
            "in ChatGPT Shopping and Google Shopping for branded goods.",
            "Fill the Shopify barcode field with the GS1 GTIN (8, 12, 13 or 14 digits) and emit it as JSON-LD gtin."))
    field_points = sum(3.0 * field_ok[f] / n for f in OPENAI_FIELDS)
    gtin_points = 8.0 * counts["VALID_GS1_GTIN"] / n
    return {"score": int(round(field_points + gtin_points)), "rows": n,
            "field_pass": {f: f"{field_ok[f]}/{n}" for f in OPENAI_FIELDS}, "gtin_counts": counts, "defects": defects}


# ------------------------------------------------------------------ Check 3: non-JS raw HTML + variant parity
def _norm(s: str) -> str:
    return _WS_RE.sub(" ", strip_html(s).lower()).strip()


def analyze_raw_page(url: str, page: Dict[str, Any], expected: Dict[str, Any]) -> Dict[str, Any]:
    ld, text = page["ld"], _norm(page["text"])
    html_src = page.get("html", "")
    offers = ld.get("offers", [])
    title = _norm(expected.get("title") or ld.get("name") or "")
    desc = _norm(expected.get("description") or "")
    price = expected.get("price")
    meta = page.get("meta", {})
    raw_names = [_norm(ld.get("name", "")), _norm(meta.get("og:title", ""))]
    title_ok = (bool(title) and title in text) or any(raw_names)  # JSON-LD / og:title are part of the raw HTML
    desc_ok = (len(ld.get("description", "")) >= MIN_DESCRIPTION_CHARS
               or len(meta.get("og:description", "") or meta.get("description", "")) >= MIN_DESCRIPTION_CHARS
               or (len(desc) >= 20 and desc[:40] in text))
    price_ok = any(o.get("price") is not None for o in offers) or (
        price is not None and (f"{price:.2f}" in text or (float(price).is_integer() and f"{int(price)}" in text)))
    avail_ok = any(o.get("availability") in VALID_AVAILABILITY for o in offers)
    marker = next((m for m in _SHELL_MARKERS if m in html_src), "") or ("empty root div" if _SHELL_ROOT_RE.search(html_src) else "")
    js_shell = not offers and (len(text) < 400 or not title_ok) and (bool(marker) or len(text) < 200)
    facts = {"title": title_ok, "description": desc_ok, "price": price_ok, "availability": avail_ok}
    return {"url": url, "status": page["status"], "jsonld_offer_nodes": len(offers), "jsonld_product": ld["has_product"],
            "invalid_jsonld_blocks": page.get("invalid_jsonld_blocks", 0), "visible_text_chars": len(text),
            "facts_in_raw_html": facts, "facts_passed": sum(facts.values()), "js_shell": js_shell,
            "shell_marker": marker if js_shell else ""}


def pick_parity_candidate(products: List[Dict[str, Any]]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]]:
    """(product, default variant, secondary variant) preferring a price difference, then an availability one."""
    for want_price in (True, False):
        for p in products:
            vs = [v for v in (p.get("variants") or []) if isinstance(v, dict) and v.get("id")]
            if len(vs) < 2:
                continue
            d = vs[0]
            for v in vs[1:]:
                dp, vp = parse_price(d.get("price")), parse_price(v.get("price"))
                if want_price and dp is not None and vp is not None and abs(dp - vp) > 0.005:
                    return p, d, v
                if not want_price and bool(d.get("available")) != bool(v.get("available")):
                    return p, d, v
    return None


def variant_parity(url: str, page: Optional[Dict[str, Any]], default: Dict[str, Any],
                   target: Dict[str, Any]) -> Dict[str, Any]:
    tid, tsku = str(target.get("id")), str(target.get("sku") or "").strip()
    exp_price, def_price = parse_price(target.get("price")), parse_price(default.get("price"))
    exp_avail = map_availability(target["available"]) if isinstance(target.get("available"), bool) else None
    out = {"status": "", "url": url, "test_variant_id": tid, "default_variant_id": str(default.get("id")),
           "expected_price": exp_price, "default_price": def_price, "expected_availability": exp_avail,
           "raw_offer_price": None, "raw_offer_availability": None, "matched_by": "", "evidence": ""}
    if page is None or page["status"] != 200:
        out.update(status="VARIANT_URL_UNREACHABLE",
                   evidence=f"GET {url} returned HTTP {page['status'] if page else 'no response'}")
        return out
    offers = page["ld"].get("offers", [])
    matched, how = None, ""
    for o in offers:
        m = _VARIANT_PARAM_RE.search(o.get("url") or "")
        if m and m.group(1) == tid:
            matched, how = o, "offer_url"
            break
    if matched is None and tsku:
        matched = next((o for o in offers if o.get("sku") == tsku), None)
        how = "sku" if matched else ""
    if matched is None and len(offers) == 1:
        matched, how = offers[0], "single_offer"
    if not offers:
        out.update(status="VARIANT_PAGE_NO_OFFER", evidence="raw HTML of the ?variant= URL has 0 JSON-LD Offer nodes")
        return out
    if matched is None:
        prices = sorted({o["price"] for o in offers if o.get("price") is not None})
        hit = exp_price is not None and any(abs(p - exp_price) <= 0.005 for p in prices)
        out.update(status="VARIANT_PARITY_OK" if hit else "VARIANT_OFFER_MISMATCH", matched_by="price_only",
                   evidence=f"{len(offers)} offers without variant ids; prices {prices[:6]}")
        return out
    out.update(raw_offer_price=matched.get("price"), raw_offer_availability=matched.get("availability"), matched_by=how)
    price_ok = exp_price is None or (matched.get("price") is not None and abs(matched["price"] - exp_price) <= 0.005)
    avail_ok = exp_avail is None or matched.get("availability") in (None, exp_avail)
    if price_ok and avail_ok:
        out.update(status="VARIANT_PARITY_OK", evidence=f"Offer for ?variant={tid} reads {matched.get('price')} "
                                                       f"{matched.get('availability') or ''}".strip())
    elif (not price_ok and def_price is not None and matched.get("price") is not None
          and abs(matched["price"] - def_price) <= 0.005 and how in ("single_offer", "")):
        out.update(status="VARIANT_JSONLD_FROZEN_ON_DEFAULT",
                   evidence=f"?variant={tid} should be {exp_price} but raw JSON-LD stays on the default variant "
                            f"price {def_price}")
    else:
        out.update(status="VARIANT_OFFER_MISMATCH",
                   evidence=f"?variant={tid}: catalog {exp_price} {exp_avail or ''} vs raw JSON-LD "
                            f"{matched.get('price')} {matched.get('availability') or ''}".strip())
    return out


def check_non_js(pages: List[Dict[str, Any]], parity: Dict[str, Any]) -> Dict[str, Any]:
    defects: List[Dict[str, Any]] = []
    shells = [p for p in pages if p["js_shell"]]
    if shells:
        defects.append(_defect(
            "JS_SHELL_BLIND_PDP", "critical", "non_js_variant_parity",
            f"{len(shells)}/{len(pages)} product pages are client-side hydration shells in raw HTML "
            f"({shells[0]['shell_marker'] or 'near-empty body'}, 0 JSON-LD Offer nodes). OAI-SearchBot and "
            "PerplexityBot do not run JavaScript, so they see no product, price or stock.",
            "Server-render the product title, description, price and a Product JSON-LD block with Offer in the "
            "initial HTML (SSR / SSG), not only after hydration."))
    no_offer = [p for p in pages if not p["js_shell"] and p["status"] == 200 and not p["jsonld_offer_nodes"]]
    if no_offer:
        defects.append(_defect("NO_JSONLD_OFFER_IN_RAW_HTML", "high", "non_js_variant_parity",
                               f"{len(no_offer)}/{len(pages)} product pages have no JSON-LD Offer in raw HTML "
                               f"(first: {no_offer[0]['url']}).",
                               "Emit schema.org Product + Offer (price, priceCurrency, availability, url, sku) in a "
                               "server-rendered application/ld+json block."))
    gaps = [p for p in pages if p["status"] == 200 and not p["js_shell"] and p["facts_passed"] < 4]
    if gaps:
        missing = sorted({k for p in gaps for k, v in p["facts_in_raw_html"].items() if not v})
        defects.append(_defect("RAW_HTML_MISSING_PRODUCT_FACTS", "high" if "price" in missing else "medium",
                               "non_js_variant_parity",
                               f"Raw non-JS HTML of {len(gaps)} product pages lacks: {', '.join(missing)}.",
                               "Render those facts in the initial HTML or JSON-LD so non-JS agents can quote them."))
    unreachable = [p for p in pages if p["status"] != 200]
    if unreachable:
        defects.append(_defect("PDP_NON_JS_GET_FAILED", "high", "non_js_variant_parity",
                               f"{len(unreachable)}/{len(pages)} product pages did not return HTTP 200 to a non-JS GET "
                               f"(first: {unreachable[0]['url']} -> {unreachable[0]['status'] or 'no response'}).",
                               "Serve product pages to non-browser clients without bot challenges."))
    st = parity["status"]
    if st == "VARIANT_JSONLD_FROZEN_ON_DEFAULT":
        defects.append(_defect("VARIANT_JSONLD_FROZEN_ON_DEFAULT", "critical", "non_js_variant_parity",
                               parity["evidence"] + f" ({parity['url']}). Agents quote the wrong price for the variant.",
                               "Render JSON-LD from product.selected_or_first_available_variant (or list every "
                               "variant as its own Offer with url ?variant=<id>) so the raw HTML follows ?variant=."))
    elif st == "VARIANT_OFFER_MISMATCH":
        defects.append(_defect("VARIANT_OFFER_MISMATCH", "high", "non_js_variant_parity",
                               parity["evidence"] + f" ({parity['url']}).",
                               "Make each variant Offer price / availability match the catalog for that variant id."))
    elif st == "VARIANT_PAGE_NO_OFFER":
        defects.append(_defect("VARIANT_PAGE_NO_OFFER", "high", "non_js_variant_parity",
                               parity["evidence"] + f" ({parity['url']}).",
                               "Emit an Offer for the selected ?variant= in the server-rendered JSON-LD."))
    elif st == "VARIANT_URL_UNREACHABLE":
        defects.append(_defect("VARIANT_URL_UNREACHABLE", "medium", "non_js_variant_parity", parity["evidence"],
                               "Keep /products/<handle>?variant=<id> URLs reachable to non-JS clients."))
    fact_ratio = (sum(p["facts_passed"] for p in pages) / (4.0 * len(pages))) if pages else 0.0
    parity_points = {"VARIANT_PARITY_OK": 10.0, "VARIANT_OFFER_MISMATCH": 2.0}.get(st)
    if parity_points is None:
        parity_points = 10.0 * fact_ratio if st.startswith("NOT_TESTED") else 0.0
    return {"score": int(round(15.0 * fact_ratio + parity_points)), "pages": pages, "variant_parity": parity,
            "defects": defects}


# ------------------------------------------------------------------ Check 4: UCP + ACP
def _deep_strings(node: Any, depth: int = 0) -> List[str]:
    if depth > 12:
        return []
    if isinstance(node, dict):
        return [k for k in node if isinstance(k, str)] + [s for v in node.values() for s in _deep_strings(v, depth + 1)]
    if isinstance(node, list):
        return [s for v in node for s in _deep_strings(v, depth + 1)]
    return [node] if isinstance(node, str) else []


def _nonempty(v: Any) -> bool:
    return v not in (None, "", [], {}) and not isinstance(v, bool)


def parse_manifest(status: int, headers: Dict[str, str], body: str) -> Tuple[str, Any]:
    if status == 0:
        return "UNREACHABLE", None
    if status != 200:
        return "MISSING", None
    raw = (body or "").strip()
    if not raw or raw.startswith("<"):
        return "MISSING", None  # soft 404 HTML page
    try:
        data = json.loads(raw)
    except ValueError:
        return "INVALID_JSON", None
    return ("VALID_JSON", data) if isinstance(data, dict) else ("INVALID_JSON", None)


def check_ucp(ucp: Tuple[int, Dict[str, str], str], acp: Tuple[int, Dict[str, str], str], ucp_url: str,
              rows: List[Dict[str, Any]], pages_ld: List[Dict[str, Any]], parity: Dict[str, Any]) -> Dict[str, Any]:
    defects: List[Dict[str, Any]] = []
    state, data = parse_manifest(*ucp)
    final_url = ucp[1].get("x-b2a-final-url", ucp_url) if ucp[0] else ucp_url
    info: Dict[str, Any] = {"url": ucp_url, "http_status": ucp[0], "manifest_status": "", "version": "",
                            "has_services": False, "has_payment_handlers": False, "checkout_capability": False,
                            "https": final_url.lower().startswith("https://"), "missing_keys": []}
    score = 0
    if state == "VALID_JSON":
        root = data.get("ucp") if isinstance(data.get("ucp"), dict) else {}
        version = data.get("version", root.get("version"))
        services = data.get("services", root.get("services"))
        pay = data.get("payment") if isinstance(data.get("payment"), dict) else {}
        handlers = (data.get("payment_handlers") or root.get("payment_handlers") or pay.get("handlers")
                    or (root.get("payment") or {}).get("handlers") if isinstance(root.get("payment", {}), dict) else None)
        strings = _deep_strings(data)
        checkout = any(s.startswith("dev.ucp.shopping.checkout") for s in strings)
        insecure = sorted({s for s in strings if s.lower().startswith("http://")})[:3]
        info.update(version=str(version or "")[:40], has_services=_nonempty(services), has_payment_handlers=
                    _nonempty(handlers), checkout_capability=checkout)
        missing = [k for k, ok in (("version", _nonempty(version)), ("services", _nonempty(services)),
                                   ("payment_handlers_or_checkout_capability", _nonempty(handlers) or checkout)) if not ok]
        info["missing_keys"] = missing
        if not info["https"] or insecure:
            info["https"] = False
            info["manifest_status"] = "UCP_MANIFEST_NOT_HTTPS"
            score += 1
            defects.append(_defect("UCP_NOT_HTTPS", "high", "ucp_protocol",
                                   f"/.well-known/ucp is served or points at plain HTTP ({insecure or final_url}).",
                                   "Serve the UCP manifest and every service / payment endpoint over HTTPS only."))
        elif missing:
            info["manifest_status"] = "UCP_MANIFEST_INCOMPLETE"
            score += 4
            defects.append(_defect("UCP_MANIFEST_INCOMPLETE", "medium", "ucp_protocol",
                                   f"/.well-known/ucp is JSON but lacks: {', '.join(missing)}.",
                                   "Publish version, services and payment_handlers (or the dev.ucp.shopping.checkout "
                                   "capability) in the UCP manifest."))
        else:
            info["manifest_status"] = "UCP_MANIFEST_VALID"
            score += 7
        if checkout and info["https"]:
            score += 2
    elif state == "INVALID_JSON":
        info["manifest_status"] = "UCP_MANIFEST_INVALID_JSON"
        score += 1
        defects.append(_defect("UCP_MANIFEST_INVALID_JSON", "high", "ucp_protocol",
                               "/.well-known/ucp returned HTTP 200 but the body is not a JSON object.",
                               "Return a valid JSON object with Content-Type application/json."))
    else:
        info["manifest_status"] = "UCP_UNREACHABLE" if state == "UNREACHABLE" else "UCP_MANIFEST_MISSING"
        defects.append(_defect("UCP_MANIFEST_MISSING", "medium", "ucp_protocol",
                               f"No Universal Commerce Protocol manifest at {ucp_url} (HTTP {ucp[0] or 'no response'}). "
                               "Agents such as Google AI Mode cannot discover native checkout.",
                               "Enable UCP (Shopify Agentic storefronts / Google Merchant Center UCP) so "
                               "/.well-known/ucp lists version, services and dev.ucp.shopping.checkout."))
    acp_state, acp_data = parse_manifest(*acp)
    acp_info = {"http_status": acp[0], "status": "ACP_MANIFEST_PRESENT" if acp_state == "VALID_JSON" else
                "ACP_MANIFEST_INVALID_JSON" if acp_state == "INVALID_JSON" else "ACP_MANIFEST_MISSING"}
    if acp_state == "VALID_JSON":
        score += 1
    has_shipping = any(ld.get("has_shipping") for ld in pages_ld)
    has_returns = any(ld.get("has_returns") for ld in pages_ld)
    has_ids = any(r["gtin_status"] == "VALID_GS1_GTIN" for r in rows) or any(ld.get("mpn") for ld in pages_ld)
    score += (2 if has_shipping else 0) + (2 if has_returns else 0) + (1 if has_ids else 0)
    reasons: List[str] = []
    if parity.get("status") in ("VARIANT_JSONLD_FROZEN_ON_DEFAULT", "VARIANT_OFFER_MISMATCH"):
        reasons.append("variant_price_mismatch")
    if not has_shipping:
        reasons.append("missing_shipping_schema")
    if not has_returns:
        reasons.append("missing_return_policy_schema")
    if not has_ids:
        reasons.append("missing_product_identifiers")
    if any(not r["fields"]["price"]["ok"] for r in rows):
        reasons.append("price_or_currency_invalid")
    if any(not r["fields"]["availability"]["ok"] for r in rows):
        reasons.append("availability_unmapped")
    if not rows:
        reasons.append("no_product_data")
    risk = "HIGH" if "variant_price_mismatch" in reasons or len(reasons) >= 3 else "MEDIUM" if reasons else "LOW"
    if not has_shipping:
        defects.append(_defect("MISSING_SHIPPING_SCHEMA", "medium", "ucp_protocol",
                               "No OfferShippingDetails / hasShippingService in product or Organization JSON-LD.",
                               "Add shippingDetails (rate, destination, handling + transit time) to Offer JSON-LD or "
                               "configure shipping in Merchant Center."))
    if not has_returns:
        defects.append(_defect("MISSING_RETURN_POLICY_SCHEMA", "medium", "ucp_protocol",
                               "No hasMerchantReturnPolicy in product or Organization JSON-LD.",
                               "Add a MerchantReturnPolicy (window, fees, method, country) to Organization or Offer "
                               "JSON-LD."))
    if risk == "HIGH":
        defects.append(_defect("UCP_CHECKOUT_ELIGIBILITY_RISK_HIGH", "high", "ucp_protocol",
                               f"UCP checkout eligibility risk is HIGH: {', '.join(reasons)}. Merchant Center UCP "
                               "checkout requires accurate variant prices, shipping, returns and product identifiers.",
                               "Fix the listed reasons first; they disqualify agent-native checkout even with a manifest."))
    return {"score": min(score, SUBSCORE_MAX["ucp_protocol"]), "ucp": info, "acp": acp_info,
            "checkout_eligibility": {"risk": risk, "reasons": reasons, "has_shipping_schema": has_shipping,
                                     "has_return_policy_schema": has_returns, "has_product_identifiers": has_ids},
            "defects": defects}


# ------------------------------------------------------------------ orchestration
def _defect(code: str, severity: str, check: str, evidence: str, fix: str) -> Dict[str, Any]:
    return {"code": code, "severity": severity, "check": check, "evidence": evidence[:600], "fix": fix}


def grade_for(score: int) -> str:
    return "A" if score >= 85 else "B" if score >= 70 else "C" if score >= 50 else "D" if score >= 30 else "F"


def _is_gift_card(handle_or_path: str, product_type: str) -> bool:
    """Gift cards carry no GTIN and are excluded from shopping feeds, so they are never sampled."""
    h = handle_or_path.lower()
    return "gift-card" in h or "giftcard" in h or "gift card" in product_type.lower()


def _same_site(a: str, b: str) -> bool:
    return a == b or a.split(".")[-2:] == b.split(".")[-2:]


def audit_storefront(domain: Any, *, max_products: int = 3, check_variant_parity: bool = True,
                     fetcher: Optional[Fetcher] = None) -> Dict[str, Any]:
    """Run all 4 checks against one storefront. Deterministic for a given set of HTTP responses."""
    host = normalize_target(domain)
    if isinstance(max_products, bool) or not isinstance(max_products, int):
        raise B2AError("max_products must be an integer from 1 to 10")
    max_products = max(1, min(int(max_products), MAX_PRODUCTS))
    if fetcher is None:
        host = resolve_public_target(host)
        fetcher = SafeFetcher()
    base = f"https://{host}"
    log: List[Dict[str, Any]] = []
    own_rules: List[Tuple[bool, str]] = []

    def get(path_or_url: str, *, polite: bool = True) -> Tuple[int, Dict[str, str], str]:
        url = path_or_url if path_or_url.startswith("http") else base + path_or_url
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        if polite and not robots_path_allowed(own_rules, path or "/"):
            log.append({"url": url, "status": "skipped_robots"})
            return 0, {"x-b2a-error": "skipped_robots"}, ""
        status, headers, body = fetcher(url)
        log.append({"url": url, "status": status})
        return status, {str(k).lower(): str(v) for k, v in (headers or {}).items()}, body or ""

    rs, rh, rbody = get("/robots.txt", polite=False)
    own_rules = robots_rules_for(parse_robots(rbody) if rs == 200 else [], OWN_ROBOTS_TOKEN)[0]
    hs, hh, hbody = get("/")
    final = urlsplit(hh.get("x-b2a-final-url", "") or rh.get("x-b2a-final-url", ""))
    base_note = ""
    if final.scheme == "https" and final.hostname and final.hostname != host and _same_site(final.hostname, host):
        if final.hostname != "www." + host and not host.startswith("www."):
            # The apex hands off to a checkout / regional subdomain: audit the www storefront (its own origin and
            # robots.txt) when it serves 200 to a non-JS GET.
            wrs, wrh, wrbody = get(f"https://www.{host}/robots.txt", polite=False)
            www_rules = robots_rules_for(parse_robots(wrbody) if wrs == 200 else [], OWN_ROBOTS_TOKEN)[0]
            ws, wh, wbody = (fetcher(f"https://www.{host}/") if robots_path_allowed(www_rules, "/")
                             else (0, {"x-b2a-error": "skipped_robots"}, ""))
            log.append({"url": f"https://www.{host}/", "status": ws or wh.get("x-b2a-error", 0)})
            wh = {str(k).lower(): str(v) for k, v in (wh or {}).items()}
            if ws == 200 and urlsplit(wh.get("x-b2a-final-url", "")).hostname in ("www." + host, None):
                base_note = f"{host} redirects to {final.hostname}; audited the www.{host} storefront instead"
                base, hs, hh, hbody = f"https://www.{host}", ws, wh, wbody or ""
                rs, rh, rbody, own_rules = wrs, {**wrh, "x-b2a-final-url": f"{base}/robots.txt"}, wrbody, www_rules
            elif hs == 200:
                base = f"https://{final.hostname}"
        elif hs == 200:
            base = f"https://{final.hostname}"
    robots_host = urlsplit(rh.get("x-b2a-final-url", "")).hostname
    if robots_host and robots_host != urlsplit(base).hostname:
        rs, rh, rbody = get(base + "/robots.txt", polite=False)
        own_rules = robots_rules_for(parse_robots(rbody) if rs == 200 else [], OWN_ROBOTS_TOKEN)[0]
    home = parse_page(hs, hh, hbody) if (hs or hh.get("x-b2a-error") != "skipped_robots") else None
    store = {"seller_name": "", "seller_source": "none", "currency": ""}
    if home:
        if home["meta"].get("og:site_name"):
            store.update(seller_name=home["meta"]["og:site_name"], seller_source="og:site_name")
        elif home["ld"].get("org_name"):
            store.update(seller_name=home["ld"]["org_name"], seller_source="json-ld Organization")
        store["currency"] = home["currency"]

    ps, _ph, pbody = get("/products.json?limit=10")
    products: List[Dict[str, Any]] = []
    if ps == 200:
        try:
            data = json.loads(pbody)
            if isinstance(data, dict) and isinstance(data.get("products"), list):
                products = [p for p in data["products"] if isinstance(p, dict) and p.get("handle")
                            and not _is_gift_card(str(p["handle"]), str(p.get("product_type") or ""))][:max_products]
        except ValueError:
            products = []
    platform = "shopify" if products else "unknown"
    parity_reserved = 1 if check_variant_parity and products else 0
    page_budget = min(max_products, MAX_PAGE_FETCHES - parity_reserved)
    if products:
        page_urls = [f"{base}/products/{p['handle']}" for p in products[:page_budget]]
    else:
        seen: List[str] = []
        for href in _PRODUCT_HREF_RE.findall(hbody or ""):
            u = urljoin(base + "/", _html.unescape(href))
            pu = urlsplit(u)
            if pu.scheme in ("http", "https") and pu.hostname and _same_site(pu.hostname, host) and u not in seen \
                    and not _is_gift_card(pu.path, ""):
                seen.append(u)
        page_urls = seen[:MAX_PAGE_FETCHES]
    parsed: Dict[str, Dict[str, Any]] = {}
    for u in page_urls:
        parsed[u] = parse_page(*get(u))

    if not store["seller_name"]:
        for pg in parsed.values():
            name = pg["meta"].get("og:site_name") or pg["ld"].get("org_name")
            if name:
                store.update(seller_name=name, seller_source="og:site_name / Organization")
                break
    if not store["currency"]:
        store["currency"] = next((pg["currency"] for pg in parsed.values() if pg["currency"]), "")

    rows: List[Dict[str, Any]] = []
    if products:
        for p in products:
            page = parsed.get(f"{base}/products/{p['handle']}")
            variants = [v for v in (p.get("variants") or []) if isinstance(v, dict)]
            picks = variants[:1]
            alt = next((v for v in variants[1:] if parse_price(v.get("price")) != parse_price(variants[0].get("price"))),
                       variants[1] if len(variants) > 1 else None)
            if alt is not None:
                picks.append(alt)
            for v in picks:
                rows.append(variant_row_from_catalog(base, p, v, variants.index(v), page, store))
    else:
        for u, pg in parsed.items():
            if pg["status"] == 200:
                rows.extend(variant_rows_from_page(base, pg, store, u))
                if len(rows) >= MAX_PRODUCTS * 2:
                    break
    rows = rows[: MAX_PRODUCTS * 2]

    raw_pages: List[Dict[str, Any]] = []
    for u, pg in parsed.items():
        prod = next((p for p in products if u == f"{base}/products/{p['handle']}"), None)
        v0 = ((prod or {}).get("variants") or [{}])[0]
        expected = {"title": strip_html((prod or {}).get("title")), "description": strip_html((prod or {}).get("body_html")),
                    "price": parse_price(v0.get("price")) if isinstance(v0, dict) else None}
        raw_pages.append(analyze_raw_page(u, pg, expected))

    if not check_variant_parity:
        parity = {"status": "NOT_TESTED_DISABLED", "url": "", "evidence": "variant parity check disabled"}
    elif not products:
        parity = {"status": "NOT_TESTED_NO_CATALOG", "url": "",
                  "evidence": "no /products.json catalog to choose a secondary variant from"}
    else:
        cand = pick_parity_candidate(products)
        if cand is None:
            parity = {"status": "NOT_TESTED_NO_MULTI_PRICE_VARIANTS", "url": "",
                      "evidence": "sampled products have no variants that differ in price or availability"}
        else:
            prod, d, v = cand
            purl = f"{base}/products/{prod['handle']}?variant={v['id']}"
            parity = variant_parity(purl, parse_page(*get(purl)), d, v)
            parity["product"] = prod["handle"]

    pages_ld = ([home["ld"]] if home else []) + [pg["ld"] for pg in parsed.values()]
    ucp_url = f"https://{urlsplit(base).hostname}/.well-known/ucp"
    ucp_resp = get(ucp_url)
    acp_resp = get(f"https://{urlsplit(base).hostname}/.well-known/agent-commerce.json")

    if all(entry["status"] in (0, "skipped_robots") for entry in log):
        raise B2AError("storefront could not be reached")

    first_path = urlsplit(page_urls[0]).path if page_urls else "/products/"
    crawler = check_crawler_access((rs, rbody), home, first_path, list(parsed.values()))
    feed = check_openai_feed(rows)
    non_js = check_non_js(raw_pages, parity)
    ucp = check_ucp(ucp_resp, acp_resp, ucp_url, rows, pages_ld, parity)

    sub = {"crawler_access": crawler.pop("score"), "openai_9field_gtin": feed.pop("score"),
           "non_js_variant_parity": non_js.pop("score"), "ucp_protocol": ucp.pop("score")}
    defects = crawler.pop("defects") + feed.pop("defects") + non_js.pop("defects") + ucp.pop("defects")
    defects.sort(key=lambda d: (SEVERITY_RANK[d["severity"]], CHECK_ORDER[d["check"]], d["code"]))
    score = sum(sub.values())
    sev = {s: sum(1 for d in defects if d["severity"] == s) for s in SEVERITY_RANK}
    by = {r["bot"]: r["verdict"] for r in crawler["matrix"]}
    summary = (f"{host}: B2A readiness {score}/100 (grade {grade_for(score)}). Crawler access "
               f"{sub['crawler_access']}/25, OpenAI 9-field + GTIN {sub['openai_9field_gtin']}/35, non-JS variant "
               f"parity {sub['non_js_variant_parity']}/25, UCP {sub['ucp_protocol']}/15. OAI-SearchBot "
               f"{by['OAI-SearchBot']}, GPTBot {by['GPTBot']}; UCP manifest {ucp['ucp']['manifest_status']}; "
               f"variant parity {parity['status']}. {len(defects)} defects ({sev['critical']} critical, "
               f"{sev['high']} high)." + (f" Fix first: {defects[0]['code']}." if defects else ""))
    return {
        "engine_version": ENGINE_VERSION, "domain": host, "base_url": base, "base_url_note": base_note,
        "platform": platform,
        "readiness_score": score, "grade": grade_for(score), "sub_scores": sub, "sub_score_max": dict(SUBSCORE_MAX),
        "defect_counts": sev, "blocking_defects": defects, "sampled_variants": rows,
        "crawler_matrix": crawler.pop("matrix"), "crawler_access": crawler, "openai_feed": feed,
        "non_js": non_js, "ucp": ucp, "requests": log, "summary": summary,
    }
# ==== END SHARED B2A ENGINE ====


# ------------------------------------------------------------------ Actor input + records
import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

ACTOR_NAME = "chatgpt-shopping-ucp-audit"
VERSION = "1.0.0"
PPE_EVENT = "storefront_b2a_readiness_audit"
MAX_DOMAINS = 25


def make_fetcher() -> Fetcher:
    """One polite, SSRF-checked fetcher per audited domain (tests monkeypatch this)."""
    return SafeFetcher()


def parse_input(inp: Any) -> Dict[str, Any]:
    if not isinstance(inp, dict):
        raise ValueError("input must be a JSON object")
    domains = inp.get("domains")
    if isinstance(domains, str):
        domains = [d for d in re.split(r"[\s,]+", domains) if d]
    if not isinstance(domains, list) or not domains:
        raise ValueError("domains must be a non-empty array of storefront domains or URLs")
    if len(domains) > MAX_DOMAINS:
        raise ValueError(f"at most {MAX_DOMAINS} domains per run (got {len(domains)})")
    mp = inp.get("maxProductsPerDomain", 3)
    if isinstance(mp, bool) or not isinstance(mp, int) or not 1 <= mp <= MAX_PRODUCTS:
        raise ValueError(f"maxProductsPerDomain must be an integer from 1 to {MAX_PRODUCTS}")
    parity = inp.get("checkVariantParity", True)
    if not isinstance(parity, bool):
        raise ValueError("checkVariantParity must be true or false")
    hosts: List[str] = []
    rejected: List[Dict[str, str]] = []
    for raw in domains:
        try:
            host = normalize_target(raw)
        except B2AError as e:
            rejected.append({"input": str(raw)[:200], "error": str(e)})
            continue
        if host not in hosts:
            hosts.append(host)
    if not hosts:
        raise ValueError("no valid public storefront domain in input: " + "; ".join(r["error"] for r in rejected))
    return {"domains": hosts, "rejected": rejected, "max_products": mp, "check_variant_parity": parity}


def _verdict(report: Dict[str, Any], bot: str) -> str:
    return next((r["verdict"] for r in report["crawler_matrix"] if r["bot"] == bot), "unknown")


def to_record(report: Dict[str, Any], audited_at: str) -> Dict[str, Any]:
    sub, defects = report["sub_scores"], report["blocking_defects"]
    gt = report["openai_feed"]["gtin_counts"]
    return {
        "domain": report["domain"], "readiness_score": report["readiness_score"], "grade": report["grade"],
        "crawler_access": sub["crawler_access"], "openai_9field_gtin": sub["openai_9field_gtin"],
        "non_js_variant_parity": sub["non_js_variant_parity"], "ucp_protocol": sub["ucp_protocol"],
        "defect_count": len(defects), "critical_defects": report["defect_counts"]["critical"],
        "top_defect": defects[0]["code"] if defects else "", "defect_codes": [d["code"] for d in defects],
        "oai_searchbot": _verdict(report, "OAI-SearchBot"), "chatgpt_user": _verdict(report, "ChatGPT-User"),
        "perplexitybot": _verdict(report, "PerplexityBot"), "googlebot": _verdict(report, "Googlebot"),
        "gptbot": _verdict(report, "GPTBot"), "google_extended": _verdict(report, "Google-Extended"),
        "gtin_valid": gt["VALID_GS1_GTIN"], "gtin_invalid": gt["INVALID_GTIN_CHECK_DIGIT"],
        "gtin_missing": gt["MISSING_GTIN"], "sampled_variant_count": len(report["sampled_variants"]),
        "variant_parity_status": report["non_js"]["variant_parity"]["status"],
        "ucp_manifest_status": report["ucp"]["ucp"]["manifest_status"],
        "ucp_checkout_risk": report["ucp"]["checkout_eligibility"]["risk"],
        "acp_status": report["ucp"]["acp"]["status"], "platform": report["platform"], "summary": report["summary"],
        "blocking_defects": defects, "sampled_variants": report["sampled_variants"],
        "crawler_matrix": report["crawler_matrix"], "non_js": report["non_js"], "ucp": report["ucp"],
        "requests": report["requests"], "base_url": report["base_url"], "engine_version": report["engine_version"],
        "audited_at": audited_at,
    }


def audit_one(host: str, opts: Dict[str, Any], fetcher_factory: Optional[Callable[[], Fetcher]] = None,
              now: Optional[datetime] = None) -> Dict[str, Any]:
    """Audit one domain. Returns {"record": ...} or {"error": ...}; failures are never billed."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        fetcher = (fetcher_factory or make_fetcher)()
        report = audit_storefront(host, max_products=opts["max_products"],
                                  check_variant_parity=opts["check_variant_parity"], fetcher=fetcher)
    except B2AError as e:
        return {"error": {"domain": host, "error": str(e)}}
    return {"record": to_record(report, stamp)}


def _summary(opts: Dict[str, Any], records: List[Dict[str, Any]], failed: List[Dict[str, str]]) -> Dict[str, Any]:
    scores = [r["readiness_score"] for r in records]
    return {
        "actor": ACTOR_NAME, "version": VERSION, "engine_version": ENGINE_VERSION,
        "domains_requested": len(opts["domains"]) + len(opts["rejected"]), "domains_audited": len(records),
        "rejected_inputs": opts["rejected"], "failed_domains": failed,
        "average_readiness_score": round(sum(scores) / len(scores), 1) if scores else None,
        "max_products_per_domain": opts["max_products"], "check_variant_parity": opts["check_variant_parity"],
        "scores": {r["domain"]: r["readiness_score"] for r in records},
        "chargeable_events": {PPE_EVENT: len(records)},
    }


def run(inp: Dict[str, Any], fetcher_factory: Optional[Callable[[], Fetcher]] = None,
        now: Optional[datetime] = None) -> Dict[str, Any]:
    """CLI / library path: audit every domain sequentially and return records + summary (nothing is billed)."""
    opts = parse_input(inp)
    records: List[Dict[str, Any]] = []
    failed: List[Dict[str, str]] = []
    for host in opts["domains"]:
        res = audit_one(host, opts, fetcher_factory, now)
        if "record" in res:
            records.append(res["record"])
        else:
            failed.append(res["error"])
    return {"records": records, "summary": _summary(opts, records, failed)}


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
            opts = parse_input(inp)
        except ValueError as e:
            await Actor.fail(status_message=f"Invalid input: {e}")
            return
        records: List[Dict[str, Any]] = []
        failed: List[Dict[str, str]] = []
        stopped = False
        for host in opts["domains"]:
            # Audit, then charge exactly one event, then push: a cap or short charge wastes at most one audit.
            res = await asyncio.to_thread(audit_one, host, opts)
            if "error" in res:
                failed.append(res["error"])
                continue
            try:
                pushed, stopped = await _push_charged(Actor, [res["record"]], PPE_EVENT)
            except ChargeError as e:
                await Actor.fail(status_message=str(e))
                return
            if pushed:
                records.append(res["record"])
            if stopped:
                break
        summary = _summary(opts, records, failed)
        summary["records_pushed"] = len(records)
        if stopped:
            summary["delivery_stopped"] = "charge_limit_reached"
        await Actor.set_value("SUMMARY", summary)
        avg = summary["average_readiness_score"]
        await Actor.set_status_message(f"{len(records)} storefront B2A readiness audits"
                                       + (f", average score {avg}/100" if avg is not None else "")
                                       + (f", {len(failed)} unreachable" if failed else ""))


def cli_main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--input", required=True)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    with open(a.input, encoding="utf-8") as fh:
        result = run(json.load(fh))
    text = json.dumps(result, indent=2, ensure_ascii=True)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text)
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
