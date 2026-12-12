// ---- Structured Output Healer core (JavaScript port of the Python engine; keep in sync) ----
const __QUOTES = { '"': '"', "'": "'", '“': '”', '‘': '’' };
const __VALID = 'VALID_AS_IS', __REPAIRED = 'REPAIRED_VALID', __REJ_SCHEMA = 'REJECT_SCHEMA_VIOLATION', __REJ_PARSE = 'REJECT_UNPARSEABLE';

const __BOM = String.fromCharCode(0xFEFF), __WS = ' \t\r\n' + __BOM + String.fromCharCode(0xA0);

class HealParseError extends Error {}

function __add(repairs, code) { if (!repairs.includes(code)) repairs.push(code); }

function __balancedEnd(s, start) {
  let depth = 0, i = start, quote = null;
  while (i < s.length) {
    const c = s[i];
    if (quote) {
      if (c === '\\') { i += 2; continue; }
      if (c === (__QUOTES[quote] || quote)) quote = null;
    } else if (c in __QUOTES) quote = c;
    else if (c === '{' || c === '[') depth++;
    else if (c === '}' || c === ']') { depth--; if (depth === 0) return i + 1; }
    i++;
  }
  return null;
}

function __extractCandidate(text, repairs) {
  let s = text.replace(new RegExp('^' + __BOM), '').trim();
  const fenceRe = /```[ \t]*([A-Za-z0-9_-]*)[ \t]*\r?\n?([\s\S]*?)```/g;
  const fences = [...s.matchAll(fenceRe)].map(m => [m[1], m[2]]);
  if (fences.length) {
    const pref = fences.filter(([lang]) => ['json', 'json5', 'javascript', 'js', ''].includes(lang.toLowerCase())).map(f => f[1]);
    s = (pref.length ? pref[0] : fences[0][1]).trim();
    __add(repairs, 'stripped_markdown_fence');
  } else if (s.startsWith('```')) {
    s = s.replace(/^```[A-Za-z0-9_-]*[ \t]*\r?\n?/, '').trim();
    __add(repairs, 'stripped_markdown_fence');
  }
  if (s && !'{['.includes(s[0])) {
    const pos = [s.indexOf('{'), s.indexOf('[')].filter(p => p >= 0);
    if (pos.length) {
      const start = Math.min(...pos);
      const end = __balancedEnd(s, start);
      s = end ? s.slice(start, end) : s.slice(start);
      __add(repairs, 'extracted_json_from_prose');
      return s;
    }
  }
  if (s && '{['.includes(s[0])) {
    const end = __balancedEnd(s, 0);
    if (end && s.slice(end).trim()) { s = s.slice(0, end); __add(repairs, 'trimmed_trailing_text'); }
  }
  return s;
}

class __Lenient {
  constructor(s, repairs) { this.s = s; this.i = 0; this.n = s.length; this.repairs = repairs; }
  fail(msg) { throw new HealParseError(`${msg} at char ${this.i}`); }
  peek() { return this.i < this.n ? this.s[this.i] : null; }
  ws() {
    const s = this.s;
    while (this.i < this.n) {
      const c = s[this.i];
      if (__WS.includes(c)) this.i++;
      else if (s.startsWith('//', this.i) || c === '#') {
        __add(this.repairs, 'removed_comments');
        const nl = s.indexOf('\n', this.i); this.i = nl < 0 ? this.n : nl + 1;
      } else if (s.startsWith('/*', this.i)) {
        const end = s.indexOf('*/', this.i + 2);
        if (end < 0) this.fail('unterminated comment');
        __add(this.repairs, 'removed_comments'); this.i = end + 2;
      } else break;
    }
  }
  parse() { this.ws(); const v = this.value(); this.ws(); if (this.i < this.n) this.fail('unexpected trailing content'); return v; }
  value() {
    this.ws();
    const c = this.peek();
    if (c === null) this.fail('unexpected end of input (truncated output)');
    if (c === '{') return this.obj();
    if (c === '[') return this.arr();
    if (c in __QUOTES) return this.string();
    if ('+-.0123456789'.includes(c)) return this.number();
    if (/[A-Za-z_$]/.test(c)) return this.literal();
    this.fail(`unexpected character '${c}'`);
  }
  string() {
    const q = this.s[this.i], close = __QUOTES[q];
    if (q === "'") __add(this.repairs, 'single_quoted_strings');
    else if (q !== '"') __add(this.repairs, 'smart_quotes');
    this.i++;
    const buf = [];
    for (;;) {
      if (this.i >= this.n) this.fail('unterminated string (truncated output)');
      const c = this.s[this.i];
      if (c === '\\') {
        if (this.i + 1 >= this.n) this.fail('unterminated escape (truncated output)');
        const nxt = this.s[this.i + 1];
        buf.push(nxt === "'" ? "'" : c + nxt);
        this.i += 2; continue;
      }
      if (c === close) { this.i++; break; }
      if (c === '"') buf.push('\\"');
      else if (c.charCodeAt(0) < 0x20) { __add(this.repairs, 'escaped_control_characters'); buf.push(JSON.stringify(c).slice(1, -1)); }
      else buf.push(c);
      this.i++;
    }
    try { return JSON.parse('"' + buf.join('') + '"'); } catch (e) { this.fail('invalid string escape'); }
  }
  number() {
    const re = /[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?/y; re.lastIndex = this.i;
    const m = re.exec(this.s);
    if (!m) this.fail('invalid number');
    const txt = m[0];
    let body = txt.replace(/^[+-]+/, '');
    if (/^0\d/.test(body)) this.fail('ambiguous number with leading zeros');
    this.i += txt.length;
    const nxt = this.peek();
    if (nxt !== null && /[A-Za-z0-9_]/.test(nxt)) this.fail('number followed by letters (unquoted string)');
    if (txt.startsWith('+') || body.startsWith('.') || body.endsWith('.')) __add(this.repairs, 'normalized_numbers');
    const sign = txt.startsWith('-') ? '-' : '';
    if (body.startsWith('.')) body = '0' + body;
    if (body.endsWith('.')) body = body.slice(0, -1);
    const v = Number(sign + body);
    if (!Number.isFinite(v)) this.fail('number overflow');
    return v;
  }
  literal() {
    const re = /[A-Za-z_$][\w$]*/y; re.lastIndex = this.i;
    const word = re.exec(this.s)[0];
    const map = { true: true, false: false, null: null }, py = { True: true, False: false, None: null };
    if (Object.prototype.hasOwnProperty.call(map, word)) { this.i += word.length; return map[word]; }
    if (Object.prototype.hasOwnProperty.call(py, word)) { __add(this.repairs, 'python_literals'); this.i += word.length; return py[word]; }
    this.fail(`non-JSON bare word '${word}' (ambiguous)`);
  }
  key() {
    const c = this.peek();
    if (c !== null && c in __QUOTES) return this.string();
    const re = /[A-Za-z_$][\w$\-]*/y; re.lastIndex = this.i;
    const m = re.exec(this.s);
    if (!m) this.fail('expected object key');
    __add(this.repairs, 'unquoted_keys'); this.i += m[0].length;
    return m[0];
  }
  startsValueOrKey(c) { return c in __QUOTES || /[A-Za-z0-9_${\[\-+.]/.test(c); }
  obj() {
    this.i++;
    const d = {};
    for (;;) {
      this.ws();
      let c = this.peek();
      if (c === null) this.fail('unexpected end of input inside object (truncated output)');
      if (c === '}') { this.i++; return d; }
      const k = this.key();
      this.ws();
      if (this.peek() !== ':') this.fail("expected ':' after key");
      this.i++;
      const val = this.value();
      if (Object.prototype.hasOwnProperty.call(d, k) && !__deepEqual(d[k], val)) this.fail(`ambiguous duplicate key '${k}' with different values`);
      d[k] = val;
      this.ws();
      c = this.peek();
      if (c === ',') {
        this.i++; this.ws();
        if (this.peek() === '}') { __add(this.repairs, 'removed_trailing_commas'); this.i++; return d; }
      } else if (c === '}') { this.i++; return d; }
      else if (c === null) this.fail('unexpected end of input inside object (truncated output)');
      else if (this.startsValueOrKey(c)) __add(this.repairs, 'inserted_missing_commas');
      else this.fail(`unexpected character '${c}' in object`);
    }
  }
  arr() {
    this.i++;
    const out = [];
    for (;;) {
      this.ws();
      let c = this.peek();
      if (c === null) this.fail('unexpected end of input inside array (truncated output)');
      if (c === ']') { this.i++; return out; }
      out.push(this.value());
      this.ws();
      c = this.peek();
      if (c === ',') {
        this.i++; this.ws();
        if (this.peek() === ']') { __add(this.repairs, 'removed_trailing_commas'); this.i++; return out; }
      } else if (c === ']') { this.i++; return out; }
      else if (c === null) this.fail('unexpected end of input inside array (truncated output)');
      else if (this.startsValueOrKey(c)) __add(this.repairs, 'inserted_missing_commas');
      else this.fail(`unexpected character '${c}' in array`);
    }
  }
}

function __lenientParse(text, repairs) {
  // Always the lenient parser: JSON.parse silently keeps the last duplicate key. Strict JSON logs zero repairs.
  return new __Lenient(text, repairs).parse();
}

function __stable(v) {
  if (Array.isArray(v)) return '[' + v.map(__stable).join(',') + ']';
  if (v && typeof v === 'object') return '{' + Object.keys(v).sort().map(k => JSON.stringify(k) + ':' + __stable(v[k])).join(',') + '}';
  return JSON.stringify(v);
}
function __deepEqual(a, b) { return __stable(a) === __stable(b); }

function __resolve(schema, root) {
  let seen = 0;
  while (schema && typeof schema === 'object' && '$ref' in schema && seen < 32) {
    const ref = schema.$ref;
    if (!ref.startsWith('#')) throw new Error(`only local $ref supported, got ${ref}`);
    let node = root;
    for (const part of ref.slice(1).split('/').filter(Boolean)) node = node[part.replace(/~1/g, '/').replace(/~0/g, '~')];
    schema = node; seen++;
  }
  return schema;
}

function __typeOk(v, t) {
  switch (t) {
    case 'object': return v !== null && typeof v === 'object' && !Array.isArray(v);
    case 'array': return Array.isArray(v);
    case 'string': return typeof v === 'string';
    case 'boolean': return typeof v === 'boolean';
    case 'null': return v === null;
    case 'integer': return typeof v === 'number' && Number.isInteger(v);
    case 'number': return typeof v === 'number';
    default: return true;
  }
}
function __types(schema) { const t = schema.type; return t === undefined ? [] : (typeof t === 'string' ? [t] : [...t]); }
function __jtype(v) {
  if (v === null) return 'null';
  if (typeof v === 'boolean') return 'boolean';
  if (typeof v === 'number') return Number.isInteger(v) ? 'integer' : 'number';
  if (typeof v === 'string') return 'string';
  return Array.isArray(v) ? 'array' : 'object';
}

const __FORMATS = {
  'date': s => /^\d{4}-\d{2}-\d{2}$/.test(s) && !isNaN(Date.parse(s + 'T00:00:00Z')) && new Date(s + 'T00:00:00Z').toISOString().slice(0, 10) === s,
  'date-time': s => /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$/.test(s) && !isNaN(Date.parse(s.replace(' ', 'T'))),
  'email': s => /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(s),
  'uri': s => /^[A-Za-z][A-Za-z0-9+.-]*:[^\s]+$/.test(s),
  'uuid': s => /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(s),
};

function __validate(v, schema, root, path = '$') {
  schema = __resolve(schema, root);
  const errs = [];
  if (schema === true || (schema && typeof schema === 'object' && Object.keys(schema).length === 0)) return errs;
  if (schema === false) return [{ path, keyword: 'false', message: 'no value allowed' }];
  const E = (keyword, message) => errs.push({ path, keyword, message });
  const types = __types(schema);
  if (types.length && !types.some(t => __typeOk(v, t))) { E('type', `expected ${types.join('/')}, got ${__jtype(v)}`); return errs; }
  if ('const' in schema && !__deepEqual(v, schema.const)) E('const', `must equal ${JSON.stringify(schema.const)}`);
  if ('enum' in schema && !schema.enum.some(e => __deepEqual(e, v))) E('enum', `must be one of ${JSON.stringify(schema.enum)}`);
  if (typeof v === 'string') {
    if ('minLength' in schema && [...v].length < schema.minLength) E('minLength', `shorter than ${schema.minLength}`);
    if ('maxLength' in schema && [...v].length > schema.maxLength) E('maxLength', `longer than ${schema.maxLength}`);
    if ('pattern' in schema && !new RegExp(schema.pattern).test(v)) E('pattern', `does not match ${schema.pattern}`);
    if (schema.format in __FORMATS && !__FORMATS[schema.format](v)) E('format', `not a valid ${schema.format}`);
  }
  if (typeof v === 'number') {
    if ('minimum' in schema && v < schema.minimum) E('minimum', `less than ${schema.minimum}`);
    if ('maximum' in schema && v > schema.maximum) E('maximum', `greater than ${schema.maximum}`);
    if (typeof schema.exclusiveMinimum === 'number' && v <= schema.exclusiveMinimum) E('exclusiveMinimum', `not greater than ${schema.exclusiveMinimum}`);
    if (typeof schema.exclusiveMaximum === 'number' && v >= schema.exclusiveMaximum) E('exclusiveMaximum', `not less than ${schema.exclusiveMaximum}`);
    if (schema.multipleOf && Math.abs(v / schema.multipleOf - Math.round(v / schema.multipleOf)) > 1e-9) E('multipleOf', `not a multiple of ${schema.multipleOf}`);
  }
  if (__typeOk(v, 'object')) {
    const props = schema.properties || {};
    for (const r of schema.required || []) if (!(r in v)) errs.push({ path: `${path}.${r}`, keyword: 'required', message: 'required property missing' });
    for (const [k, sub] of Object.entries(props)) if (k in v) errs.push(...__validate(v[k], sub, root, `${path}.${k}`));
    const ap = 'additionalProperties' in schema ? schema.additionalProperties : true;
    for (const k of Object.keys(v)) {
      if (k in props) continue;
      if (ap === false) errs.push({ path: `${path}.${k}`, keyword: 'additionalProperties', message: 'unknown property' });
      else if (ap && typeof ap === 'object') errs.push(...__validate(v[k], ap, root, `${path}.${k}`));
    }
    if ('minProperties' in schema && Object.keys(v).length < schema.minProperties) E('minProperties', `fewer than ${schema.minProperties} properties`);
    if ('maxProperties' in schema && Object.keys(v).length > schema.maxProperties) E('maxProperties', `more than ${schema.maxProperties} properties`);
  }
  if (Array.isArray(v)) {
    const items = schema.items;
    const prefix = schema.prefixItems || (Array.isArray(items) ? items : null);
    v.forEach((item, idx) => {
      if (prefix && idx < prefix.length) errs.push(...__validate(item, prefix[idx], root, `${path}[${idx}]`));
      else if (items && typeof items === 'object' && !Array.isArray(items)) errs.push(...__validate(item, items, root, `${path}[${idx}]`));
    });
    if ('minItems' in schema && v.length < schema.minItems) E('minItems', `fewer than ${schema.minItems} items`);
    if ('maxItems' in schema && v.length > schema.maxItems) E('maxItems', `more than ${schema.maxItems} items`);
    if (schema.uniqueItems && new Set(v.map(__stable)).size !== v.length) E('uniqueItems', 'items are not unique');
  }
  for (const sub of schema.allOf || []) errs.push(...__validate(v, sub, root, path));
  if (schema.anyOf && !schema.anyOf.some(s => __validate(v, s, root, path).length === 0)) E('anyOf', 'matches none of anyOf');
  if (schema.oneOf && schema.oneOf.filter(s => __validate(v, s, root, path).length === 0).length !== 1) E('oneOf', 'must match exactly one of oneOf');
  if (schema.not && __validate(v, schema.not, root, path).length === 0) E('not', "must not match 'not' schema");
  return errs;
}

function __coerceScalar(v, t, path, repairs) {
  if (t === 'integer') {
    if (typeof v === 'string' && /^\s*-?\d+\s*$/.test(v)) { __add(repairs, `coerced_string_to_integer@${path}`); return [true, parseInt(v.trim(), 10)]; }
  } else if (t === 'number') {
    if (typeof v === 'string' && /^\s*-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*$/.test(v)) {
      const num = Number(v.trim());
      if (!Number.isFinite(num)) return [false, v];
      __add(repairs, `coerced_string_to_number@${path}`); return [true, num];
    }
  } else if (t === 'boolean') {
    if (typeof v === 'string' && ['true', 'false'].includes(v.trim().toLowerCase())) { __add(repairs, `coerced_string_to_boolean@${path}`); return [true, v.trim().toLowerCase() === 'true']; }
  } else if (t === 'string') {
    if (typeof v === 'number') { __add(repairs, `coerced_number_to_string@${path}`); return [true, JSON.stringify(v)]; }
  } else if (t === 'null') {
    if (typeof v === 'string' && ['null', 'None'].includes(v.trim())) { __add(repairs, `coerced_string_to_null@${path}`); return [true, null]; }
  } else if (t === 'object' || t === 'array') {
    if (typeof v === 'string' && '{['.includes(v.trim().slice(0, 1)) && v.trim()) {
      let parsed;
      try { parsed = __lenientParse(v.trim(), []); } catch (e) { return [false, v]; }
      if (__typeOk(parsed, t)) { __add(repairs, `decoded_stringified_json@${path}`); return [true, parsed]; }
    }
  }
  return [false, v];
}

function __coerce(v, schema, root, path, repairs, opts) {
  schema = __resolve(schema, root);
  if (!schema || typeof schema !== 'object') return v;
  for (const sub of schema.allOf || []) v = __coerce(v, sub, root, path, repairs, opts);
  for (const key of ['anyOf', 'oneOf']) {
    const branches = schema[key];
    if (branches && !branches.some(b => __validate(v, b, root, path).length === 0)) {
      const ok = [];
      for (const b of branches) {
        const trial = [];
        const cand = __coerce(JSON.parse(JSON.stringify(v)), b, root, path, trial, opts);
        if (__validate(cand, b, root, path).length === 0) ok.push([cand, trial]);
      }
      if (ok.length === 1) { v = ok[0][0]; ok[0][1].forEach(r => __add(repairs, r)); }
    }
  }
  const types = __types(schema);
  if (types.length && !types.some(t => __typeOk(v, t))) {
    for (const t of types) { const [done, nv] = __coerceScalar(v, t, path, repairs); if (done) { v = nv; break; } }
  }
  if ('enum' in schema && typeof v === 'string' && !schema.enum.some(e => __deepEqual(e, v))) {
    const hits = schema.enum.filter(e => typeof e === 'string' && e.trim().toLowerCase() === v.trim().toLowerCase());
    if (hits.length === 1) { __add(repairs, `normalized_enum_case@${path}`); v = hits[0]; }
  }
  if (__typeOk(v, 'object')) {
    const props = schema.properties || {};
    const ap = 'additionalProperties' in schema ? schema.additionalProperties : true;
    const out = {};
    for (const [k, val] of Object.entries(v)) {
      if (k in props) out[k] = __coerce(val, props[k], root, `${path}.${k}`, repairs, opts);
      else if (ap === false && opts.dropUnknownProperties) __add(repairs, `removed_unknown_property@${path}.${k}`);
      else if (ap && typeof ap === 'object') out[k] = __coerce(val, ap, root, `${path}.${k}`, repairs, opts);
      else out[k] = val;
    }
    v = out;
  } else if (Array.isArray(v)) {
    const items = schema.items;
    const prefix = schema.prefixItems || (Array.isArray(items) ? items : null);
    v = v.map((x, i) => (prefix && i < prefix.length) ? __coerce(x, prefix[i], root, `${path}[${i}]`, repairs, opts)
      : (items && typeof items === 'object' && !Array.isArray(items)) ? __coerce(x, items, root, `${path}[${i}]`, repairs, opts) : x);
  }
  return v;
}

function __unwrap(v, schema, root, repairs) {
  schema = __resolve(schema, root);
  const types = __types(schema);
  const wantsObj = types.includes('object') || (!types.length && 'properties' in schema);
  const wantsArr = types.includes('array');
  if (typeof v === 'string' && '{['.includes(v.trim().slice(0, 1)) && v.trim() && (wantsObj || wantsArr)) {
    try { v = __lenientParse(v.trim(), repairs); __add(repairs, 'decoded_double_encoded_json'); } catch (e) { return v; }
  }
  if (wantsObj && Array.isArray(v) && v.length === 1 && __typeOk(v[0], 'object')) { __add(repairs, 'unwrapped_single_element_array'); v = v[0]; }
  if (wantsObj && __typeOk(v, 'object')) {
    const props = schema.properties || {};
    const required = schema.required || [];
    const hasAll = o => required.every(r => r in o);
    if (required.length && !hasAll(v) && !Object.keys(v).some(k => k in props)) {
      const cands = Object.keys(v).filter(k => __typeOk(v[k], 'object') && hasAll(v[k]));
      if (cands.length === 1) { __add(repairs, `unwrapped_wrapper_key:${cands[0]}`); v = v[cands[0]]; }
    }
  }
  if (wantsArr && __typeOk(v, 'object') && Object.keys(v).length === 1) {
    const k = Object.keys(v)[0];
    if (Array.isArray(v[k])) { __add(repairs, `unwrapped_wrapper_key:${k}`); v = v[k]; }
  }
  return v;
}

function healLLMOutput(text, schema, options) {
  const opts = Object.assign({ dropUnknownProperties: true, coerceTypes: true }, options || {});
  const repairs = [];
  const res = { status: null, data: null, repairs, errors: [], missing_required: [] };
  let raw = String(text);
  const stripped = raw.trim();
  if (stripped.startsWith('"')) { // whole output is a JSON string literal wrapping JSON
    let inner = null;
    try { inner = JSON.parse(stripped); } catch (e) { inner = null; }
    if (typeof inner === 'string' && inner.trim() && '{['.includes(inner.trim()[0])) { raw = inner; __add(repairs, 'decoded_double_encoded_json'); }
  }
  const cand = __extractCandidate(raw, repairs);
  if (!cand) { res.status = __REJ_PARSE; res.errors = [{ path: '$', keyword: 'parse', message: 'empty output' }]; return res; }
  let val;
  try { val = __lenientParse(cand, repairs); }
  catch (e) {
    if (!(e instanceof HealParseError)) throw e;
    res.status = __REJ_PARSE; res.errors = [{ path: '$', keyword: 'parse', message: e.message }]; return res;
  }
  val = __unwrap(val, schema, schema, repairs);
  if (opts.coerceTypes) val = __coerce(val, schema, schema, '$', repairs, opts);
  const errors = __validate(val, schema, schema);
  if (errors.length) {
    res.status = __REJ_SCHEMA; res.errors = errors; res.rejected_candidate = val;
    res.missing_required = errors.filter(e => e.keyword === 'required').map(e => e.path);
    return res;
  }
  res.status = repairs.length ? __REPAIRED : __VALID;
  res.data = val;
  return res;
}
