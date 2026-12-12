# Transcript Quote Verifier to EDL: Premiere, CapCut, Descript, DaVinci Resolve

Turn LLM-picked quotes into **source-true clip timecodes** and a ready-to-import **Edit Decision List (CMX3600 EDL + CSV)**. Paste a timestamped transcript (SRT, WebVTT, or Whisper / Deepgram / AssemblyAI JSON segments) plus the quotes your AI suggested. Every quote that exists as an exact, continuous span gets real `start_tc` / `end_tc` from your transcript. Every quote that was **paraphrased, spliced from different moments, or hallucinated** is flagged `ABSTAIN_UNVERIFIED` and gets **no timecode at all**. Offsets are never invented.

Built for podcast clippers, video editors, social media teams, newsrooms, documentary producers and AI agents that cut shorts, reels and TikToks from long-form video.

## What does Transcript Quote Verifier to EDL do?

LLMs are great at finding "the best 30 seconds" and terrible at quoting them back verbatim. They smooth grammar, drop filler words, merge two sentences from different minutes, or invent a punchier line the guest never said. If that text goes straight into a caption or a clip, you publish a misquote.

This Actor is the deterministic verification step between the LLM and your timeline:

1. **Tokenizes** the transcript and each quote (case, punctuation, curly apostrophes and filler words like um / uh are normalized on both sides).
2. **Locates exact continuous word spans**, across cue / segment boundaries when needed.
3. **Emits timecodes only from your input**: segment boundaries, or word-level timestamps when you provide them (word-exact cuts).
4. **Diagnoses failures** without guessing: `SPLICED_NON_CONTIGUOUS` (lists the real fragments and where they are), `PARAPHRASED` (shows the closest real passage for a human to re-pick), `NOT_IN_TRANSCRIPT` (hallucinated), `TOO_SHORT`, or `ABSTAIN_AMBIGUOUS` when the phrase occurs more than once.
5. **Exports** a CMX3600 EDL (imports into Adobe Premiere Pro, DaVinci Resolve, Avid, Final Cut via XML converters) and a CSV clip list (CapCut, Descript, Google Sheets, Airtable).

## Why use it?

- **Zero misquotes**: a quote either matches your transcript word for word or it is held back.
- **No invented offsets**: abstained quotes carry `null` timecodes, always. A unit test asserts every emitted timecode is a timestamp from your input.
- **Deterministic and cheap**: no LLM calls, no audio processing, runs in seconds on thousands of quotes.
- **Agent friendly**: strict JSON verdicts an AI agent can branch on (`VERIFIED_EXACT` vs `ABSTAIN_*`).

## How to use

1. Paste your SRT / VTT into **Transcript**, or JSON segments into **Transcript segments**.
2. Paste the LLM's proposed quotes into **Quotes to verify** (plain strings or `{"id", "text", "near_seconds"}` objects).
3. Set **Timeline frame rate** and **Source clip name** for the EDL.
4. Run. Download the dataset (JSON / CSV / Excel) and the `EDL.edl`, `EDL.csv` files from the key-value store.

## Input

| Field | Type | Description |
|---|---|---|
| `transcript_text` | string | SRT or WebVTT transcript. |
| `segments` | array | Alternative: `[{"start": 1.0, "end": 4.5, "text": "...", "speaker": "A", "words": [{"word": "Hi", "start": 1.0, "end": 1.2}]}]`. Seconds or `HH:MM:SS,mmm`. |
| `quotes` | array | Required. Strings or `{"id": "hook", "text": "...", "near_seconds": 120}`. |
| `min_words` | integer | Minimum words per quote (default 3). |
| `ambiguous_policy` | `abstain` / `first` | What to do when a phrase occurs more than once (default `abstain`). `near_seconds` on a quote always disambiguates. |
| `ignore_fillers` | boolean | Ignore um, uh, erm, hmm on both sides (default true). |
| `fps` | integer | EDL frame rate, non-drop-frame (default 30). |
| `source_clip_name`, `edl_title` | string | Written into the EDL. |

