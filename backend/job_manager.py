import asyncio
import json
import os
import shutil
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

from backend.processor import (
    SegmentPlan,
    create_sample_tutorial,
    download_youtube_section,
    download_youtube_subtitles,
    download_youtube_video,
    fetch_youtube_oembed,
    inspect_video_file,
    inspect_youtube,
    plan_segments,
    render_reel,
)


class JobManager:
    def __init__(self, jobs_root: Path):
        self.jobs_root = jobs_root
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.index_file = self.jobs_root / "jobs_index.json"
        self.jobs: dict[str, dict[str, Any]] = {}
        self.subscribers: dict[str, list[asyncio.Queue]] = {}
        self._load_index()

    def _load_index(self) -> None:
        if self.index_file.exists():
            try:
                data = json.loads(self.index_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for job in data.values():
                        if job.get("status") in {"queued", "processing"}:
                            job["status"] = "failed"
                            job["error"] = "Interrupted by server restart"
                            job["message"] = "Interrupted by server restart"
                    self.jobs = data
                    self._save_index()
            except Exception:
                self.jobs = {}

    def _save_index(self) -> None:
        self.index_file.write_text(
            json.dumps(self.jobs, separators=(",", ":")),
            encoding="utf-8",
        )

    def list_jobs(self, owner_id: Optional[str] = None) -> list[dict[str, Any]]:
        jobs = self.jobs.values()
        if owner_id is not None:
            jobs = [j for j in jobs if j.get("owner_id") == owner_id]
        return sorted(
            jobs,
            key=lambda j: j.get("created_at", 0),
            reverse=True,
        )

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        return self.jobs.get(job_id)

    def subscribe(self, job_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self.subscribers.setdefault(job_id, []).append(q)
        return q

    def unsubscribe(self, job_id: str, q: asyncio.Queue) -> None:
        if job_id in self.subscribers and q in self.subscribers[job_id]:
            self.subscribers[job_id].remove(q)

    def _emit(self, job_id: str, event: str, payload: dict[str, Any]) -> None:
        msg = {"event": event, "data": payload}
        for q in list(self.subscribers.get(job_id, [])):
            q.put_nowait(msg)

    def _update_job(self, job_id: str, persist: bool = True, **fields: Any) -> dict[str, Any]:
        job = self.jobs[job_id]
        job.update(fields)
        if persist:
            self._save_index()
        return job

    def delete_job(self, job_id: str, owner_id: Optional[str] = None) -> bool:
        if job_id not in self.jobs:
            return False
        if owner_id is not None and self.jobs[job_id].get("owner_id") != owner_id:
            return False
        job_dir = self.jobs_root / job_id
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        del self.jobs[job_id]
        self._save_index()
        return True

    async def create_and_start_job(
        self,
        source_type: str,
        url: Optional[str] = None,
        upload_path: Optional[Path] = None,
        upload_name: Optional[str] = None,
        target_duration: str = "60",
        style: str = "cleantech",
        crop_mode: str = "center",
        captions_enabled: bool = True,
        owner_id: Optional[str] = None,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:10]
        job_dir = self.jobs_root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        job = {
            "id": job_id,
            "owner_id": owner_id,
            "source_type": source_type,
            "url": url,
            "title": upload_name or url or "Tutorial Short",
            "uploader": "",
            "thumbnail": None,
            "duration": 0,
            "target_duration": target_duration,
            "style": style,
            "crop_mode": crop_mode,
            "captions_enabled": captions_enabled,
            "status": "queued",
            "progress": 0,
            "message": "Starting pipeline...",
            "reels": [],
            "error": None,
            "created_at": time.time(),
        }
        self.jobs[job_id] = job

        if source_type == "youtube" and url:
            meta = await fetch_youtube_oembed(url)
            segments = plan_segments(meta["duration"], target_duration, meta.get("chapters"))
            embed_reels = [
                {
                    "mode": "embed",
                    "video_id": meta["id"],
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
            self._update_job(
                job_id,
                url=meta["url"],
                title=meta["title"],
                uploader=meta["uploader"],
                thumbnail=meta["thumbnail"],
                duration=meta["duration"],
                reels=embed_reels,
                status="completed",
                progress=100,
                message=f"Ready! {len(embed_reels)} scrollable shorts generated.",
            )
            if not os.environ.get("RENDER") or (self.jobs_root.parent / "cookies.txt").exists():
                async def _prewarm() -> None:
                    sem = asyncio.Semaphore(2)
                    async def _grab(r: dict[str, Any]) -> None:
                        async with sem:
                            try:
                                await download_youtube_section(
                                    meta["url"], float(r["start"]), float(r["end"]), job_dir / f"clip_{r['index']:02d}.mp4"
                                )
                            except Exception:
                                pass
                    await asyncio.gather(*(_grab(r) for r in embed_reels[:2]))
                asyncio.create_task(_prewarm())
            return job

        self._save_index()
        asyncio.create_task(
            self._run_job(job_id, job_dir, source_type, url, upload_path, upload_name)
        )
        return job

    async def _run_job(
        self,
        job_id: str,
        job_dir: Path,
        source_type: str,
        url: Optional[str],
        upload_path: Optional[Path],
        upload_name: Optional[str],
    ) -> None:
        job = self.jobs[job_id]
        try:
            self._update_job(job_id, status="processing", progress=5, message="Inspecting source tutorial...")
            self._emit(job_id, "progress", {"progress": 5, "message": "Inspecting source tutorial...", "status": "processing"})

            cues: list[dict] = []
            chapters: list[dict] = []
            use_sections = False
            yt_url: Optional[str] = None
            source_path: Optional[Path] = None

            if source_type == "youtube":
                if not url:
                    raise ValueError("YouTube URL is required.")
                # Fast-path: <1s oEmbed + chapters + parallel background pre-slice of Parts 1-3
                meta = await fetch_youtube_oembed(url)
                self._update_job(
                    job_id,
                    url=meta["url"],
                    title=meta["title"],
                    uploader=meta["uploader"],
                    thumbnail=meta["thumbnail"],
                    duration=meta["duration"],
                    progress=60,
                    message="Building instant scrollable shorts feed...",
                )
                self._emit(job_id, "meta", meta)
                segments = plan_segments(meta["duration"], job["target_duration"], meta.get("chapters"))
                embed_reels = [
                    {
                        "mode": "embed",
                        "video_id": meta["id"],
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
                self._update_job(
                    job_id,
                    reels=embed_reels,
                    status="completed",
                    progress=100,
                    message=f"Ready! {len(embed_reels)} scrollable shorts generated.",
                )
                for r in embed_reels:
                    self._emit(job_id, "reel", r)
                self._emit(job_id, "completed", self.jobs[job_id])

                # Skip heavy background pre-slicing on Render Free unless cookies.txt is loaded
                if not os.environ.get("RENDER") or (self.jobs_root.parent / "cookies.txt").exists():
                    async def _prewarm() -> None:
                        sem = asyncio.Semaphore(2)
                        async def _grab(r: dict[str, Any]) -> None:
                            async with sem:
                                try:
                                    await download_youtube_section(
                                        meta["url"], float(r["start"]), float(r["end"]), job_dir / f"clip_{r['index']:02d}.mp4"
                                    )
                                except Exception:
                                    pass
                        await asyncio.gather(*(_grab(r) for r in embed_reels[:2]))

                    asyncio.create_task(_prewarm())
                return

            elif source_type == "upload":
                if not upload_path or not upload_path.exists():
                    raise ValueError("Uploaded video file not found.")
                dest_source = job_dir / f"source{upload_path.suffix}"
                shutil.move(str(upload_path), str(dest_source))
                source_path = dest_source
                meta = await inspect_video_file(source_path, upload_name or source_path.name)
                total_duration = meta["duration"]
                self._update_job(
                    job_id,
                    title=meta["title"],
                    uploader=meta["uploader"],
                    duration=total_duration,
                    progress=35,
                    message="Analyzing uploaded video...",
                )
                self._emit(job_id, "meta", meta)

            elif source_type == "sample":
                source_path = job_dir / "sample_source.mp4"
                meta = await create_sample_tutorial(source_path)
                total_duration = meta["duration"]
                chapters = meta["chapters"]
                cues = [
                    {"start": 0.5, "end": 5.5, "text": "Step 1: Initialize FastAPI & FFmpeg"},
                    {"start": 6.0, "end": 11.5, "text": "Zero fake delays — pure real-time streaming"},
                    {"start": 12.5, "end": 18.0, "text": "Step 2: Smart 9:16 vertical auto-reframe"},
                    {"start": 18.5, "end": 23.5, "text": "Keeps speakers and code centered"},
                    {"start": 24.5, "end": 30.0, "text": "Step 3: Burn-in dynamic captions"},
                    {"start": 30.5, "end": 35.5, "text": "Export MP4 & SRT shorts instantly"},
                ]
                self._update_job(
                    job_id,
                    title=meta["title"],
                    uploader=meta["uploader"],
                    duration=total_duration,
                    progress=35,
                    message="Sample tutorial ready. Segmenting...",
                )
                self._emit(job_id, "meta", meta)

            else:
                raise ValueError(f"Unsupported source_type: {source_type}")

            # Segment planning
            segments = plan_segments(
                total_duration=total_duration,
                target_duration=job["target_duration"],
                chapters=chapters,
                transcript_cues=cues,
            )

            self._update_job(
                job_id,
                progress=50,
                message=f"Rendering {len(segments)} vertical reel(s)...",
            )
            self._emit(job_id, "progress", {
                "progress": 50,
                "message": f"Rendering {len(segments)} vertical reel(s)...",
                "status": "processing",
            })

            rendered_reels: list[dict[str, Any]] = []
            render_sem = asyncio.Semaphore(3)
            completed_count = 0

            async def process_one(idx: int, seg: SegmentPlan) -> None:
                nonlocal completed_count
                async with render_sem:
                    filename = f"reel_{idx:02d}.mp4"
                    srt_filename = f"reel_{idx:02d}.srt"
                    out_mp4 = job_dir / filename
                    out_srt = job_dir / srt_filename

                    clip_source = source_path
                    is_section = False
                    if use_sections and yt_url:
                        dl_msg = f"Downloading & rendering clip {idx}/{len(segments)}..."
                        self._emit(job_id, "progress", {"progress": max(20, 20 + int(((idx - 1) / len(segments)) * 30)), "message": dl_msg, "status": "processing"})
                        clip_path = job_dir / f"clip_{seg.index:02d}.mp4"
                        clip_source = await download_youtube_section(yt_url, seg.start, seg.start + seg.duration, clip_path)
                        is_section = True

                    assert clip_source is not None
                    render_seg = (
                        SegmentPlan(
                            index=seg.index,
                            total=seg.total,
                            title=seg.title,
                            start=0.0,
                            duration=seg.duration,
                            cues=seg.cues,
                        )
                        if is_section
                        else seg
                    )

                    await render_reel(
                        source_path=clip_source,
                        segment=render_seg,
                        style=job["style"],
                        crop_mode=job["crop_mode"],
                        captions_enabled=job["captions_enabled"],
                        output_mp4=out_mp4,
                        output_srt=out_srt,
                    )

                    size_bytes = out_mp4.stat().st_size if out_mp4.exists() else 0
                    reel_info = {
                        "mode": "mp4",
                        "index": seg.index,
                        "total": seg.total,
                        "title": seg.title,
                        "start": seg.start,
                        "duration": round(seg.duration, 1),
                        "filename": filename,
                        "srt_filename": srt_filename,
                        "size_mb": round(size_bytes / (1024 * 1024), 2),
                        "video_url": f"/api/reels/{job_id}/{filename}",
                        "download_url": f"/api/reels/{job_id}/{filename}/download",
                        "srt_url": f"/api/reels/{job_id}/{filename}/srt",
                        "cues": seg.cues,
                    }
                    rendered_reels.append(reel_info)
                    rendered_reels.sort(key=lambda r: r["index"])
                    completed_count += 1
                    pct = 50 + int((completed_count / len(segments)) * 48)
                    msg = f"Rendered {completed_count}/{len(segments)}: {seg.title}"
                    self._update_job(job_id, reels=rendered_reels, progress=pct, message=msg)
                    self._emit(job_id, "reel", reel_info)
                    self._emit(job_id, "progress", {"progress": pct, "message": msg, "status": "processing"})

            await asyncio.gather(*(process_one(idx, seg) for idx, seg in enumerate(segments, start=1)))

            self._update_job(
                job_id,
                status="completed",
                progress=100,
                message=f"Generated {len(rendered_reels)} vertical reel(s)!",
            )
            self._emit(job_id, "completed", self.jobs[job_id])

        except Exception as exc:
            err_msg = str(exc)
            self._update_job(
                job_id,
                status="failed",
                error=err_msg,
                message=f"Failed: {err_msg}",
            )
            self._emit(job_id, "error", {"error": err_msg, "status": "failed"})
