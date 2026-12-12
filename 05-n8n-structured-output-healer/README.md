# LLM JSON Fixer and Schema Validator with n8n Code Node Generator

Fix broken LLM JSON **deterministically** and validate it against **your JSON Schema**, then drop the same engine into **n8n** as a copy-paste Code node. Repairs what is unambiguous (markdown code fences, prose around the JSON, trailing commas, single and smart quotes, unquoted keys, comments, Python `True` / `None`, missing commas, double-encoded JSON, wrapper keys like `{"data": ...}`, `"42"` vs `42` type drift, enum case drift, unknown properties) and **refuses to invent** anything else: missing required fields are rejected with `REJECT_SCHEMA_VIOLATION`, truncated or ambiguous output with `REJECT_UNPARSEABLE`. No LLM calls, no retries, no tokens.

Built for n8n, Make and Zapier automation builders, AI agent developers, LangChain / LlamaIndex pipelines, OpenAI / Anthropic / Gemini structured-output users and anyone whose workflow breaks on "Unexpected token in JSON".

## What does the Structured Output Healer do?

For every raw LLM output you send:

1. **Extracts** the JSON from fences, chatty prefixes and trailing notes.
2. **Parses leniently** with a hand-written parser that logs each repair (`removed_trailing_commas`, `single_quoted_strings`, `unquoted_keys`, `python_literals`, `smart_quotes`, `inserted_missing_commas`, `removed_comments`, ...). Truncated strings, `NaN`, bare words, numbers with leading zeros and duplicate keys with different values are rejected, never guessed.
3. **Unwraps** single wrapper keys or single-element arrays only when exactly one candidate holds your required fields.
4. **Coerces** schema-guided, unambiguous drift: `"42"` to `42` for integers, `"19.90"` to `19.9` for numbers, `"true"` / `"false"` to booleans, `" High "` to `"high"` for enums, stringified nested JSON, extra keys dropped when `additionalProperties: false`.
5. **Validates** against your schema (type, required, properties, additionalProperties, items, prefixItems, enum, const, min / max, lengths, pattern, format date / date-time / email / uri / uuid, anyOf, oneOf, allOf, not, local `$ref`).
6. **Returns a verdict**: `VALID_AS_IS`, `REPAIRED_VALID`, `REJECT_SCHEMA_VIOLATION` or `REJECT_UNPARSEABLE`, with the full repair log, errors with JSON paths and `missing_required`.
7. **Generates an n8n pack**: a Code node (JavaScript port of the same engine with your schema embedded, verified for identical results against the Python engine) plus **5 deterministic replay fixtures** (valid, fenced + trailing commas, Python-style literal, type drift + wrapper, missing required field) for regression tests.

## Why use it?

- **Never silently wrong**: "repair" never means "make something up". A missing `email` stays missing and the item is rejected.
- **Deterministic**: same input, same output, every time. Fixtures are byte-stable.
- **Cheaper than re-prompting**: no second LLM call to fix JSON.
- **Auditable**: every change is logged with its JSON path, for example `coerced_string_to_integer@$.company_size`.

## How to use

1. Paste your **Target JSON Schema** (OpenAI `response_format` / `json_schema` envelopes are unwrapped automatically).
2. Paste raw **LLM outputs** (strings or `{"id", "text"}` objects).
3. Run. Read verdicts in the dataset. Copy `N8N_CODE_NODE.js` from the key-value store into an n8n **Code** node (mode: Run Once for Each Item) right after your AI Agent / LLM node, then add an **IF** node on `heal_status`.
4. Save `REPLAY_FIXTURES` into your test suite to lock behavior.

## Input

| Field | Type | Description |
|---|---|---|
| `schema` | object | Required. Target JSON Schema. |
| `outputs` | array | Raw LLM outputs: strings or `{"id", "text"}`. |
| `coerce_types` | boolean | Unambiguous type / enum drift fixes (default true). |
| `drop_unknown_properties` | boolean | Drop extras when `additionalProperties: false` (default true). |
| `generate_n8n_pack` | boolean | Emit the n8n Code node and 5 fixtures (default true). |
| `n8n_input_field` | string | Item field holding the LLM text in n8n (default `output`). |
| `n8n_on_reject` | `route` / `throw` | Emit `heal_status` for routing, or fail the item. |

