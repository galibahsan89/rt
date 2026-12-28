import os
import time
import uuid
import base64
import tempfile
import asyncio
from typing import Dict, Any, Optional

import httpx
import yt_dlp
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse

app = FastAPI()

YT_API_BASE = "https://www.youtube.com/youtubei/v1"
MEDIA_CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL = 3600  # 1 hour

COOKIE_FILE_PATH: Optional[str] = None
_cookies_env = os.environ.get("YT_COOKIES", "").strip()
_cookies_b64 = os.environ.get("YT_COOKIES_B64", "").strip()
if _cookies_b64:
    try:
        _cookies_env = base64.b64decode(_cookies_b64).decode("utf-8")
    except Exception:
        pass
if _cookies_env:
    fd, path = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(_cookies_env)
    COOKIE_FILE_PATH = path


def _prune_cache() -> None:
    now = time.time()
    expired = [k for k, v in MEDIA_CACHE.items() if now - v["ts"] > CACHE_TTL]
    for k in expired:
        MEDIA_CACHE.pop(k, None)


def _extract_video(video_id: str) -> Dict[str, Any]:
    ydl_opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "extract_flat": False,
    }
    if COOKIE_FILE_PATH:
        ydl_opts["cookiefile"] = COOKIE_FILE_PATH

    url = f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return info


def _build_player_response(info: Dict[str, Any], public_base: str) -> Dict[str, Any]:
    _prune_cache()
    video_id = info.get("id", "")
    title = info.get("title", "")
    author = info.get("uploader") or info.get("channel") or ""
    duration_s = int(info.get("duration") or 0)
    duration_ms = str(duration_s * 1000)

    formats = info.get("formats") or []
    adaptive = []

    # Collect H.264 MP4 video streams <= 360p (prioritizing 144p/240p) + AAC M4A audio
    video_candidates = []
    audio_candidates = []

    for f in formats:
        furl = f.get("url")
        if not furl or f.get("protocol") not in ("https", "http", None):
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        ext = f.get("ext") or ""
        itag_raw = str(f.get("format_id") or "")
        if not itag_raw.isdigit():
            continue
        itag = int(itag_raw)

        if vcodec.startswith("avc1") and acodec == "none" and ext == "mp4":
            height = int(f.get("height") or 0)
            if 0 < height <= 360:
                video_candidates.append((height, itag, f))
        elif acodec.startswith("mp4a") and vcodec == "none" and ext in ("m4a", "mp4"):
            abr = float(f.get("abr") or f.get("tbr") or 0)
            audio_candidates.append((abr, itag, f))

    # Deduplicate by itag and keep 144p/240p/360p + best AAC (itag 140 preferred)
    video_candidates.sort(key=lambda x: x[0])
    audio_candidates.sort(key=lambda x: (0 if x[1] == 140 else 1, -x[0]))

    selected = [x[2] for x in video_candidates[:3]] + [x[2] for x in audio_candidates[:2]]

    for f in selected:
        itag = int(f["format_id"])
        token = uuid.uuid4().hex[:12]
        clen = f.get("filesize") or f.get("filesize_approx") or 0
        MEDIA_CACHE[token] = {
            "url": f["url"],
            "headers": f.get("http_headers") or {},
            "ts": time.time(),
        }
        proxy_url = f"{public_base}/m/{token}?x=1"
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        if vcodec != "none":
            mime = f'video/mp4; codecs="{vcodec}"'
            entry: Dict[str, Any] = {
                "itag": itag,
                "url": proxy_url,
                "mimeType": mime,
                "bitrate": int((f.get("tbr") or f.get("vbr") or 100) * 1000),
                "averageBitrate": int((f.get("tbr") or f.get("vbr") or 100) * 1000),
                "width": int(f.get("width") or 256),
                "height": int(f.get("height") or 144),
                "fps": int(f.get("fps") or 30),
                "qualityLabel": f"{int(f.get('height') or 144)}p",
                "approxDurationMs": duration_ms,
            }
        else:
            mime = f'audio/mp4; codecs="{acodec}"'
            entry = {
                "itag": itag,
                "url": proxy_url,
                "mimeType": mime,
                "bitrate": int((f.get("abr") or f.get("tbr") or 128) * 1000),
                "averageBitrate": int((f.get("abr") or f.get("tbr") or 128) * 1000),
                "audioSampleRate": str(int(f.get("asr") or 44100)),
                "audioChannels": int(f.get("audio_channels") or 2),
                "approxDurationMs": duration_ms,
            }
        if clen:
            entry["contentLength"] = str(int(clen))
        adaptive.append(entry)

    return {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "videoId": video_id,
            "title": title,
            "author": author,
            "lengthSeconds": str(duration_s),
            "isLive": bool(info.get("is_live")),
        },
        "streamingData": {
            "expiresInSeconds": "3600",
            "formats": [],
            "adaptiveFormats": adaptive,
        },
    }


