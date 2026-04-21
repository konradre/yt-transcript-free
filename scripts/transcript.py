#!/usr/bin/env python3
"""
YouTube Transcript Retrieval — free-tier chain

Primary:  youtube-video-summarizer-gpt-ai.p.rapidapi.com/api/v1/get-transcript-v2
          (RapidAPI, 100 free calls/month)
Fallback: yt-dlp direct-connect (no proxy)
Cache:    SQLite, 7-day TTL, shared across both sources
Output:   plain text (default) or sparse [HH:MM:SS] timestamps every 30s

Stdlib-only Python (urllib, sqlite3, subprocess). No venv, no pip install.
Requires `yt-dlp` binary on PATH for the fallback path.
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# === CONFIGURATION ===
API_HOST = "youtube-video-summarizer-gpt-ai.p.rapidapi.com"
API_URL = f"https://{API_HOST}/api/v1/get-transcript-v2"

CACHE_DIR = Path.home() / ".cache" / "yt-transcript-free"
CACHE_DB = CACHE_DIR / "transcripts.db"
CACHE_TTL_DAYS = 7
CACHE_SCHEMA_VERSION = 2  # bump if payload shape changes

LANG_PREFERENCE = ["en-US", "en-GB", "en-AU", "en", "en_auto_auto", "en_auto"]

REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
RETRY_BACKOFF = [2, 4, 8]
USER_AGENT = "yt-transcript-free/1.0 (+https://rapidapi.com)"
# HTTP statuses that indicate permanent failure — skip retries, fall through to fallback.
# 401 invalid key, 402 quota exhausted, 403 forbidden/blocked.
NON_RETRIABLE_HTTP = frozenset({401, 402, 403})

YTDLP_TIMEOUT = 60
YTDLP_SOCKET_TIMEOUT = 30

TIMESTAMP_INTERVAL = 30  # sparse-timestamp cadence


# === ENV / .env LOADING ===
def load_dotenv(skill_root: Path) -> None:
    envfile = skill_root / ".env"
    if not envfile.exists():
        return
    for line in envfile.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)


def get_api_key() -> Optional[str]:
    """Return RAPIDAPI_KEY, or None if unset/placeholder."""
    key = os.environ.get("RAPIDAPI_KEY", "").strip()
    if not key or key == "your_rapidapi_key_here":
        return None
    return key


# === VIDEO ID EXTRACTION ===
def extract_video_id(url_or_id: str) -> str:
    s = url_or_id.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    if "youtube.com/watch?v=" in s:
        return s.split("v=", 1)[1].split("&", 1)[0]
    if "youtu.be/" in s:
        return s.split("youtu.be/", 1)[1].split("?", 1)[0].split("&", 1)[0]
    if "youtube.com/shorts/" in s:
        return s.split("shorts/", 1)[1].split("?", 1)[0].split("&", 1)[0]
    raise ValueError(f"Could not extract video ID from: {url_or_id}")


# === CACHE ===
def init_cache() -> sqlite3.Connection:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CACHE_DB)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS transcripts (
            video_id TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL,
            payload TEXT NOT NULL,
            source TEXT NOT NULL,
            fetched_at INTEGER NOT NULL
        )"""
    )
    conn.commit()
    return conn


def cache_get(conn: sqlite3.Connection, video_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT schema_version, payload, fetched_at FROM transcripts WHERE video_id = ?",
        (video_id,),
    ).fetchone()
    if not row:
        return None
    schema_version, payload_json, fetched_at = row
    if schema_version != CACHE_SCHEMA_VERSION:
        return None
    if time.time() - fetched_at > CACHE_TTL_DAYS * 86400:
        return None
    return json.loads(payload_json)


def cache_set(conn: sqlite3.Connection, video_id: str, result: Dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO transcripts "
        "(video_id, schema_version, payload, source, fetched_at) VALUES (?, ?, ?, ?, ?)",
        (
            video_id,
            CACHE_SCHEMA_VERSION,
            json.dumps(result),
            result.get("source", "unknown"),
            int(time.time()),
        ),
    )
    conn.commit()


# === RAPIDAPI FETCHER ===
class RapidApiError(Exception):
    def __init__(self, code: Any, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


def _http_get_rapidapi(video_id: str, api_key: str) -> Dict[str, Any]:
    params = urllib.parse.urlencode({"video_id": video_id, "platform": "youtube"})
    url = f"{API_URL}?{params}"
    headers = {
        "x-rapidapi-host": API_HOST,
        "x-rapidapi-key": api_key,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,  # RapidAPI edge 403s default Python-urllib UA
    }
    last_err: Optional[Exception] = None
    for attempt in range(MAX_RETRIES):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in NON_RETRIABLE_HTTP:
                raise RuntimeError(
                    f"RapidAPI HTTP {e.code} ({e.reason}) — permanent failure, not retrying"
                ) from e
            last_err = e
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_BACKOFF[attempt])
        except Exception as e:
            last_err = e
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_BACKOFF[attempt])
    raise RuntimeError(f"RapidAPI request failed after {MAX_RETRIES} retries: {last_err}")


