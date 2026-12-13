#!/usr/bin/env bash
# Publish all 6 Pay-Per-Event Actors to Apify in one command.
#
#   ./publish_all_apify.sh                       # test gate, then push all 6
#   ./publish_all_apify.sh 02-ats-jobs-unified-feed   # push a subset
#   DRY_RUN=1 ./publish_all_apify.sh             # stage builds + print plan, no push
#   SKIP_TESTS=1 ./publish_all_apify.sh          # skip the pytest gate (not recommended)
#
# Auth: run `apify login` once, or export APIFY_TOKEN (used non-interactively).
# Username: auto-detected from `apify info`, or set APIFY_USERNAME. It replaces the
# __APIFY_USERNAME__ token in each README (MCP URLs) inside a staged copy; sources stay untouched.
# Extra flags for `apify push` (for example --wait-for-finish=600): APIFY_PUSH_FLAGS.
set -euo pipefail

FLEET_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$FLEET_DIR"

ALL_ACTORS=(
  01-transcript-quote-to-edl
  02-ats-jobs-unified-feed
  03-sec-edgar-filing-diff
  04-fda-nhtsa-recall-sentinel
  05-n8n-structured-output-healer
  06-chatgpt-shopping-ucp-audit
)
if [ "$#" -gt 0 ]; then ACTORS=("$@"); else ACTORS=("${ALL_ACTORS[@]}"); fi

DRY_RUN="${DRY_RUN:-0}"
log() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

for a in "${ACTORS[@]}"; do
  [ -f "$a/.actor/actor.json" ] || die "unknown actor dir: $a"
done

# ---- 0. PPE config gate (fail fast, before tests, auth or any push) --------------------
# Validates all 7 Pay-Per-Event definitions across the whole fleet, even for a subset push.
log "Validating Pay-Per-Event definitions"
python3 "$FLEET_DIR/scripts/validate_ppe.py" --root "$FLEET_DIR" || die "PPE validation failed; fix .actor/pay_per_event.json before deploying"

# ---- 1. test gate --------------------------------------------------------------------
if [ "${SKIP_TESTS:-0}" != "1" ]; then
  log "Running test suite (gate)"
  PYTEST="$FLEET_DIR/../bet_a_verifiedfix/.venv/bin/pytest"
  if [ -x "$PYTEST" ]; then "$PYTEST" -q tests/; else python3 -m pytest -q tests/; fi
fi

# ---- 2. CLI + auth -------------------------------------------------------------------
if [ "$DRY_RUN" != "1" ]; then
  command -v apify >/dev/null 2>&1 || die "Apify CLI not found. Install: npm install -g apify-cli"
  # The CLI reads APIFY_TOKEN from the environment directly; never pass the token as an argument (ps / history leak).
  apify info >/dev/null 2>&1 || die "Not logged in. Run: apify login (or export APIFY_TOKEN)"
fi

USERNAME="${APIFY_USERNAME:-}"
if [ -z "$USERNAME" ] && [ "$DRY_RUN" != "1" ]; then
  USERNAME="$(apify info 2>/dev/null | sed -n 's/.*[Uu]sername:[[:space:]]*\([A-Za-z0-9._-]*\).*/\1/p' | head -n1)"
fi
[ -n "$USERNAME" ] || USERNAME="YOUR_APIFY_USERNAME"
log "Publishing as: $USERNAME"

# ---- 3. stage + push -----------------------------------------------------------------
STAGE_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/apify_fleet.XXXXXX")"
trap 'rm -rf "$STAGE_ROOT"' EXIT

for a in "${ACTORS[@]}"; do
  name="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["name"])' "$a/.actor/actor.json")"
  stage="$STAGE_ROOT/$a"
  log "[$a] staging build context for actor '$name'"
  mkdir -p "$stage"
  (cd "$a" && tar --exclude='__pycache__' --exclude='*.pyc' --exclude='storage' -cf - .) | (cd "$stage" && tar -xf -)
  python3 - "$stage/README.md" "$USERNAME" <<'PY'
import sys
path, user = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read().replace("__APIFY_USERNAME__", user)
open(path, "w", encoding="utf-8").write(text)
PY
  python3 -m py_compile "$stage/src/main.py"
  if command -v apify >/dev/null 2>&1; then
    apify validate-schema "$stage/.actor/input_schema.json"
  elif [ "$DRY_RUN" = "1" ]; then
    # DRY_RUN without the Apify CLI: structural check only (a real push always requires the CLI, see step 2).
    echo "DRY_RUN: apify CLI not installed; structural input_schema check only"
    python3 - "$stage/.actor/input_schema.json" <<'PYIN'
import json, sys
s = json.load(open(sys.argv[1], encoding="utf-8"))
assert s.get("schemaVersion") == 1 and s.get("type") == "object" and s.get("title"), "invalid input_schema header"
assert isinstance(s.get("properties"), dict) and s["properties"], "input_schema has no properties"
for k, p in s["properties"].items():
    assert p.get("title") and p.get("type") and p.get("description"), f"invalid input prop {k}"
for r in s.get("required", []):
    assert r in s["properties"], f"required field {r} is not a property"
PYIN
  else
    die "Apify CLI not found. Install: npm install -g apify-cli"
  fi
  python3 - "$stage/.actor/output_schema.json" <<'PYOUT'
import json, sys
s = json.load(open(sys.argv[1], encoding="utf-8"))
assert s.get("actorOutputSchemaVersion") == 1 and s.get("title") and isinstance(s.get("properties"), dict) and s["properties"], "invalid output_schema"
for k, v in s["properties"].items():
    assert v.get("type") == "string" and v.get("title") and "{{" in v.get("template", ""), f"invalid output prop {k}"
PYOUT

  if [ "$DRY_RUN" = "1" ]; then
    echo "DRY_RUN: would run 'apify push ${APIFY_PUSH_FLAGS:-}' in $stage"
  else
    # shellcheck disable=SC2086
    (cd "$stage" && apify push ${APIFY_PUSH_FLAGS:-})
  fi
done

# ---- 4. monetization checklist ---------------------------------------------------------
log "Pay-Per-Event pricing to set in Apify Console > Actor > Publication > Monetization"
echo "  This script does not configure live monetization. Until these prices are live in the Console the"
echo "  Actors run unmonetized: charge_before_push bills nothing then, so verify pricing before announcing."
for a in "${ACTORS[@]}"; do
  python3 - "$a" <<'PY'
import json, sys
d = sys.argv[1]
name = json.load(open(f"{d}/.actor/actor.json"))["name"]
for ev, spec in json.load(open(f"{d}/.actor/pay_per_event.json")).items():
    print(f"  {name:32s} {ev:30s} ${spec['eventPriceUsd']:<8} {spec['eventTitle']}")
PY
done
log "Done. Store URLs: https://apify.com/$USERNAME/<actor-name>  MCP: https://mcp.apify.com?tools=$USERNAME/<actor-name>"
