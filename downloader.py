"""YouTube Full HD (1080p) + Audio fetcher and downloader."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import imageio_ffmpeg
import yt_dlp

# Prefer 1080p H.264 + AAC MP4 for universal playback, then any 1080p codec + M4A/best audio,
# then fall back to the highest available <=1080p stream if the video has no 1080p upload.
FORMAT_1080P_WITH_AUDIO = (
    "bestvideo[height=1080][vcodec^=avc1]+bestaudio[ext=m4a]/"
    "bestvideo[height=1080]+bestaudio[ext=m4a]/"
    "bestvideo[height=1080]+bestaudio/"
    "bestvideo[height<=1080][vcodec^=avc1]+bestaudio[ext=m4a]/"
    "bestvideo[height<=1080]+bestaudio[ext=m4a]/"
    "bestvideo[height<=1080]+bestaudio/"
    "best[height<=1080]"
)

FORMAT_STRICT_1080P_WITH_AUDIO = (
    "bestvideo[height=1080][vcodec^=avc1]+bestaudio[ext=m4a]/"
    "bestvideo[height=1080]+bestaudio[ext=m4a]/"
    "bestvideo[height=1080]+bestaudio/"
    "best[height=1080]"
)

YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}


@dataclass(frozen=True)
class StreamSelection:
    """Details of the selected video and audio streams."""

    width: int | None
    height: int | None
    fps: float | None
    vcodec: str | None
    acodec: str | None
    filesize_approx: int | None


@dataclass(frozen=True)
class VideoInfo:
    """Fetched YouTube video metadata and selected 1080p stream plan."""

    video_id: str
    title: str
    channel: str
    description: str
    tags: tuple[str, ...]
    duration_seconds: int | None
    webpage_url: str
    has_1080p: bool
    max_available_height: int | None
    selection: StreamSelection


@dataclass(frozen=True)
class DownloadResult:
    """Final verified download output details."""

    video_info: VideoInfo
    output_path: Path
    file_size_bytes: int
    has_video_stream: bool
    has_audio_stream: bool
    verified_resolution: str | None


class QuietYTDLLogger:
    """Suppress noisy yt-dlp stdout while capturing warnings/errors if needed."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def debug(self, msg: str) -> None:
        return

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)

    def error(self, msg: str) -> None:
        self.errors.append(msg)


def validate_youtube_url(raw_url: str) -> str:
    """Validate and normalize a YouTube video URL."""
    url = raw_url.strip().strip('"').strip("'")
    if not url:
        raise ValueError("Please provide a YouTube video link.")

    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"https://{url}"

    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    if host not in YOUTUBE_HOSTS:
        raise ValueError(
            f"Unsupported URL host '{host}'. Please provide a valid youtube.com or youtu.be link."
        )
    return url