def _pick_rapidapi_track(
    transcripts: Dict[str, Any],
) -> Tuple[Optional[str], Optional[List[Dict[str, Any]]], str]:
    for k in LANG_PREFERENCE:
        tr = transcripts.get(k)
        if isinstance(tr, dict) and isinstance(tr.get("default"), list):
            return k, tr["default"], "default"
    for k, tr in transcripts.items():
        if k.lower().startswith("en") and isinstance(tr, dict) and isinstance(tr.get("default"), list):
            return k, tr["default"], "default"
    for k, tr in transcripts.items():
        if isinstance(tr, dict) and isinstance(tr.get("default"), list):
            return k, tr["default"], "default"
    for k in LANG_PREFERENCE:
        tr = transcripts.get(k)
        if isinstance(tr, dict) and isinstance(tr.get("custom"), list):
            return k, tr["custom"], "custom"
    for k, tr in transcripts.items():
        if isinstance(tr, dict) and isinstance(tr.get("custom"), list):
            return k, tr["custom"], "custom"
    return None, None, "default"


def fetch_via_rapidapi(video_id: str, api_key: str) -> Dict[str, Any]:
    """Returns normalized intermediate shape, or raises RapidApiError/RuntimeError."""
    raw = _http_get_rapidapi(video_id, api_key)
    code = raw.get("code")
    if code != 100000:
        raise RapidApiError(code, raw.get("message") or "unknown RapidAPI error")
    data = raw.get("data") or {}
    transcripts = data.get("transcripts") or {}
    lang_key, segments, track_fmt = _pick_rapidapi_track(transcripts)
    if not segments:
        raise RapidApiError("NO_TRANSCRIPT", f"No usable track; available={list(transcripts.keys())}")
    avail = data.get("language_code") or []
    return {
        "video_id": video_id,
        "video_title": (data.get("videoInfo") or {}).get("title"),
        "available_languages": [item.get("code") for item in avail if isinstance(item, dict)],
        "used_lang_key": lang_key,
        "used_format": track_fmt,
        "segments": segments,
        "source": "rapidapi",
    }


# === YT-DLP FALLBACK ===
class YtdlpError(Exception):
    pass


_VTT_TIMESTAMP_RE = re.compile(
    r"(?P<s>\d{1,2}:\d{2}:\d{2})[.,]\d+\s*-->\s*(?P<e>\d{1,2}:\d{2}:\d{2})"
)


def _parse_vtt(path: Path) -> List[Dict[str, str]]:
    """
    Parse WebVTT → [{start, end, text}, ...] in the same shape as RapidAPI segments.
    Deduplicates consecutive cues with identical text (common in auto-captions'
    rolling-caption style).
    """
    content = path.read_text(encoding="utf-8", errors="replace")
    segments: List[Dict[str, str]] = []
    last_text = ""
    for block in re.split(r"\n\n+", content):
        lines = block.strip().splitlines()
        if not lines:
            continue
        ts_line = next((ln for ln in lines if "-->" in ln), None)
        if not ts_line:
            continue
        m = _VTT_TIMESTAMP_RE.search(ts_line)
        if not m:
            continue
        start, end = m.group("s"), m.group("e")
        ts_idx = lines.index(ts_line)
        text_lines = lines[ts_idx + 1 :]
        cleaned: List[str] = []
        for ln in text_lines:
            # strip WebVTT cue tags <c>, <00:00:01.000>, <c.color>, etc.
            ln = re.sub(r"<[^>]+>", "", ln)
            ln = ln.strip()
            if ln and not ln.startswith("NOTE") and not ln.startswith("STYLE"):
                cleaned.append(ln)
        text = " ".join(cleaned).strip()
        if not text or text == last_text:
            continue
        segments.append({"start": start, "end": end, "text": text})
        last_text = text
    return segments


