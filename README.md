# ParaMusic Audio Microservice

Lightweight Dockerized `yt-dlp` + PO Token (`bgutil`) audio streaming microservice for **ParaMusic** (`https://paramusic.chardivariyeman.ir`).

Downloads full, high-quality `M4A (AAC)` audio tracks, caches them on local LRU disk storage, deduplicates parallel Safari probes, and serves exact RFC 7233 `HTTP 206 Partial Content` byte ranges.

## 1-Click Deploy on Render (Free Tier)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/macsword/paramusic-audio)

Direct link:
`https://render.com/deploy?repo=https://github.com/macsword/paramusic-audio`

Render automatically reads `render.yaml`, generates `AUDIO_API_SECRET`, and exposes `/health`.

## Deploy on Hugging Face Spaces (Docker)

1. Create a new Space with **Docker (Blank)** SDK.
2. Push this repository (or mirror it) to your Space.
3. Ensure `app_port: 7860` is set (this container defaults to `PORT=7860`).
4. Add `AUDIO_API_SECRET` in Space **Settings → Variables and secrets**.

## Endpoints

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Service status, `yt-dlp` version, cache stats, PO Token server status |
| `GET` / `HEAD` | `/stream/{yt_id}` | Bearer / `X-API-Key` (if `AUDIO_API_SECRET` set) | Full `audio/mp4` with RFC 7233 `HTTP 206` Range support |
| `GET` | `/search?q=...&limit=10` | Bearer / `X-API-Key` (if `AUDIO_API_SECRET` set) | Optional YouTube search fallback |

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `7860` | HTTP port (Render injects `PORT`; HF Spaces uses `7860`) |
| `AUDIO_API_SECRET` | *(empty)* | Optional Bearer / `X-API-Key` secret for `/stream/*` and `/search` |
| `CACHE_MAX_MB` | `1024` | Max LRU disk cache size in MB (`512` on Render free tier) |
| `CACHE_DIR` | `/tmp/pm-cache` | Disk cache directory |
| `YTDLP_COOKIES_B64` | *(empty)* | Optional base64-encoded Netscape cookies file if needed |
