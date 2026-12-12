"""n8n Structured Output Healer: deterministic LLM broken-JSON repair + JSON Schema coercion.

Takes a target JSON Schema and raw LLM outputs. Repairs only what is unambiguous
(markdown fences, prose wrappers, trailing commas, single / smart quotes, unquoted keys,
comments, Python literals, missing commas, double-encoded JSON, wrapper keys, numeric and
boolean strings, enum case drift, unknown properties) and abstains on everything else:

  VALID_AS_IS              parsed strictly and valid against the schema
  REPAIRED_VALID           valid after logged, deterministic repairs
  REJECT_SCHEMA_VIOLATION  parsed, but required semantic fields are missing or values are wrong
  REJECT_UNPARSEABLE       truncated, ambiguous (NaN, bare words, duplicate keys) or not JSON

Also generates a copy-paste n8n Code node (JavaScript port of the same engine, schema
embedded) and 5 deterministic replay fixtures for regression tests.

Runs three ways:
  * Apify Actor:   python -m src
  * CLI:           python src/main.py --input input.json [--out result.json] [--n8n healer.js]
  * Library:       from main import heal, run
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import math
import os
import re
import sys
from datetime import date, datetime
from typing import Any

ACTOR_NAME = "n8n-structured-output-healer"
VERSION = "1.0.0"
PPE_HEAL = "structured_output_heal"
PPE_PACK = "n8n_replay_pack"
HERE = os.path.dirname(os.path.abspath(__file__))

VALID_AS_IS = "VALID_AS_IS"
REPAIRED_VALID = "REPAIRED_VALID"
REJECT_SCHEMA = "REJECT_SCHEMA_VIOLATION"
REJECT_PARSE = "REJECT_UNPARSEABLE"

_FENCE_RE = re.compile(r"```[ \t]*([A-Za-z0-9_-]*)[ \t]*\r?\n?(.*?)```", re.S)
_NUM_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_INT_STR = re.compile(r"^\s*-?\d+\s*$")
_FLOAT_STR = re.compile(r"^\s*-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*$")
_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")
_KEY_RE = re.compile(r"[A-Za-z_$][\w$\-]*")
_WS = " \t\r\n" + chr(0xFEFF) + chr(0xA0)  # whitespace incl. BOM and no-break space
_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’"}


class ParseError(Exception):
    pass


def _add(repairs: list[str], code: str) -> None:
    if code not in repairs:
        repairs.append(code)


# --------------------------------------------------------------------- extraction
def _balanced_end(s: str, start: int) -> int | None:
    """Index just past the bracket matching s[start], string-aware; None if unbalanced."""
    depth, i, n, quote = 0, start, len(s), None
    while i < n:
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == _QUOTES.get(quote, quote):
                quote = None
        elif c in _QUOTES:
            quote = c
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def extract_candidate(text: str, repairs: list[str]) -> str:
    s = text.lstrip(chr(0xFEFF)).strip()
    fences = _FENCE_RE.findall(s)
    if fences:
        preferred = [body for lang, body in fences if lang.lower() in ("json", "json5", "javascript", "js", "")]
        s = (preferred or [fences[0][1]])[0].strip()
        _add(repairs, "stripped_markdown_fence")
    elif s.startswith("```"):
        s = re.sub(r"^```[A-Za-z0-9_-]*[ \t]*\r?\n?", "", s).strip()
        _add(repairs, "stripped_markdown_fence")
    if s and s[0] not in "{[":
        positions = [p for p in (s.find("{"), s.find("[")) if p >= 0]
        if positions:
            start = min(positions)
            end = _balanced_end(s, start)
            s = s[start:end] if end else s[start:]
            _add(repairs, "extracted_json_from_prose")
            return s
    if s and s[0] in "{[":
        end = _balanced_end(s, 0)
        if end and s[end:].strip():
            s = s[:end]
            _add(repairs, "trimmed_trailing_text")
    return s


# ----------------------------------------------------------------- lenient parser
class _Lenient:
    def __init__(self, s: str, repairs: list[str]):
        self.s, self.i, self.n, self.repairs = s, 0, len(s), repairs

    def fail(self, msg: str):
        raise ParseError(f"{msg} at char {self.i}")

    def peek(self) -> str | None:
        return self.s[self.i] if self.i < self.n else None

    def ws(self) -> None:
        s = self.s
        while self.i < self.n:
            c = s[self.i]
            if c in _WS:
                self.i += 1
            elif s.startswith("//", self.i) or c == "#":
                _add(self.repairs, "removed_comments")
                nl = s.find("\n", self.i)
                self.i = self.n if nl < 0 else nl + 1
            elif s.startswith("/*", self.i):
                end = s.find("*/", self.i + 2)
                if end < 0:
                    self.fail("unterminated comment")
                _add(self.repairs, "removed_comments")
                self.i = end + 2
            else:
                break

    def parse(self) -> Any:
        self.ws()
        v = self.value()
        self.ws()
        if self.i < self.n:
            self.fail("unexpected trailing content")
        return v

    def value(self) -> Any:
        self.ws()
        c = self.peek()
        if c is None:
            self.fail("unexpected end of input (truncated output)")
        if c == "{":
            return self.obj()
        if c == "[":
            return self.arr()
        if c in _QUOTES:
            return self.string()
        if c in "+-.0123456789":
            return self.number()
        if c.isalpha() or c in "_$":
            return self.literal()
        self.fail(f"unexpected character {c!r}")

    def string(self) -> str:
        q = self.s[self.i]
        close = _QUOTES[q]
        if q == "'":
            _add(self.repairs, "single_quoted_strings")
        elif q != '"':
            _add(self.repairs, "smart_quotes")
        self.i += 1
        buf = []
        while True:
            if self.i >= self.n:
                self.fail("unterminated string (truncated output)")
            c = self.s[self.i]
            if c == "\\":
                if self.i + 1 >= self.n:
                    self.fail("unterminated escape (truncated output)")
                nxt = self.s[self.i + 1]
                if nxt == "'":
                    buf.append("'")
                else:
                    buf.append(c + nxt)
                self.i += 2
                continue
            if c == close:
                self.i += 1
                break
            if c == '"':
                buf.append('\\"')
            elif ord(c) < 0x20:
                _add(self.repairs, "escaped_control_characters")
                buf.append(json.dumps(c)[1:-1])
            else:
                buf.append(c)
            self.i += 1
        try:
            return json.loads('"' + "".join(buf) + '"')
        except json.JSONDecodeError as e:
            self.fail(f"invalid string escape ({e.msg})")

    def number(self) -> int | float:
        m = _NUM_RE.match(self.s, self.i)
        if not m:
            self.fail("invalid number")
        txt = m.group()
        body = txt.lstrip("+-")
        if re.match(r"0\d", body):
            self.fail("ambiguous number with leading zeros")
        self.i = m.end()
        nxt = self.peek()
        if nxt is not None and (nxt.isalnum() or nxt == "_"):
            self.fail("number followed by letters (unquoted string)")
        if txt.startswith("+") or body.startswith(".") or body.endswith("."):
            _add(self.repairs, "normalized_numbers")
        txt = txt.lstrip("+")
        sign = "-" if txt.startswith("-") else ""
        if body.startswith("."):
            body = "0" + body
        if body.endswith("."):
            body = body[:-1]
        if "." in body or "e" in body or "E" in body:
            v = float(sign + body)
            if math.isinf(v):
                self.fail("number overflow")
            return v
        return int(sign + body)

    def literal(self) -> Any:
        m = _IDENT_RE.match(self.s, self.i)
        word = m.group()
        mapping = {"true": True, "false": False, "null": None}
        py = {"True": True, "False": False, "None": None}
        if word in mapping:
            self.i = m.end()
            return mapping[word]
        if word in py:
            _add(self.repairs, "python_literals")
            self.i = m.end()
            return py[word]
        self.fail(f"non-JSON bare word {word!r} (ambiguous)")

    def _key(self) -> str:
        c = self.peek()
        if c in _QUOTES:
            return self.string()
        m = _KEY_RE.match(self.s, self.i)
        if not m:
            self.fail("expected object key")
        _add(self.repairs, "unquoted_keys")
        self.i = m.end()
        return m.group()

    def _starts_value_or_key(self, c: str) -> bool:
        return c in _QUOTES or c.isalnum() or c in "_${[-+."

    def obj(self) -> dict:
        self.i += 1
        d: dict = {}
        while True:
            self.ws()
            c = self.peek()
            if c is None:
                self.fail("unexpected end of input inside object (truncated output)")
            if c == "}":
                self.i += 1
                return d
            key = self._key()
            self.ws()
            if self.peek() != ":":
                self.fail("expected ':' after key")
            self.i += 1
            val = self.value()
            if key in d and d[key] != val:
                self.fail(f"ambiguous duplicate key {key!r} with different values")
            d[key] = val
            self.ws()
            c = self.peek()
            if c == ",":
                self.i += 1
                self.ws()
                if self.peek() == "}":
                    _add(self.repairs, "removed_trailing_commas")
                    self.i += 1
                    return d
            elif c == "}":
                self.i += 1
                return d
            elif c is None:
                self.fail("unexpected end of input inside object (truncated output)")
            elif self._starts_value_or_key(c):
                _add(self.repairs, "inserted_missing_commas")
            else:
                self.fail(f"unexpected character {c!r} in object")

    def arr(self) -> list:
        self.i += 1
        out: list = []
        while True:
            self.ws()
            c = self.peek()
            if c is None:
                self.fail("unexpected end of input inside array (truncated output)")
            if c == "]":
                self.i += 1
                return out
            out.append(self.value())
            self.ws()
            c = self.peek()
            if c == ",":
                self.i += 1
                self.ws()
                if self.peek() == "]":
                    _add(self.repairs, "removed_trailing_commas")
                    self.i += 1
                    return out
            elif c == "]":
                self.i += 1
                return out
            elif c is None:
                self.fail("unexpected end of input inside array (truncated output)")
            elif self._starts_value_or_key(c):
                _add(self.repairs, "inserted_missing_commas")
            else:
                self.fail(f"unexpected character {c!r} in array")


def lenient_parse(text: str, repairs: list[str]) -> Any:
    """Always the same hand-written parser (no json.loads fast path): stdlib json silently
    accepts duplicate keys, NaN and 1e400, and the n8n JavaScript port must agree byte for byte.
    Strict JSON passes through it with zero repairs logged."""
    return _Lenient(text, repairs).parse()


# --------------------------------------------------------------------- validation
def _resolve(schema: Any, root: dict) -> Any:
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 32:
        ref = schema["$ref"]
        if not ref.startswith("#"):
            raise ValueError(f"only local $ref supported, got {ref}")
        node: Any = root
        for part in [p for p in ref[1:].split("/") if p]:
            node = node[part.replace("~1", "/").replace("~0", "~")]
        schema = node
        seen += 1
    return schema


def _type_ok(v: Any, t: str) -> bool:
    if t == "object":
        return isinstance(v, dict)
    if t == "array":
        return isinstance(v, list)
    if t == "string":
        return isinstance(v, str)
    if t == "boolean":
        return isinstance(v, bool)
    if t == "null":
        return v is None
    if t == "integer":
        return (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and v.is_integer())
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    return True


def _types(schema: dict) -> list[str]:
    t = schema.get("type")
    if t is None:
        return []
    return [t] if isinstance(t, str) else list(t)


_FORMATS = {
    "date": lambda s: bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s)) and _safe(lambda: date.fromisoformat(s)),
    "date-time": lambda s: bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?", s))
    and _safe(lambda: datetime.fromisoformat(s.replace("Z", "+00:00"))),
    "email": lambda s: bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s)),
    "uri": lambda s: bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s]+", s)),
    "uuid": lambda s: bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", s)),
}


def _safe(fn) -> bool:
    try:
        fn()
        return True
    except (ValueError, TypeError):
        return False


def validate(v: Any, schema: Any, root: dict, path: str = "$") -> list[dict]:
    schema = _resolve(schema, root)
    errs: list[dict] = []
    if schema is True or schema == {}:
        return errs
    if schema is False:
        return [{"path": path, "keyword": "false", "message": "no value allowed"}]
    E = lambda kw, msg: errs.append({"path": path, "keyword": kw, "message": msg})  # noqa: E731
    types = _types(schema)
    if types and not any(_type_ok(v, t) for t in types):
        E("type", f"expected {'/'.join(types)}, got {_jtype(v)}")
        return errs
    if "const" in schema and v != schema["const"]:
        E("const", f"must equal {schema['const']!r}")
    if "enum" in schema and v not in schema["enum"]:
        E("enum", f"must be one of {schema['enum']}")
    if isinstance(v, str):
        if "minLength" in schema and len(v) < schema["minLength"]:
            E("minLength", f"shorter than {schema['minLength']}")
        if "maxLength" in schema and len(v) > schema["maxLength"]:
            E("maxLength", f"longer than {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], v):
            E("pattern", f"does not match {schema['pattern']}")
        fmt = schema.get("format")
        if fmt in _FORMATS and not _FORMATS[fmt](v):
            E("format", f"not a valid {fmt}")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if "minimum" in schema and v < schema["minimum"]:
            E("minimum", f"less than {schema['minimum']}")
        if "maximum" in schema and v > schema["maximum"]:
            E("maximum", f"greater than {schema['maximum']}")
        if isinstance(schema.get("exclusiveMinimum"), (int, float)) and v <= schema["exclusiveMinimum"]:
            E("exclusiveMinimum", f"not greater than {schema['exclusiveMinimum']}")
        if isinstance(schema.get("exclusiveMaximum"), (int, float)) and v >= schema["exclusiveMaximum"]:
            E("exclusiveMaximum", f"not less than {schema['exclusiveMaximum']}")
        if schema.get("multipleOf") and abs(v / schema["multipleOf"] - round(v / schema["multipleOf"])) > 1e-9:
            E("multipleOf", f"not a multiple of {schema['multipleOf']}")
    if isinstance(v, dict):
        props = schema.get("properties") or {}
        for r in schema.get("required") or []:
            if r not in v:
                errs.append({"path": f"{path}.{r}", "keyword": "required", "message": "required property missing"})
        for k, sub in props.items():
            if k in v:
                errs += validate(v[k], sub, root, f"{path}.{k}")
        ap = schema.get("additionalProperties", True)
        for k in v:
            if k in props:
                continue
            if ap is False:
                errs.append({"path": f"{path}.{k}", "keyword": "additionalProperties", "message": "unknown property"})
            elif isinstance(ap, dict):
                errs += validate(v[k], ap, root, f"{path}.{k}")
        if "minProperties" in schema and len(v) < schema["minProperties"]:
            E("minProperties", f"fewer than {schema['minProperties']} properties")
        if "maxProperties" in schema and len(v) > schema["maxProperties"]:
            E("maxProperties", f"more than {schema['maxProperties']} properties")
    if isinstance(v, list):
        items = schema.get("items")
        prefix = schema.get("prefixItems") or (items if isinstance(items, list) else None)
        for idx, item in enumerate(v):
            if prefix is not None and idx < len(prefix):
                errs += validate(item, prefix[idx], root, f"{path}[{idx}]")
            elif isinstance(items, dict):
                errs += validate(item, items, root, f"{path}[{idx}]")
        if "minItems" in schema and len(v) < schema["minItems"]:
            E("minItems", f"fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(v) > schema["maxItems"]:
            E("maxItems", f"more than {schema['maxItems']} items")
        if schema.get("uniqueItems") and len({json.dumps(x, sort_keys=True) for x in v}) != len(v):
            E("uniqueItems", "items are not unique")
    for sub in schema.get("allOf") or []:
        errs += validate(v, sub, root, path)
    if "anyOf" in schema and not any(not validate(v, s, root, path) for s in schema["anyOf"]):
        E("anyOf", "matches none of anyOf")
    if "oneOf" in schema and sum(1 for s in schema["oneOf"] if not validate(v, s, root, path)) != 1:
        E("oneOf", "must match exactly one of oneOf")
    if "not" in schema and not validate(v, schema["not"], root, path):
        E("not", "must not match 'not' schema")
    return errs


def _jtype(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


# ---------------------------------------------------------------------- coercion
def _coerce_scalar(v: Any, t: str, path: str, repairs: list[str]) -> tuple[bool, Any]:
    if t == "integer":
        if isinstance(v, str) and _INT_STR.match(v):
            _add(repairs, f"coerced_string_to_integer@{path}")
            return True, int(v.strip())
        if isinstance(v, float) and v.is_integer():
            _add(repairs, f"coerced_float_to_integer@{path}")
            return True, int(v)
    elif t == "number":
        if isinstance(v, str) and _FLOAT_STR.match(v):
            txt = v.strip()
            num = float(txt) if any(ch in txt for ch in ".eE") else int(txt)
            if isinstance(num, float) and math.isinf(num):
                return False, v
            _add(repairs, f"coerced_string_to_number@{path}")
            return True, num
    elif t == "boolean":
        if isinstance(v, str) and v.strip().lower() in ("true", "false"):
            _add(repairs, f"coerced_string_to_boolean@{path}")
            return True, v.strip().lower() == "true"
    elif t == "string":
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            _add(repairs, f"coerced_number_to_string@{path}")
            return True, json.dumps(v)
    elif t == "null":
        if isinstance(v, str) and v.strip() in ("null", "None"):
            _add(repairs, f"coerced_string_to_null@{path}")
            return True, None
    elif t in ("object", "array"):
        if isinstance(v, str) and v.strip()[:1] in ("{", "["):
            try:
                parsed = lenient_parse(v.strip(), [])
            except ParseError:
                return False, v
            if _type_ok(parsed, t):
                _add(repairs, f"decoded_stringified_json@{path}")
                return True, parsed
    return False, v


def coerce(v: Any, schema: Any, root: dict, path: str, repairs: list[str], opts: dict) -> Any:
    schema = _resolve(schema, root)
    if not isinstance(schema, dict):
        return v
    for sub in schema.get("allOf") or []:
        v = coerce(v, sub, root, path, repairs, opts)
    for key in ("anyOf", "oneOf"):
        branches = schema.get(key)
        if branches and not any(not validate(v, b, root, path) for b in branches):
            ok = []
            for b in branches:
                trial: list[str] = []
                cand = coerce(copy.deepcopy(v), b, root, path, trial, opts)
                if not validate(cand, b, root, path):
                    ok.append((cand, trial))
            if len(ok) == 1:
                v = ok[0][0]
                for r in ok[0][1]:
                    _add(repairs, r)
    types = _types(schema)
    if types == ["integer"] and isinstance(v, float) and v.is_integer():
        v = int(v)  # 42.0 is already a valid JSON Schema integer; emit it canonically
    if types and not any(_type_ok(v, t) for t in types):
        for t in types:
            done, nv = _coerce_scalar(v, t, path, repairs)
            if done:
                v = nv
                break
    if "enum" in schema and v not in schema["enum"] and isinstance(v, str):
        hits = [e for e in schema["enum"] if isinstance(e, str) and e.strip().lower() == v.strip().lower()]
        if len(hits) == 1:
            _add(repairs, f"normalized_enum_case@{path}")
            v = hits[0]
    if isinstance(v, dict):
        props = schema.get("properties") or {}
        out = {}
        ap = schema.get("additionalProperties", True)
        for k, val in v.items():
            if k in props:
                out[k] = coerce(val, props[k], root, f"{path}.{k}", repairs, opts)
            elif ap is False and opts["drop_unknown_properties"]:
                _add(repairs, f"removed_unknown_property@{path}.{k}")
            elif isinstance(ap, dict):
                out[k] = coerce(val, ap, root, f"{path}.{k}", repairs, opts)
            else:
                out[k] = val
        v = out
    elif isinstance(v, list):
        items = schema.get("items")
        prefix = schema.get("prefixItems") or (items if isinstance(items, list) else None)
        v = [
            coerce(x, prefix[i], root, f"{path}[{i}]", repairs, opts) if prefix is not None and i < len(prefix)
            else coerce(x, items, root, f"{path}[{i}]", repairs, opts) if isinstance(items, dict) else x
            for i, x in enumerate(v)
        ]
    return v


def unwrap(v: Any, schema: dict, root: dict, repairs: list[str]) -> Any:
    schema = _resolve(schema, root)
    types = _types(schema)
    wants_obj = "object" in types or (not types and "properties" in schema)
    wants_arr = "array" in types
    if isinstance(v, str) and v.strip()[:1] in ("{", "[") and (wants_obj or wants_arr):
        try:
            v = lenient_parse(v.strip(), repairs)
            _add(repairs, "decoded_double_encoded_json")
        except ParseError:
            return v
    if wants_obj and isinstance(v, list) and len(v) == 1 and isinstance(v[0], dict):
        _add(repairs, "unwrapped_single_element_array")
        v = v[0]
    if wants_obj and isinstance(v, dict):
        props = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        if required and not required.issubset(v) and not (set(v) & set(props)):
            cands = [k for k, x in v.items() if isinstance(x, dict) and required.issubset(x)]
            if len(cands) == 1:
                _add(repairs, f"unwrapped_wrapper_key:{cands[0]}")
                v = v[cands[0]]
    if wants_arr and isinstance(v, dict) and len(v) == 1:
        (k, x), = v.items()
        if isinstance(x, list):
            _add(repairs, f"unwrapped_wrapper_key:{k}")
            v = x
    return v


# --------------------------------------------------------------------------- heal
DEFAULT_OPTS = {"drop_unknown_properties": True, "coerce_types": True}


def heal(text: Any, schema: dict, opts: dict | None = None) -> dict:
    opts = {**DEFAULT_OPTS, **(opts or {})}
    raw = text if isinstance(text, str) else json.dumps(text)
    repairs: list[str] = []
    res: dict[str, Any] = {"status": None, "data": None, "repairs": repairs, "errors": [], "missing_required": []}
    stripped = raw.strip()
    if stripped.startswith('"'):  # whole output is a JSON string literal wrapping JSON
        try:
            inner = json.loads(stripped)
        except ValueError:
            inner = None
        if isinstance(inner, str) and inner.strip()[:1] in ("{", "["):
            raw = inner
            _add(repairs, "decoded_double_encoded_json")
    cand = extract_candidate(raw, repairs)
    if not cand:
        res.update(status=REJECT_PARSE, errors=[{"path": "$", "keyword": "parse", "message": "empty output"}])
        return res
    try:
        val = lenient_parse(cand, repairs)
    except ParseError as e:
        res.update(status=REJECT_PARSE, errors=[{"path": "$", "keyword": "parse", "message": str(e)}])
        return res
    val = unwrap(val, schema, schema, repairs)
    if opts["coerce_types"]:
        val = coerce(val, schema, schema, "$", repairs, opts)
    errors = validate(val, schema, schema)
    if errors:
        res.update(status=REJECT_SCHEMA, errors=errors, rejected_candidate=val,
                   missing_required=[e["path"] for e in errors if e["keyword"] == "required"])
        return res
    res.update(status=VALID_AS_IS if not repairs else REPAIRED_VALID, data=val)
    return res


# ------------------------------------------------------------------ fixtures + n8n
def synth_example(schema: Any, root: dict, name: str = "value") -> Any:
    schema = _resolve(schema, root)
    if not isinstance(schema, dict):
        return None
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    if "default" in schema and not validate(schema["default"], schema, root):
        return schema["default"]
    if schema.get("examples") and not validate(schema["examples"][0], schema, root):
        return schema["examples"][0]
    for key in ("anyOf", "oneOf"):
        if schema.get(key):
            return synth_example(schema[key][0], root, name)
    types = [t for t in _types(schema) if t != "null"] or (["object"] if "properties" in schema else ["string"])
    t = types[0]
    if t == "object":
        return {k: synth_example(s, root, k) for k, s in (schema.get("properties") or {}).items()}
    if t == "array":
        items = schema.get("items") if isinstance(schema.get("items"), dict) else {}
        count = max(1, int(schema.get("minItems", 1)))
        return [synth_example(items, root, name) for _ in range(count)]
    if t == "integer":
        lo, hi = schema.get("minimum"), schema.get("maximum")
        v = 42
        if lo is not None and v < lo:
            v = int(math.ceil(lo))
        if hi is not None and v > hi:
            v = int(math.floor(hi))
        return v
    if t == "number":
        lo, hi = schema.get("minimum"), schema.get("maximum")
        v = 19.5
        if lo is not None and v < lo:
            v = float(lo)
        if hi is not None and v > hi:
            v = float(hi)
        return v
    if t == "boolean":
        return True
    fmt = schema.get("format")
    v = {"date": "2026-01-15", "date-time": "2026-01-15T09:30:00Z", "email": "jane.doe@example.com",
         "uri": "https://example.com/item", "uuid": "123e4567-e89b-42d3-a456-426614174000"}.get(fmt, f"example {name}")
    if schema.get("minLength") and len(v) < schema["minLength"]:
        v = v + "x" * (schema["minLength"] - len(v))
    if schema.get("maxLength") and len(v) > schema["maxLength"]:
        v = v[: schema["maxLength"]]
    return v


def _js_like(v: Any, indent: int = 0) -> str:
    """Render with unquoted keys, single-quoted strings and Python literals (LLM-style drift)."""
    pad = "  " * (indent + 1)
    if isinstance(v, dict):
        if not v:
            return "{}"
        parts = []
        for k, x in v.items():
            key = k if re.fullmatch(r"[A-Za-z_$][\w$]*", k) else "'" + k.replace("\\", "\\\\").replace("'", "\\'") + "'"
            parts.append(f"{pad}{key}: {_js_like(x, indent + 1)}")
        return "{\n" + ",\n".join(parts) + "\n" + "  " * indent + "}"
    if isinstance(v, list):
        return "[" + ", ".join(_js_like(x, indent + 1) for x in v) + "]"
    if isinstance(v, str):
        return "'" + json.dumps(v)[1:-1].replace("\\\"", '"').replace("'", "\\'") + "'"
    if v is True:
        return "True"
    if v is False:
        return "False"
    if v is None:
        return "None"
    return json.dumps(v)


def _drift(v: Any) -> Any:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, dict):
        return {k: _drift(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_drift(x) for x in v]
    return v


def _trailing_commas(v: Any) -> str:
    txt = json.dumps(v, indent=2, ensure_ascii=False)
    return re.sub(r"(\S)(\n\s*[}\]])", r"\1,\2", txt)


def build_fixtures(schema: dict, opts: dict) -> list[dict]:
    example = synth_example(schema, schema)
    root = _resolve(schema, schema)
    required = list((root.get("required") or [])) if isinstance(root, dict) else []
    specs = [
        ("F1_valid_canonical", "Canonical valid payload synthesized from the schema", json.dumps(example, ensure_ascii=False), VALID_AS_IS),
        ("F2_markdown_fence_trailing_commas", "LLM wrapped the JSON in prose + a ```json fence and left trailing commas",
         "Sure! Here is the structured output you asked for:\n```json\n" + _trailing_commas(example) + "\n```\nLet me know if you need anything else.",
         REPAIRED_VALID),
        ("F3_single_quotes_unquoted_keys_python_literals",
         "Python / JS style literal: # comment, unquoted keys, single quotes, True/False/None",
         "# model output\n" + _js_like(example), REPAIRED_VALID),
        ("F4_type_drift_wrapper_key", "Numbers and booleans as strings, payload wrapped in an extra {\"data\": ...} key",
         json.dumps({"data": _drift(example)}, ensure_ascii=False), REPAIRED_VALID),
    ]
    if required:
        broken = {k: x for k, x in example.items() if k != required[0]}
        specs.append(("F5_missing_required_field", f"Required semantic field '{required[0]}' is absent: must be rejected, never invented",
                      json.dumps(broken, ensure_ascii=False), REJECT_SCHEMA))
    else:
        specs.append(("F5_truncated_output", "Output cut off mid-object (max tokens hit): must be rejected, never auto-closed",
                      json.dumps(example, ensure_ascii=False)[:-1], REJECT_PARSE))
    fixtures = []
    for fid, desc, text, intended in specs:
        r = heal(text, schema, opts)
        fixtures.append({
            "fixture_id": fid, "description": desc, "input_text": text,
            "intended_status": intended, "expected_status": r["status"], "expected_output": r["data"],
            "expected_repairs": r["repairs"], "matches_intent": r["status"] == intended,
        })
    return fixtures


def build_n8n_snippet(schema: dict, opts: dict, input_field: str, on_reject: str) -> str:
    with open(os.path.join(HERE, "n8n_healer_core.js"), encoding="utf-8") as fh:
        core = fh.read()
    cfg = {"dropUnknownProperties": bool(opts["drop_unknown_properties"]), "coerceTypes": bool(opts["coerce_types"])}
    header = (
        "// n8n Code node: Structured Output Healer (deterministic, no LLM call)\n"
        "// Mode: Run Once for Each Item. Paste after your AI Agent / LLM node.\n"
        f"// Generated by Apify Actor {ACTOR_NAME} v{VERSION}. Statuses: VALID_AS_IS, REPAIRED_VALID,\n"
        "// REJECT_SCHEMA_VIOLATION, REJECT_UNPARSEABLE. Route on heal_status with an IF node.\n"
        f"const SCHEMA = {json.dumps(schema, indent=2, ensure_ascii=True)};\n"
        f"const OPTIONS = {json.dumps(cfg)};\n"
        f"const INPUT_FIELD = {json.dumps(input_field)};\n"
        f"const ON_REJECT = {json.dumps(on_reject)}; // 'route' (emit heal_status) or 'throw' (fail the item)\n\n"
    )
    glue = (
        "\n// ---- n8n glue ----\n"
        "const __raw = $json[INPUT_FIELD];\n"
        "const __res = healLLMOutput(typeof __raw === 'string' ? __raw : JSON.stringify(__raw), SCHEMA, OPTIONS);\n"
        "if (__res.status.startsWith('REJECT') && ON_REJECT === 'throw') {\n"
        "  throw new Error(`${__res.status}: ${JSON.stringify(__res.errors).slice(0, 500)}`);\n"
        "}\n"
        "return { json: { ...(__res.data && typeof __res.data === 'object' && !Array.isArray(__res.data) ? __res.data : { data: __res.data }),\n"
        "  heal_status: __res.status, heal_repairs: __res.repairs, heal_errors: __res.errors } };\n"
    )
    return header + core + glue


def build_core_js() -> str:
    with open(os.path.join(HERE, "n8n_healer_core.js"), encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------- run
def _load_schema(raw: Any) -> dict:
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("`schema` must be a JSON Schema object")
    # Unwrap OpenAI-style {"name":..., "schema": {...}} / {"json_schema": {"schema": ...}} envelopes.
    if "json_schema" in raw and isinstance(raw["json_schema"], dict):
        raw = raw["json_schema"]
    if "schema" in raw and isinstance(raw["schema"], dict) and "type" not in raw:
        raw = raw["schema"]
    return raw


def run(inp: dict) -> dict:
    if not inp.get("schema"):
        raise ValueError("Provide `schema` (JSON Schema object or string)")
    schema = _load_schema(inp["schema"])
    opts = {"drop_unknown_properties": bool(inp.get("drop_unknown_properties", True)),
            "coerce_types": bool(inp.get("coerce_types", True))}
    outputs = inp.get("outputs") or []
    if isinstance(outputs, str):
        outputs = [outputs]
    records = []
    for i, o in enumerate(outputs):
        oid, text = (f"o{i + 1}", o) if not isinstance(o, dict) or "text" not in o else (str(o.get("id", f"o{i + 1}")), o["text"])
        r = heal(text, schema, opts)
        raw = text if isinstance(text, str) else json.dumps(text)
        records.append({
            "output_id": oid, "status": r["status"], "healed_json": r["data"],
            "healed_json_text": json.dumps(r["data"], ensure_ascii=False) if r["status"] in (VALID_AS_IS, REPAIRED_VALID) else None,
            "repairs": r["repairs"], "errors": r["errors"], "missing_required": r["missing_required"],
            "rejected_candidate_unvalidated": r.get("rejected_candidate"),
            "input_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(), "input_preview": raw[:200],
        })
    gen = bool(inp.get("generate_n8n_pack", True))
    fixtures = build_fixtures(schema, opts) if gen else []
    snippet = build_n8n_snippet(schema, opts, inp.get("n8n_input_field", "output"), inp.get("n8n_on_reject", "route")) if gen else None
    counts = {s: sum(1 for r in records if r["status"] == s) for s in (VALID_AS_IS, REPAIRED_VALID, REJECT_SCHEMA, REJECT_PARSE)}
    summary = {
        "actor": ACTOR_NAME, "version": VERSION, "outputs": len(records), "status_counts": counts,
        "schema_sha256": hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest(),
        "fixtures": len(fixtures), "fixtures_match_intent": all(f["matches_intent"] for f in fixtures),
        "chargeable_events": {PPE_HEAL: len(records), PPE_PACK: 1 if gen else 0},
    }
    return {"records": records, "summary": summary, "fixtures": fixtures, "n8n_code_node_js": snippet}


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


# -------------------------------------------------------------------------- apify
async def apify_main() -> None:
    from apify import Actor

    async with Actor:
        inp = await Actor.get_input() or {}
        try:
            result = run(inp)
        except (ValueError, json.JSONDecodeError) as e:
            await Actor.fail(status_message=f"Invalid input: {e}")
            return

        async def publish_pack() -> None:
            await Actor.set_value("N8N_CODE_NODE.js", result["n8n_code_node_js"], content_type="application/javascript")
            await Actor.set_value("REPLAY_FIXTURES", result["fixtures"])

        try:
            pushed, stopped = await _push_charged(Actor, result["records"], PPE_HEAL)
            if stopped:
                result["summary"]["delivery_stopped"] = "charge_limit_reached"
            if result["n8n_code_node_js"]:
                if await charge_before_push(Actor, PPE_PACK, 1) == 1:
                    await deliver_paid(Actor, PPE_PACK, 1, publish_pack, {"fixtures": result["fixtures"]})
                else:
                    Actor.log.warning("n8n pack skipped: max total charge reached before the $0.25 pack event")
                    result["summary"]["n8n_pack_skipped"] = "max_total_charge_reached"
        except ChargeError as e:
            await Actor.fail(status_message=str(e))
            return
        result["summary"]["records_pushed"] = pushed
        await Actor.set_value("SUMMARY", result["summary"])
        c = result["summary"]["status_counts"]
        await Actor.set_status_message(f"{pushed} outputs: {c[VALID_AS_IS]} valid, {c[REPAIRED_VALID]} repaired, "
                                       f"{c[REJECT_SCHEMA] + c[REJECT_PARSE]} rejected")


def cli_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--input", required=True)
    ap.add_argument("--out")
    ap.add_argument("--n8n", help="Write the n8n Code node JavaScript here")
    ap.add_argument("--fixtures", help="Write the replay fixtures JSON here")
    a = ap.parse_args(argv)
    with open(a.input, encoding="utf-8") as fh:
        result = run(json.load(fh))
    if a.n8n and result["n8n_code_node_js"]:
        open(a.n8n, "w", encoding="utf-8").write(result["n8n_code_node_js"])
    if a.fixtures:
        open(a.fixtures, "w", encoding="utf-8").write(json.dumps(result["fixtures"], indent=2, ensure_ascii=True))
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