@app.get("/")
async def health():
    return {"status": "ok", "cookies_loaded": COOKIE_FILE_PATH is not None}


@app.get("/m/{token}")
async def proxy_media(token: str, request: Request):
    item = MEDIA_CACHE.get(token)
    if not item:
        raise HTTPException(status_code=404, detail="Stream expired")

    target_url = item["url"]
    headers = {
        "User-Agent": item["headers"].get(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        )
    }

    # RetroTube appends &range=START-END; also support standard Range header
    range_q = request.query_params.get("range")
    range_hdr = request.headers.get("range")
    if range_q:
        headers["Range"] = f"bytes={range_q}"
    elif range_hdr:
        headers["Range"] = range_hdr

    client = httpx.AsyncClient(follow_redirects=True, timeout=30.0)
    req = client.build_request("GET", target_url, headers=headers)
    upstream = await client.send(req, stream=True)

    # RetroTube expects HTTP 200 for &range=START-END chunk fetches
    out_status = 200 if (range_q and upstream.status_code == 206) else upstream.status_code
    out_headers = {}
    for h in ("content-type", "content-length", "accept-ranges"):
        if h in upstream.headers:
            out_headers[h] = upstream.headers[h]
    if not range_q and "content-range" in upstream.headers:
        out_headers["content-range"] = upstream.headers["content-range"]

    async def body_stream():
        try:
            async for chunk in upstream.aiter_bytes(32768):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(body_stream(), status_code=out_status, headers=out_headers)


@app.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def proxy_youtubei(path: str, request: Request):
    raw_body = await request.body()

    # Intercept /v1/player to resolve streams via yt-dlp
    if path.rstrip("/") == "player":
        try:
            payload = await request.json()
            video_id = payload.get("videoId")
        except Exception:
            video_id = None

        if video_id:
            try:
                info = await asyncio.to_thread(_extract_video, video_id)
                host = request.headers.get("x-forwarded-host") or request.headers.get("host")
                public_base = f"https://{host}"
                result = _build_player_response(info, public_base)
                return JSONResponse(result)
            except Exception as e:
                return JSONResponse(
                    {
                        "playabilityStatus": {
                            "status": "ERROR",
                            "reason": f"Relay error: {str(e)[:120]}",
                        }
                    }
                )

    # Pass all other InnerTube calls (browse, search, next, account_menu, etc.) straight through
    qs = request.url.query
    upstream_url = f"{YT_API_BASE}/{path}" + (f"?{qs}" if qs else "")
    fwd_headers = {}
    for k, v in request.headers.items():
        kl = k.lower()
        if kl in ("host", "content-length", "accept-encoding", "connection", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"):
            continue
        fwd_headers[k] = v

    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        resp = await client.request(
            request.method,
            upstream_url,
            content=raw_body,
            headers=fwd_headers,
        )

    out_headers = {}
    if "content-type" in resp.headers:
        out_headers["content-type"] = resp.headers["content-type"]
    return Response(content=resp.content, status_code=resp.status_code, headers=out_headers)