```json
{
  "transcript_text": "1\n00:00:04,500 --> 00:00:09,200\nUm, the biggest mistake founders make is charging too little for too long.\n",
  "quotes": [
    {"id": "hook", "text": "The biggest mistake founders make is charging too little for too long."},
    {"id": "fake", "text": "Pricing is the only growth lever that matters."}
  ],
  "fps": 30,
  "source_clip_name": "episode_042.mp4"
}
```

## Output

One dataset item per quote:

```json
{
  "quote_id": "hook",
  "verdict": "VERIFIED_EXACT",
  "reason": "EXACT_CONTINUOUS_SPAN",
  "start_tc": "00:00:04,500",
  "end_tc": "00:00:09,200",
  "start_seconds": 4.5,
  "end_seconds": 9.2,
  "duration_seconds": 4.7,
  "timing_source": "segment_boundaries",
  "segment_coverage": "full_segments",
  "segment_ids": ["2"],
  "matched_source_text": "Um, the biggest mistake founders make is charging too little for too long."
}
```

```json
{
  "quote_id": "fake",
  "verdict": "ABSTAIN_UNVERIFIED",
  "reason": "NOT_IN_TRANSCRIPT",
  "start_tc": null,
  "end_tc": null,
  "closest_overlap_ratio": 0.3,
  "closest_source_text": "..."
}
```

`timing_source` is `word_timestamps` (word-exact) when you pass word timings, otherwise `segment_boundaries` with `segment_coverage` telling you whether the quote fills whole cues or sits inside a longer cue (trim by eye).

Key-value store: `EDL.edl` (CMX3600), `EDL.csv` (clip list), `SUMMARY` (counts per verdict and reason).

## Pricing

Pay-Per-Event, you pay only for results:

| Event | Price | When |
|---|---|---|
| `verified_transcript_export` | $0.50 | Once per run, only if at least one quote is `VERIFIED_EXACT`. |

A run where every quote abstains costs nothing beyond the tiny platform start fee. Verifying 50 quotes against a 2 hour podcast is still one $0.50 export.

## MCP and AI agents

This Actor is designed to be called by AI agents through the **Apify MCP server**. Add it to Claude Desktop, Claude Code, Cursor, VS Code or any MCP client:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com/?actors=__APIFY_USERNAME__/transcript-quote-to-edl",
      "headers": {"Authorization": "Bearer YOUR_APIFY_TOKEN"}
    }
  }
}
```

Agent recipe: "Find the 5 best quotes in this transcript, then call transcript-quote-to-edl to verify them; only use quotes with verdict VERIFIED_EXACT, and re-pick from closest_source_text for PARAPHRASED ones." The strict verdict enum makes this a reliable guardrail against misquotes in agentic video pipelines.

Also callable from n8n, Make, Zapier, the Apify API (`POST /v2/acts/__APIFY_USERNAME__~transcript-quote-to-edl/run-sync-get-dataset-items`) and the Python / JavaScript clients.

## Run locally (free)

```bash
python src/main.py --input fixtures/sample_input.json --edl quotes.edl --csv quotes.csv
```

The engine is pure Python standard library; the Apify SDK is only used on the platform.

## FAQ

**Does it transcribe audio?** No. Bring any transcript (Whisper, Descript, YouTube captions, Rev, Otter). This keeps it fast, cheap and private.

**Why did a real quote abstain?** Most often the LLM changed a word, merged two sentences (`SPLICED_NON_CONTIGUOUS`, with the real fragments listed) or the phrase is repeated (`ABSTAIN_AMBIGUOUS`; add `near_seconds`).

**Are timecodes frame accurate?** With word timestamps, cuts are word-exact. With cue-level transcripts, cuts snap to the cue boundaries that contain the quote; the EDL widens source in/out to whole frames so no word is clipped.

**Which editors import the EDL?** CMX3600 imports into Premiere Pro, DaVinci Resolve and Avid. Use the CSV for CapCut, Descript and spreadsheets.

**Is my transcript stored?** Only in your own Apify run storage, under your retention settings.

## Limitations

- Matching is word-level and language-agnostic for Latin scripts; CJK transcripts without spaces need word-segmented input.
- Drop-frame timecode is not emitted; use non-drop-frame timelines or convert in your NLE.
