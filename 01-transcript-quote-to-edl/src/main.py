"""Source-Matched Clip & Quote Verifier -> Premiere / CapCut / Descript EDL.

Deterministic engine: locates LLM-proposed quotes as exact, continuous word spans
inside a timestamped transcript and emits source-true timecodes. Anything that is
paraphrased, spliced from non-adjacent spans, ambiguous or absent is returned as an
ABSTAIN verdict with no timecodes. Offsets are never invented: every timecode comes
straight from the supplied segment or word timestamps.

Runs three ways:
  * Apify Actor:   python -m src            (Apify SDK, Pay-Per-Event charging)
  * CLI:           python src/main.py --input input.json [--out result.json]
  * Library:       from main import run; run({...})
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from typing import Any

ACTOR_NAME = "transcript-quote-to-edl"
VERSION = "1.0.0"
PPE_EVENT = "verified_transcript_export"

VERIFIED = "VERIFIED_EXACT"
ABSTAIN_UNVERIFIED = "ABSTAIN_UNVERIFIED"
ABSTAIN_AMBIGUOUS = "ABSTAIN_AMBIGUOUS"

FILLERS = {"um", "uh", "erm", "uhm", "hmm", "mm", "ah", "er"}
_WORD_RE = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)*")
_TC_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[,.](\d{1,3}))?\s*$")
_CUE_RE = re.compile(
    r"((?:\d+:)?\d{1,2}:\d{1,2}(?:[,.]\d{1,3})?)\s*-->\s*((?:\d+:)?\d{1,2}:\d{1,2}(?:[,.]\d{1,3})?)"
)
_TAG_RE = re.compile(r"<[^>]+>")
_ELLIPSIS_RE = re.compile(r"\.\.\.|…|\[\.\.\.\]")


# --------------------------------------------------------------------------- time
def parse_time(value: Any) -> float:
    """Accept seconds (int/float/numeric str) or HH:MM:SS,mmm / MM:SS.mmm timecodes."""
    if isinstance(value, bool):
        raise ValueError(f"invalid time: {value!r}")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"negative time: {value!r}")
        return float(value)
    s = str(value).strip()
    try:
        f = float(s)
        if f < 0:
            raise ValueError(f"negative time: {value!r}")
        return f
    except ValueError:
        pass
    m = _TC_RE.match(s)
    if not m:
        raise ValueError(f"unparseable time: {value!r}")
    h, mi, se, ms = m.groups()
    millis = int((ms or "0").ljust(3, "0"))
    return int(h or 0) * 3600 + int(mi) * 60 + int(se) + millis / 1000.0


def fmt_tc(seconds: float) -> str:
    """Seconds -> HH:MM:SS,mmm (SRT style)."""
    total_ms = int(round(seconds * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def frames_to_smpte(frames: int, fps: int) -> str:
    """Integer frame count -> HH:MM:SS:FF non-drop-frame timecode."""
    h, rem = divmod(frames, 3600 * fps)
    m, rem = divmod(rem, 60 * fps)
    s, f = divmod(rem, fps)
    return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"


def seconds_to_frames(seconds: float, fps: int, round_up: bool = False) -> int:
    exact = seconds * fps
    if round_up:
        return int(-(-(exact - 1e-6) // 1))
    return int((exact + 1e-6) // 1)


# --------------------------------------------------------------------- transcript
def parse_subtitles(text: str) -> list[dict]:
    """Parse SRT or WebVTT text into [{id, start, end, text}] segments."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip(chr(0xFEFF))
    segments: list[dict] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [ln for ln in block.split("\n") if ln.strip()]
        cue_idx = next((i for i, ln in enumerate(lines) if _CUE_RE.search(ln)), None)
        if cue_idx is None:
            continue
        m = _CUE_RE.search(lines[cue_idx])
        body = " ".join(_TAG_RE.sub("", ln).strip() for ln in lines[cue_idx + 1 :])
        cue_id = lines[cue_idx - 1].strip() if cue_idx >= 1 else str(len(segments) + 1)
        segments.append(
            {"id": cue_id, "start": parse_time(m.group(1)), "end": parse_time(m.group(2)), "text": body}
        )
    return segments


