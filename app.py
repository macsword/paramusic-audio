import asyncio
import base64
import hmac
import json
import os
import re
import shutil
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
        _cp = Path("/tmp/pm-cookies.txt")
        _cp.write_bytes(base64.b64decode(_cookies_b64))
        os.chmod(_cp, 0o600)
        COOKIES_PATH = _cp
    except Exception:
        COOKIES_PATH = None

app = FastAPI(title="ParaMusic Audio Microservice", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*"],
)

_locks: dict[str, asyncio.Lock] = {}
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
        with urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=0.6) as resp:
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


async def run_cmd(args: list[str], timeout: float = 90.0) -> Tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return 124, "", "Command timed out"
    return proc.returncode or 0, stdout_b.decode("utf-8", "replace"), stderr_b.decode("utf-8", "replace")


async def download_m4a(yt_id: str) -> Path:
    target = CACHE_DIR / f"{yt_id}.m4a"
    if target.is_file() and target.stat().st_size > 16384:
        os.utime(target, None)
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
        "--remote-components", "ejs:github",
        "--socket-timeout", "15",
        "--retries", "2",
        "--fragment-retries", "3",
        "--concurrent-fragments", "8",
    ]
    if COOKIES_PATH and COOKIES_PATH.is_file():
        base_args += ["--cookies", str(COOKIES_PATH)]

    # Try clients one at a time. Combining clients can abort the whole
    # extraction when any one of them hits YouTube's bot check.
    m4a_fmt = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio[protocol=m3u8_native]/bestaudio"
    strategies = [
        ["--extractor-args", "youtube:player_client=visionos", "-f", m4a_fmt],
        ["--extractor-args", "youtube:player_client=ios_producer", "-f", m4a_fmt],
        ["--extractor-args", "youtube:player_client=web_safari", "-f", m4a_fmt],
        ["--extractor-args", "youtube:player_client=default,web_safari", "-f", m4a_fmt],
        ["--extractor-args", "youtube:player_client=tv", "-f", "234/233/bestaudio[protocol=m3u8_native]/bestaudio"],
        ["--extractor-args", "youtube:player_client=android", "-f", m4a_fmt],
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
        for strat in strategies:
            cleanup_tmps()
            cmd = base_args + strat + ["-o", out_tpl, url]
            rc, _out, err = await run_cmd(cmd, timeout=90.0)
            candidates = [p for p in CACHE_DIR.glob(f"{tmp_prefix}.*") if p.is_file() and p.suffix.lower() != ".ytdl" and p.stat().st_size > 16384]
            if rc == 0 and candidates:
                downloaded_file = candidates[0]
                break
            one = err.strip().splitlines()[-1] if err.strip() else f"yt-dlp exited {rc}"
            client = strat[1].split("player_client=", 1)[-1] if len(strat) > 1 else "?"
            last_err = (last_err + " | " if last_err else "") + client + ": " + one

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

        os.utime(target, None)
        evict_lru_cache()
        return target
    finally:
        cleanup_tmps()


async def ensure_cached(yt_id: str) -> Tuple[Path, bool]:
    target = CACHE_DIR / f"{yt_id}.m4a"
    if target.is_file() and target.stat().st_size > 16384:
        os.utime(target, None)
        return target, True

    lock = _locks.get(yt_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[yt_id] = lock

    async with lock:
        if target.is_file() and target.stat().st_size > 16384:
            os.utime(target, None)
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
        "auth_enabled": bool(AUDIO_API_SECRET),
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
