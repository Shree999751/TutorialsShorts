import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable, Optional


@dataclass
class SegmentPlan:
    index: int
    total: int
    title: str
    start: float
    duration: float
    cues: list[dict]


def check_dependencies() -> dict:
    """Verify ffmpeg, ffprobe, and yt-dlp availability."""
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    ytdlp_path = shutil.which("yt-dlp")
    if not ytdlp_path:
        # Check inside current python venv Scripts
        import sys
        venv_ytdlp = Path(sys.executable).parent / "yt-dlp.exe"
        if venv_ytdlp.exists():
            ytdlp_path = str(venv_ytdlp)
    return {
        "ffmpeg": bool(ffmpeg_path),
        "ffprobe": bool(ffprobe_path),
        "yt_dlp": bool(ytdlp_path),
        "ffmpeg_path": ffmpeg_path,
        "ffprobe_path": ffprobe_path,
        "ytdlp_path": ytdlp_path,
    }


def _ensure_cookies_file() -> Optional[Path]:
    """Load YouTube cookies.txt from disk or YOUTUBE_COOKIES_B64 / YOUTUBE_COOKIES env vars."""
    cookies_file = Path(__file__).resolve().parent.parent / "cookies.txt"
    if cookies_file.exists() and cookies_file.stat().st_size > 20:
        return cookies_file
    b64 = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()
    raw = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if b64:
        try:
            import base64
            cookies_file.write_bytes(base64.b64decode(b64))
            return cookies_file
        except Exception:
            pass
    if raw:
        cookies_file.write_text(raw, encoding="utf-8")
        return cookies_file
    return None


def _get_ytdlp_cmd(player_clients: Optional[str] = None, use_cookies: bool = True) -> list[str]:
    import sys
    venv_ytdlp = Path(sys.executable).parent / "yt-dlp.exe"
    if venv_ytdlp.exists():
        base = [str(venv_ytdlp)]
    elif shutil.which("yt-dlp"):
        base = ["yt-dlp"]
    else:
        base = [sys.executable, "-m", "yt_dlp"]

    if shutil.which("node"):
        base.extend(["--js-runtimes", "node"])

    base.extend(["--force-ipv4", "--socket-timeout", "8", "--no-check-certificates"])

    proxy_url = os.environ.get("YTDLP_PROXY", "").strip()
    if proxy_url:
        base.extend(["--proxy", proxy_url])

    cookies_file = _ensure_cookies_file() if use_cookies else None
    if cookies_file:
        base.extend(["--cookies", str(cookies_file)])
        if player_clients:
            base.extend(["--extractor-args", f"youtube:player_client={player_clients}"])
    else:
        clients = player_clients or "tv_simply,ios,android_vr,mweb,web"
        base.extend(["--extractor-args", f"youtube:player_client={clients}"])
    return base


def extract_youtube_id(url: str) -> Optional[str]:
    from urllib.parse import parse_qs, urlparse

    raw = url.strip()
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}:
        return None
    if host == "youtu.be":
        vid = parsed.path.lstrip("/").split("/")[0]
        return vid if re.fullmatch(r"[a-zA-Z0-9_-]{11}", vid) else None
    qs_v = parse_qs(parsed.query).get("v", [])
    if qs_v and re.fullmatch(r"[a-zA-Z0-9_-]{11}", qs_v[0]):
        return qs_v[0]
    m = re.match(r"^/(?:shorts|embed|live)/([a-zA-Z0-9_-]{11})(?:[/?#]|$)", parsed.path)
    return m.group(1) if m else None


def normalize_youtube_url(url: str) -> Optional[str]:
    """Validate and extract YouTube video ID, returning canonical watch URL."""
    vid = extract_youtube_id(url)
    return f"https://www.youtube.com/watch?v={vid}" if vid else None