def normalize_text(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).lower()
    return t.replace("’", "'").replace("‘", "'").replace("`", "'")


def tokenize(text: str, ignore_fillers: bool = True) -> list[str]:
    toks = _WORD_RE.findall(normalize_text(text))
    return [t for t in toks if not (ignore_fillers and t in FILLERS)]


def load_segments(inp: dict) -> list[dict]:
    raw = inp.get("segments")
    if isinstance(raw, str) and raw.strip():
        raw = json.loads(raw)
    if not raw:
        sub = inp.get("transcript_text") or inp.get("srt") or inp.get("vtt") or ""
        raw = parse_subtitles(sub) if sub else []
    if not raw:
        raise ValueError("No transcript supplied: provide `segments` or `transcript_text` (SRT/VTT).")
    segs = []
    for i, s in enumerate(raw):
        start, end = parse_time(s["start"]), parse_time(s["end"])
        if end < start:
            raise ValueError(f"segment {i} ends before it starts ({start} > {end})")
        words = None
        if s.get("words"):
            words = [
                {"text": str(w.get("word", w.get("text", ""))), "start": parse_time(w["start"]), "end": parse_time(w["end"])}
                for w in s["words"]
            ]
        segs.append({"index": i, "id": str(s.get("id", i + 1)), "start": start, "end": end,
                     "text": str(s.get("text", "")), "speaker": s.get("speaker"), "words": words})
    return segs


def build_token_stream(segs: list[dict], ignore_fillers: bool) -> list[dict]:
    stream: list[dict] = []
    for seg in segs:
        if seg["words"]:
            for w in seg["words"]:
                for tok in tokenize(w["text"], ignore_fillers):
                    stream.append({"tok": tok, "seg": seg["index"], "ws": w["start"], "we": w["end"]})
        else:
            for tok in tokenize(seg["text"], ignore_fillers):
                stream.append({"tok": tok, "seg": seg["index"], "ws": None, "we": None})
    return stream


# ------------------------------------------------------------------------ matching
def _find_all(stream_toks: list[str], index: dict, q: list[str]) -> list[int]:
    hits = []
    m = len(q)
    for pos in index.get(q[0], ()):
        if stream_toks[pos : pos + m] == q:
            hits.append(pos)
    return hits


def _longest_run_at(stream_toks: list[str], index: dict, q: list[str], i: int) -> tuple[int, int]:
    best_len, best_pos = 0, -1
    for pos in index.get(q[i], ()):
        L = 0
        while i + L < len(q) and pos + L < len(stream_toks) and stream_toks[pos + L] == q[i + L]:
            L += 1
        if L > best_len:
            best_len, best_pos = L, pos
    return best_len, best_pos


def _best_window_overlap(stream_toks: list[str], q: list[str]) -> tuple[float, int]:
    m = len(q)
    if not stream_toks or m == 0:
        return 0.0, -1
    need = Counter(q)
    win: Counter = Counter()
    overlap = 0
    best, best_pos = 0, 0
    for j, t in enumerate(stream_toks):
        if win[t] < need.get(t, 0):
            overlap += 1
        win[t] += 1
        if j >= m:
            old = stream_toks[j - m]
            win[old] -= 1
            if win[old] < need.get(old, 0):
                overlap -= 1
        if overlap > best:
            best, best_pos = overlap, max(0, j - m + 1)
    return best / m, best_pos