def resolve_ffmpeg_path() -> str:
    """Return system ffmpeg if available, otherwise bundled imageio-ffmpeg binary."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _base_ydl_options(format_spec: str) -> dict[str, Any]:
    """Build common yt-dlp options for fetching and downloading single videos."""
    opts: dict[str, Any] = {
        "format": format_spec,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ffmpeg_location": resolve_ffmpeg_path(),
        "logger": QuietYTDLLogger(),
    }
    if shutil.which("node"):
        opts["js_runtimes"] = {"node": {}}
    return opts


def _extract_stream_selection(info: dict[str, Any]) -> StreamSelection:
    """Extract selected video/audio stream metadata from yt-dlp info dict."""
    requested = info.get("requested_formats") or []
    if requested:
        video_fmt = next(
            (fmt for fmt in requested if fmt.get("vcodec") not in (None, "none")),
            requested[0],
        )
        audio_fmt = next(
            (fmt for fmt in requested if fmt.get("acodec") not in (None, "none")),
            requested[-1],
        )
        sizes = [
            fmt.get("filesize") or fmt.get("filesize_approx")
            for fmt in requested
            if fmt.get("filesize") or fmt.get("filesize_approx")
        ]
        total_size = sum(sizes) if sizes else None
        return StreamSelection(
            width=video_fmt.get("width"),
            height=video_fmt.get("height"),
            fps=video_fmt.get("fps"),
            vcodec=video_fmt.get("vcodec"),
            acodec=audio_fmt.get("acodec"),
            filesize_approx=total_size,
        )

    return StreamSelection(
        width=info.get("width"),
        height=info.get("height"),
        fps=info.get("fps"),
        vcodec=info.get("vcodec"),
        acodec=info.get("acodec"),
        filesize_approx=info.get("filesize") or info.get("filesize_approx"),
    )


def _build_video_info(info: dict[str, Any]) -> VideoInfo:
    """Convert raw yt-dlp metadata dict into a structured VideoInfo object."""
    formats = info.get("formats") or []
    heights = [
        int(fmt["height"])
        for fmt in formats
        if fmt.get("height") and fmt.get("vcodec") not in (None, "none")
    ]
    has_1080p = any(h == 1080 for h in heights)
    max_height = max(heights) if heights else None

    raw_tags = info.get("tags") or []
    clean_tags = tuple(str(tag).strip() for tag in raw_tags if str(tag).strip())

    return VideoInfo(
        video_id=str(info.get("id") or ""),
        title=str(info.get("title") or "Untitled Video"),
        channel=str(info.get("channel") or info.get("uploader") or "Unknown Channel"),
        description=str(info.get("description") or "").strip(),
        tags=clean_tags,
        duration_seconds=int(info["duration"]) if info.get("duration") else None,
        webpage_url=str(info.get("webpage_url") or ""),
        has_1080p=has_1080p,
        max_available_height=max_height,
        selection=_extract_stream_selection(info),
    )


def fetch_video_info(url: str, strict_1080: bool = False) -> VideoInfo:
    """Fetch video metadata and planned 1080p+audio stream info without downloading."""
    normalized_url = validate_youtube_url(url)
    format_spec = FORMAT_STRICT_1080P_WITH_AUDIO if strict_1080 else FORMAT_1080P_WITH_AUDIO
    opts = _base_ydl_options(format_spec)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(normalized_url, download=False)
        if not info:
            raise RuntimeError("Failed to fetch video metadata from YouTube.")
        return _build_video_info(info)


def verify_media_streams(file_path: Path) -> tuple[bool, bool, str | None]:
    """Verify via ffmpeg that the output file contains both video and audio streams."""
    ffmpeg_exe = resolve_ffmpeg_path()
    proc = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-i", str(file_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    stderr = proc.stderr or ""
    has_video = "Video:" in stderr
    has_audio = "Audio:" in stderr
    res_match = re.search(r"Video:.*?(\d{3,4}x\d{3,4})", stderr)
    resolution = res_match.group(1) if res_match else None
    return has_video, has_audio, resolution


def download_1080p_with_audio(
    url: str,
    output_dir: Path,
    strict_1080: bool = False,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> DownloadResult:
    """Fetch metadata, download Full HD (1080p) video with audio, merge to MP4, and verify."""
    normalized_url = validate_youtube_url(url)
    output_dir.mkdir(parents=True, exist_ok=True)

    format_spec = FORMAT_STRICT_1080P_WITH_AUDIO if strict_1080 else FORMAT_1080P_WITH_AUDIO
    opts = _base_ydl_options(format_spec)
    opts.update(
        {
            "outtmpl": str(output_dir / "%(title).150B [%(id)s].%(ext)s"),
            "merge_output_format": "mp4",
            "windowsfilenames": True,
            "retries": 5,
            "fragment_retries": 5,
            "concurrent_fragment_downloads": 4,
        }
    )

    final_paths: list[Path] = []

    def _on_progress(data: dict[str, Any]) -> None:
        if progress_callback:
            progress_callback(data)

    def _on_postprocess(data: dict[str, Any]) -> None:
        if data.get("status") == "finished":
            filepath = (data.get("info_dict") or {}).get("filepath")
            if filepath:
                final_paths.append(Path(filepath))

    opts["progress_hooks"] = [_on_progress]
    opts["postprocessor_hooks"] = [_on_postprocess]

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(normalized_url, download=True)
        if not info:
            raise RuntimeError("Download failed: no video information returned.")
        video_info = _build_video_info(info)
        expected_base = Path(ydl.prepare_filename(info))

    candidate_paths = [
        *reversed(final_paths),
        expected_base.with_suffix(".mp4"),
        expected_base,
    ]
    output_path = next((p for p in candidate_paths if p.exists()), None)
    if output_path is None:
        raise FileNotFoundError(
            f"Download finished, but output file was not found near {expected_base}"
        )

    has_video, has_audio, resolution = verify_media_streams(output_path)
    if not has_video or not has_audio:
        raise RuntimeError(
            f"Output verification failed for '{output_path.name}' "
            f"(video_stream={has_video}, audio_stream={has_audio})."
        )

    return DownloadResult(
        video_info=video_info,
        output_path=output_path,
        file_size_bytes=output_path.stat().st_size,
        has_video_stream=has_video,
        has_audio_stream=has_audio,
        verified_resolution=resolution,
    )
