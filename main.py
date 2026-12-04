"""CLI entry point for YouTube 1080p Full HD download + Facebook Page upload."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from yt_dlp.utils import DownloadError

from downloader import (
    VideoInfo,
    download_1080p_with_audio,
    fetch_video_info,
)
from facebook_uploader import (
    FacebookUploadError,
    build_post_description,
    format_tags_as_hashtags,
    has_facebook_config,
    load_facebook_config,
    upload_video_to_facebook_page,
    verify_page_credentials,
)

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "downloads"


def _format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "Unknown"
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:d}:{mins:02d}:{secs:02d}"
    return f"{mins:d}:{secs:02d}"


def _format_size(num_bytes: int | None) -> str:
    if not num_bytes:
        return "Unknown"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def _print_video_summary(info: VideoInfo) -> None:
    sel = info.selection
    resolution = f"{sel.width}x{sel.height}" if sel.width and sel.height else "Unknown"
    fps_text = f" @ {sel.fps:.0f}fps" if sel.fps else ""
    quality_tag = "Full HD (1080p)" if sel.height == 1080 else f"{sel.height}p"

    print("\n--- Video Details ---")
    print(f"Title      : {info.title}")
    print(f"Channel    : {info.channel}")
    print(f"Duration   : {_format_duration(info.duration_seconds)}")
    print(f"Selected   : {quality_tag} ({resolution}{fps_text})")
    print(f"Codecs     : video={sel.vcodec or 'unknown'}, audio={sel.acodec or 'unknown'}")
    print(f"Est. Size  : {_format_size(sel.filesize_approx)}")
    if not info.has_1080p:
        print(
            f"[Note] 1080p stream is not available on YouTube for this video; "
            f"using highest available ({info.max_available_height or 'unknown'}p)."
        )


def _download_progress_printer() -> Any:
    last_line_len = 0

    def _callback(data: dict[str, Any]) -> None:
        nonlocal last_line_len
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            downloaded = data.get("downloaded_bytes") or 0
            speed = data.get("speed")
            eta = data.get("eta")

            pct = f"{(downloaded / total) * 100:5.1f}%" if total else "  ... "
            speed_str = f"{_format_size(int(speed))}/s" if speed else "--/s"
            eta_str = f"{int(eta)}s" if eta is not None else "--"
            line = f"  Downloading: {pct} | {_format_size(downloaded)} | {speed_str} | ETA {eta_str}"
            pad = max(0, last_line_len - len(line))
            last_line_len = len(line)
            print(f"\r{line}{' ' * pad}", end="", flush=True)
        elif status == "finished":
            line = "  Stream downloaded. Processing..."
            pad = max(0, last_line_len - len(line))
            last_line_len = 0
            print(f"\r{line}{' ' * pad}")

    return _callback


def _fb_upload_progress_printer() -> Any:
    last_line_len = 0

    def _callback(sent_bytes: int, total_bytes: int) -> None:
        nonlocal last_line_len
        pct = (sent_bytes / total_bytes) * 100 if total_bytes else 0.0
        line = (
            f"  Uploading to Facebook: {pct:5.1f}% | "
            f"{_format_size(sent_bytes)} / {_format_size(total_bytes)}"
        )
        pad = max(0, last_line_len - len(line))
        last_line_len = len(line)
        print(f"\r{line}{' ' * pad}", end="", flush=True)
        if sent_bytes >= total_bytes:
            print()

    return _callback


def _prompt_with_default(prompt_label: str, default_value: str) -> str:
    """Prompt user for input; return default_value if Enter is pressed."""
    try:
        entered = input(prompt_label).strip()
    except EOFError:
        return default_value
    return entered if entered else default_value


def _resolve_fb_metadata(
    args: argparse.Namespace,
    default_title: str,
    default_description: str,
    default_tags: tuple[str, ...],
) -> tuple[str, str, list[str] | str]:
    """Gather custom Title, Description, and Tags from CLI flags or interactive prompts."""
    interactive = not args.non_interactive and sys.stdin.isatty()

    if args.title is not None:
        title = args.title.strip()
    elif interactive:
        print(f"\nDefault Title: {default_title}")
        title = _prompt_with_default(
            "Custom Facebook Title (press Enter to keep default): ",
            default_title,
        )
    else:
        title = default_title

    if args.description is not None:
        description = args.description.strip()
    elif interactive:
        preview = (
            f"{default_description[:80].replace(chr(10), ' ')}..."
            if len(default_description) > 80
            else default_description.replace("\n", " ")
        )
        print(f"Default Description: {preview or '(empty)'}")
        entered_desc = _prompt_with_default(
            "Custom Facebook Description (Enter to keep default, '-' for empty): ",
            default_description,
        )
        description = "" if entered_desc == "-" else entered_desc
    else:
        description = default_description

    if args.tags is not None:
        tags: list[str] | str = args.tags
    elif interactive:
        default_tags_preview = ", ".join(default_tags[:8]) if default_tags else "(none)"
        print(f"Default YouTube Tags: {default_tags_preview}")
        entered_tags = _prompt_with_default(
            "Custom Tags (comma-separated, e.g. tech, coding; Enter to keep default, '-' for none): ",
            ",".join(default_tags),
        )
        tags = "" if entered_tags == "-" else entered_tags
    else:
        tags = list(default_tags)

    return title, description, tags


def _should_upload_to_facebook(args: argparse.Namespace) -> bool:
    """Decide whether to proceed with Facebook Page upload after download."""
    if args.download_only:
        return False
    if args.upload_fb:
        return True
    if args.non_interactive or not sys.stdin.isatty():
        return False

    prompt = (
        "\nUpload this video to your Facebook Page now? [Y/n]: "
        if has_facebook_config()
        else "\nUpload this video to your Facebook Page? (requires .env setup) [y/N]: "
    )
    try:
        answer = input(prompt).strip().lower()
    except EOFError:
        return False

    if has_facebook_config():
        return answer in ("", "y", "yes")
    return answer in ("y", "yes")


def _run_facebook_upload(
    video_path: Path,
    args: argparse.Namespace,
    default_title: str,
    default_description: str,
    default_tags: tuple[str, ...],
) -> None:
    """Load Facebook config, gather custom post metadata, and upload video."""
    config = load_facebook_config()
    page_id, page_name = verify_page_credentials(config)
    print(f"\nConnected Facebook Page: {page_name} (ID: {page_id})")

    title, description, tags = _resolve_fb_metadata(
        args=args,
        default_title=default_title,
        default_description=default_description,
        default_tags=default_tags,
    )
    hashtags = format_tags_as_hashtags(tags)
    final_desc = build_post_description(description, tags)
    published = not args.draft

    print("\n--- Facebook Post Preview ---")
    print(f"Title       : {title or '(none)'}")
    print(f"Hashtags    : {' '.join(hashtags) if hashtags else '(none)'}")
    print(f"Visibility  : {'Publish immediately' if published else 'Draft (unpublished)'}")
    print(f"Description : {(final_desc[:120] + '...') if len(final_desc) > 120 else (final_desc or '(none)')}")

    print("\nUploading video to Facebook Page...")
    fb_result = upload_video_to_facebook_page(
        video_path=video_path,
        config=config,
        title=title,
        description=description,
        tags=tags,
        published=published,
        progress_callback=_fb_upload_progress_printer(),
    )

    print("\nFacebook upload complete!")
    print(f"Video ID   : {fb_result.video_id}")
    print(f"Status     : {'Published' if fb_result.published else 'Saved as Draft'}")
    print(f"Post URL   : {fb_result.post_url}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch a YouTube video in Full HD (1080p) with audio and upload it to a Facebook Page."
    )
    parser.add_argument(
        "url",
        nargs="?",
        help="YouTube video URL (if omitted, you will be prompted interactively).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output folder (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--info-only",
        action="store_true",
        help="Fetch and display YouTube video + 1080p stream info without downloading.",
    )
    parser.add_argument(
        "--strict-1080",
        action="store_true",
        help="Fail instead of falling back if 1080p is not available for the video.",
    )
    parser.add_argument(
        "--upload-fb",
        action="store_true",
        help="Upload the downloaded video to your Facebook Page automatically.",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Only download from YouTube and skip Facebook upload.",
    )
    parser.add_argument(
        "--fb-file",
        type=Path,
        help="Upload an existing local MP4 video file directly to your Facebook Page.",
    )
    parser.add_argument(
        "--title",
        help="Custom Facebook video title.",
    )
    parser.add_argument(
        "--description",
        help="Custom Facebook video description.",
    )
    parser.add_argument(
        "--tags",
        help="Comma-separated tags converted into #hashtags in the Facebook description.",
    )
    parser.add_argument(
        "--draft",
        action="store_true",
        help="Save the Facebook video as an unpublished draft instead of publishing immediately.",
    )
    parser.add_argument(
        "--check-fb",
        action="store_true",
        help="Verify FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN in .env and exit.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Do not prompt for missing values; use defaults or fail.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    args = parse_args(argv if argv is not None else sys.argv[1:])

    try:
        if args.check_fb:
            config = load_facebook_config()
            page_id, page_name = verify_page_credentials(config)
            print(f"Facebook Page verified: {page_name} (ID: {page_id})")
            return 0

        if args.fb_file:
            default_title = args.fb_file.stem
            _run_facebook_upload(
                video_path=args.fb_file,
                args=args,
                default_title=default_title,
                default_description="",
                default_tags=(),
            )
            return 0

        url = args.url
        if not url:
            if args.non_interactive:
                print("Error: No YouTube URL provided.", file=sys.stderr)
                return 1
            try:
                url = input("Paste YouTube video link: ").strip()
            except EOFError:
                print("Error: No YouTube URL provided.", file=sys.stderr)
                return 1

        print("[1/3] Fetching video metadata...")
        info = fetch_video_info(url, strict_1080=args.strict_1080)
        _print_video_summary(info)

        if args.info_only:
            return 0

        print("\n[2/3] Downloading Full HD (1080p) video + audio and merging to MP4...")
        result = download_1080p_with_audio(
            url=url,
            output_dir=args.output,
            strict_1080=args.strict_1080,
            progress_callback=_download_progress_printer(),
        )

        print("\n[3/3] Verification complete!")
        print(f"Saved To   : {result.output_path}")
        print(f"File Size  : {_format_size(result.file_size_bytes)}")
        print(f"Resolution : {result.verified_resolution or 'verified'}")
        print(
            f"Streams    : Video={'OK' if result.has_video_stream else 'MISSING'}, "
            f"Audio={'OK' if result.has_audio_stream else 'MISSING'}"
        )

        if _should_upload_to_facebook(args):
            _run_facebook_upload(
                video_path=result.output_path,
                args=args,
                default_title=result.video_info.title,
                default_description=result.video_info.description,
                default_tags=result.video_info.tags,
            )

        return 0
    except (ValueError, DownloadError, FileNotFoundError, FacebookUploadError, RuntimeError) as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled by user.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