def _span_timing(stream: list[dict], segs: list[dict], pos: int, m: int) -> dict:
    first, last = stream[pos], stream[pos + m - 1]
    seg_ids = sorted({stream[k]["seg"] for k in range(pos, pos + m)})
    if first["ws"] is not None and last["we"] is not None:
        start, end, source = first["ws"], last["we"], "word_timestamps"
        coverage = "word_exact"
    else:
        start, end, source = segs[first["seg"]]["start"], segs[last["seg"]]["end"], "segment_boundaries"
        seg_tok_counts = Counter(t["seg"] for t in stream if t["seg"] in seg_ids)
        span_tok_counts = Counter(stream[k]["seg"] for k in range(pos, pos + m))
        coverage = "full_segments" if seg_tok_counts == span_tok_counts else "partial_segments"
    return {
        "start_seconds": round(start, 3),
        "end_seconds": round(end, 3),
        "duration_seconds": round(end - start, 3),
        "start_tc": fmt_tc(start),
        "end_tc": fmt_tc(end),
        "timing_source": source,
        "segment_coverage": coverage,
        "segment_ids": [segs[i]["id"] for i in seg_ids],
        "speakers": sorted({str(segs[i]["speaker"]) for i in seg_ids if segs[i]["speaker"]}),
        "source_text": " ".join(segs[i]["text"].strip() for i in seg_ids),
    }


def verify_quote(quote: dict, stream: list[dict], segs: list[dict], opts: dict) -> dict:
    toks = [t["tok"] for t in stream]
    index: dict[str, list[int]] = defaultdict(list)
    for k, t in enumerate(toks):
        index[t].append(k)
    return _verify(quote, stream, toks, index, segs, opts)


def _verify(quote, stream, toks, index, segs, opts) -> dict:
    text = quote["text"]
    q = tokenize(text, opts["ignore_fillers"])
    rec: dict[str, Any] = {
        "quote_id": quote["id"],
        "quote_text": text,
        "quote_token_count": len(q),
        "verdict": ABSTAIN_UNVERIFIED,
        "reason": None,
        "start_tc": None,
        "end_tc": None,
        "start_seconds": None,
        "end_seconds": None,
        "duration_seconds": None,
        "occurrence_count": 0,
        "contains_ellipsis": bool(_ELLIPSIS_RE.search(text)),
        "fragments": [],
        "closest_source_text": None,
        "closest_overlap_ratio": None,
    }
    if not q:
        rec["reason"] = "EMPTY_QUOTE"
        return rec
    if len(q) < opts["min_words"]:
        rec["reason"] = "TOO_SHORT"
        return rec

    hits = _find_all(toks, index, q)
    rec["occurrence_count"] = len(hits)
    if hits:
        chosen = None
        if len(hits) == 1:
            chosen = hits[0]
        elif quote.get("near_seconds") is not None:
            near = parse_time(quote["near_seconds"])
            chosen = min(hits, key=lambda p: (abs(segs[stream[p]["seg"]]["start"] - near), p))
            rec["disambiguated_by"] = "near_seconds"
        elif opts["ambiguous_policy"] == "first":
            chosen = hits[0]
            rec["disambiguated_by"] = "first_occurrence"
        if chosen is None:
            rec["verdict"] = ABSTAIN_AMBIGUOUS
            rec["reason"] = "MULTIPLE_EXACT_MATCHES"
            rec["candidate_start_tcs"] = [_span_timing(stream, segs, p, len(q))["start_tc"] for p in hits[:20]]
            return rec
        timing = _span_timing(stream, segs, chosen, len(q))
        rec.update({k: v for k, v in timing.items() if k != "source_text"})
        rec["matched_source_text"] = timing["source_text"]
        rec["verdict"] = VERIFIED
        rec["reason"] = "EXACT_CONTINUOUS_SPAN"
        return rec

    # Not continuous. Diagnose without ever emitting top-level timecodes.
    i, covered, frags = 0, 0, []
    while i < len(q):
        L, pos = _longest_run_at(toks, index, q, i)
        if L >= opts["min_fragment_words"]:
            t = _span_timing(stream, segs, pos, L)
            frags.append({"text": " ".join(q[i : i + L]), "word_count": L,
                          "start_tc": t["start_tc"], "end_tc": t["end_tc"], "segment_ids": t["segment_ids"]})
            covered += L
            i += L
        else:
            i += 1
    coverage = covered / len(q)
    ratio, wpos = _best_window_overlap(toks, q)
    rec["closest_overlap_ratio"] = round(ratio, 3)
    if wpos >= 0 and ratio > 0:
        w_segs = sorted({stream[k]["seg"] for k in range(wpos, min(len(stream), wpos + len(q)))})
        rec["closest_source_text"] = " ".join(segs[s]["text"].strip() for s in w_segs)
    if len(frags) >= 2 and coverage >= opts["splice_coverage"]:
        rec["reason"] = "SPLICED_NON_CONTIGUOUS"
        rec["fragments"] = frags
    elif ratio >= opts["paraphrase_overlap"]:
        rec["reason"] = "PARAPHRASED"
        rec["fragments"] = frags
    else:
        rec["reason"] = "NOT_IN_TRANSCRIPT"
    rec["fragment_coverage_ratio"] = round(coverage, 3)
    return rec


