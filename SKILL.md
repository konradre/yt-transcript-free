---
name: yt-transcript-free
description: Retrieves YouTube video transcripts for summarization and analysis. Use when the user provides a YouTube URL or video ID and wants a transcript, summary, analysis, key points, or breakdown of the video. Handles English priority with foreign fallback, SQLite caching, token-optimized output, and automatic source fallback.
allowed-tools: Bash(python*), Bash(yt-dlp*), Read
---

# YouTube Transcript

Retrieves YouTube video transcripts via a two-layer chain:

1. **Primary:** `youtube-video-summarizer-gpt-ai.p.rapidapi.com/api/v1/get-transcript-v2` (RapidAPI, 100 free calls/month per account)
2. **Fallback:** `yt-dlp` direct-connect (no proxy, stdlib subprocess)

Both sources are free.

## Quick Start

```bash
python scripts/transcript.py "<URL_OR_ID>"
```

Stdlib-only Python (`urllib`, `sqlite3`, `subprocess`) — no venv, no `pip install`. Requires `yt-dlp` binary on `$PATH` for the fallback path (`pip install -U yt-dlp`).

## Setup

1. Get a RapidAPI key from [youtube-video-summarizer-gpt-ai](https://rapidapi.com/rahilkhan224/api/youtube-video-summarizer-gpt-ai) (free tier: 100 calls/month)
2. Copy `.env.example` to `.env` in the skill root
3. Replace `RAPIDAPI_KEY=your_rapidapi_key_here` with the real key

The `RAPIDAPI_KEY` env var takes precedence over `.env` when set before invocation.

**No RAPIDAPI_KEY?** The skill still works — primary is skipped with a warning and yt-dlp fallback runs immediately.

## Workflow

### 1. Retrieve transcript (plain text)

```bash
python scripts/transcript.py "https://www.youtube.com/watch?v=VIDEO_ID"
```

### 2. Sparse timestamps (LLM-token-efficient)

```bash
python scripts/transcript.py "VIDEO_ID" --timestamps
```

`[HH:MM:SS]` markers inserted at most every 30 seconds.

### 3. Metadata only

```bash
python scripts/transcript.py "VIDEO_ID" --info-only
```

Shows: title, available_languages, used_lang_key, source (`rapidapi` or `ytdlp`), cache_hit, segment_count.

### 4. Force a specific source

```bash
# Skip primary, go straight to yt-dlp (useful when RapidAPI quota is exhausted)
python scripts/transcript.py "VIDEO_ID" --source ytdlp

# Use only RapidAPI, fail if it doesn't work
python scripts/transcript.py "VIDEO_ID" --source rapidapi
```

### 5. JSON for piping

```bash
python scripts/transcript.py "VIDEO_ID" --json
```

## CLI Options

| Option | Description |
|--------|-------------|
| `--no-cache` | Bypass the 7-day SQLite cache |
| `--timestamps` | Emit `[HH:MM:SS]` markers every 30s |
| `--json` | Output full result as JSON |
| `--info-only` | Metadata without transcript body |
| `--source rapidapi\|ytdlp` | Force one retrieval path (skip the other) |

## Architecture

| Component | Implementation |
|-----------|----------------|
| Primary | RapidAPI `GET /api/v1/get-transcript-v2` with `x-rapidapi-key` + `x-rapidapi-host` |
| Primary retries | 3× exponential backoff (2s, 4s, 8s) |
| Fallback | `yt-dlp --skip-download --write-sub --write-auto-sub --sub-langs en` direct-connect |
| Fallback broadening | If no English VTT: retry with `--sub-langs "en.*"` (accepts 429 risk) |
| Fallback picker | Manual English → any manual → auto-generated English → any auto |
| Cache | SQLite at `~/.cache/yt-transcript-free/transcripts.db`, 7-day TTL, keyed by video_id, shared across sources |
| Schema version | `CACHE_SCHEMA_VERSION = 2` — bump invalidates older cache entries |
| Language (RapidAPI) | Preference: `en-US` → `en-GB` → `en-AU` → `en` → `en_auto_auto` → `en_auto` → any `en*` → any |
| Segment format (RapidAPI) | `default` (~3-5s) preferred over `custom` (~20-30s) |
| Segment format (yt-dlp) | VTT cues, dedup of consecutive identical text (rolling-caption artifact) |
| Output | Plain text or sparse `[HH:MM:SS]` every 30s |

## Dispatch Logic

```
extract_video_id(url_or_id)
├─ cache hit? → return (cache_hit: true)
├─ RAPIDAPI_KEY set AND --source != ytdlp?
│   └─ try fetch_via_rapidapi
│       ├─ success → cache & return (source: rapidapi)
│       └─ fail → accumulate error, fall through
├─ --source != rapidapi?
│   └─ try fetch_via_ytdlp
│       ├─ success → cache & return (source: ytdlp)
│       └─ fail → accumulate error
└─ no path succeeded → error: ALL_SOURCES_FAILED with joined messages
```

## Error Handling

| Condition | Behavior |
|-----------|----------|
| `RAPIDAPI_KEY` unset/placeholder | Log warning, skip primary, attempt fallback |
| RapidAPI quota exhausted (HTTP 429) | Primary raises, fallback attempted |
| RapidAPI `code != 100000` | Raise with message, fallback attempted |
| yt-dlp not on PATH | Fallback raises `YtdlpError`; if primary also failed, exit 1 with combined error |
| yt-dlp 429 on sub-download | Attempt 1 narrow (`en`) usually succeeds; attempt 2 widens (`en.*`) |
| Both sources fail | JSON error with `error_code: ALL_SOURCES_FAILED` and joined error messages |
| Invalid video URL | Exit 2 on extraction error |

## yt-dlp Freshness

yt-dlp must be kept reasonably current — YouTube changes its internal player API ~quarterly, and older yt-dlp versions can fail with "sign-in required" or subtitle extraction errors. Refresh with:

```bash
pip install -U yt-dlp
```

Skill was verified against `yt-dlp 2025.12.08` on 2026-04-21.

## Provenance

Retrieval logic ported from an n8n HTTP Request workflow that used the same RapidAPI endpoint. Language preference order, segment concatenation, and response schema handling match that reference implementation. The yt-dlp fallback is additive — not part of the original n8n flow.

## Dependencies

- Python 3.9+ (stdlib only)
- `yt-dlp` binary on PATH (for fallback only)
- Network access to `youtube-video-summarizer-gpt-ai.p.rapidapi.com` (primary) and YouTube (fallback)
- Valid RapidAPI subscription — free tier: 100 calls/month