def _ytdlp_run(video_id: str, sub_langs: str, workdir: Path) -> None:
    """Invoke yt-dlp to download only captions to workdir. Raises YtdlpError on failure."""
    if not shutil.which("yt-dlp"):
        raise YtdlpError("yt-dlp binary not found on PATH — install with `pip install -U yt-dlp`")
    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [
        "yt-dlp",
        "--write-sub",
        "--write-auto-sub",
        "--sub-langs", sub_langs,
        "--sub-format", "vtt/best",
        "--skip-download",
        "--no-warnings",
        "--no-progress",
        "--socket-timeout", str(YTDLP_SOCKET_TIMEOUT),
        "-o", str(workdir / "%(id)s.%(ext)s"),
        url,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=YTDLP_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise YtdlpError(f"yt-dlp timed out after {YTDLP_TIMEOUT}s")
    # yt-dlp returns non-zero on subtitle-partial failures; trust file presence over exit code
    if proc.returncode != 0 and not list(workdir.glob(f"{video_id}*.vtt")):
        stderr_tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise YtdlpError(f"yt-dlp exit {proc.returncode}: {' | '.join(stderr_tail)}")


def _pick_vtt_file(video_id: str, workdir: Path) -> Tuple[Optional[Path], Optional[str]]:
    """
    Pick the best VTT among files yt-dlp produced.

    Priority:
      1. Manual English: {id}.en.vtt, {id}.en-US.vtt, {id}.en-GB.vtt, ...
      2. Any manual: {id}.<lang>.vtt where <lang> does NOT contain '-orig'
      3. Auto-generated English: {id}.en*-orig.vtt
      4. Any auto-generated: {id}*-orig.vtt
    Returns (path, lang_key) or (None, None).
    """
    files = sorted(workdir.glob(f"{video_id}*.vtt"))
    if not files:
        return None, None

    def lang_of(p: Path) -> str:
        # filename: <id>.<lang>.vtt
        stem = p.stem  # <id>.<lang>
        return stem[len(video_id) + 1 :] if stem.startswith(video_id + ".") else stem

    manual_en: List[Path] = []
    manual_any: List[Path] = []
    auto_en: List[Path] = []
    auto_any: List[Path] = []
    for f in files:
        lang = lang_of(f)
        is_auto = "-orig" in lang or lang.endswith(".orig")
        is_en = lang.lower().startswith("en")
        if is_auto and is_en:
            auto_en.append(f)
        elif is_auto:
            auto_any.append(f)
        elif is_en:
            manual_en.append(f)
        else:
            manual_any.append(f)

    for bucket in (manual_en, manual_any, auto_en, auto_any):
        for f in bucket:
            return f, lang_of(f)
    return None, None


def fetch_via_ytdlp(video_id: str) -> Dict[str, Any]:
    """
    Free fallback using yt-dlp direct-connect (no proxy).
    Narrow sub-lang request ('en') to avoid 429 on rolling variant downloads.
    Returns the normalized intermediate shape or raises YtdlpError.
    """
    with tempfile.TemporaryDirectory(prefix="yt-alt-") as td:
        workdir = Path(td)

        # Attempt 1: minimal request — most likely to stay under rate limit
        try:
            _ytdlp_run(video_id, "en", workdir)
        except YtdlpError:
            pass  # fall through to wider attempt

        vtt_path, lang = _pick_vtt_file(video_id, workdir)

        # Attempt 2: widen to en.* variants if nothing usable yet
        if not vtt_path:
            try:
                _ytdlp_run(video_id, "en.*", workdir)
            except YtdlpError:
                pass
            vtt_path, lang = _pick_vtt_file(video_id, workdir)

        if not vtt_path:
            raise YtdlpError(f"yt-dlp produced no usable VTT for {video_id}")

        segments = _parse_vtt(vtt_path)
        if not segments:
            raise YtdlpError(f"VTT at {vtt_path.name} parsed to zero segments")

        return {
            "video_id": video_id,
            "video_title": None,  # yt-dlp path doesn't fetch full video metadata
            "available_languages": None,  # not reliably discoverable without extra player API call
            "used_lang_key": lang,
            "used_format": "vtt",
            "segments": segments,
            "source": "ytdlp",
        }


# === FORMATTING ===
def _hms_to_seconds(hms: str) -> int:
    parts = [int(p) for p in hms.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[-3] * 3600 + parts[-2] * 60 + parts[-1]


def format_plain(segments: List[Dict[str, Any]]) -> str:
    out = [(seg.get("text") or "").strip() for seg in segments]
    return re.sub(r"\s+", " ", " ".join(t for t in out if t)).strip()


def format_sparse(segments: List[Dict[str, Any]], interval: int = TIMESTAMP_INTERVAL) -> str:
    lines: List[str] = []
    buf: List[str] = []
    next_stamp = 0
    last_emitted = -1
    for seg in segments:
        t = (seg.get("text") or "").strip()
        if not t:
            continue
        start_s = _hms_to_seconds(str(seg.get("start", "00:00:00")))
        if start_s >= next_stamp and last_emitted != start_s:
            if buf:
                lines.append(" ".join(buf))
                buf = []
            hh, rem = divmod(start_s, 3600)
            mm, ss = divmod(rem, 60)
            lines.append(f"[{hh:02d}:{mm:02d}:{ss:02d}]")
            next_stamp = start_s + interval
            last_emitted = start_s
        buf.append(t)
    if buf:
        lines.append(" ".join(buf))
    return "\n".join(lines).strip()


# === ORCHESTRATION ===
def get_transcript(
    url_or_id: str,
    *,
    api_key: Optional[str],
    use_cache: bool = True,
    fmt: str = "plain",
    skip_primary: bool = False,
    skip_fallback: bool = False,
) -> Dict[str, Any]:
    video_id = extract_video_id(url_or_id)
    conn = init_cache() if use_cache else None

    cached = cache_get(conn, video_id) if conn is not None else None
    result: Optional[Dict[str, Any]] = cached

    errors: List[str] = []

    # Primary: RapidAPI
    if result is None and not skip_primary:
        if api_key is None:
            errors.append("rapidapi: RAPIDAPI_KEY not set; skipping primary")
        else:
            try:
                result = fetch_via_rapidapi(video_id, api_key)
            except (RapidApiError, RuntimeError) as e:
                errors.append(f"rapidapi: {e}")

    # Fallback: yt-dlp direct-connect
    if result is None and not skip_fallback:
        try:
            result = fetch_via_ytdlp(video_id)
        except YtdlpError as e:
            errors.append(f"ytdlp: {e}")

    if result is None:
        return {
            "video_id": video_id,
            "error": True,
            "error_code": "ALL_SOURCES_FAILED",
            "error_message": " ; ".join(errors) or "No retrieval path succeeded",
        }

    if conn is not None and cached is None:
        cache_set(conn, video_id, result)

    segments = result.get("segments") or []
    text = format_sparse(segments) if fmt == "timestamps" else format_plain(segments)
    out = {k: v for k, v in result.items() if k != "segments"}
    out["segment_count"] = len(segments)
    out["transcript"] = text
    out["error"] = False
    out["cache_hit"] = cached is not None
    return out


# === CLI ===
def main() -> int:
    parser = argparse.ArgumentParser(
        description="YouTube transcript retrieval: RapidAPI primary, yt-dlp fallback, both free."
    )
    parser.add_argument("video", help="YouTube URL or 11-char video ID")
    parser.add_argument("--no-cache", action="store_true", help="Bypass the 7-day SQLite cache")
    parser.add_argument("--timestamps", action="store_true", help="Emit sparse [HH:MM:SS] markers")
    parser.add_argument("--json", action="store_true", help="Output full result as JSON")
    parser.add_argument("--info-only", action="store_true", help="Metadata only, no transcript body")
    parser.add_argument("--source", choices=["rapidapi", "ytdlp"],
                        help="Force one retrieval path (skip the other)")
    args = parser.parse_args()

    skill_root = Path(__file__).resolve().parent.parent
    load_dotenv(skill_root)
    api_key = get_api_key()

    skip_primary = args.source == "ytdlp"
    skip_fallback = args.source == "rapidapi"

    try:
        result = get_transcript(
            args.video,
            api_key=api_key,
            use_cache=not args.no_cache,
            fmt="timestamps" if args.timestamps else "plain",
            skip_primary=skip_primary,
            skip_fallback=skip_fallback,
        )
    except ValueError as e:
        sys.stderr.write(f"ERROR: {e}\n")
        return 2
    except Exception as e:
        sys.stderr.write(f"ERROR: {e}\n")
        return 1

    if result.get("error"):
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            sys.stderr.write(
                f"ERROR [{result.get('error_code')}]: {result.get('error_message')}\n"
            )
        return 1

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.info_only:
        print(f"video_id:            {result['video_id']}")
        print(f"title:               {result.get('video_title')}")
        langs = result.get("available_languages")
        langs_disp = ", ".join(langs) if langs else "(unknown — ytdlp path)"
        print(f"available_languages: {langs_disp}")
        print(f"used_lang_key:       {result.get('used_lang_key')}")
        print(f"used_format:         {result.get('used_format')}")
        print(f"source:              {result.get('source')}")
        print(f"cache_hit:           {result.get('cache_hit')}")
        print(f"segment_count:       {result.get('segment_count')}")
        return 0

    print(result["transcript"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