# ------------------------------------------------------------------------- exports
def build_csv(records: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Index", "Quote ID", "Name", "Start TC", "End TC", "Start Seconds", "End Seconds",
                "Duration Seconds", "Timing Source", "Segment Coverage", "Segment IDs", "Source Text"])
    n = 0
    for r in records:
        if r["verdict"] != VERIFIED:
            continue
        n += 1
        name = r["quote_text"].strip().replace("\n", " ")
        w.writerow([n, r["quote_id"], name[:80], r["start_tc"], r["end_tc"], r["start_seconds"], r["end_seconds"],
                    r["duration_seconds"], r["timing_source"], r["segment_coverage"], ";".join(r["segment_ids"]),
                    r["matched_source_text"]])
    return buf.getvalue()


def build_cmx3600(records: list[dict], fps: int, title: str, clip_name: str) -> str:
    """CMX3600 EDL. Source in/out widen to whole frames (floor in, ceil out) so no word is clipped;
    record timeline is laid end to end in integer frames, so events never overlap."""
    lines = [f"TITLE: {title}", "FCM: NON-DROP FRAME", ""]
    rec_cursor = 0
    n = 0
    for r in records:
        if r["verdict"] != VERIFIED:
            continue
        n += 1
        src_in = seconds_to_frames(r["start_seconds"], fps)
        src_out = max(src_in + 1, seconds_to_frames(r["end_seconds"], fps, round_up=True))
        dur = src_out - src_in
        lines.append(
            f"{n:03d}  AX       AA/V  C        {frames_to_smpte(src_in, fps)} {frames_to_smpte(src_out, fps)} "
            f"{frames_to_smpte(rec_cursor, fps)} {frames_to_smpte(rec_cursor + dur, fps)}"
        )
        lines.append(f"* FROM CLIP NAME: {clip_name}")
        comment = re.sub(r"\s+", " ", r["quote_text"]).strip()[:200]
        lines.append(f"* COMMENT: [{r['quote_id']}] {comment}")
        lines.append("")
        rec_cursor += dur
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- run
DEFAULTS = {
    "min_words": 3,
    "min_fragment_words": 3,
    "splice_coverage": 0.8,
    "paraphrase_overlap": 0.5,
    "ignore_fillers": True,
    "ambiguous_policy": "abstain",
    "fps": 30,
    "edl_title": "Verified Quotes",
    "source_clip_name": "SOURCE",
}


def _load_quotes(inp: dict) -> list[dict]:
    raw = inp.get("quotes") or []
    if isinstance(raw, str):
        raw = json.loads(raw) if raw.strip().startswith("[") else [ln for ln in raw.split("\n") if ln.strip()]
    out = []
    for i, q in enumerate(raw):
        if isinstance(q, str):
            out.append({"id": f"q{i + 1}", "text": q})
        else:
            out.append({"id": str(q.get("id", f"q{i + 1}")), "text": str(q.get("text", q.get("quote", ""))),
                        "near_seconds": q.get("near_seconds")})
    if not out:
        raise ValueError("No quotes supplied: provide `quotes` as strings or {id, text} objects.")
    return out


