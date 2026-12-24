import asyncio
import json
import os
import re
import secrets
import shutil
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from backend.billing import (
    PRO_COOKIE_NAME,
    PRO_INR_PAISE,
    create_checkout_session,
    create_razorpay_checkout,
    dodo_configured,
    get_pro_secret,
    razorpay_configured,
    restore_subscription_by_email,
    sign_pro_token,
    verify_checkout_result,
    verify_pro_token,
    verify_razorpay_payment,
)

from backend.job_manager import JobManager
from backend.processor import (
    SegmentPlan,
    _ensure_cookies_file,
    _resolve_direct_url,
    check_dependencies,
    detect_thumbnail_crop_x,
    download_youtube_section,
    fetch_youtube_oembed,
    normalize_youtube_url,
    plan_segments,
    render_reel,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path.home() / ".tutorial_shorts"
JOBS_DIR = DATA_DIR / "jobs"
UPLOADS_DIR = DATA_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
PRO_SECRET = get_pro_secret(DATA_DIR)
CLIENT_COOKIE_NAME = "ts_uid"


def _get_or_create_client_id(request: Request) -> tuple[str, bool]:
    raw = (request.cookies.get(CLIENT_COOKIE_NAME) or "").strip()
    if re.fullmatch(r"[a-f0-9]{16,32}", raw):
        return raw, False
    return secrets.token_hex(16), True


def _set_client_cookie(response: JSONResponse, client_id: str, request: Request) -> None:
    response.set_cookie(
        key=CLIENT_COOKIE_NAME,
        value=client_id,
        max_age=365 * 86400,
        httponly=True,
        samesite="lax",
        secure=_public_base_url(request).startswith("https://"),
    )


def _public_base_url(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def _get_pro_payload(request: Request) -> Optional[dict]:
    token = request.cookies.get(PRO_COOKIE_NAME) or request.headers.get("x-pro-token")
    return verify_pro_token(token, PRO_SECRET)


def _require_pro(request: Request) -> dict:
    payload = _get_pro_payload(request)
    if not payload:
        raise HTTPException(
            status_code=402,
            detail="Pro subscription ($1/month) required to download shorts.",
        )
    return payload


def _set_pro_cookie(response: JSONResponse, token: str, request: Request) -> None:
    response.set_cookie(
        key=PRO_COOKIE_NAME,
        value=token,
        max_age=32 * 86400,
        httponly=True,
        samesite="lax",
        secure=_public_base_url(request).startswith("https://"),
    )


class RestoreProRequest(BaseModel):
    email: str


class CheckoutRequest(BaseModel):
    currency: str = "USD"


class RazorpayVerifyRequest(BaseModel):
    razorpay_payment_id: str
    razorpay_signature: str
    razorpay_subscription_id: str = ""
    razorpay_order_id: str = ""
    email: str = ""


MAX_UPLOAD_BYTES = 500 * 1024 * 1024
MAX_COOKIES_BYTES = 1024 * 1024
VALID_DURATIONS = {"30", "60", "90", "full"}
VALID_STYLES = {"minimalist", "hormozi", "cleantech"}
VALID_CROPS = {"center", "left", "right", "auto"}


def _is_valid_crop_mode(crop_mode: str) -> bool:
    if crop_mode in VALID_CROPS:
        return True
    if crop_mode.startswith("manual:"):
        try:
            pct = float(crop_mode.split(":", 1)[1])
            return 0.0 <= pct <= 100.0
        except ValueError:
            return False
    return False


def _safe_job_id(job_id: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{4,32}", job_id):
        raise HTTPException(status_code=400, detail="Invalid job ID")
    return job_id


def _validate_options(target_duration: str, style: str, crop_mode: str) -> None:
    if target_duration not in VALID_DURATIONS:
        raise HTTPException(status_code=400, detail="Invalid target_duration")
    if style not in VALID_STYLES:
        raise HTTPException(status_code=400, detail="Invalid style")
    if not _is_valid_crop_mode(crop_mode):
        raise HTTPException(status_code=400, detail="Invalid crop_mode")

# Migrate existing workspace jobs once so Live Server file-watcher never reloads on writes
_legacy_jobs = BASE_DIR / "jobs"
if _legacy_jobs.exists() and not (JOBS_DIR / "jobs_index.json").exists():
    shutil.copytree(_legacy_jobs, JOBS_DIR, dirs_exist_ok=True)

app = FastAPI(title="Tutorial Shorts Repurposer API", version="1.0.0")
app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

job_manager = JobManager(JOBS_DIR)
_INDEX_CACHE: tuple[float, str] = (0.0, "")


class InspectRequest(BaseModel):
    url: str


class DetectCropRequest(BaseModel):
    thumbnail: str = ""
    title: str = ""


class CreateJobRequest(BaseModel):
    source_type: str = "youtube"  # "youtube"
    url: Optional[str] = None
    target_duration: str = "60"
    style: str = "cleantech"
    crop_mode: str = "center"
    captions_enabled: bool = True


class SyncDurationRequest(BaseModel):
    duration: float


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_frontend():
    global _INDEX_CACHE
    index_file = BASE_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    mtime = index_file.stat().st_mtime
    if _INDEX_CACHE[0] != mtime:
        _INDEX_CACHE = (mtime, index_file.read_text(encoding="utf-8"))
    return HTMLResponse(
        content=_INDEX_CACHE[1],
        headers={"Cache-Control": "no-cache"},
    )


@app.api_route("/ping", methods=["GET", "HEAD"])
async def ping():
    return {"ok": True}


@app.get("/favicon.svg")
@app.get("/favicon.ico")
async def serve_favicon():
    icon_file = BASE_DIR / "favicon.svg"
    if not icon_file.exists():
        raise HTTPException(status_code=404, detail="favicon.svg not found")
    return FileResponse(
        path=icon_file,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/manifest.webmanifest")
async def serve_manifest():
    manifest_file = BASE_DIR / "manifest.webmanifest"
    if not manifest_file.exists():
        raise HTTPException(status_code=404, detail="manifest.webmanifest not found")
    return FileResponse(
        path=manifest_file,
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/sw.js")
async def serve_sw():
    sw_file = BASE_DIR / "sw.js"
    if not sw_file.exists():
        raise HTTPException(status_code=404, detail="sw.js not found")
    return FileResponse(
        path=sw_file,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/icon-192.png")
@app.get("/icon-512.png")
async def serve_pwa_icon(request: Request):
    name = "icon-512.png" if request.url.path.endswith("512.png") else "icon-192.png"
    icon_file = BASE_DIR / name
    if not icon_file.exists():
        raise HTTPException(status_code=404, detail=f"{name} not found")
    return FileResponse(
        path=icon_file,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.api_route("/api/health", methods=["GET", "HEAD"])
async def health_check():
    if not hasattr(health_check, "_deps"):
        health_check._deps = check_dependencies()
    deps = health_check._deps
    cookies_exists = _ensure_cookies_file() is not None
    return {
        "status": "ok" if (deps["ffmpeg"] and deps["yt_dlp"]) else "degraded",
        "dependencies": deps,
        "cookies_configured": cookies_exists,
        "is_cloud": bool(os.environ.get("RENDER")),
    }


@app.post("/api/cookies")
async def upload_cookies(file: UploadFile = File(...)):
    content = await file.read(MAX_COOKIES_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="Empty cookies file.")
    if len(content) > MAX_COOKIES_BYTES:
        raise HTTPException(status_code=413, detail="Cookies file too large (max 1 MB).")
    (BASE_DIR / "cookies.txt").write_bytes(content)
    return {"saved": True}


@app.post("/api/inspect")
async def inspect_url(req: InspectRequest):
    canonical = normalize_youtube_url(req.url)
    if not canonical:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL.")
    try:
        return await fetch_youtube_oembed(canonical)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/ai/detect-crop")
async def ai_detect_crop(req: DetectCropRequest):
    if not req.thumbnail.startswith(("https://", "http://")):
        return {"crop_x": 50}
    crop_x = await detect_thumbnail_crop_x(req.thumbnail, req.title)
    return {"crop_x": crop_x}


@app.post("/api/jobs")
async def create_job(req: CreateJobRequest, request: Request):
    _validate_options(req.target_duration, req.style, req.crop_mode)
    if req.source_type == "youtube":
        if not req.url or not normalize_youtube_url(req.url):
            raise HTTPException(status_code=400, detail="Please enter a valid YouTube URL.")
    else:
        raise HTTPException(status_code=400, detail="Invalid source_type. Use 'youtube' or /api/upload.")

    client_id, is_new = _get_or_create_client_id(request)
    job = await job_manager.create_and_start_job(
        source_type=req.source_type,
        url=req.url,
        target_duration=req.target_duration,
        style=req.style,
        crop_mode=req.crop_mode,
        captions_enabled=req.captions_enabled,
        owner_id=client_id,
    )
    response = JSONResponse(job)
    if is_new:
        _set_client_cookie(response, client_id, request)
    return response


@app.post("/api/upload")
async def create_upload_job(
    request: Request,
    file: UploadFile = File(...),
    target_duration: str = Form("60"),
    style: str = Form("cleantech"),
    crop_mode: str = Form("center"),
    captions_enabled: bool = Form(True),
):
    _validate_options(target_duration, style, crop_mode)
    ext = Path(file.filename or "video.mp4").suffix.lower()
    if ext not in {".mp4", ".mov", ".webm", ".mkv", ".avi"}:
        raise HTTPException(status_code=400, detail="Unsupported video format. Please upload MP4, MOV, WebM, or MKV.")

    temp_path = UPLOADS_DIR / f"{uuid.uuid4().hex}{ext}"
    total_bytes = 0
    try:
        with temp_path.open("wb") as f:
            while chunk := await file.read(4 * 1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Video exceeds 500 MB limit.")
                await asyncio.to_thread(f.write, chunk)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise

    client_id, is_new = _get_or_create_client_id(request)
    job = await job_manager.create_and_start_job(
        source_type="upload",
        upload_path=temp_path,
        upload_name=Path(file.filename or "Uploaded Tutorial").name,
        target_duration=target_duration,
        style=style,
        crop_mode=crop_mode,
        captions_enabled=captions_enabled,
        owner_id=client_id,
    )
    response = JSONResponse(job)
    if is_new:
        _set_client_cookie(response, client_id, request)
    return response


@app.get("/api/jobs")
async def list_jobs(request: Request):
    client_id, is_new = _get_or_create_client_id(request)
    response = JSONResponse({"jobs": job_manager.list_jobs(owner_id=client_id)})
    if is_new:
        _set_client_cookie(response, client_id, request)
    return response


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    job = job_manager.get_job(_safe_job_id(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/api/jobs/{job_id}/sync-duration")
async def sync_job_duration(job_id: str, body: SyncDurationRequest):
    safe_id = _safe_job_id(job_id)
    job = job_manager.get_job(safe_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("source_type") != "youtube" or body.duration <= 10.0 or body.duration > 86400.0:
        return job

    first_reel = (job.get("reels") or [{}])[0]
    vid = first_reel.get("video_id") or ""
    if not vid:
        return job

    segments = plan_segments(float(body.duration), job.get("target_duration", "60"))
    embed_reels = [
        {
            "mode": "embed",
            "video_id": vid,
            "index": seg.index,
            "total": seg.total,
            "title": seg.title,
            "start": int(seg.start),
            "end": int(seg.start + seg.duration),
            "duration": round(seg.duration, 1),
            "cues": seg.cues,
        }
        for seg in segments
    ]
    updated = job_manager._update_job(
        safe_id,
        duration=float(body.duration),
        reels=embed_reels,
        message=f"Ready! {len(embed_reels)} scrollable shorts generated.",
    )
    return updated


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str, request: Request):
    client_id, _ = _get_or_create_client_id(request)
    deleted = job_manager.delete_job(_safe_job_id(job_id), owner_id=client_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"deleted": True, "id": job_id}


@app.get("/api/jobs/{job_id}/stream")
async def stream_job(job_id: str):
    job = job_manager.get_job(_safe_job_id(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    async def event_generator():
        # Send immediate snapshot so client never waits
        yield f"event: snapshot\ndata: {json.dumps(job)}\n\n"
        if job["status"] in {"completed", "failed"}:
            return

        q = job_manager.subscribe(job_id)
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
                    if msg["event"] in {"completed", "error"}:
                        break
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    current = job_manager.get_job(job_id)
                    if not current or current["status"] in {"completed", "failed"}:
                        break
        finally:
            job_manager.unsubscribe(job_id, q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/jobs/{job_id}/reels/{index}/prefetch")
async def prefetch_next_reels(job_id: str, index: int):
    # Avoid firing background yt-dlp bursts on Render shared IPs unless proxied
    if os.environ.get("RENDER") and not os.environ.get("YTDLP_PROXY"):
        return {"queued": 0}
    job = job_manager.get_job(_safe_job_id(job_id))
    if not job or not job.get("url"):
        return {"queued": 0}

    targets = [
        r for r in job.get("reels", [])
        if index < int(r.get("index", 0)) <= index + 3
    ]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    async def _run() -> None:
        sem = asyncio.Semaphore(3)
        async def _grab(r: dict) -> None:
            async with sem:
                clip_path = job_dir / f"clip_{int(r['index']):02d}.mp4"
                if not clip_path.exists():
                    try:
                        await download_youtube_section(
                            job["url"], float(r["start"]), float(r["end"]), clip_path
                        )
                    except Exception:
                        pass
        await asyncio.gather(*(_grab(r) for r in targets))

    asyncio.create_task(_run())
    return {"queued": len(targets)}


@app.get("/api/jobs/{job_id}/reels/{index}/clip")
async def stream_clip_reel(job_id: str, index: int):
    job = job_manager.get_job(_safe_job_id(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    reel = next((r for r in job.get("reels", []) if r.get("index") == index), None)
    if not reel:
        raise HTTPException(status_code=404, detail="Reel not found")

    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    clip_path = job_dir / f"clip_{index:02d}.mp4"
    if not clip_path.exists():
        if not job.get("url"):
            raise HTTPException(status_code=404, detail="Source URL unavailable")
        try:
            clip_path = await download_youtube_section(
                job["url"], float(reel["start"]), float(reel["end"]), clip_path
            )
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    return FileResponse(
        path=clip_path,
        media_type="video/mp4",
        headers={"Cache-Control": "public, max-age=86400"},
    )


_DOWNLOAD_TASKS: dict[str, asyncio.Task] = {}
_DOWNLOAD_ERRORS: dict[str, str] = {}


async def _prepare_reel_mp4(job: dict, job_id: str, index: int, reel: dict) -> Path:
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = job_dir / f"reel_{index:02d}.mp4"
    out_srt = job_dir / f"reel_{index:02d}.srt"
    if out_mp4.exists() and out_mp4.stat().st_size > 1000:
        return out_mp4
    if reel.get("mode") != "embed" or not job.get("url"):
        raise RuntimeError("Reel file not available")

    clip_path = job_dir / f"clip_{index:02d}.mp4"
    crop_mode = job.get("crop_mode", "center")
    if crop_mode == "auto" and reel.get("crop_x") is not None:
        crop_mode = f"manual:{reel['crop_x']}"

    # Fast path: single-pass direct stream cut + 9:16 render when clip isn't cached yet
    if not clip_path.exists():
        direct_url = await _resolve_direct_url(job["url"])
        if direct_url:
            try:
                seg_direct = SegmentPlan(
                    index=index,
                    total=int(reel["total"]),
                    title=reel["title"],
                    start=float(reel["start"]),
                    duration=float(reel["duration"]),
                    cues=reel.get("cues") or [],
                )
                await render_reel(
                    source_path=direct_url,  # type: ignore[arg-type]
                    segment=seg_direct,
                    style=job.get("style", "cleantech"),
                    crop_mode=crop_mode,
                    captions_enabled=bool(job.get("captions_enabled", True)),
                    output_mp4=out_mp4,
                    output_srt=out_srt,
                )
                return out_mp4
            except Exception:
                out_mp4.unlink(missing_ok=True)

    clip_source = await download_youtube_section(
        job["url"], float(reel["start"]), float(reel["end"]), clip_path
    )
    seg = SegmentPlan(
        index=index,
        total=int(reel["total"]),
        title=reel["title"],
        start=0.0,
        duration=float(reel["duration"]),
        cues=reel.get("cues") or [],
    )
    await render_reel(
        source_path=clip_source,
        segment=seg,
        style=job.get("style", "cleantech"),
        crop_mode=crop_mode,
        captions_enabled=bool(job.get("captions_enabled", True)),
        output_mp4=out_mp4,
        output_srt=out_srt,
    )
    return out_mp4


@app.post("/api/jobs/{job_id}/reels/{index}/prepare-download")
async def prepare_reel_download(job_id: str, index: int, request: Request):
    _require_pro(request)
    job = job_manager.get_job(_safe_job_id(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    reel = next((r for r in job.get("reels", []) if r.get("index") == index), None)
    if not reel:
        raise HTTPException(status_code=404, detail="Reel not found")

    key = f"{job_id}:{index}"
    out_mp4 = JOBS_DIR / job_id / f"reel_{index:02d}.mp4"
    if out_mp4.exists() and out_mp4.stat().st_size > 1000:
        _DOWNLOAD_ERRORS.pop(key, None)
        return {"status": "ready", "download_url": f"/api/jobs/{job_id}/reels/{index}/render-download"}

    if key in _DOWNLOAD_ERRORS:
        err_msg = _DOWNLOAD_ERRORS.pop(key)
        return {"status": "error", "detail": err_msg}

    task = _DOWNLOAD_TASKS.get(key)
    if task is None or task.done():
        async def _worker() -> None:
            try:
                await _prepare_reel_mp4(job, job_id, index, reel)
            except Exception as exc:
                err_str = str(exc)
                if "not a bot" in err_str.lower() or "sign in" in err_str.lower():
                    _DOWNLOAD_ERRORS[key] = "YouTube requires fresh cookies.txt on this network. Load cookies.txt on the home page and retry."
                else:
                    _DOWNLOAD_ERRORS[key] = f"Download failed: {err_str}"
            finally:
                _DOWNLOAD_TASKS.pop(key, None)

        _DOWNLOAD_TASKS[key] = asyncio.create_task(_worker())

    return {"status": "preparing"}


@app.get("/api/jobs/{job_id}/reels/{index}/render-download")
async def render_and_download_reel(job_id: str, index: int, request: Request):
    _require_pro(request)
    job = job_manager.get_job(_safe_job_id(job_id))
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    reel = next((r for r in job.get("reels", []) if r.get("index") == index), None)
    if not reel:
        raise HTTPException(status_code=404, detail="Reel not found")

    try:
        out_mp4 = await _prepare_reel_mp4(job, job_id, index, reel)
    except Exception as exc:
        err_str = str(exc)
        if "not a bot" in err_str.lower() or "sign in" in err_str.lower():
            raise HTTPException(
                status_code=422,
                detail="YouTube requires fresh cookies.txt to download MP4s on this network. Load cookies.txt on the home page and retry.",
            )
        raise HTTPException(status_code=500, detail=f"Download failed: {err_str}")

    return FileResponse(
        path=out_mp4,
        media_type="video/mp4",
        filename=f"short_{job_id}_part_{index:02d}.mp4",
    )


@app.get("/api/reels/{job_id}/{filename}")
async def serve_reel(job_id: str, filename: str):
    safe_name = Path(filename).name
    file_path = JOBS_DIR / _safe_job_id(job_id) / safe_name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Reel not found")
    return FileResponse(
        path=file_path,
        media_type="video/mp4",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/reels/{job_id}/{filename}/download")
async def download_reel(job_id: str, filename: str, request: Request):
    _require_pro(request)
    safe_name = Path(filename).name
    file_path = JOBS_DIR / _safe_job_id(job_id) / safe_name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Reel not found")
    return FileResponse(
        path=file_path,
        media_type="video/mp4",
        filename=f"short_{job_id}_{safe_name}",
    )


@app.get("/api/reels/{job_id}/{filename}/srt")
async def download_reel_srt(job_id: str, filename: str, request: Request):
    _require_pro(request)
    safe_stem = Path(filename).stem
    srt_path = JOBS_DIR / _safe_job_id(job_id) / f"{safe_stem}.srt"
    if not srt_path.exists():
        raise HTTPException(status_code=404, detail="SRT file not found")
    return FileResponse(
        path=srt_path,
        media_type="text/plain; charset=utf-8",
        filename=f"short_{job_id}_{safe_stem}.srt",
    )


@app.get("/api/pro/status")
async def pro_status(request: Request):
    payload = _get_pro_payload(request)
    return {
        "pro": bool(payload),
        "email": payload.get("email") if payload else None,
        "price": "$1/month",
        "price_inr": f"₹{PRO_INR_PAISE // 100}/month",
        "inr_paise": PRO_INR_PAISE,
        "provider": "dual",
        "dodo_configured": dodo_configured(),
        "razorpay_configured": razorpay_configured(),
        "billing_configured": dodo_configured() or razorpay_configured(),
    }


@app.post("/api/pro/checkout")
async def pro_checkout(request: Request, body: Optional[CheckoutRequest] = None):
    currency = (body.currency if body else "USD").strip().upper()
    if currency == "INR":
        if not razorpay_configured():
            raise HTTPException(
                status_code=503,
                detail="Razorpay is not configured yet (set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET).",
            )
        try:
            return create_razorpay_checkout(DATA_DIR)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    if not dodo_configured():
        raise HTTPException(
            status_code=503,
            detail="Dodo Payments is not configured yet (set DODO_PAYMENTS_API_KEY and DODO_PRODUCT_ID).",
        )
    try:
        checkout_url = create_checkout_session(_public_base_url(request))
        return {"provider": "dodo", "url": checkout_url}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/pro/razorpay/verify")
async def pro_razorpay_verify(body: RazorpayVerifyRequest, request: Request):
    if not razorpay_configured():
        raise HTTPException(status_code=503, detail="Razorpay is not configured.")
    try:
        email, sub_id = verify_razorpay_payment(
            payment_id=body.razorpay_payment_id,
            signature=body.razorpay_signature,
            subscription_id=body.razorpay_subscription_id,
            order_id=body.razorpay_order_id,
            email=body.email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    token = sign_pro_token(email=email, sub_id=sub_id, secret=PRO_SECRET)
    response = JSONResponse({"pro": True, "email": email})
    _set_pro_cookie(response, token, request)
    return response


@app.get("/api/pro/verify")
async def pro_verify(request: Request, subscription_id: str = "", payment_id: str = ""):
    if not dodo_configured():
        raise HTTPException(status_code=503, detail="Dodo Payments is not configured.")
    try:
        email, sub_id = verify_checkout_result(subscription_id=subscription_id, payment_id=payment_id)
    except ValueError as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    token = sign_pro_token(email=email, sub_id=sub_id, secret=PRO_SECRET)
    response = JSONResponse({"pro": True, "email": email})
    _set_pro_cookie(response, token, request)
    return response


@app.post("/api/pro/restore")
async def pro_restore(body: RestoreProRequest, request: Request):
    if not (dodo_configured() or razorpay_configured()):
        raise HTTPException(status_code=503, detail="Billing is not configured yet.")
    try:
        email, sub_id = restore_subscription_by_email(body.email)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    token = sign_pro_token(email=email, sub_id=sub_id, secret=PRO_SECRET)
    response = JSONResponse({"pro": True, "email": email})
    _set_pro_cookie(response, token, request)
    return response


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)