async def run_subprocess(cmd: list[str], cwd: Optional[str] = None) -> tuple[int, str, str]:
    """Run a subprocess asynchronously without blocking the event loop."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
    )
    stdout, stderr = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


_OEMBED_CACHE: dict[str, tuple[float, dict]] = {}


async def fetch_youtube_oembed(url: str) -> dict:
    """Fast metadata + duration + chapters via parallel YouTube oEmbed & watch page (<1s, cached 15m)."""
    import concurrent.futures
    import urllib.request
    import urllib.parse

    vid = extract_youtube_id(url)
    if not vid:
        raise ValueError("Invalid YouTube URL.")
    now = time.time()
    cached = _OEMBED_CACHE.get(vid)
    if cached and cached[0] > now:
        return dict(cached[1])
    canonical = f"https://www.youtube.com/watch?v={vid}"

    def _get_oembed() -> dict:
        oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(canonical)}&format=json"
        with urllib.request.urlopen(oembed_url, timeout=4) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _parse_iso_duration(iso_str: str) -> Optional[float]:
        m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso_str or "")
        if not m or not any(m.groups()):
            return None
        h, mins, s = (int(x or 0) for x in m.groups())
        return float(h * 3600 + mins * 60 + s)

    def _get_watch_meta() -> tuple[float, list[dict]]:
        import gzip
        duration: Optional[float] = None
        chapters: list[dict] = []
        try:
            req = urllib.request.Request(
                canonical,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip",
                    "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+667",
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
            html = raw.decode("utf-8", errors="replace")

            m = re.search(r'"lengthSeconds"\s*:\s*"(\d+)"', html)
            if m:
                duration = float(m.group(1))
            if not duration:
                m_ms = re.search(r'"approxDurationMs"\s*:\s*"(\d+)"', html)
                if m_ms:
                    duration = int(m_ms.group(1)) / 1000.0
            if not duration:
                m_iso = re.search(r'itemprop="duration"\s+content="(PT[^"]+)"', html)
                if m_iso:
                    duration = _parse_iso_duration(m_iso.group(1))

            ch_matches = re.findall(
                r'"chapterRenderer":\{"title":\{"simpleText":"([^"]+)"\},"timeRangeStartMillis":(\d+)',
                html,
            )
            for idx, (ch_title, ms_str) in enumerate(ch_matches):
                start_s = int(ms_str) / 1000.0
                end_s = int(ch_matches[idx + 1][1]) / 1000.0 if idx + 1 < len(ch_matches) else (duration or 1800.0)
                chapters.append({"title": ch_title, "start_time": start_s, "end_time": end_s})
        except Exception:
            pass

        if not duration:
            for client_ctx, ua in (
                ({"clientName": "TVHTML5", "clientVersion": "7.20240724.13.00", "hl": "en", "gl": "US"}, "Mozilla/5.0 (SMART-TV; Linux; Tizen 6.0) AppleWebKit/537.36"),
                ({"clientName": "ANDROID", "clientVersion": "19.09.37", "hl": "en", "gl": "US"}, "com.google.android.youtube/19.09.37 (Linux; U; Android 14)"),
            ):
                try:
                    p_req = urllib.request.Request(
                        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                        data=json.dumps({"videoId": vid, "context": {"client": client_ctx}}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "User-Agent": ua},
                        method="POST",
                    )
                    with urllib.request.urlopen(p_req, timeout=4) as p_resp:
                        pdata = json.loads(p_resp.read().decode("utf-8", errors="replace"))
                    ls = (pdata.get("videoDetails") or {}).get("lengthSeconds")
                    if ls and float(ls) > 0:
                        duration = float(ls)
                        break
                except Exception:
                    pass

        return float(duration or 1800.0), chapters, bool(duration)

    def _fetch() -> dict:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_oe = pool.submit(_get_oembed)
            f_wm = pool.submit(_get_watch_meta)
            oe = f_oe.result()
            duration, chapters, duration_exact = f_wm.result()
        result = {
            "source": "youtube",
            "url": canonical,
            "id": vid,
            "title": oe.get("title") or "YouTube Tutorial",
            "uploader": oe.get("author_name") or "YouTube Creator",
            "duration": duration,
            "duration_exact": duration_exact,
            "thumbnail": oe.get("thumbnail_url") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "chapters": chapters,
            "has_captions": False,
        }
        if duration_exact:
            _OEMBED_CACHE[vid] = (time.time() + 900, result)
        return dict(result)

    return await asyncio.to_thread(_fetch)


async def inspect_youtube(url: str) -> dict:
    """Fetch YouTube metadata and chapters quickly using yt-dlp."""
    canonical = normalize_youtube_url(url)
    if not canonical:
        raise ValueError("Invalid YouTube URL. Please provide a valid youtube.com or youtu.be link.")

    cmd = _get_ytdlp_cmd() + [
        "--dump-single-json",
        "--no-playlist",
        "--skip-download",
        "--no-warnings",
        canonical,
    ]
    code, out, err = await run_subprocess(cmd)
    if code != 0 or not out.strip():
        if "not a bot" in err.lower() or "sign in" in err.lower():
            cookies_path = Path(__file__).resolve().parent.parent / "cookies.txt"
            raise RuntimeError(
                f"YouTube requires authentication on this network. Export your YouTube cookies to {cookies_path} and retry, or use Upload Video."
            )
        raise RuntimeError(f"Could not inspect YouTube video: {err.strip() or 'Unknown error'}")

    data = json.loads(out)
    chapters = [
        {
            "title": ch.get("title") or f"Step {idx + 1}",
            "start_time": float(ch.get("start_time", 0)),
            "end_time": float(ch.get("end_time", 0)),
        }
        for idx, ch in enumerate(data.get("chapters") or [])
    ]

    return {
        "source": "youtube",
        "url": canonical,
        "id": data.get("id"),
        "title": data.get("title") or "Untitled Tutorial",
        "uploader": data.get("uploader") or data.get("channel") or "YouTube Creator",
        "duration": float(data.get("duration") or 0),
        "thumbnail": data.get("thumbnail") or f"https://i.ytimg.com/vi/{data.get('id')}/hqdefault.jpg",
        "chapters": chapters,
        "has_captions": bool(data.get("subtitles") or data.get("automatic_captions")),
    }


async def inspect_video_file(file_path: Path, original_name: str) -> dict:
    """Inspect a local video file using ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    code, out, err = await run_subprocess(cmd)
    if code != 0 or not out.strip():
        raise RuntimeError(f"Failed to read video metadata: {err.strip()}")

    data = json.loads(out)
    fmt = data.get("format", {})
    duration = float(fmt.get("duration") or 0)
    video_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})

    return {
        "source": "upload",
        "title": Path(original_name).stem.replace("_", " ").replace("-", " ").title(),
        "uploader": "Local Upload",
        "duration": duration,
        "width": int(video_stream.get("width") or 1920),
        "height": int(video_stream.get("height") or 1080),
        "thumbnail": None,
        "chapters": [],
        "has_captions": False,
    }


def _parse_vtt_timestamp(ts: str) -> float:
    parts = ts.strip().replace(",", ".").split(":")
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    elif len(parts) == 2:
        m, s = parts
        return int(m) * 60 + float(s)
    return 0.0


def parse_vtt_file(vtt_path: Path) -> list[dict]:
    """Parse WebVTT cues into [{start, end, text}]."""
    if not vtt_path.exists():
        return []
    content = vtt_path.read_text(encoding="utf-8", errors="replace")
    cues = []
    blocks = re.split(r"\r?\n\r?\n", content)
    for block in blocks:
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        time_line = next((l for l in lines if "-->" in l), None)
        if not time_line:
            continue
        m = re.match(r"([\d:\.]+)\s*-->\s*([\d:\.]+)", time_line)
        if not m:
            continue
        start = _parse_vtt_timestamp(m.group(1))
        end = _parse_vtt_timestamp(m.group(2))
        idx = lines.index(time_line)
        raw_text = " ".join(lines[idx + 1:])
        clean_text = re.sub(r"<[^>]+>", "", raw_text).strip()
        if clean_text and end > start:
            cues.append({"start": start, "end": end, "text": clean_text})
    return cues