def run(inp: dict) -> dict:
    opts = {**DEFAULTS, **{k: v for k, v in inp.items() if k in DEFAULTS and v is not None}}
    opts["fps"] = int(opts["fps"])
    if opts["fps"] <= 0:
        raise ValueError("fps must be positive")
    if opts["ambiguous_policy"] not in ("abstain", "first"):
        raise ValueError("ambiguous_policy must be 'abstain' or 'first'")
    segs = load_segments(inp)
    quotes = _load_quotes(inp)
    stream = build_token_stream(segs, opts["ignore_fillers"])
    toks = [t["tok"] for t in stream]
    index: dict[str, list[int]] = defaultdict(list)
    for k, t in enumerate(toks):
        index[t].append(k)
    records = [_verify(q, stream, toks, index, segs, opts) for q in quotes]
    verified = [r for r in records if r["verdict"] == VERIFIED]
    reasons = Counter(r["reason"] for r in records if r["verdict"] != VERIFIED)
    summary = {
        "actor": ACTOR_NAME,
        "version": VERSION,
        "segments": len(segs),
        "transcript_tokens": len(stream),
        "quotes_total": len(records),
        "verified": len(verified),
        "abstained": len(records) - len(verified),
        "abstain_reasons": dict(sorted(reasons.items())),
        "fps": opts["fps"],
        "chargeable_events": {PPE_EVENT: 1 if verified else 0},
    }
    return {
        "records": records,
        "summary": summary,
        "edl_csv": build_csv(records),
        "edl_cmx3600": build_cmx3600(records, opts["fps"], opts["edl_title"], opts["source_clip_name"]),
    }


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


# --------------------------------------------------------------------------- apify
async def apify_main() -> None:
    from apify import Actor

    async with Actor:
        inp = await Actor.get_input() or {}
        try:
            result = run(inp)
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            await Actor.fail(status_message=f"Invalid input: {e}")
            return

        async def publish() -> None:
            await Actor.push_data(result["records"])
            await Actor.set_value("EDL.csv", result["edl_csv"], content_type="text/csv")
            await Actor.set_value("EDL.edl", result["edl_cmx3600"], content_type="text/plain")

        if result["summary"]["verified"]:  # the export is the paid deliverable: charge first, then hand it over
            try:
                paid = await charge_before_push(Actor, PPE_EVENT, 1)
            except ChargeError as e:
                await Actor.fail(status_message=str(e))
                return
            if paid < 1:
                await Actor.fail(status_message="Max total charge is below the $0.50 verified export price; raise the run's max charge.")
                return
            await deliver_paid(Actor, PPE_EVENT, 1, publish, {"records": result["records"]})
        else:
            await publish()  # every quote abstained: the export is free
        await Actor.set_value("SUMMARY", result["summary"])
        s = result["summary"]
        await Actor.set_status_message(f"{s['verified']}/{s['quotes_total']} quotes verified; {s['abstained']} abstained")


def cli_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--input", required=True, help="Path to input JSON (same shape as the Actor input)")
    ap.add_argument("--out", help="Write full result JSON here (default: stdout)")
    ap.add_argument("--csv", help="Also write the CSV EDL here")
    ap.add_argument("--edl", help="Also write the CMX3600 EDL here")
    a = ap.parse_args(argv)
    with open(a.input, encoding="utf-8") as fh:
        result = run(json.load(fh))
    if a.csv:
        open(a.csv, "w", encoding="utf-8").write(result["edl_csv"])
    if a.edl:
        open(a.edl, "w", encoding="utf-8").write(result["edl_cmx3600"])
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
