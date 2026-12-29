import os
import gc
import time
import uuid
import base64
import shutil
import tempfile
import asyncio
from collections import OrderedDict
from typing import Dict, Any, Optional, List

import httpx
import yt_dlp
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse

# Single-concurrency Semaphore(1) keeps RAM under Render 512 MB without starving Deno EJS

app = FastAPI()

YT_API_BASE = "https://www.youtube.com/youtubei/v1"
MEDIA_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
VIDEO_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
CACHE_TTL = 3600       # 1 hour for media tokens
VIDEO_CACHE_TTL = 600  # 10 min for extracted video metadata
MAX_MEDIA_CACHE = 60
MAX_VIDEO_CACHE = 20

# Serialize yt-dlp + Deno extractions so 2+ requests never double-spike RAM
EXTRACT_SEM = asyncio.Semaphore(1)

# Single shared HTTP client instead of creating a new SSL pool on every request
HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global HTTP_CLIENT
    if HTTP_CLIENT is None or HTTP_CLIENT.is_closed:
        limits = httpx.Limits(max_connections=16, max_keepalive_connections=6)
        HTTP_CLIENT = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=limits,
        )
    return HTTP_CLIENT


@app.on_event("shutdown")
async def _shutdown():
    global HTTP_CLIENT
    if HTTP_CLIENT is not None and not HTTP_CLIENT.is_closed:
        await HTTP_CLIENT.aclose()


DENO_PATH = shutil.which("deno") or "/usr/local/bin/deno"

COOKIE_FILE_PATH: Optional[str] = None
COOKIE_LINE_COUNT: int = 0
_cookies_env = os.environ.get("YT_COOKIES", "").strip()
_cookies_b64 = os.environ.get("YT_COOKIES_B64", "").strip()
if _cookies_b64:
    try:
        _cookies_env = base64.b64decode(_cookies_b64).decode("utf-8")
    except Exception:
        pass
if _cookies_env:
    if "\n" not in _cookies_env and "\\n" in _cookies_env:
        _cookies_env = _cookies_env.replace("\\n", "\n")
    lines = [ln for ln in _cookies_env.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    COOKIE_LINE_COUNT = len(lines)
    if COOKIE_LINE_COUNT > 0:
        if not _cookies_env.startswith("# Netscape HTTP Cookie File"):
            _cookies_env = "# Netscape HTTP Cookie File\n" + _cookies_env
        fd, path = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_cookies_env + "\n")
        COOKIE_FILE_PATH = path


def _prune_caches() -> None:
    now = time.time()
    for k in [k for k, v in MEDIA_CACHE.items() if now - v["ts"] > CACHE_TTL]:
        MEDIA_CACHE.pop(k, None)
    while len(MEDIA_CACHE) > MAX_MEDIA_CACHE:
        MEDIA_CACHE.popitem(last=False)

    for k in [k for k, v in VIDEO_CACHE.items() if now - v["ts"] > VIDEO_CACHE_TTL]:
        VIDEO_CACHE.pop(k, None)
    while len(VIDEO_CACHE) > MAX_VIDEO_CACHE:
        VIDEO_CACHE.popitem(last=False)


def _extract_video(video_id: str) -> Dict[str, Any]:
    url = f"https://www.youtube.com/watch?v={video_id}"
    js_rt = {"deno": {"path": DENO_PATH}} if os.path.exists(DENO_PATH) else {}

    # Skip blocked HTML watch pages on API-first clients for faster, lower-RAM extraction
    attempts: List[Dict[str, Any]] = [
        {"use_cookies": True, "clients": ["tv", "mweb"], "skip_web": True},
        {"use_cookies": False, "clients": ["android_vr", "tv_simply", "ios"], "skip_web": True},
        {"use_cookies": True, "clients": None, "skip_web": False},
        {"use_cookies": False, "clients": ["web_embedded", "tv"], "skip_web": False},
    ]

    last_err: Optional[Exception] = None
    for att in attempts:
        if att["use_cookies"] and not COOKIE_FILE_PATH:
            continue
        ydl_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": False,
            "socket_timeout": 12,
            "retries": 1,
            "remote_components": ["ejs:github"],
        }
        if js_rt:
            ydl_opts["js_runtimes"] = js_rt
        if att["use_cookies"] and COOKIE_FILE_PATH:
            ydl_opts["cookiefile"] = COOKIE_FILE_PATH
        yt_args: Dict[str, Any] = {}
        if att["clients"]:
            yt_args["player_client"] = att["clients"]
        if att.get("skip_web"):
            yt_args["player_skip"] = ["webpage", "configs"]
        if yt_args:
            ydl_opts["extractor_args"] = {"youtube": yt_args}

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and info.get("formats"):
                # Keep only the minimal fields needed so huge storyboard/caption dicts can be freed immediately
                slim = {
                    "id": info.get("id", video_id),
                    "title": info.get("title", ""),
                    "uploader": info.get("uploader") or info.get("channel") or "",
                    "duration": info.get("duration") or 0,
                    "is_live": bool(info.get("is_live")),
                    "formats": [
                        {
                            "format_id": f.get("format_id"),
                            "url": f.get("url"),
                            "protocol": f.get("protocol"),
                            "vcodec": f.get("vcodec"),
                            "acodec": f.get("acodec"),
                            "ext": f.get("ext"),
                            "height": f.get("height"),
                            "width": f.get("width"),
                            "fps": f.get("fps"),
                            "tbr": f.get("tbr"),
                            "vbr": f.get("vbr"),
                            "abr": f.get("abr"),
                            "asr": f.get("asr"),
                            "audio_channels": f.get("audio_channels"),
                            "filesize": f.get("filesize"),
                            "filesize_approx": f.get("filesize_approx"),
                            "http_headers": f.get("http_headers"),
                        }
                        for f in (info.get("formats") or [])
                    ],
                }
                del info
                gc.collect()
                return slim
        except Exception as e:
            last_err = e
            gc.collect()
            continue

    if last_err:
        raise last_err
    raise RuntimeError("No playable formats returned")