def plan_segments(
    total_duration: float,
    target_duration: str,
    chapters: Optional[list[dict]] = None,
    transcript_cues: Optional[list[dict]] = None,
) -> list[SegmentPlan]:
    """Divide a tutorial into vertical reel segments."""
    total_duration = max(total_duration, 5.0)
    chapters = chapters or []
    transcript_cues = transcript_cues or []

    raw_segments: list[tuple[str, float, float]] = []

    if target_duration == "full" and chapters:
        for idx, ch in enumerate(chapters):
            start = max(0.0, float(ch.get("start_time", 0)))
            end = float(ch.get("end_time", 0)) or (
                float(chapters[idx + 1]["start_time"]) if idx + 1 < len(chapters) else total_duration
            )
            dur = min(90.0, max(5.0, end - start))
            raw_segments.append((ch.get("title") or f"Step {idx + 1}", start, dur))
    else:
        seg_len = 60.0 if target_duration == "full" else float(target_duration)
        if total_duration <= seg_len:
            raw_segments.append(("Full Tutorial Highlight", 0.0, total_duration))
        else:
            count = max(1, math.ceil(total_duration / seg_len))
            for i in range(count):
                start = round(i * seg_len, 2)
                dur = round(min(seg_len, total_duration - start), 2)
                if dur < 3.0:
                    continue
                title = f"Part {i + 1}"
                if chapters:
                    matching = [c["title"] for c in chapters if c["start_time"] <= start + 2]
                    if matching:
                        title = matching[-1]
                raw_segments.append((title, start, dur))

    plans: list[SegmentPlan] = []
    total = len(raw_segments)
    for idx, (title, start, dur) in enumerate(raw_segments, start=1):
        seg_end = start + dur
        seg_cues = []
        for c in transcript_cues:
            if c["end"] > start and c["start"] < seg_end:
                seg_cues.append({
                    "start": max(0.0, round(c["start"] - start, 2)),
                    "end": min(dur, round(c["end"] - start, 2)),
                    "text": c["text"],
                })
        if not seg_cues:
            # Generate crisp step-synced cues so captions are always dynamic & meaningful
            chunk = dur / 3.0
            seg_cues = [
                {"start": 0.0, "end": round(chunk, 2), "text": f"{title}"},
                {"start": round(chunk, 2), "end": round(chunk * 2, 2), "text": "Follow along step-by-step"},
                {"start": round(chunk * 2, 2), "end": round(dur, 2), "text": f"Part {idx} of {total} complete"},
            ]
        plans.append(SegmentPlan(
            index=idx,
            total=total,
            title=title,
            start=start,
            duration=dur,
            cues=seg_cues,
        ))

    return plans


def _fmt_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _fmt_srt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds - int(seconds)) * 1000))
    if ms >= 1000:
        ms = 999
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_captions(
    segment: SegmentPlan,
    style: str,
    ass_path: Path,
    srt_path: Path,
) -> None:
    """Write styled .ass and standard .srt caption files for a reel."""
    # SRT
    srt_lines = []
    for i, cue in enumerate(segment.cues, start=1):
        srt_lines.append(f"{i}")
        srt_lines.append(f"{_fmt_srt_time(cue['start'])} --> {_fmt_srt_time(cue['end'])}")
        srt_lines.append(cue["text"])
        srt_lines.append("")
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    # ASS Styles (720x1280 vertical canvas)
    if style == "hormozi":
        cap_style = "Style: Caption,Arial,44,&H0000D7FF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3,1,2,40,40,180,1"
        badge_style = "Style: Badge,Arial,26,&H00FFFFFF,&H000000FF,&H00000000,&H99000000,-1,0,0,0,100,100,0,0,3,2,0,8,30,30,90,1"
    elif style == "minimalist":
        cap_style = "Style: Caption,Arial,32,&H00FFFFFF,&H000000FF,&H00111111,&H99000000,0,0,0,0,100,100,0,0,3,2,0,2,40,40,150,1"
        badge_style = "Style: Badge,Arial,22,&H00E4E4E7,&H000000FF,&H00000000,&H66000000,0,0,0,0,100,100,0,0,3,1,0,8,30,30,80,1"
    else:  # cleantech
        cap_style = "Style: Caption,Arial,36,&H00FFFFFF,&H000000FF,&H002A170F,&HAA0F172A,-1,0,0,0,100,100,0,0,3,2,0,2,40,40,165,1"
        badge_style = "Style: Badge,Arial,24,&H00F6823B,&H000000FF,&H000F172A,&HCC0F172A,-1,0,0,0,100,100,0,0,3,2,0,8,30,30,85,1"

    ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 720
PlayResY: 1280
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{cap_style}
{badge_style}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = [
        f"Dialogue: 1,{_fmt_ass_time(0)},{_fmt_ass_time(segment.duration)},Badge,,0,0,0,,STEP {segment.index}/{segment.total}: {segment.title.upper()}"
    ]
    for cue in segment.cues:
        text = cue["text"].replace("\n", "\\N")
        if style == "hormozi":
            text = text.upper()
        events.append(
            f"Dialogue: 0,{_fmt_ass_time(cue['start'])},{_fmt_ass_time(cue['end'])},Caption,,0,0,0,,{text}"
        )

    ass_path.write_text(ass_header + "\n".join(events) + "\n", encoding="utf-8")