```json
{
  "schema": {
    "type": "object",
    "properties": {
      "lead_name": {"type": "string"},
      "email": {"type": "string", "format": "email"},
      "priority": {"type": "string", "enum": ["low", "medium", "high"]},
      "is_qualified": {"type": "boolean"}
    },
    "required": ["lead_name", "email", "priority", "is_qualified"],
    "additionalProperties": false
  },
  "outputs": ["Sure! ```json\n{'lead_name': 'Grace', email: 'grace@example.com', 'priority': 'High', 'is_qualified': 'true',}\n```"]
}
```

## Output

```json
{
  "output_id": "o1",
  "status": "REPAIRED_VALID",
  "healed_json": {"lead_name": "Grace", "email": "grace@example.com", "priority": "high", "is_qualified": true},
  "repairs": ["stripped_markdown_fence", "single_quoted_strings", "unquoted_keys", "removed_trailing_commas",
              "normalized_enum_case@$.priority", "coerced_string_to_boolean@$.is_qualified"],
  "errors": [],
  "missing_required": []
}
```

A rejected item:

```json
{"output_id": "o2", "status": "REJECT_SCHEMA_VIOLATION", "healed_json": null, "missing_required": ["$.email"],
 "errors": [{"path": "$.email", "keyword": "required", "message": "required property missing"}]}
```

In n8n the Code node returns your healed fields plus `heal_status`, `heal_repairs` and `heal_errors` on each item.

## Pricing

Pay-Per-Event:

| Event | Price | When |
|---|---|---|
| `structured_output_heal` | $5 per 1,000 ($0.005 each) | Each LLM output parsed, repaired and validated. |
| `n8n_replay_pack` | $0.25 per run | n8n Code node + 5 replay fixtures generated (turn off with `generate_n8n_pack: false`). |

Once the Code node is in your workflow it runs inside n8n for free; use the Actor for audits, batch backfills, fixture generation and agents.

## MCP and AI agents

Let any MCP-capable agent self-check its structured output through the **Apify MCP server**:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com/?actors=__APIFY_USERNAME__/n8n-structured-output-healer",
      "headers": {"Authorization": "Bearer YOUR_APIFY_TOKEN"}
    }
  }
}
```

Agent pattern: "Before returning JSON, call n8n-structured-output-healer with the schema; if status starts with REJECT, regenerate only the fields in missing_required." This turns schema failures into a precise, cheap retry instead of a blind re-prompt.

## Run locally (free)

```bash
python src/main.py --input fixtures/sample_input.json --n8n healer_node.js --fixtures fixtures.json
```

## FAQ

**Why not just ask the LLM to fix it?** That costs tokens, adds latency and can change values. This engine only performs reversible, logged, unambiguous edits.

**Will it fill defaults for missing fields?** No. Missing required data is a semantic failure and is rejected so a human or the model can supply it.

**Which repairs are considered ambiguous?** Truncated output (max tokens hit), `NaN` / `Infinity`, unquoted string values, leading-zero numbers like `007`, duplicate keys with different values, `"42.5"` for an integer, `"yes"` for a boolean, and multiple possible wrapper keys.

**Does the n8n node need npm packages?** No. It is dependency-free JavaScript and works in n8n Cloud and self-hosted.

**Is the JavaScript identical to the Actor?** It is a line-by-line port; the test suite runs the generated node in Node.js against the Python engine and requires identical statuses, repair logs and outputs.

## Limitations

- Remote `$ref` URLs, `patternProperties`, `dependentSchemas` and `if / then / else` are not evaluated.
- Number-to-string coercion cannot restore leading zeros a model already dropped (for example ZIP codes).
