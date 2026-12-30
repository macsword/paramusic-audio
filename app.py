import asyncio
from contextlib import contextmanager
import difflib
import hashlib
import html
import unicodedata
import urllib.parse
import base64
import hmac
import json
import os
import re
import shutil
import tempfile
import signal
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path
from typing import AsyncGenerator, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

CACHE_DIR = Path(os.environ.get("CACHE_DIR", "/tmp/pm-cache"))
CACHE_MAX_MB = max(64, int(os.environ.get("CACHE_MAX_MB", "1024")))
AUDIO_API_SECRET = os.environ.get("AUDIO_API_SECRET", "").strip()
YTDLP_BIN = os.environ.get("YTDLP_BIN") or shutil.which("yt-dlp") or "yt-dlp"
FFMPEG_BIN = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg") or "ffmpeg"
CHUNK_SIZE = 65536  # 64 KB streaming chunks

CACHE_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("XDG_CACHE_HOME", "/tmp/yt-dlp-cache")
Path(os.environ["XDG_CACHE_HOME"]).mkdir(parents=True, exist_ok=True)

# Optional base64-encoded Netscape cookies file for heavily rate-limited IPs
COOKIES_PATH: Optional[Path] = None
_cookies_b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
if _cookies_b64:
    try:
        _decoded = base64.b64decode(_cookies_b64)
        if _decoded.strip():
            _cp = Path("/tmp/pm-cookies.txt")
            # A previous run may have left this file read-only (0o400); replace it.
            try:
                if _cp.exists() or _cp.is_symlink():
                    _cp.unlink()
            except OSError:
                pass
            _fd = os.open(str(_cp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(_fd, "wb") as _fh:
                _fh.write(_decoded)
            # Master copy is read-only; yt-dlp only ever sees a temporary copy.
            os.chmod(_cp, 0o400)
            COOKIES_PATH = _cp
    except Exception:
        COOKIES_PATH = None
if COOKIES_PATH is None:
    # Alternatively point YTDLP_COOKIES_FILE at a Netscape cookies file (e.g. a Render secret file)
    _cookies_file = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if _cookies_file:
        try:
            # expanduser so "~/..." works when the service runs under launchd on macOS
            _fp = Path(_cookies_file).expanduser()
            if _fp.is_file() and _fp.stat().st_size > 0:
                COOKIES_PATH = _fp
        except OSError:
            COOKIES_PATH = None


def cookie_diagnostics() -> dict:
    """Non-secret summary of the loaded cookies file (names only, never values)."""
    info: dict = {"loaded": cookies_configured()}
    try:
        if COOKIES_PATH and COOKIES_PATH.is_file():
            names = []
            for line in COOKIES_PATH.read_text(errors="replace").splitlines():
                l = line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line
                parts = l.split("	")
                if len(parts) >= 7 and "youtube" in parts[0]:
                    names.append(parts[5])
            info["youtube_cookie_count"] = len(names)
            info["has_login_info"] = "LOGIN_INFO" in names
            info["has_sid"] = "SID" in names or "__Secure-3PSID" in names
            info["bytes"] = COOKIES_PATH.stat().st_size
    except Exception as e:
        info["error"] = type(e).__name__
    return info


@contextmanager
def temp_cookies_copy():
    """Yield a fresh, private copy of the master cookies file for one yt-dlp run.

    yt-dlp rewrites the file given to --cookies when it exits, which can drop
    rotated/invalidated session cookies from the master. So the master
    (COOKIES_PATH) is never passed to yt-dlp directly: each invocation gets its
    own copy (0o600), which is deleted afterwards. Yields None when no cookies
    are configured.
    """
    tmp_path: Optional[str] = None
    try:
        if COOKIES_PATH and COOKIES_PATH.is_file():
            tf = tempfile.NamedTemporaryFile(prefix="pm-ck-", suffix=".txt", delete=False)
            tmp_path = tf.name
            tf.close()
            shutil.copyfile(COOKIES_PATH, tmp_path)
            os.chmod(tmp_path, 0o600)
        yield tmp_path
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            except OSError:
                pass


def cookies_configured() -> bool:
    """True when a non-empty YouTube cookies file is available for yt-dlp."""
    try:
        return bool(COOKIES_PATH and COOKIES_PATH.is_file() and COOKIES_PATH.stat().st_size > 0)
    except OSError:
        return False


def active_sources() -> list:
    # v2.2.0: YouTube via yt-dlp is tried first with or without cookies (a home Mac on a
    # residential/VPN IP usually does not need cookies).
    first = "youtube_cookies" if cookies_configured() else "youtube"
    return [first, "invidious", "soundcloud"]


SERVICE_VERSION = "2.2.3"
APP_VERSION = SERVICE_VERSION
app = FastAPI(title="ParaMusic Audio Microservice", version=SERVICE_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*"],
)

_locks: dict[str, asyncio.Lock] = {}
# v2.1.5: Render free tier has ~0.1 vCPU; run only one uncached download (yt-dlp + Node) at a time.
# v2.2.0: configurable; a strong home Mac can run several downloads in parallel (DOWNLOAD_CONCURRENCY=3).
try:
    DOWNLOAD_CONCURRENCY = max(1, int(os.environ.get("DOWNLOAD_CONCURRENCY", "1")))
except ValueError:
    DOWNLOAD_CONCURRENCY = 1
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)

# bgutil PO-token HTTP provider (started by start.sh inside the Docker image on 127.0.0.1:4416).
POT_SERVER_URL = (os.environ.get("POT_SERVER_URL", "").strip() or "http://127.0.0.1:4416").rstrip("/")
_yt_dlp_version: Optional[str] = None


def get_yt_dlp_version() -> str:
    global _yt_dlp_version
    if _yt_dlp_version is None:
        try:
            out = subprocess.check_output([YTDLP_BIN, "--version"], text=True, timeout=15).strip()
            _yt_dlp_version = out or "unknown"
        except Exception:
            try:
                import yt_dlp
                _yt_dlp_version = getattr(yt_dlp.version, "__version__", "unknown")
            except Exception:
                _yt_dlp_version = "unknown"
    return _yt_dlp_version


def check_pot_server() -> bool:
    try:
        with urllib.request.urlopen(POT_SERVER_URL + "/ping", timeout=0.6) as resp:
            return resp.status == 200
    except Exception:
        return False


def verify_auth(request: Request) -> None:
    if not AUDIO_API_SECRET:
        return
    token = ""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    if not token:
        token = request.headers.get("x-api-key", "").strip()
    if not token or not hmac.compare_digest(token, AUDIO_API_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized")


def cache_stats() -> Tuple[int, float]:
    files = list(CACHE_DIR.glob("*.m4a"))
    total_bytes = 0
    for f in files:
        try:
            total_bytes += f.stat().st_size
        except OSError:
            pass
    return len(files), round(total_bytes / (1024 * 1024), 2)


def evict_lru_cache() -> None:
    max_bytes = CACHE_MAX_MB * 1024 * 1024
    entries = []
    total = 0
    for f in CACHE_DIR.glob("*.m4a"):
        try:
            st = f.stat()
            entries.append((st.st_mtime, st.st_size, f))
            total += st.st_size
        except OSError:
            pass
    if total <= max_bytes:
        return
    entries.sort(key=lambda x: x[0])  # oldest mtime first
    for _, size, f in entries:
        if total <= max_bytes:
            break
        try:
            f.unlink(missing_ok=True)
            total -= size
        except OSError:
            pass


def parse_range_header(range_header: str, file_size: int) -> Optional[Tuple[int, int]]:
    m = RANGE_RE.match(range_header.strip())
    if not m or file_size <= 0:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return None
    if start_s and end_s:
        start = int(start_s)
        end = min(int(end_s), file_size - 1)
    elif start_s:
        start = int(start_s)
        end = file_size - 1
    else:
        suffix = int(end_s)
        if suffix <= 0:
            return None
        start = max(0, file_size - suffix)
        end = file_size - 1
    if start < 0 or start > end or start >= file_size:
        return None
    return start, end


def _log(msg: str) -> None:
    print(f"[pm {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _tail(err: str, n: int = 300) -> str:
    lines = [ln.strip() for ln in (err or "").strip().splitlines() if ln.strip()]
    return " / ".join(lines[-3:])[-n:]


_pot_cache = {"t": 0.0, "ok": False}


def pot_provider_args() -> list:
    """yt-dlp args for the bgutil PO-token provider.

    When the bgutil HTTP server answers /ping, point the plugin at it explicitly.
    When it is not reachable (e.g. a home Mac without bgutil), disable plugin loading so the
    installed bgutil plugin never tries to reach 127.0.0.1:4416 (no wasted time, no warnings).
    The result is cached for 30 seconds.
    """
    now = time.time()
    if now - _pot_cache["t"] > 30:
        _pot_cache["ok"] = check_pot_server()
        _pot_cache["t"] = now
    if _pot_cache["ok"]:
        return ["--extractor-args", "youtubepot-bgutilhttp:base_url=" + POT_SERVER_URL]
    return ["--no-plugin-dirs"]


async def run_cmd(args: list[str], timeout: float = 90.0) -> Tuple[int, str, str]:
    # Own session so a timeout kills yt-dlp together with any node/ffmpeg children.
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except Exception:
            stdout_b, stderr_b = b"", b""
        tail = (stderr_b or b"").decode("utf-8", "replace")
        return 124, (stdout_b or b"").decode("utf-8", "replace"), ("Command timed out " + tail).strip()
    return proc.returncode or 0, stdout_b.decode("utf-8", "replace"), stderr_b.decode("utf-8", "replace")


async def download_m4a(yt_id: str, expected: float = 0.0) -> Path:
    target = CACHE_DIR / f"{yt_id}.m4a"
    if await accept_cached_file(target, expected, 16384):
        return target

    url = f"https://www.youtube.com/watch?v={yt_id}"
    tmp_prefix = f".tmp-{yt_id}-{uuid.uuid4().hex[:8]}"
    out_tpl = str(CACHE_DIR / f"{tmp_prefix}.%(ext)s")

    base_args = [
        YTDLP_BIN,
        "--no-playlist",
        "--no-part",
        "--no-warnings",
        "--js-runtimes", "node",
        "--socket-timeout", "15",
        "--retries", "10",
        "--fragment-retries", "10",
        "--file-access-retries", "5",
        # Default is to skip unavailable fragments, which silently yields a truncated file.
        "--abort-on-unavailable-fragments",
        "--concurrent-fragments", "8",
    ]

    # Try clients one at a time. Combining clients can abort the whole
    # extraction when any one of them hits YouTube's bot check.
    base_args += pot_provider_args()
    m4a_fmt = "140/bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/251/bestaudio/best"
    # v2.1.4: Render free CPU is slow and EJS challenge solving needs time, so
    # allow 75s for default and 45s for the tv fallback. Both clients accept cookies.
    strategies = [
        ("default", 75.0),
        ("tv", 45.0),
    ]

    last_err = ""
    downloaded_file: Optional[Path] = None

    def cleanup_tmps() -> None:
        for p in CACHE_DIR.glob(f"{tmp_prefix}*"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    try:
        for client, attempt_timeout in strategies:
            cleanup_tmps()
            strat = ["--extractor-args", f"youtube:player_client={client}", "-f", m4a_fmt]
            t_start = time.time()
            # Fresh temp copy per attempt so yt-dlp can never rewrite the master.
            with temp_cookies_copy() as ck_copy:
                cmd = base_args + (["--cookies", ck_copy] if ck_copy else []) + strat + ["-o", out_tpl, url]
                _log(f"yt-dlp start vid={yt_id} client={client} cookies={bool(ck_copy)}")
                rc, _out, err = await run_cmd(cmd, timeout=attempt_timeout)
            candidates = [p for p in CACHE_DIR.glob(f"{tmp_prefix}.*") if p.is_file() and p.suffix.lower() != ".ytdl" and p.stat().st_size > 16384]
            size = candidates[0].stat().st_size if candidates else 0
            _log(f"yt-dlp end vid={yt_id} client={client} rc={rc} bytes={size} t={time.time() - t_start:.1f}s stderr={_tail(err)}")
            if rc == 0 and candidates:
                downloaded_file = candidates[0]
                break
            one = err.strip().splitlines()[-1] if err.strip() else f"yt-dlp exited {rc}"
            last_err = (last_err + " | " if last_err else "") + client + ": " + one
            if "not a bot" in err:
                _log(f"yt-dlp bot-check vid={yt_id}; skipping remaining clients")
                break

        if not downloaded_file:
            raise HTTPException(status_code=502, detail=f"Failed to fetch audio: {last_err}")

        # Ensure clean M4A container with faststart for Safari HTTP 206 seeking
        if downloaded_file.suffix.lower() == ".m4a":
            os.replace(downloaded_file, target)
        else:
            remux_tmp = CACHE_DIR / f"{tmp_prefix}-out.m4a"
            # Try lossless stream copy into M4A first (instant for AAC/MP4 HLS), else transcode to AAC 128k
            rc, _, _ = await run_cmd(
                [FFMPEG_BIN, "-y", "-i", str(downloaded_file), "-vn", "-c:a", "copy", "-movflags", "+faststart", str(remux_tmp)],
                timeout=45.0,
            )
            if rc != 0 or not remux_tmp.is_file() or remux_tmp.stat().st_size < 16384:
                rc, _, err = await run_cmd(
                    [FFMPEG_BIN, "-y", "-i", str(downloaded_file), "-vn", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(remux_tmp)],
                    timeout=90.0,
                )
                if rc != 0 or not remux_tmp.is_file():
                    raise HTTPException(status_code=502, detail=f"ffmpeg remux failed: {err[-200:]}")
            os.replace(remux_tmp, target)
            downloaded_file.unlink(missing_ok=True)

        fresh_dur = await probe_duration(target)
        if not is_duration_valid(fresh_dur, expected):
            _log(
                f"rejecting invalid download vid={yt_id} duration={fresh_dur:.1f}s "
                f"expected={float(expected or 0):.1f}s"
            )
            _delete_cached(target)
            raise HTTPException(
                status_code=502,
                detail=f"invalid duration {fresh_dur:.1f}s vs expected {float(expected or 0):.0f}s",
            )
        _write_duration_meta(target, fresh_dur)
        os.utime(target, None)
        evict_lru_cache()
        return target
    finally:
        cleanup_tmps()


async def ensure_cached(yt_id: str) -> Tuple[Path, bool]:
    target = CACHE_DIR / f"{yt_id}.m4a"
    if await accept_cached_file(target, 0.0, 16384):
        return target, True

    lock = _locks.get(yt_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[yt_id] = lock

    async with lock:
        if await accept_cached_file(target, 0.0, 16384):
            return target, True
        path = await download_m4a(yt_id)
        return path, False


async def file_chunk_stream(path: Path, start: int, length: int) -> AsyncGenerator[bytes, None]:
    remaining = length
    with open(path, "rb") as f:
        f.seek(start)
        while remaining > 0:
            chunk = f.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


@app.get("/")
async def root():
    return {"service": "paramusic-audio", "ok": True, "health": "/health"}


@app.get("/health")
async def health():
    count, size_mb = cache_stats()
    return {
        "ok": True,
        "yt_dlp": get_yt_dlp_version(),
        "cached_files": count,
        "cache_mb": size_mb,
        "cache_max_mb": CACHE_MAX_MB,
        "pot_server": check_pot_server(),
        "download_concurrency": DOWNLOAD_CONCURRENCY,
        "auth_enabled": bool(AUDIO_API_SECRET),
        "version": SERVICE_VERSION,
        "cookies_configured": cookies_configured(),
        "cookies": cookie_diagnostics(),
        "sources": active_sources(),
    }


@app.api_route("/stream/{yt_id}", methods=["GET", "HEAD"])
async def stream_audio(yt_id: str, request: Request):
    verify_auth(request)
    if not YT_ID_RE.match(yt_id):
        raise HTTPException(status_code=400, detail="Invalid YouTube ID")

    path, cache_hit = await ensure_cached(yt_id)
    file_size = path.stat().st_size

    base_headers = {
        "Content-Type": "audio/mp4",
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=86400",
        "ETag": f'"{yt_id}-{file_size}"',
        "X-ParaMusic-Cache": "HIT" if cache_hit else "MISS",
    }

    if request.method == "HEAD":
        base_headers["Content-Length"] = str(file_size)
        return Response(status_code=200, headers=base_headers)

    range_header = request.headers.get("range")
    if range_header:
        parsed = parse_range_header(range_header, file_size)
        if not parsed:
            return Response(
                status_code=416,
                headers={
                    "Content-Range": f"bytes */{file_size}",
                    "Accept-Ranges": "bytes",
                },
            )
        start, end = parsed
        length = end - start + 1
        base_headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        base_headers["Content-Length"] = str(length)
        return StreamingResponse(
            file_chunk_stream(path, start, length),
            status_code=206,
            headers=base_headers,
            media_type="audio/mp4",
        )

    base_headers["Content-Length"] = str(file_size)
    return StreamingResponse(
        file_chunk_stream(path, 0, file_size),
        status_code=200,
        headers=base_headers,
        media_type="audio/mp4",
    )


@app.get("/search")
async def search_youtube(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(10, ge=1, le=25),
):
    verify_auth(request)
    cmd = [
        YTDLP_BIN,
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        f"ytsearch{limit}:{q}",
    ]
    rc, out, err = await run_cmd(cmd, timeout=25.0)
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"Search failed: {err[-200:]}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Invalid search JSON")
    items = []
    for e in data.get("entries") or []:
        vid = e.get("id")
        if not vid or not YT_ID_RE.match(str(vid)):
            continue
        thumbs = e.get("thumbnails") or []
        cover = thumbs[-1].get("url") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        items.append({
            "id": f"yt:{vid}",
            "ytId": vid,
            "title": e.get("title") or "",
            "artist": e.get("channel") or e.get("uploader") or "",
            "duration": int(e.get("duration") or 0),
            "cover": cover,
        })
    return JSONResponse({"items": items})


# ---------------------------------------------------------------------------
# /stream-track : full-track resolution by artist + title (+ ytId)
#   With YouTube cookies configured (YTDLP_COOKIES_B64 / YTDLP_COOKIES_FILE):
#     1. YouTube via yt-dlp with --cookies (ytId directly, else ytsearch5 + scoring)
#     2. Invidious public API (YouTube audio proxied by the instance, no cookies)
#     3. SoundCloud via yt-dlp (full-length, non-DRM, non-preview uploads only)
#   Without cookies (v2.2.0, e.g. a home Mac with a residential/VPN IP):
#     1. YouTube via yt-dlp without --cookies (ytId directly, else ytsearch5 + scoring)
#     2. Invidious
#     3. SoundCloud
# ---------------------------------------------------------------------------

FFPROBE_BIN = os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe") or "ffprobe"
INVIDIOUS_BASES = [
    b.strip().rstrip("/")
    for b in os.environ.get("INVIDIOUS_BASES", "https://yt.chocolatemoo53.com").split(",")
    if b.strip()
]
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
MIN_FULL_BYTES = 450 * 1024

_BAD_WORDS = [
    "slowed", "sped up", "spedup", "speed up", "speedup", "reverb", "remix", "cover", "karaoke",
    "instrumental", "nightcore", "bass boosted", "bass boost", "8d", "mashup", "flip", "bootleg",
    "edit", "edits", "flips", "vip", "live", "acoustic", "piano", "tribute", "reaction", "loop", "extended", "tutorial",
    "lesson", "teaser", "snippet", "preview", "acapella", "a capella", "vocals only", "chipmunk",
    "daycore", "remake", "parody", "type beat", "concert", "session", "unplugged", "demo",
    "remixes", "mix", "version", "1 hour", "hour", "کاور", "ریمیکس", "بیکلام", "بی کلام", "اجرای زنده",
]


def _norm(s: str) -> str:
    s = html.unescape(s or "")
    s = unicodedata.normalize("NFKC", s).lower()
    s = s.replace("ي", "ی").replace("ك", "ک").replace("’", "'").replace("`", "'")
    s = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", s)  # drop bracketed qualifiers
    s = re.sub(r"\b(feat|ft|featuring)\b.*$", " ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _bad_flags(text: str) -> set:
    t = html.unescape(text or "").lower()
    out = set()
    for w in _BAD_WORDS:
        if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", t) if w.isascii() else (w in t):
            out.add(w)
    return out


def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def score_candidate(artist: str, title: str, expected: float, cand_title: str, cand_author: str, cand_dur: float) -> Optional[float]:
    """Return a score (higher is better) or None if the candidate must be rejected."""
    cand_dur = float(cand_dur or 0)
    if cand_dur and cand_dur <= 35:
        return None
    if expected >= 60 and cand_dur:
        if cand_dur < max(60.0, expected * 0.75):
            return None
        if cand_dur > expected * 1.6 + 30:
            return None
    elif cand_dur and cand_dur > 15 * 60:
        return None

    requested = f"{artist} {title}"
    extra_bad = _bad_flags(cand_title) - _bad_flags(requested)
    if extra_bad:
        return None

    nt, na = _norm(title), _norm(artist)
    ct, ca = _norm(cand_title), _norm(cand_author)
    title_in = bool(nt) and (nt in ct or _sim(nt, ct) > 0.75)
    if not title_in:
        parts = re.split(r"\s[-–—|]\s", html.unescape(cand_title or ""))
        title_in = any(_sim(nt, _norm(p)) > 0.8 for p in parts)
    if not title_in:
        return None
    artist_tokens = [w for w in na.split() if len(w) > 1]
    hay = f"{ct} {ca}"
    artist_hit = (not artist_tokens) or any(w in hay for w in artist_tokens) or _sim(na, ca) > 0.7
    if not artist_hit:
        return None

    score = 1.0 + _sim(nt, ct)
    if "topic" in (cand_author or "").lower():
        score += 0.6  # auto-generated album audio: exact studio track
    if "official audio" in (cand_title or "").lower():
        score += 0.4
    if expected >= 60 and cand_dur:
        diff = abs(cand_dur - expected)
        score += max(0.0, 1.0 - diff / max(30.0, expected * 0.25))
    return score


def _http_json(url: str, timeout: float = 15.0):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _http_download(url: str, dest: Path, timeout: float = 60.0, max_bytes: int = 80 * 1024 * 1024) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype or "application/json" in ctype:
            raise RuntimeError(f"unexpected content-type {ctype}")
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError("file too large")
                f.write(chunk)
    return total


def is_duration_valid(actual_sec: float, expected_sec: float) -> bool:
    """Reject truncated/preview files and accidental long compilations.

    v2.2.1: a 39.4s preview of a ~198s song (Ashe - Stop The Wedding!) was cached
    and kept being served. Validate the probed duration against the expected one.
    """
    try:
        actual = float(actual_sec) if actual_sec is not None else 0.0
    except (TypeError, ValueError):
        return False
    if actual <= 0:
        return False
    try:
        expected = float(expected_sec or 0)
    except (TypeError, ValueError):
        expected = 0.0
    if expected >= 60:
        # v2.2.2: 85% so a 196.3s cut of a 242s song (No Time To Die) is rejected.
        if actual < max(45.0, expected * 0.85):
            return False
        if actual > max(expected * 2.5, expected + 300):
            return False
        return True
    if expected > 0:
        return actual >= max(20.0, expected * 0.85)
    # Unknown expected duration: 30-39s previews/Shorts are not full tracks.
    return actual >= 45.0


def _meta_path(path: Path) -> Path:
    return path.with_suffix(".json")


def _delete_cached(path: Path) -> None:
    for p in (path, _meta_path(path)):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _write_duration_meta(path: Path, duration: float) -> None:
    try:
        _meta_path(path).write_text(json.dumps({"duration": round(float(duration), 2)}), encoding="utf-8")
    except OSError:
        pass


async def cached_duration(path: Path) -> float:
    meta = _meta_path(path)
    if meta.is_file():
        try:
            d = float(json.loads(meta.read_text(encoding="utf-8")).get("duration") or 0)
            if d > 0:
                return d
        except Exception:
            pass
    dur = await probe_duration(path)
    if dur > 0:
        _write_duration_meta(path, dur)
    return dur


async def accept_cached_file(path: Path, expected: float, min_size: int) -> bool:
    """True if a cached file exists and its duration is valid; otherwise evict it."""
    if not (path.is_file() and path.stat().st_size > min_size):
        return False
    dur = await cached_duration(path)
    if is_duration_valid(dur, expected):
        os.utime(path, None)
        return True
    _log(
        f"evicting invalid short cache file={path.name} duration={dur:.1f}s "
        f"expected={float(expected or 0):.1f}s"
    )
    _delete_cached(path)
    return False


async def probe_duration(path: Path) -> float:
    rc, out, _ = await run_cmd(
        [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        timeout=20.0,
    )
    try:
        return float(out.strip().splitlines()[0])
    except Exception:
        return 0.0


async def finalize_audio(src: Path, target: Path, expected: float) -> Tuple[bool, str]:
    """Validate a downloaded file is a full track and store it as faststart M4A at target."""
    if not src.is_file():
        return False, "missing file"
    size = src.stat().st_size
    if size < MIN_FULL_BYTES:
        return False, f"too small ({size} bytes)"
    dur = await probe_duration(src)
    if not is_duration_valid(dur, expected):
        return False, f"invalid duration {dur:.1f}s vs expected {float(expected or 0):.0f}s"
    with open(src, "rb") as f:
        head = f.read(12)
    is_mp4 = len(head) >= 8 and head[4:8] == b"ftyp"
    tmp_out = target.with_name(target.stem + ".part.m4a")
    rc, err = 1, ""
    if is_mp4:
        rc, _, err = await run_cmd(
            [FFMPEG_BIN, "-y", "-i", str(src), "-vn", "-c:a", "copy", "-movflags", "+faststart", str(tmp_out)],
            timeout=60.0,
        )
    if rc != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < MIN_FULL_BYTES:
        tmp_out.unlink(missing_ok=True)
        rc, _, err = await run_cmd(
            [FFMPEG_BIN, "-y", "-i", str(src), "-vn", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(tmp_out)],
            timeout=120.0,
        )
    if rc != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < MIN_FULL_BYTES:
        tmp_out.unlink(missing_ok=True)
        return False, f"ffmpeg failed: {err[-150:]}"
    os.replace(tmp_out, target)
    if src != target:
        src.unlink(missing_ok=True)
    final_dur = await probe_duration(target)
    if not is_duration_valid(final_dur, expected):
        _delete_cached(target)
        return False, f"invalid duration {final_dur:.1f}s vs expected {float(expected or 0):.0f}s"
    _write_duration_meta(target, final_dur or dur)
    return True, f"{(final_dur or dur):.0f}s"


async def try_invidious(artist: str, title: str, expected: float, yt_id: str, target: Path, tmp_prefix: str) -> Tuple[bool, str]:
    errors = []
    for base in INVIDIOUS_BASES:
        candidates: list = []
        if yt_id and YT_ID_RE.match(yt_id):
            candidates.append((99.0, yt_id, "ytId"))
        if artist or title:
            try:
                q = urllib.parse.quote(f"{artist} {title}".strip())
                res = await asyncio.to_thread(_http_json, f"{base}/api/v1/search?type=video&q={q}", 15.0)
                scored = []
                for rr in res if isinstance(res, list) else []:
                    if rr.get("type") != "video" or not rr.get("videoId"):
                        continue
                    if yt_id and rr.get("videoId") == yt_id:
                        continue
                    sc = score_candidate(artist, title, expected, rr.get("title") or "", rr.get("author") or "", rr.get("lengthSeconds") or 0)
                    if sc is not None:
                        scored.append((sc, rr["videoId"], rr.get("title") or ""))
                scored.sort(key=lambda x: -x[0])
                candidates += scored[:4]
            except Exception as e:
                errors.append(f"{base} search: {str(e)[:80]}")
                if not candidates:
                    continue
        for _sc, vid, label in candidates:
            for itag in ("140", "139", "251"):
                tmp = CACHE_DIR / f"{tmp_prefix}-inv-{vid}-{itag}.bin"
                try:
                    await asyncio.to_thread(
                        _http_download, f"{base}/latest_version?id={vid}&itag={itag}&local=true", tmp, 30.0
                    )
                except Exception as e:
                    errors.append(f"{vid}/{itag}: {str(e)[:60]}")
                    tmp.unlink(missing_ok=True)
                    continue
                ok, why = await finalize_audio(tmp, target, expected)
                if ok:
                    return True, f"invidious:{vid}:{label}"
                errors.append(f"{vid}/{itag}: {why}")
                if "duration" in why or "small" in why:
                    break
    return False, " | ".join(errors[-4:]) or "no invidious candidates"


async def try_soundcloud(artist: str, title: str, expected: float, target: Path, tmp_prefix: str) -> Tuple[bool, str]:
    q = f"{artist} {title}".strip()
    rc, out, err = await run_cmd(
        [YTDLP_BIN, "--flat-playlist", "--dump-json", "--no-warnings", "--socket-timeout", "15", f"scsearch10:{q}"],
        timeout=28.0,
    )
    if rc != 0 and not out.strip():
        return False, f"sc search failed: {err.strip()[-120:]}"
    scored = []
    for line in out.splitlines():
        try:
            e = json.loads(line)
        except Exception:
            continue
        url = e.get("url") or e.get("webpage_url")
        if not url:
            continue
        sc = score_candidate(artist, title, expected, e.get("title") or "", e.get("uploader") or "", e.get("duration") or 0)
        if sc is not None:
            scored.append((sc, url, e.get("title") or ""))
    scored.sort(key=lambda x: -x[0])
    errors = []
    for _sc, url, label in scored[:4]:
        out_tpl = str(CACHE_DIR / f"{tmp_prefix}-sc.%(ext)s")
        for p in CACHE_DIR.glob(f"{tmp_prefix}-sc.*"):
            p.unlink(missing_ok=True)
        rc, _, err = await run_cmd(
            [YTDLP_BIN, "--no-playlist", "--no-warnings", "--no-part", "--socket-timeout", "15",
             "--retries", "10", "--fragment-retries", "10", "--file-access-retries", "5",
             "--abort-on-unavailable-fragments",
             "--concurrent-fragments", "8", "-f", "bestaudio", "-o", out_tpl, url],
            timeout=28.0,
        )
        files = [p for p in CACHE_DIR.glob(f"{tmp_prefix}-sc.*") if p.is_file() and not p.name.endswith(".ytdl")]
        if rc != 0 or not files:
            last = err.strip().splitlines()[-1] if err.strip() else f"rc {rc}"
            errors.append(f"{label[:40]}: {last[-80:]}")
            continue
        ok, why = await finalize_audio(files[0], target, expected)
        if ok:
            return True, f"soundcloud:{label}"
        errors.append(f"{label[:40]}: {why}")
    for p in CACHE_DIR.glob(f"{tmp_prefix}-sc.*"):
        p.unlink(missing_ok=True)
    return False, " | ".join(errors[-3:]) or "no full-length soundcloud match"


async def _youtube_search_candidates(artist: str, title: str, expected: float, yt_id: str, errors: list) -> list:
    """Search YouTube (ytsearch5), with cookies when configured, and return up to 2 scored (vid, title) candidates."""
    out_list: list = []
    q = f"{artist} {title}".strip()
    t_start = time.time()
    _log(f"ytsearch start q={q!r}")
    with temp_cookies_copy() as ck_copy:
        cmd = [
            YTDLP_BIN,
            "--flat-playlist",
            "--dump-single-json",
            "--no-warnings",
            "--socket-timeout", "15",
        ] + pot_provider_args()
        if ck_copy:
            cmd += ["--cookies", ck_copy]
        cmd.append(f"ytsearch5:{q} official audio")
        rc, out, err = await run_cmd(cmd, timeout=28.0)
    _log(f"ytsearch end rc={rc} t={time.time() - t_start:.1f}s out_bytes={len(out)} stderr={_tail(err)}")
    if rc == 0 and out.strip():
        try:
            entries = json.loads(out).get("entries") or []
        except Exception:
            entries = []
        scored = []
        for e in entries:
            vid = str(e.get("id") or "")
            if not YT_ID_RE.match(vid) or vid == yt_id:
                continue
            sc = score_candidate(
                artist, title, expected,
                e.get("title") or "",
                e.get("channel") or e.get("uploader") or "",
                e.get("duration") or 0,
            )
            if sc is not None:
                scored.append((sc, vid, e.get("title") or ""))
        scored.sort(key=lambda x: -x[0])
        out_list = [(vid, label) for _sc, vid, label in scored[:2]]
    else:
        last = err.strip().splitlines()[-1] if err.strip() else f"rc {rc}"
        errors.append("search: " + last[-100:])
    return out_list


async def try_youtube_cookies(artist: str, title: str, expected: float, yt_id: str, target: Path) -> Tuple[bool, str]:
    """Download full audio straight from YouTube with yt-dlp (with or without cookies).

    Uses ytId directly when given; otherwise searches YouTube and ranks results with
    the shared scoring/rejection rules. download_m4a() keeps the player-client
    fallbacks and the bgutil PO-token provider, and passes --cookies when configured.
    v2.2.0: also runs without cookies (home Mac on a residential/VPN IP).
    """
    label_prefix = "youtube_cookies" if cookies_configured() else "youtube"
    errors: list[str] = []
    candidates: list[Tuple[str, str]] = []
    if yt_id and YT_ID_RE.match(yt_id):
        candidates.append((yt_id, "ytId"))
    if (artist or title) and not candidates:
        candidates += await _youtube_search_candidates(artist, title, expected, yt_id, errors)

    # If a direct ytId was given, only search YouTube after that ytId fails.
    can_search_later = bool(yt_id and YT_ID_RE.match(yt_id)) and bool(artist or title)
    bot_checked = False
    idx = 0
    while True:
        if idx >= len(candidates):
            if can_search_later and not bot_checked:
                can_search_later = False
                candidates += await _youtube_search_candidates(artist, title, expected, yt_id, errors)
            if idx >= len(candidates):
                break
        vid, label = candidates[idx]
        idx += 1
        try:
            src = await download_m4a(vid, expected)
        except HTTPException as e:
            errors.append(f"{vid}: {str(e.detail)[:140]}")
            if "not a bot" in str(e.detail):
                bot_checked = True
                _log(f"{label_prefix}: bot-check from YouTube; not trying more candidates")
                break
            continue
        except Exception as e:
            errors.append(f"{vid}: {str(e)[:100]}")
            continue
        # Copy so the per-video cache (/stream/{yt_id}) is kept by finalize_audio.
        tmp = CACHE_DIR / f".tmp-ytc-{vid}-{uuid.uuid4().hex[:8]}.m4a"
        try:
            shutil.copyfile(src, tmp)
            ok, why = await finalize_audio(tmp, target, expected)
        finally:
            tmp.unlink(missing_ok=True)
        if ok:
            return True, f"{label_prefix}:{vid}:{label}"
        errors.append(f"{vid}: {why}")
        if "duration" in why:
            # Drop the per-video cache too, so /stream/{yt_id} cannot keep serving it,
            # and let the loop fall through to an artist+title YouTube search.
            _log(f"{label_prefix}: rejected {vid} ({label}): {why}")
            _delete_cached(src)
    return False, " | ".join(errors[-3:]) or "no full-length youtube match"


def track_cache_path(artist: str, title: str, yt_id: str) -> Path:
    if artist or title:
        key = "t:" + _norm(artist) + "|" + _norm(title)
    else:
        key = "y:" + yt_id
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]
    return CACHE_DIR / f"trk-{digest}.m4a"


async def resolve_track(artist: str, title: str, expected: float, yt_id: str) -> Tuple[Path, bool, str]:
    target = track_cache_path(artist, title, yt_id)
    if await accept_cached_file(target, expected, MIN_FULL_BYTES):
        return target, True, "cache"

    lock_key = target.name
    lock = _locks.get(lock_key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[lock_key] = lock
    async with lock:
        if await accept_cached_file(target, expected, MIN_FULL_BYTES):
            return target, True, "cache"
        # Serialize uncached downloads so concurrent requests cannot starve the CPU.
        async with DOWNLOAD_SEMAPHORE:
            if await accept_cached_file(target, expected, MIN_FULL_BYTES):
                return target, True, "cache"
            return await _resolve_track_uncached(artist, title, expected, yt_id, target)


async def _resolve_track_uncached(artist: str, title: str, expected: float, yt_id: str, target: Path) -> Tuple[Path, bool, str]:
    tmp_prefix = f".tmp-trk-{uuid.uuid4().hex[:8]}"
    notes = []
    try:
        t_res = time.time()
        _log(f"resolve start artist={artist!r} title={title!r} ytId={yt_id!r} expected={expected:.0f} cookies={cookies_configured()}")
        # v2.2.0: try YouTube directly whether or not cookies are configured.
        yt_label = "youtube_cookies" if cookies_configured() else "youtube"
        ok, info = await try_youtube_cookies(artist, title, expected, yt_id, target)
        _log(f"{yt_label} result ok={ok} info={info[:300]} t={time.time() - t_res:.1f}s")
        if ok:
            evict_lru_cache()
            return target, False, info
        notes.append(yt_label + ": " + info)
        ok, info = await try_invidious(artist, title, expected, yt_id, target, tmp_prefix)
        _log(f"invidious result ok={ok} info={info[:300]} t={time.time() - t_res:.1f}s")
        if ok:
            evict_lru_cache()
            return target, False, info
        notes.append("invidious: " + info)
        if artist or title:
            ok, info = await try_soundcloud(artist, title, expected, target, tmp_prefix)
            _log(f"soundcloud result ok={ok} info={info[:300]} t={time.time() - t_res:.1f}s")
            if ok:
                evict_lru_cache()
                return target, False, info
            notes.append("soundcloud: " + info)
        raise HTTPException(status_code=502, detail="No full-track source succeeded: " + " || ".join(notes)[:600])
    finally:
        for p in CACHE_DIR.glob(f"{tmp_prefix}*"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


async def find_cached_track(artist: str, title: str, duration: float, yt_id: str) -> Optional[Path]:
    """Look only at local cache. Never search or download."""
    artist, title, yt_id = artist.strip(), title.strip(), yt_id.strip()
    if yt_id and not YT_ID_RE.match(yt_id):
        yt_id = ""
    if not (artist or title or yt_id):
        return None
    path = track_cache_path(artist, title, yt_id)
    if await accept_cached_file(path, float(duration or 0), MIN_FULL_BYTES):
        return path
    return None


async def cache_check_response(artist: str, title: str, duration: float, yt_id: str):
    path = await find_cached_track(artist, title, duration, yt_id)
    if path is None:
        return JSONResponse(status_code=404, content={"ok": False, "cache_hit": False},
                            headers={"Cache-Control": "no-store"})
    try:
        size = path.stat().st_size
        dur = await cached_duration(path)
    except OSError:
        return JSONResponse(status_code=404, content={"ok": False, "cache_hit": False})
    yt = yt_id.strip()
    return JSONResponse(content={
        "ok": True,
        "cache_hit": True,
        "source": "cache",
        "bytes": size,
        "duration": round(dur, 1),
        "ytId": yt if YT_ID_RE.match(yt) else "",
    }, headers={"Cache-Control": "no-store"})


@app.get("/cache-check")
async def cache_check(
    request: Request,
    artist: str = Query("", max_length=200),
    title: str = Query("", max_length=300),
    duration: float = Query(0, ge=0),
    ytId: str = Query("", max_length=20),
):
    """Dedicated probe: older servers return 404 here without starting a download."""
    verify_auth(request)
    return await cache_check_response(artist, title, duration, ytId)


@app.api_route("/stream-track", methods=["GET", "HEAD"])
async def stream_track(
    request: Request,
    artist: str = Query("", max_length=200),
    title: str = Query("", max_length=300),
    duration: float = Query(0, ge=0),
    ytId: str = Query("", max_length=20),
    cache_only: int = Query(0),
):
    verify_auth(request)
    artist, title, ytId = artist.strip(), title.strip(), ytId.strip()
    if ytId and not YT_ID_RE.match(ytId):
        ytId = ""
    if not (artist or title or ytId):
        raise HTTPException(status_code=400, detail="artist/title or ytId required")

    if cache_only:
        cached_path = await find_cached_track(artist, title, float(duration or 0), ytId)
        if cached_path is None:
            return JSONResponse(status_code=404, content={"ok": False, "cache_hit": False})
        path, cache_hit, source = cached_path, True, "cache"
    else:
        path, cache_hit, source = await resolve_track(artist, title, float(duration or 0), ytId)
    file_size = path.stat().st_size
    base_headers = {
        "Content-Type": "audio/mp4",
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=86400",
        "ETag": f'"{path.stem}-{file_size}"',
        "X-ParaMusic-Cache": "HIT" if cache_hit else "MISS",
        "X-ParaMusic-Source": source.split(":")[0],
    }
    if request.method == "HEAD":
        base_headers["Content-Length"] = str(file_size)
        return Response(status_code=200, headers=base_headers)
    range_header = request.headers.get("range")
    if range_header:
        parsed = parse_range_header(range_header, file_size)
        if not parsed:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"})
        start, end = parsed
        length = end - start + 1
        base_headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        base_headers["Content-Length"] = str(length)
        return StreamingResponse(file_chunk_stream(path, start, length), status_code=206, headers=base_headers, media_type="audio/mp4")
    base_headers["Content-Length"] = str(file_size)
    return StreamingResponse(file_chunk_stream(path, 0, file_size), status_code=200, headers=base_headers, media_type="audio/mp4")


@app.get("/resolve-track")
async def resolve_track_info(
    request: Request,
    artist: str = Query("", max_length=200),
    title: str = Query("", max_length=300),
    duration: float = Query(0, ge=0),
    ytId: str = Query("", max_length=20),
    cache_only: int = Query(0),
):
    """Resolve + cache a track and report source, size and duration (diagnostics)."""
    verify_auth(request)
    if cache_only:
        return await cache_check_response(artist, title, float(duration or 0), ytId)
    ytId = ytId.strip() if YT_ID_RE.match(ytId.strip() or "") else ""
    t0 = time.time()
    path, hit, source = await resolve_track(artist.strip(), title.strip(), float(duration or 0), ytId)
    return {
        "ok": True,
        "cache_hit": hit,
        "source": source,
        "bytes": path.stat().st_size,
        "duration": round(await probe_duration(path), 1),
        "elapsed": round(time.time() - t0, 2),
    }