async def download_youtube_subtitles(url: str, dest_dir: Path) -> list[dict]:
    """Quickly fetch only English VTT subtitles without downloading video."""
    out_template = str(dest_dir / "subs.%(ext)s")
    cmd = _get_ytdlp_cmd() + [
        "--skip-download",
        "--write-auto-subs",
        "--write-subs",
        "--sub-lang", "en",
        "--sub-format", "vtt",
        "--no-playlist",
        "--no-warnings",
        "-o", out_template,
        url,
    ]
    await run_subprocess(cmd)
    vtt_files = list(dest_dir.glob("subs*.vtt"))
    return parse_vtt_file(vtt_files[0]) if vtt_files else []


_STREAM_URL_CACHE: dict[str, tuple[float, str]] = {}
_URL_LOCKS: dict[str, asyncio.Lock] = {}
_CLIP_LOCKS: dict[str, asyncio.Lock] = {}


async def _resolve_direct_url(url: str) -> Optional[str]:
    now = time.time()
    cached = _STREAM_URL_CACHE.get(url)
    if cached and cached[0] > now:
        return cached[1]
    ulock = _URL_LOCKS.setdefault(url, asyncio.Lock())
    async with ulock:
        now = time.time()
        cached = _STREAM_URL_CACHE.get(url)
        if cached and cached[0] > now:
            return cached[1]
        attempts = (
            [("ios,android_vr", False), (None, True), ("web_safari,mweb", True), ("tv_simply", False)]
            if _ensure_cookies_file()
            else [("ios,android_vr", False), ("tv,android", False), ("mweb,ios", False)]
        )
        for clients, use_ck in attempts:
            g_cmd = _get_ytdlp_cmd(clients, use_cookies=use_ck) + [
                "--no-playlist",
                "--no-warnings",
                "-f", "18/best[ext=mp4][height<=720]/best[height<=720]/best",
                "-g",
                url,
            ]
            try:
                code, out, err = await asyncio.wait_for(run_subprocess(g_cmd), timeout=20)
            except asyncio.TimeoutError:
                continue
            direct_urls = [u.strip() for u in out.splitlines() if u.strip()]
            if code == 0 and len(direct_urls) == 1:
                _STREAM_URL_CACHE[url] = (now + 2700, direct_urls[0])
                return direct_urls[0]
            if "429" in err or "too many requests" in err.lower():
                break
    return None


async def download_youtube_section(
    url: str,
    start: float,
    end: float,
    dest_path: Path,
) -> Path:
    """Download only a specific [start, end] clip from YouTube via cached direct stream seek."""
    lock = _CLIP_LOCKS.setdefault(str(dest_path), asyncio.Lock())
    async with lock:
        if dest_path.exists() and dest_path.stat().st_size > 1000:
            return dest_path

        dur = max(1.0, end - start)
        direct_url = await _resolve_direct_url(url)

        if direct_url:
            tmp_path = dest_path.with_suffix(".tmp.mp4")
            proxy_url = os.environ.get("YTDLP_PROXY", "").strip()
            ff_cmd = ["ffmpeg", "-y"]
            if proxy_url.startswith("http://"):
                ff_cmd.extend(["-http_proxy", proxy_url])
            ff_cmd.extend([
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "3",
                "-ss", f"{start:.2f}",
                "-t", f"{dur:.2f}",
                "-i", direct_url,
                "-c", "copy",
                "-movflags", "+faststart",
                str(tmp_path),
            ])
            try:
                fcode, _, _ = await asyncio.wait_for(run_subprocess(ff_cmd), timeout=60)
            except asyncio.TimeoutError:
                fcode = 1
            if fcode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 1000:
                tmp_path.replace(dest_path)
                return dest_path
            tmp_path.unlink(missing_ok=True)
            _STREAM_URL_CACHE.pop(url, None)

        # Fallback: yt-dlp --download-sections across client & cookie fallbacks
        out_template = str(dest_path.with_suffix(".%(ext)s"))
        attempts = (
            [("ios,android_vr", False), (None, True), ("web_safari,mweb", True), ("tv_simply", False)]
            if _ensure_cookies_file()
            else [("ios,android_vr", False), ("tv,android", False), ("mweb,ios", False)]
        )
        last_err = "Timed out"
        for clients, use_ck in attempts:
            cmd = _get_ytdlp_cmd(clients, use_cookies=use_ck) + [
                "--concurrent-fragments", "8",
                "--http-chunk-size", "10M",
                "--download-sections", f"*{start:.2f}-{end:.2f}",
                "-f", "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480][ext=mp4]/best[height<=720]/best",
                "--merge-output-format", "mp4",
                "--no-playlist",
                "-o", out_template,
                url,
            ]
            try:
                code, _, err = await asyncio.wait_for(run_subprocess(cmd), timeout=60)
            except asyncio.TimeoutError:
                last_err = "Timed out"
                continue
            if code == 0 and dest_path.exists():
                return dest_path
            candidates = [p for p in dest_path.parent.glob(f"{dest_path.stem}.*") if p.suffix in {".mp4", ".mkv", ".webm"}]
            if candidates:
                return candidates[0]
            if err:
                last_err = err
                if "429" in err or "too many requests" in err.lower():
                    break
        if "429" in last_err or "too many requests" in last_err.lower():
            raise RuntimeError("YouTube rate-limited this server IP (429). Set YTDLP_PROXY in Render env vars to fix permanently.")
        if "not a bot" in last_err.lower() or "sign in" in last_err.lower():
            raise RuntimeError("YouTube requires cookies.txt on this network.")
        raise RuntimeError(f"Section download failed: {last_err[-300:]}")