def _build_player_response(info: Dict[str, Any], public_base: str) -> Dict[str, Any]:
    _prune_caches()
    video_id = info.get("id", "")
    title = info.get("title", "")
    author = info.get("uploader") or ""
    duration_s = int(info.get("duration") or 0)
    duration_ms = str(duration_s * 1000)

    formats = info.get("formats") or []
    adaptive = []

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
        MEDIA_CACHE.move_to_end(token)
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

    _prune_caches()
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


async def _get_or_extract_player(video_id: str, public_base: str) -> Dict[str, Any]:
    _prune_caches()
    cached = VIDEO_CACHE.get(video_id)
    if cached and (time.time() - cached["ts"]) < VIDEO_CACHE_TTL:
        VIDEO_CACHE.move_to_end(video_id)
        return cached["data"]

    async with EXTRACT_SEM:
        # Re-check cache in case another request just extracted the same video
        cached = VIDEO_CACHE.get(video_id)
        if cached and (time.time() - cached["ts"]) < VIDEO_CACHE_TTL:
            return cached["data"]
        info = await asyncio.to_thread(_extract_video, video_id)
        result = _build_player_response(info, public_base)
        del info
        gc.collect()
        if result.get("streamingData", {}).get("adaptiveFormats"):
            VIDEO_CACHE[video_id] = {"data": result, "ts": time.time()}
            VIDEO_CACHE.move_to_end(video_id)
            _prune_caches()
        return result


@app.get("/")
async def health():
    _prune_caches()
    return {
        "status": "ok",
        "cookies_loaded": COOKIE_FILE_PATH is not None,
        "cookie_lines": COOKIE_LINE_COUNT,
        "deno_found": os.path.exists(DENO_PATH),
        "cached_streams": len(MEDIA_CACHE),
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
    }


@app.get("/test/{video_id}")
async def test_video(video_id: str, request: Request):
    try:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        res = await _get_or_extract_player(video_id, f"https://{host}")
        return {
            "ok": True,
            "title": res["videoDetails"]["title"],
            "streams": len(res["streamingData"]["adaptiveFormats"]),
            "itags": [f["itag"] for f in res["streamingData"]["adaptiveFormats"]],
        }
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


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

    range_q = request.query_params.get("range")
    range_hdr = request.headers.get("range")
    if range_q:
        headers["Range"] = f"bytes={range_q}"
    elif range_hdr:
        headers["Range"] = range_hdr

    client = _get_client()
    req = client.build_request("GET", target_url, headers=headers)
    upstream = await client.send(req, stream=True)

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

    return StreamingResponse(body_stream(), status_code=out_status, headers=out_headers)


@app.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def proxy_youtubei(path: str, request: Request):
    raw_body = await request.body()

    if path.rstrip("/") == "player":
        try:
            payload = await request.json()
            video_id = payload.get("videoId")
        except Exception:
            video_id = None

        if video_id:
            try:
                host = request.headers.get("x-forwarded-host") or request.headers.get("host")
                public_base = f"https://{host}"
                result = await _get_or_extract_player(video_id, public_base)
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

    qs = request.url.query
    upstream_url = f"{YT_API_BASE}/{path}" + (f"?{qs}" if qs else "")
    fwd_headers = {}
    for k, v in request.headers.items():
        kl = k.lower()
        if kl in ("host", "content-length", "accept-encoding", "connection", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"):
            continue
        fwd_headers[k] = v

    client = _get_client()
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