async def download_youtube_video(
    url: str,
    dest_dir: Path,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> tuple[Path, list[dict]]:
    """Download YouTube video (max 720p mp4) + auto subtitles with concurrent fragments."""
    video_path = dest_dir / "source.mp4"
    if video_path.exists() and video_path.stat().st_size > 10000:
        vtt_files = list(dest_dir.glob("source*.vtt"))
        cues = parse_vtt_file(vtt_files[0]) if vtt_files else []
        if progress_cb:
            progress_cb("Using cached source video", 45)
        return video_path, cues

    out_template = str(dest_dir / "source.%(ext)s")
    cmd = _get_ytdlp_cmd() + [
        "--concurrent-fragments", "8",
        "--http-chunk-size", "10M",
        "--buffer-size", "16K",
        "-f", "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]/best",
        "--merge-output-format", "mp4",
        "--write-auto-subs",
        "--write-subs",
        "--sub-lang", "en",
        "--sub-format", "vtt",
        "--no-playlist",
        "--newline",
        "-o", out_template,
        url,
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    stream_idx = 0
    last_pct = -1
    assert proc.stdout is not None
    while True:
        line_bytes = await proc.stdout.readline()
        if not line_bytes:
            break
        line = line_bytes.decode("utf-8", errors="replace").strip()
        if "[download] Destination:" in line:
            stream_idx += 1
            last_pct = -1
        elif "[Merger]" in line or "[ffmpeg]" in line or "Merging formats" in line:
            if progress_cb:
                progress_cb("Merging audio & video...", 44)
            continue

        m = re.search(r"(\d+(?:\.\d+)?)%", line)
        if m and progress_cb:
            pct = int(float(m.group(1)))
            if pct >= last_pct + 5 or pct == 100:
                last_pct = pct
                if stream_idx <= 1:
                    label = f"Downloading video stream ({pct}%)"
                    overall = 10 + int(pct * 0.25)
                else:
                    label = f"Downloading audio stream ({pct}%)"
                    overall = 35 + int(pct * 0.08)
                progress_cb(label, min(43, overall))

    code = await proc.wait()
    if code != 0 or not video_path.exists():
        candidates = [p for p in dest_dir.glob("source.*") if p.suffix in {".mp4", ".mkv", ".webm"}]
        if not candidates:
            raise RuntimeError("yt-dlp failed to download the video. The video may be private or restricted.")
        video_path = candidates[0]

    vtt_files = list(dest_dir.glob("source*.vtt"))
    cues = parse_vtt_file(vtt_files[0]) if vtt_files else []
    return video_path, cues


_YUNET_MODEL_PATH = Path(__file__).resolve().parent / "models" / "face_detection_yunet_2023mar.onnx"
_YUNET_CACHE: dict[tuple[int, int], object] = {}


def _get_yunet_detector(w: int, h: int):
    """Load and cache OpenCV YuNet face detector (~230KB ONNX, ~30MB RAM)."""
    key = (w, h)
    if key in _YUNET_CACHE:
        return _YUNET_CACHE[key]
    if not _YUNET_MODEL_PATH.exists():
        return None
    try:
        import cv2
        det = cv2.FaceDetectorYN.create(
            model=str(_YUNET_MODEL_PATH),
            config="",
            input_size=(w, h),
            score_threshold=0.55,
            nms_threshold=0.3,
            top_k=10,
        )
        _YUNET_CACHE[key] = det
        return det
    except Exception:
        return None


def _detect_faces_yunet(frame_a: bytes, frame_b: bytes = b"", w: int = 320, h: int = 180) -> dict:
    """Detect faces & active speaker motion using OpenCV YuNet + NumPy."""
    if len(frame_a) != w * h * 3:
        return {"count": 0, "best_ratio": 0.5, "faces": []}
    det = _get_yunet_detector(w, h)
    if det is None:
        return {"count": 0, "best_ratio": 0.5, "faces": []}
    try:
        import cv2
        import numpy as np
        arr_a = np.frombuffer(frame_a, dtype=np.uint8).reshape((h, w, 3))
        bgr_a = cv2.cvtColor(arr_a, cv2.COLOR_RGB2BGR)
        _, faces = det.detect(bgr_a)
        if faces is None or len(faces) == 0:
            return {"count": 0, "best_ratio": 0.5, "faces": []}

        arr_b = np.frombuffer(frame_b, dtype=np.uint8).reshape((h, w, 3)) if len(frame_b) == w * h * 3 else None
        win_w = w * (9.0 / 16.0) * (9.0 / 16.0)
        half = win_w / 2.0
        span = max(1.0, w - win_w)

        scored = []
        for f in faces:
            x, y, fw, fh = float(f[0]), float(f[1]), float(f[2]), float(f[3])
            conf = float(f[-1])
            cx = max(0.0, min(float(w), x + fw * 0.5))
            ratio = max(0.0, min(1.0, (cx - half) / span))
            area = max(1.0, fw * fh) / float(w * h)
            motion = 0.0
            if arr_b is not None:
                x0 = max(0, int(x))
                y0 = max(0, int(y + fh * 0.45))  # lower face / mouth region
                x1 = min(w, int(x + fw))
                y1 = min(h, int(y + fh))
                if x1 > x0 and y1 > y0:
                    diff = np.abs(arr_a[y0:y1, x0:x1].astype(np.int16) - arr_b[y0:y1, x0:x1].astype(np.int16))
                    motion = float(np.mean(diff)) / 255.0
            score = area * (1.0 + motion * 8.0) * conf
            scored.append({"cx_pct": int(round(ratio * 100)), "ratio": ratio, "conf": round(conf, 2), "score": score})

        scored.sort(key=lambda item: item["score"], reverse=True)
        return {"count": len(scored), "best_ratio": scored[0]["ratio"], "faces": scored}
    except Exception:
        return {"count": 0, "best_ratio": 0.5, "faces": []}


async def _gemini_vision_crop(frame_a: bytes, w: int = 320, h: int = 180, context: str = "") -> Optional[tuple[int, str]]:
    """Optional Gemini 2.5 Flash Vision bounding-box crop when GEMINI_API_KEY is configured."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or len(frame_a) != w * h * 3:
        return None

    def _call() -> Optional[tuple[int, str]]:
        import base64
        import urllib.request
        import cv2
        import numpy as np
        arr = np.frombuffer(frame_a, dtype=np.uint8).reshape((h, w, 3))
        ok, jpg = cv2.imencode(".jpg", cv2.cvtColor(arr, cv2.COLOR_RGB2BGR), [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not ok:
            return None
        b64 = base64.b64encode(jpg.tobytes()).decode("ascii")
        payload = json.dumps({
            "contents": [{
                "parts": [
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                    {"text": f"Find the main subject (active speaker face or main code/slide focus) in this 16:9 frame. Context: {context[:200]}. Return ONLY JSON: {{\"x\": <int 0-100 where 0=left, 50=center, 100=right>, \"reason\": \"<2-3 words>\"}}"},
                ]
            }],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        txt = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(txt)
        return max(0, min(100, int(parsed["x"]))), str(parsed.get("reason") or "AI vision")[:28]

    try:
        return await asyncio.to_thread(_call)
    except Exception:
        return None


async def _extract_rgb_frame(input_arg: str, seek_sec: Optional[float] = None, w: int = 320, h: int = 180) -> bytes:
    """Extract a lightweight raw RGB24 frame via FFmpeg for YuNet face & saliency analysis."""
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if seek_sec is not None:
        cmd.extend(["-ss", f"{max(0.0, seek_sec):.2f}"])
    cmd.extend([
        "-i", input_arg,
        "-frames:v", "1",
        "-vf", f"scale={w}:{h}:flags=fast_bilinear",
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "pipe:1",
    ])
    try:
        proc = await asyncio.wait_for(
            asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            ),
            timeout=10,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        if proc.returncode == 0 and len(out) == w * h * 3:
            return out
    except Exception:
        pass
    return b""


def _analyze_rgb_zones(frame_a: bytes, frame_b: bytes = b"", w: int = 320, h: int = 180) -> dict:
    """Use OpenCV YuNet face/speaker detection + NumPy 5-zone edge/motion saliency."""
    if len(frame_a) != w * h * 3:
        return {"zones": [], "best_ratio": 0.5, "dominant": "center", "faces": 0}

    yunet = _detect_faces_yunet(frame_a, frame_b, w, h)
    try:
        import numpy as np
        arr_a = np.frombuffer(frame_a, dtype=np.uint8).reshape((h, w, 3)).astype(np.float32)
        y0, y1 = int(h * 0.08), int(h * 0.90)
        sub_a = arr_a[y0:y1]
        edge_cols = np.mean(np.abs(np.diff(sub_a, axis=1, prepend=sub_a[:, :1])), axis=(0, 2)) / 255.0
        if len(frame_b) == w * h * 3:
            arr_b = np.frombuffer(frame_b, dtype=np.uint8).reshape((h, w, 3)).astype(np.float32)
            mot_cols = np.mean(np.abs(sub_a - arr_b[y0:y1]), axis=(0, 2)) / 255.0
        else:
            mot_cols = np.zeros(w, dtype=np.float32)

        zones = []
        zw = w // 5
        for zi in range(5):
            x0, x1 = zi * zw, (zi + 1) * zw if zi < 4 else w
            face_here = sum(1 for f in yunet["faces"] if abs(f["cx_pct"] - zi * 25) <= 18)
            zones.append({
                "pct": zi * 25,
                "faces": face_here,
                "edge": round(float(np.mean(edge_cols[x0:x1])), 3),
                "motion": round(float(np.mean(mot_cols[x0:x1])), 3),
            })

        if yunet["count"] >= 1:
            return {
                "zones": zones,
                "best_ratio": yunet["best_ratio"],
                "dominant": "speaker",
                "faces": yunet["count"],
            }

        col_scores = mot_cols * 2.2 + edge_cols * 1.2
        win_w = max(16, int(w * (9.0 / 16.0) * (9.0 / 16.0)))
        kernel = np.ones(win_w, dtype=np.float32)
        conv = np.convolve(col_scores, kernel, mode="valid")
        best_left = int(np.argmax(conv)) if len(conv) else 0
        span = max(1, w - win_w)
        best_ratio = max(0.0, min(1.0, best_left / span))
        return {"zones": zones, "best_ratio": best_ratio, "dominant": "screen", "faces": 0}
    except Exception:
        return {"zones": [], "best_ratio": yunet["best_ratio"], "dominant": "speaker" if yunet["count"] else "center", "faces": yunet["count"]}


def _score_rgb_columns(frame_a: bytes, frame_b: bytes = b"", w: int = 320, h: int = 180, focus_hint: str = "balanced") -> float:
    """Return optimal horizontal crop ratio [0.0..1.0] prioritizing YuNet faces, then edge/motion."""
    info = _analyze_rgb_zones(frame_a, frame_b, w, h)
    if info.get("faces", 0) >= 1 and focus_hint != "content":
        return info["best_ratio"]
    if not info["zones"]:
        return info["best_ratio"]
    if focus_hint == "content":
        best_z = max(info["zones"], key=lambda z: z["edge"] * 2.0 + z["motion"] * 1.5)
        return best_z["pct"] / 100.0
    return info["best_ratio"]


async def _groq_crop_bias(text_context: str) -> str:
    """Use Groq API (when GROQ_API_KEY is configured) to classify speaker vs slides/code focus."""
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key or not text_context.strip():
        return "balanced"

    def _call() -> str:
        import urllib.request
        payload = json.dumps({
            "model": "openai/gpt-oss-20b",
            "temperature": 0,
            "max_tokens": 40,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": "Classify video segment framing focus as JSON {\"focus\": \"speaker\"|\"content\"|\"balanced\"}. Use \"speaker\" for talking-head/interview/commentary, \"content\" for coding/slides/screen demo.",
                },
                {"role": "user", "content": text_context[:500]},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "TutorialShorts/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        focus = str(parsed.get("focus", "balanced")).lower()
        return focus if focus in {"speaker", "content", "balanced"} else "balanced"

    try:
        return await asyncio.to_thread(_call)
    except Exception:
        return "balanced"


async def plan_auto_crops_for_youtube(video_id: str, title: str, reels: list[dict]) -> list[dict]:
    """Sample real YouTube frames (1.jpg, 2.jpg, 3.jpg) and use Groq AI to plan dynamic per-reel keyframes."""
    frame_urls = [f"https://i.ytimg.com/vi/{video_id}/{i}.jpg" for i in (1, 2, 3)]
    frames = await asyncio.gather(*(_extract_rgb_frame(u, None) for u in frame_urls))
    analyses = [_analyze_rgb_zones(f) for f in frames]
    valid = [a for a in analyses if a["zones"]]

    fallback_pcts = [int(round(a["best_ratio"] * 100)) for a in analyses]
    api_key = os.environ.get("GROQ_API_KEY", "").strip()

    def _fallback_list() -> list[dict]:
        out: list[dict] = []
        n = max(1, len(reels))
        for idx, r in enumerate(reels):
            bucket = min(2, int((idx / n) * 3))
            a = analyses[bucket] if analyses[bucket]["zones"] else (valid[0] if valid else {"best_ratio": 0.5, "dominant": "center"})
            pct = int(round(a["best_ratio"] * 100))
            side = "left" if pct < 38 else ("right" if pct > 62 else "center")
            reason = f"{'Speaker' if a['dominant'] == 'speaker' else 'Focus'} {side}"
            dur = float(r.get("duration") or 60)
            alt_a = analyses[min(2, bucket + 1)] if valid else a
            alt_pct = int(round(alt_a["best_ratio"] * 100)) if alt_a["zones"] else pct
            kfs = [{"t": 0.0, "x": pct, "reason": reason}]
            if abs(alt_pct - pct) >= 10 and dur >= 16:
                alt_side = "left" if alt_pct < 38 else ("right" if alt_pct > 62 else "center")
                kfs.append({"t": round(dur * 0.5, 1), "x": alt_pct, "reason": f"Track {alt_side}"})
            out.append({"crop_x": pct, "crop_reason": reason, "keyframes": kfs})
        return out

    if not api_key or not reels:
        return _fallback_list()

    sample_reels = [
        {
            "i": r["index"],
            "dur": int(r.get("duration") or 60),
            "title": r.get("title", ""),
            "text": " | ".join(f"{int(c.get('start', 0) - float(r.get('start', 0)))}s:{c.get('text', '')}" for c in (r.get("cues") or [])[:4])[:220],
        }
        for r in reels[:14]
    ]

    def _ask_groq() -> list[dict]:
        import urllib.request
        prompt_data = {
            "video_title": title,
            "frame_telemetry_early_mid_late": [
                {"slot": i + 1, "best_pct": fallback_pcts[i], "dominant": analyses[i]["dominant"], "zones": analyses[i]["zones"]}
                for i in range(3) if analyses[i]["zones"]
            ],
            "segments": sample_reels,
        }
        payload = json.dumps({
            "model": "openai/gpt-oss-120b",
            "temperature": 0.25,
            "max_tokens": 1800,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an AI 9:16 dynamic camera director for short-form video clipping. "
                        "Given 5-zone frame telemetry (pct 0=far-left, 50=center, 100=far-right; skin=speaker face, edge=code/slides) "
                        "and timestamped segment cues, plan 1-3 dynamic camera keyframes per segment so the 9:16 frame follows the speaker, "
                        "guest, or active code/slides as the clip progresses. Return JSON: "
                        "{\"crops\": [{\"i\": 1, \"keyframes\": [{\"t\": 0, \"x\": 75, \"reason\": \"Speaker right\"}, {\"t\": 18, \"x\": 32, \"reason\": \"Code demo\"}]}]}"
                    ),
                },
                {"role": "user", "content": json.dumps(prompt_data)},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "TutorialShorts/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parsed = json.loads(data["choices"][0]["message"]["content"])
        crops = parsed.get("crops") or []
        by_idx: dict[int, dict] = {}
        for c in crops:
            if "i" not in c:
                continue
            raw_kfs = c.get("keyframes") or []
            kfs = []
            for k in raw_kfs[:4]:
                if "x" in k:
                    kfs.append({
                        "t": max(0.0, float(k.get("t", 0))),
                        "x": max(0, min(100, int(k["x"]))),
                        "reason": str(k.get("reason") or "AI track")[:28],
                    })
            kfs.sort(key=lambda item: item["t"])
            if not kfs and "crop_x" in c:
                kfs = [{"t": 0.0, "x": max(0, min(100, int(c["crop_x"]))), "reason": str(c.get("reason") or "AI focus")[:28]}]
            if kfs:
                by_idx[int(c["i"])] = {
                    "crop_x": kfs[0]["x"],
                    "crop_reason": kfs[0]["reason"],
                    "keyframes": kfs,
                }
        fb = _fallback_list()
        result: list[dict] = []
        for pos, r in enumerate(reels):
            if r["index"] in by_idx:
                result.append(by_idx[r["index"]])
            elif by_idx:
                nearest = min(by_idx.keys(), key=lambda k: abs(k - r["index"]))
                result.append(by_idx[nearest])
            else:
                result.append(fb[pos])
        return result

    try:
        return await asyncio.to_thread(_ask_groq)
    except Exception:
        return _fallback_list()


async def detect_thumbnail_crop_x(thumbnail_url: str, title: str = "") -> int:
    """Detect horizontal crop percentage [0..100] from a YouTube thumbnail + title."""
    if not thumbnail_url:
        return 50
    frame_a, bias = await asyncio.gather(
        _extract_rgb_frame(thumbnail_url, None),
        _groq_crop_bias(title),
    )
    ratio = _score_rgb_columns(frame_a, focus_hint=bias)
    return int(round(ratio * 100))


async def detect_subject_keyframes(
    source_path: Path,
    start: float,
    duration: float,
    cue_text: str = "",
) -> list[tuple[float, float]]:
    """Sample frames across the clip to build smooth dynamic 9:16 subject-tracking keyframes."""
    n_samples = 5 if duration >= 20 else (3 if duration >= 6 else 2)
    rel_times = [round((i / max(1, n_samples - 1)) * max(0.5, duration - 0.5), 2) for i in range(n_samples)]
    tasks = [_extract_rgb_frame(str(source_path), start + rt) for rt in rel_times]
    results = await asyncio.gather(*tasks, _groq_crop_bias(cue_text))
    frames = results[:-1]
    bias = results[-1]

    raw_pts: list[tuple[float, float]] = []
    for idx, rt in enumerate(rel_times):
        fa = frames[idx]
        fb = frames[idx + 1] if idx + 1 < len(frames) else (frames[idx - 1] if idx > 0 else b"")
        ratio = _score_rgb_columns(fa, fb, focus_hint=bias)
        raw_pts.append((rt, ratio))

    # Smooth micro-jitter (< 0.08) so panning is steady and natural
    smoothed: list[tuple[float, float]] = [raw_pts[0]]
    for rt, ratio in raw_pts[1:]:
        if abs(ratio - smoothed[-1][1]) >= 0.08:
            smoothed.append((rt, ratio))
    return smoothed


def _build_ffmpeg_dynamic_crop_expr(keyframes: list[tuple[float, float]]) -> str:
    """Build a piecewise-linear FFmpeg crop filter panning smoothly across keyframes."""
    if len(keyframes) <= 1:
        ratio = keyframes[0][1] if keyframes else 0.5
        return f"crop=min(iw\\,ih*9/16):ih:(iw-min(iw\\,ih*9/16))*{ratio:.4f}:0"

    expr = f"{keyframes[-1][1]:.4f}"
    for i in range(len(keyframes) - 2, -1, -1):
        t0, r0 = keyframes[i]
        t1, r1 = keyframes[i + 1]
        dt = max(0.1, t1 - t0)
        # Smoothly ease from r0 to r1 over the transition window
        seg_expr = f"({r0:.4f}+({r1 - r0:.4f})*min(1\\,max(0\\,(t-{t0:.2f})/{dt:.2f})))"
        expr = f"if(lt(t\\,{t1:.2f})\\,{seg_expr}\\,{expr})"
    return f"crop=min(iw\\,ih*9/16):ih:'(iw-min(iw\\,ih*9/16))*({expr})':0"


async def render_reel(
    source_path: Path,
    segment: SegmentPlan,
    style: str,
    crop_mode: str,
    captions_enabled: bool,
    output_mp4: Path,
    output_srt: Path,
) -> None:
    """Cut, 9:16 reframe, burn captions, and encode a vertical MP4 reel via FFmpeg."""
    ass_path = output_mp4.with_suffix(".ass")
    write_captions(segment, style, ass_path, output_srt)

    crop_filter: Optional[str] = None
    if crop_mode == "left":
        crop_filter = "crop=min(iw\\,ih*9/16):ih:0:0"
    elif crop_mode == "right":
        crop_filter = "crop=min(iw\\,ih*9/16):ih:(iw-min(iw\\,ih*9/16)):0"
    elif crop_mode.startswith("manual:"):
        try:
            pct = float(crop_mode.split(":", 1)[1])
            ratio = max(0.0, min(1.0, pct / 100.0))
        except ValueError:
            ratio = 0.5
        crop_filter = f"crop=min(iw\\,ih*9/16):ih:(iw-min(iw\\,ih*9/16))*{ratio:.4f}:0"
    elif crop_mode == "auto":
        cue_sample = " ".join(c.get("text", "") for c in segment.cues[:4]) or segment.title
        kfs = await detect_subject_keyframes(source_path, segment.start, segment.duration, cue_sample)
        crop_filter = _build_ffmpeg_dynamic_crop_expr(kfs)

    if crop_filter is not None:
        vf_parts = [
            crop_filter,
            "scale=720:1280:flags=fast_bilinear",
        ]
    else:
        # Fit full 16:9 tutorial inside 9:16 (720x1280) on 'center' so slides/code are never cropped
        vf_parts = [
            "scale=720:1280:force_original_aspect_ratio=decrease:flags=fast_bilinear",
            "pad=720:1280:(ow-iw)/2:(oh-ih)/2:#020617",
        ]

    if captions_enabled:
        # Escape Windows drive colon and backslashes for FFmpeg filtergraph
        escaped_ass = str(ass_path.resolve()).replace("\\", "/").replace(":", "\\:")
        vf_parts.append(f"ass='{escaped_ass}'")

    vf = ",".join(vf_parts)

    src_str = str(source_path)
    cmd = ["ffmpeg", "-y"]
    if src_str.startswith(("http://", "https://")):
        proxy_url = os.environ.get("YTDLP_PROXY", "").strip()
        if proxy_url.startswith("http://"):
            cmd.extend(["-http_proxy", proxy_url])
        cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3"])
    cmd.extend([
        "-ss", str(segment.start),
        "-t", str(segment.duration),
        "-i", src_str,
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-crf", "28",
        "-threads", "0",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "96k",
        "-movflags", "+faststart",
        str(output_mp4),
    ])
    code, _, err = await run_subprocess(cmd)
    if code != 0 or not output_mp4.exists():
        raise RuntimeError(f"FFmpeg failed on segment {segment.index}: {err[-500:]}")
