"""Local Web UI for YouTube 1080p Full HD download + Facebook Page upload."""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request
from flask_sock import Sock
from yt_dlp.utils import DownloadError

from analytics_tracker import (
    IST_TZ,
    clear_view_update_events,
    parse_fb_timestamp,
    record_and_compute_time_analytics,
    record_view_update_event,
)
from db_store import (
    get_app_setting_db,
    get_db_status,
    get_view_update_entry_db,
    is_mongo_enabled,
    load_latest_page_payload_db,
    load_recent_video_ids_db,
    migrate_local_json_to_mongo,
    record_uploaded_video_id_db,
    save_latest_page_payload_db,
    set_app_setting_db,
)
from downloader import (
    download_1080p_with_audio,
    fetch_video_info,
    verify_media_streams,
)
from facebook_uploader import (
    FacebookNetworkError,
    FacebookUploadError,
    build_post_description,
    fetch_managed_pages,
    fetch_page_videos,
    fetch_video_insights,
    format_tags_as_hashtags,
    get_token_expiry_info,
    load_facebook_config,
    normalize_plain_labels,
    search_facebook_content_tags,
    switch_active_page,
    update_facebook_token,
    upload_video_to_facebook_page,
    verify_page_credentials,
)
from ocr_extractor import extract_suggestions_from_image

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
UPLOAD_HISTORY_PATH = BASE_DIR / "upload_history.json"
OCR_TEMP_DIR = BASE_DIR / "_ocr_tmp"

app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
sock = Sock(app)

_jobs_lock = threading.Lock()
_jobs: dict[str, dict[str, Any]] = {}

ALLOWED_POLL_INTERVALS = (20, 60, 300, 0)  # 20s, 60s, 5 min, 0=Manual
SHARED_CACHE_MIN_TTL = 15.0

_fb_fetch_lock = threading.Lock()
_fb_state_lock = threading.Lock()
_fb_cache: dict[str, Any] = {
    "page_id": None,
    "payload": None,
    "fetched_mono": 0.0,
}
_fb_poll_interval: int = 20
_ws_clients: set[Any] = set()
_ws_poll_wake = threading.Event()
_poller_started: bool = False


def _load_recent_video_ids(page_id: str) -> list[str]:
    if is_mongo_enabled():
        try:
            return load_recent_video_ids_db(page_id)
        except Exception:
            pass
    if not UPLOAD_HISTORY_PATH.exists():
        return []
    try:
        data = json.loads(UPLOAD_HISTORY_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            items = data.get(page_id) or []
            return [str(item) for item in items if item]
    except (OSError, ValueError):
        return []
    return []


def _record_uploaded_video_id(page_id: str, video_id: str) -> None:
    if not page_id or not video_id:
        return
    if is_mongo_enabled():
        try:
            record_uploaded_video_id_db(page_id, video_id)
        except Exception:
            pass
    with _jobs_lock:
        try:
            raw = (
                json.loads(UPLOAD_HISTORY_PATH.read_text(encoding="utf-8"))
                if UPLOAD_HISTORY_PATH.exists()
                else {}
            )
            history = raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            history = {}

        existing = [str(item) for item in (history.get(page_id) or []) if item]
        updated = [video_id] + [vid for vid in existing if vid != video_id]
        history[page_id] = updated[:50]
        UPLOAD_HISTORY_PATH.write_text(
            json.dumps(history, indent=2),
            encoding="utf-8",
        )


def _update_job(job_id: str, **updates: Any) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(updates)


def _format_size(num_bytes: int | None) -> str:
    if not num_bytes:
        return "Unknown"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def _run_job(
    job_id: str,
    mode: str,
    url: str,
    local_filename: str,
    strict_1080: bool,
    title: str,
    description: str,
    tags: str,
    content_tags: list[str],
    send_custom_labels: bool,
    published: bool,
) -> None:
    try:
        output_path: Path
        file_size_bytes: int
        verified_resolution: str | None = None
        has_video = True
        has_audio = True

        if mode in ("download", "download_and_upload"):
            _update_job(
                job_id,
                stage="downloading",
                message="Fetching and downloading 1080p Full HD video + audio...",
            )

            def on_dl_progress(data: dict[str, Any]) -> None:
                status = data.get("status")
                if status == "downloading":
                    total = data.get("total_bytes") or data.get("total_bytes_estimate")
                    downloaded = data.get("downloaded_bytes") or 0
                    speed = data.get("speed")
                    pct = round((downloaded / total) * 100, 1) if total else 0.0
                    _update_job(
                        job_id,
                        stage="downloading",
                        download_pct=pct,
                        download_speed=f"{_format_size(int(speed))}/s" if speed else "",
                        message=f"Downloading 1080p stream ({pct:.1f}%)...",
                    )
                elif status == "finished":
                    _update_job(
                        job_id,
                        stage="verifying",
                        download_pct=100.0,
                        message="Merging MP4 and verifying video + audio streams...",
                    )

            dl_result = download_1080p_with_audio(
                url=url,
                output_dir=DOWNLOADS_DIR,
                strict_1080=strict_1080,
                progress_callback=on_dl_progress,
            )
            output_path = dl_result.output_path
            file_size_bytes = dl_result.file_size_bytes
            verified_resolution = dl_result.verified_resolution
            has_video = dl_result.has_video_stream
            has_audio = dl_result.has_audio_stream

            if not title.strip():
                title = dl_result.video_info.title
        else:
            downloads_resolved = DOWNLOADS_DIR.resolve()
            candidate = (downloads_resolved / local_filename).resolve()
            if candidate.parent != downloads_resolved or not candidate.is_file():
                raise FileNotFoundError(f"Selected file not found in downloads/: {local_filename}")

            _update_job(job_id, stage="verifying", message="Verifying local MP4 streams...")
            has_video, has_audio, verified_resolution = verify_media_streams(candidate)
            if not has_video or not has_audio:
                raise RuntimeError("Selected file must contain both video and audio streams.")
            output_path = candidate
            file_size_bytes = candidate.stat().st_size

        fb_result_data: dict[str, Any] | None = None
        if mode in ("download_and_upload", "upload_existing"):
            _update_job(
                job_id,
                stage="uploading",
                upload_pct=0.0,
                message="Starting Facebook Page upload session...",
            )
            config = load_facebook_config()

            def on_fb_progress(sent_bytes: int, total_bytes: int) -> None:
                pct = round((sent_bytes / total_bytes) * 100, 1) if total_bytes else 0.0
                _update_job(
                    job_id,
                    stage="uploading",
                    upload_pct=pct,
                    upload_sent=_format_size(sent_bytes),
                    upload_total=_format_size(total_bytes),
                    message=f"Uploading to Facebook Page ({pct:.1f}%)...",
                )

            custom_labels = normalize_plain_labels(tags) if send_custom_labels else []
            fb_res = upload_video_to_facebook_page(
                video_path=output_path,
                config=config,
                title=title,
                description=description,
                tags=tags,
                content_tags=content_tags,
                custom_labels=custom_labels,
                published=published,
                progress_callback=on_fb_progress,
            )
            _record_uploaded_video_id(config.page_id, fb_res.video_id)
            fb_result_data = {
                "video_id": fb_res.video_id,
                "post_url": fb_res.post_url,
                "published": fb_res.published,
                "title": fb_res.title,
                "description": fb_res.description,
            }

        _update_job(
            job_id,
            stage="done",
            download_pct=100.0 if mode != "upload_existing" else 0.0,
            upload_pct=100.0 if fb_result_data else 0.0,
            message="Completed successfully!",
            result={
                "output_path": str(output_path),
                "file_name": output_path.name,
                "file_size": _format_size(file_size_bytes),
                "resolution": verified_resolution or "1080p",
                "has_video": has_video,
                "has_audio": has_audio,
                "facebook": fb_result_data,
            },
        )
    except (ValueError, DownloadError, FileNotFoundError, FacebookUploadError, RuntimeError) as exc:
        _update_job(job_id, stage="error", message="Operation failed.", error=str(exc))
    except Exception as exc:
        _update_job(job_id, stage="error", message="Unexpected error.", error=str(exc))


@app.get("/")
def index() -> str:
    return render_template("index.html")


@app.get("/privacy-policy")
@app.get("/privacy")
@app.get("/data-deletion")
def privacy_policy() -> str:
    return render_template("privacy_policy.html")


@app.get("/api/fb/status")
def api_fb_status() -> Any:
    try:
        config = load_facebook_config()
        page_id, page_name = verify_page_credentials(config, timeout=8)
        refreshed_config = load_facebook_config()
        expiry = get_token_expiry_info(refreshed_config, timeout=6)
        return jsonify(
            {
                "configured": True,
                "connected": True,
                "page_id": page_id,
                "page_name": page_name,
                "api_version": refreshed_config.api_version,
                "token_expiry": expiry,
                "has_app_credentials": bool(refreshed_config.app_id and refreshed_config.app_secret),
                "app_id": refreshed_config.app_id,
                "poll_interval_seconds": _get_poll_interval(),
                "db_status": get_db_status(),
            }
        )
    except ValueError as exc:
        return jsonify(
            {
                "configured": False,
                "connected": False,
                "error_type": "config",
                "error": str(exc),
                "db_status": get_db_status(),
            }
        )
    except FacebookNetworkError as exc:
        return jsonify(
            {
                "configured": True,
                "connected": False,
                "error_type": "network",
                "error": str(exc),
                "db_status": get_db_status(),
            }
        )
    except Exception as exc:
        return jsonify(
            {
                "configured": True,
                "connected": False,
                "error_type": "auth",
                "error": str(exc),
                "db_status": get_db_status(),
            }
        )


_keepalive_last_sync_mono: float = 0.0
_keepalive_sync_running: bool = False
KEEPALIVE_SYNC_MIN_SECONDS = 300


def _run_keepalive_sync() -> None:
    global _keepalive_sync_running, _keepalive_last_sync_mono
    try:
        payload = _get_shared_fb_videos_payload(force=True)
        _broadcast_ws_payload({**payload, "type": "analytics_update"})
    except Exception:
        pass
    finally:
        with _fb_state_lock:
            _keepalive_last_sync_mono = time.monotonic()
            _keepalive_sync_running = False


@app.get("/api/health")
def api_health() -> Any:
    return jsonify({"ok": True, "service": "yt-fb-studio"})


@app.get("/api/keepalive")
def api_keepalive() -> Any:
    """Fast keep-alive ping endpoint to prevent cloud spin-down & optionally sync views to MongoDB."""
    global _keepalive_sync_running
    wants_sync = request.args.get("sync", "").strip().lower() in ("1", "true", "yes")
    sync_triggered = False

    if wants_sync:
        with _fb_state_lock:
            elapsed = time.monotonic() - _keepalive_last_sync_mono
            if not _keepalive_sync_running and elapsed >= KEEPALIVE_SYNC_MIN_SECONDS:
                _keepalive_sync_running = True
                sync_triggered = True
        if sync_triggered:
            threading.Thread(target=_run_keepalive_sync, daemon=True).start()

    now_ist = datetime.now(IST_TZ).strftime("%I:%M:%S %p").lstrip("0") + " IST"
    return jsonify(
        {
            "ok": True,
            "service": "yt-fb-studio",
            "ts_ist": now_ist,
            "sync_triggered": sync_triggered,
        }
    )


@app.get("/api/db/status")
def api_db_status() -> Any:
    return jsonify(get_db_status())


@app.get("/api/fb/pages")
def api_fb_pages() -> Any:
    try:
        config = load_facebook_config()
        pages = fetch_managed_pages(config)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except (FacebookNetworkError, FacebookUploadError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502

    return jsonify(
        {
            "ok": True,
            "active_page_id": config.page_id,
            "total_pages": len(pages),
            "has_user_token": bool(config.user_access_token),
            "pages": [
                {
                    "page_id": p.page_id,
                    "name": p.name,
                    "category": p.category,
                }
                for p in pages
            ],
        }
    )


@app.post("/api/fb/pages/select")
def api_fb_select_page() -> Any:
    data = request.get_json(silent=True) or {}
    page_id = str(data.get("page_id") or "").strip()
    try:
        selected = switch_active_page(page_id)
        _invalidate_fb_cache()
        return jsonify(
            {
                "ok": True,
                "active_page_id": selected.page_id,
                "page_name": selected.name,
                "category": selected.category,
            }
        )
    except (ValueError, FacebookNetworkError, FacebookUploadError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/fb/token")
def api_fb_update_token() -> Any:
    data = request.get_json(silent=True) or {}
    token = str(data.get("token") or "").strip()
    raw_app_id = data.get("app_id")
    raw_app_secret = data.get("app_secret")
    app_id = str(raw_app_id).strip() if raw_app_id is not None and str(raw_app_id).strip() else None
    app_secret = str(raw_app_secret).strip() if raw_app_secret is not None and str(raw_app_secret).strip() else None
    preferred_page_id = str(data.get("page_id") or "").strip() or None
    try:
        result = update_facebook_token(
            token=token,
            app_id=app_id,
            app_secret=app_secret,
            preferred_page_id=preferred_page_id,
        )
        _invalidate_fb_cache()
        return jsonify(result)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except FacebookNetworkError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    except FacebookUploadError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/fb/poll-interval")
@app.post("/api/fb/poll-interval")
def api_fb_poll_interval() -> Any:
    if request.method == "GET":
        return jsonify({"ok": True, "poll_interval_seconds": _get_poll_interval()})
    data = request.get_json(silent=True) or {}
    try:
        interval = _set_poll_interval(int(data.get("interval_seconds", 20)))
    except (TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _broadcast_ws_payload({"type": "poll_config", "poll_interval_seconds": interval})
    return jsonify({"ok": True, "poll_interval_seconds": interval})


def _build_fb_videos_payload() -> dict[str, Any]:
    """Fetch Page videos, analytics, and time-series chart data into a serializable dict."""
    config = load_facebook_config()
    summary = fetch_page_videos(
        config,
        extra_video_ids=_load_recent_video_ids(config.page_id),
        limit=100,
    )

    with _jobs_lock:
        active_jobs = [
            {
                "job_id": j["job_id"],
                "title": j.get("title") or j.get("local_filename") or j.get("url") or "Uploading Video",
                "mode": j["mode"],
                "stage": j["stage"],
                "download_pct": j.get("download_pct", 0.0),
                "upload_pct": j.get("upload_pct", 0.0),
                "message": j.get("message", "In progress..."),
            }
            for j in _jobs.values()
            if j.get("stage") in ("starting", "downloading", "verifying", "uploading")
            and j.get("mode") in ("download_and_upload", "upload_existing")
        ]

    time_analytics, per_video_deltas = record_and_compute_time_analytics(
        config.page_id,
        summary,
    )
    now_local = datetime.now(IST_TZ)
    one_hour_ago_utc = now_local.astimezone(timezone.utc) - timedelta(hours=1)
    day_ago_utc = now_local.astimezone(timezone.utc) - timedelta(hours=24)

    videos_payload = []
    for v in summary.videos:
        created = parse_fb_timestamp(v.created_time)
        uploaded_today = bool(created and created.astimezone(now_local.tzinfo).date() == now_local.date())
        uploaded_1h = bool(created and created.astimezone(timezone.utc) >= one_hour_ago_utc)
        uploaded_24h = bool(created and created.astimezone(timezone.utc) >= day_ago_utc)
        deltas = per_video_deltas.get(v.video_id) or {}
        videos_payload.append(
            {
                "video_id": v.video_id,
                "title": v.title,
                "description": v.description,
                "created_time": v.created_time,
                "length_seconds": v.length_seconds,
                "picture_url": v.picture_url,
                "permalink_url": v.permalink_url,
                "published": v.published,
                "video_status": v.video_status,
                "publish_status": v.publish_status,
                "state": v.state,
                "views": v.views,
                "post_views": v.post_views,
                "likes_count": v.likes_count,
                "comments_count": v.comments_count,
                "uploaded_today": uploaded_today,
                "uploaded_last_1h": uploaded_1h,
                "uploaded_last_24h": uploaded_24h,
                "views_gain_today": deltas.get("views_gain_today", 0),
                "views_gain_1h": deltas.get("views_gain_1h", 0),
            }
        )

    view_updates = record_view_update_event(config.page_id, summary)

    payload = {
        "ok": True,
        "page_id": config.page_id,
        "updated_at": f"{now_local.strftime('%I:%M:%S %p').lstrip('0')} IST",
        "counts": {
            "total_uploaded": summary.total_uploaded,
            "published": summary.published_count,
            "in_progress": summary.in_progress_count + len(active_jobs),
            "draft": summary.draft_count,
            "error": summary.error_count,
        },
        "analytics": {
            "page_followers": summary.page_followers,
            "page_fans": summary.page_fans,
            "total_views": summary.total_views,
            "total_post_views": summary.total_post_views,
            "total_likes": summary.total_likes,
            "total_comments": summary.total_comments,
        },
        "time_analytics": time_analytics,
        "view_updates": view_updates,
        "active_jobs": active_jobs,
        "videos": videos_payload,
    }
    if is_mongo_enabled():
        try:
            save_latest_page_payload_db(config.page_id, payload)
        except Exception:
            pass
    return payload


_poll_loaded_from_db: bool = False


def _get_poll_interval() -> int:
    global _fb_poll_interval, _poll_loaded_from_db
    with _fb_state_lock:
        if not _poll_loaded_from_db and is_mongo_enabled():
            _poll_loaded_from_db = True
            try:
                saved = get_app_setting_db("poll_interval_seconds", _fb_poll_interval)
                if int(saved) in ALLOWED_POLL_INTERVALS:
                    _fb_poll_interval = int(saved)
            except Exception:
                pass
        return _fb_poll_interval


def _set_poll_interval(seconds: int) -> int:
    global _fb_poll_interval, _poll_loaded_from_db
    if seconds not in ALLOWED_POLL_INTERVALS:
        raise ValueError(f"Unsupported poll interval {seconds}. Allowed: 20, 60, 300, or 0 (Manual).")
    with _fb_state_lock:
        _fb_poll_interval = seconds
        _poll_loaded_from_db = True
    if is_mongo_enabled():
        try:
            set_app_setting_db("poll_interval_seconds", seconds)
        except Exception:
            pass
    _ws_poll_wake.set()
    return seconds


def _load_db_fallback_payload(exc: Exception) -> dict[str, Any] | None:
    if not is_mongo_enabled():
        return None
    try:
        page_id = load_facebook_config().page_id
    except Exception:
        import os
        page_id = os.getenv("FB_PAGE_ID", "").strip()
    if not page_id:
        return None
    try:
        saved = load_latest_page_payload_db(page_id)
        if not saved:
            return None
        entry = get_view_update_entry_db(page_id) or {}
        return {
            "ok": True,
            "page_id": page_id,
            "updated_at": saved.get("updated_at") or "Saved in MongoDB",
            "counts": saved.get("counts") or {},
            "analytics": saved.get("analytics") or {},
            "time_analytics": saved.get("time_analytics") or {},
            "view_updates": entry.get("events") or [],
            "active_jobs": [],
            "videos": saved.get("videos") or [],
            "from_db_fallback": True,
            "fb_warning": f"Showing saved MongoDB data (Facebook sync paused: {exc})",
            "poll_interval_seconds": _get_poll_interval(),
        }
    except Exception:
        return None


def _invalidate_fb_cache() -> None:
    with _fb_state_lock:
        _fb_cache["page_id"] = None
        _fb_cache["payload"] = None
        _fb_cache["fetched_mono"] = 0.0
    _ws_poll_wake.set()


def _get_shared_fb_videos_payload(
    force: bool = False,
    max_age_seconds: float | None = None,
) -> dict[str, Any]:
    """Single-flight shared Facebook analytics fetch across all open browser tabs."""
    with _fb_fetch_lock:
        config = load_facebook_config()
        interval = _get_poll_interval()
        ttl = (
            max_age_seconds
            if max_age_seconds is not None
            else max(SHARED_CACHE_MIN_TTL, float(interval if interval > 0 else 300))
        )
        with _fb_state_lock:
            cached_payload = _fb_cache.get("payload")
            cached_page = _fb_cache.get("page_id")
            cached_mono = float(_fb_cache.get("fetched_mono") or 0.0)
            age = time.monotonic() - cached_mono
            if (
                not force
                and cached_payload is not None
                and cached_page == config.page_id
                and age < ttl
            ):
                return {
                    **cached_payload,
                    "poll_interval_seconds": interval,
                    "shared_cache": True,
                }

        fresh_payload = _build_fb_videos_payload()
        fresh_payload["poll_interval_seconds"] = interval
        fresh_payload["shared_cache"] = False
        with _fb_state_lock:
            _fb_cache["page_id"] = config.page_id
            _fb_cache["payload"] = fresh_payload
            _fb_cache["fetched_mono"] = time.monotonic()
        return fresh_payload


def _broadcast_ws_payload(message: dict[str, Any]) -> None:
    encoded = json.dumps(message)
    with _fb_state_lock:
        clients = list(_ws_clients)
    dead_clients: list[Any] = []
    for client in clients:
        try:
            client.send(encoded)
        except Exception:
            dead_clients.append(client)
    if dead_clients:
        with _fb_state_lock:
            for client in dead_clients:
                _ws_clients.discard(client)


def _analytics_poller_loop() -> None:
    """Single shared background poller that fetches once and pushes to all connected tabs."""
    while True:
        with _fb_state_lock:
            has_clients = bool(_ws_clients)
            interval = _fb_poll_interval
            last_mono = float(_fb_cache.get("fetched_mono") or 0.0)

        if not has_clients or interval <= 0:
            _ws_poll_wake.wait(timeout=5.0)
            _ws_poll_wake.clear()
            continue

        elapsed = time.monotonic() - last_mono
        remaining = max(0.25, float(interval) - elapsed)
        woken = _ws_poll_wake.wait(timeout=remaining)
        if woken:
            _ws_poll_wake.clear()
            # Re-read updated interval / cache state before fetching
            with _fb_state_lock:
                has_clients = bool(_ws_clients)
                interval = _fb_poll_interval
                last_mono = float(_fb_cache.get("fetched_mono") or 0.0)
            if not has_clients or interval <= 0:
                continue
            if (time.monotonic() - last_mono) < max(5.0, interval - 1.0):
                continue

        try:
            payload = _get_shared_fb_videos_payload(force=True)
            _broadcast_ws_payload({**payload, "type": "analytics_update"})
        except (ValueError, FacebookNetworkError, FacebookUploadError) as exc:
            _broadcast_ws_payload(
                {
                    "type": "error",
                    "error": str(exc),
                    "poll_interval_seconds": _get_poll_interval(),
                }
            )
        except Exception:
            pass


def _ensure_poller_started() -> None:
    global _poller_started
    with _fb_state_lock:
        if _poller_started:
            return
        _poller_started = True
        worker = threading.Thread(target=_analytics_poller_loop, daemon=True)
        worker.start()


@app.post("/api/fb/view-updates/clear")
def api_fb_clear_view_updates() -> Any:
    try:
        config = load_facebook_config()
        clear_view_update_events(config.page_id)
        _invalidate_fb_cache()
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/fb/videos")
def api_fb_videos() -> Any:
    force = request.args.get("force", "").strip().lower() in ("1", "true", "yes")
    try:
        payload = _get_shared_fb_videos_payload(force=force)
        if force and not payload.get("shared_cache"):
            _broadcast_ws_payload({**payload, "type": "analytics_update"})
        return jsonify(payload)
    except (ValueError, FacebookNetworkError, FacebookUploadError) as exc:
        fallback = _load_db_fallback_payload(exc)
        if fallback is not None:
            return jsonify(fallback)
        status_code = 400 if isinstance(exc, ValueError) else 502
        return jsonify({"ok": False, "error": str(exc)}), status_code


@sock.route("/ws/analytics")
def ws_analytics(ws: Any) -> None:
    """Stream shared Facebook Page analytics updates over WebSocket without duplicate Meta calls."""
    _ensure_poller_started()
    with _fb_state_lock:
        _ws_clients.add(ws)
        client_count = len(_ws_clients)
    _ws_poll_wake.set()

    try:
        # Send immediate cached/shared snapshot on connect (single-flight if cache is empty)
        try:
            payload = _get_shared_fb_videos_payload(force=False)
            ws.send(json.dumps({**payload, "type": "analytics_update", "connected_tabs": client_count}))
        except (ValueError, FacebookNetworkError, FacebookUploadError) as exc:
            ws.send(json.dumps({"type": "error", "error": str(exc), "poll_interval_seconds": _get_poll_interval()}))

        while ws.connected:
            try:
                raw_msg = ws.receive(timeout=30)
            except Exception:
                break
            if raw_msg is None:
                continue
            text_msg = str(raw_msg).strip()
            if text_msg == "refresh":
                try:
                    fresh = _get_shared_fb_videos_payload(force=True)
                    _broadcast_ws_payload({**fresh, "type": "analytics_update"})
                except (ValueError, FacebookNetworkError, FacebookUploadError) as exc:
                    ws.send(json.dumps({"type": "error", "error": str(exc), "poll_interval_seconds": _get_poll_interval()}))
            elif text_msg.startswith("{"):
                try:
                    cmd = json.loads(text_msg)
                    if cmd.get("action") == "set_interval":
                        interval = _set_poll_interval(int(cmd.get("interval_seconds", 20)))
                        _broadcast_ws_payload({"type": "poll_config", "poll_interval_seconds": interval})
                except Exception:
                    pass
    finally:
        with _fb_state_lock:
            _ws_clients.discard(ws)


@app.get("/api/fb/videos/<video_id>/insights")
def api_fb_video_insights(video_id: str) -> Any:
    try:
        config = load_facebook_config()
        metrics = fetch_video_insights(config, video_id)
        return jsonify({"ok": True, "video_id": video_id, "metrics": metrics})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except FacebookUploadError as exc:
        msg = str(exc)
        missing_perm = "read_insights" if "read_insights" in msg else None
        return jsonify({"ok": False, "missing_permission": missing_perm, "error": msg}), 403


@app.get("/api/downloads")
def api_downloads() -> Any:
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    for path in sorted(DOWNLOADS_DIR.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True):
        files.append(
            {
                "name": path.name,
                "size": _format_size(path.stat().st_size),
            }
        )
    return jsonify({"files": files})


@app.post("/api/youtube/fetch")
def api_youtube_fetch() -> Any:
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()
    strict_1080 = bool(data.get("strict_1080", False))
    try:
        info = fetch_video_info(url, strict_1080=strict_1080)
        sel = info.selection
        return jsonify(
            {
                "ok": True,
                "video": {
                    "video_id": info.video_id,
                    "title": info.title,
                    "channel": info.channel,
                    "description": info.description,
                    "tags": list(info.tags),
                    "duration_seconds": info.duration_seconds,
                    "webpage_url": info.webpage_url,
                    "has_1080p": info.has_1080p,
                    "max_available_height": info.max_available_height,
                    "resolution": (
                        f"{sel.width}x{sel.height}" if sel.width and sel.height else "Unknown"
                    ),
                    "fps": sel.fps,
                    "vcodec": sel.vcodec,
                    "acodec": sel.acodec,
                    "filesize_text": _format_size(sel.filesize_approx),
                },
            }
        )
    except (ValueError, DownloadError, RuntimeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/tags/preview")
def api_tags_preview() -> Any:
    data = request.get_json(silent=True) or {}
    tags = str(data.get("tags") or "")
    description = str(data.get("description") or "")
    return jsonify(
        {
            "hashtags": format_tags_as_hashtags(tags),
            "final_description": build_post_description(description, tags),
        }
    )


@app.get("/api/fb/topics")
def api_fb_topics() -> Any:
    query = str(request.args.get("q") or "").strip()
    if not query:
        return jsonify({"ok": True, "topics": []})
    try:
        config = load_facebook_config()
        topics = search_facebook_content_tags(config, query)
        return jsonify({"ok": True, "topics": topics})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except (FacebookNetworkError, FacebookUploadError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


@app.post("/api/ocr/extract")
def api_ocr_extract() -> Any:
    upload = request.files.get("image")
    if upload is None or not upload.filename:
        return jsonify({"ok": False, "error": "Please upload or paste a screenshot image."}), 400

    ext = Path(upload.filename).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"):
        ext = ".png"

    OCR_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    temp_path = OCR_TEMP_DIR / f"ocr_{uuid.uuid4().hex}{ext}"
    try:
        upload.save(str(temp_path))
        result = extract_suggestions_from_image(temp_path)
        return jsonify(
            {
                "ok": True,
                "popular": result.popular,
                "others": result.others,
                "all_suggestions": result.all_suggestions,
                "popular_hashtags": result.popular_hashtags,
                "other_hashtags": result.other_hashtags,
                "all_hashtags": result.all_hashtags,
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        temp_path.unlink(missing_ok=True)


@app.post("/api/jobs/run")
def api_jobs_run() -> Any:
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "download_and_upload")
    if mode not in ("download", "download_and_upload", "upload_existing"):
        return jsonify({"ok": False, "error": f"Invalid mode: {mode}"}), 400

    url = str(data.get("url") or "").strip()
    local_filename = str(data.get("local_filename") or "").strip()
    strict_1080 = bool(data.get("strict_1080", False))
    title = str(data.get("title") or "").strip()
    description = str(data.get("description") or "")
    tags = str(data.get("tags") or "")
    raw_content_tags = data.get("content_tags") or []
    content_tags = [str(item).strip() for item in raw_content_tags if str(item).strip()]
    send_custom_labels = bool(data.get("send_custom_labels", True))
    published = bool(data.get("published", True))

    if mode in ("download", "download_and_upload") and not url:
        return jsonify({"ok": False, "error": "Please enter a YouTube video link."}), 400
    if mode == "upload_existing" and not local_filename:
        return jsonify({"ok": False, "error": "Please select a local MP4 file."}), 400

    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {
            "job_id": job_id,
            "mode": mode,
            "title": title,
            "url": url,
            "local_filename": local_filename,
            "stage": "starting",
            "download_pct": 0.0,
            "download_speed": "",
            "upload_pct": 0.0,
            "upload_sent": "",
            "upload_total": "",
            "message": "Starting task...",
            "result": None,
            "error": None,
        }

    thread = threading.Thread(
        target=_run_job,
        args=(
            job_id,
            mode,
            url,
            local_filename,
            strict_1080,
            title,
            description,
            tags,
            content_tags,
            send_custom_labels,
            published,
        ),
        daemon=True,
    )
    thread.start()
    return jsonify({"ok": True, "job_id": job_id})


@app.get("/api/jobs/<job_id>")
def api_job_status(job_id: str) -> Any:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return jsonify({"ok": False, "error": "Job not found."}), 404
        return jsonify({"ok": True, "job": dict(job)})


def _background_snapshot_sampler() -> None:
    """Periodically sample active Page stats every 10 minutes for hourly/today view deltas."""
    import time

    while True:
        time.sleep(600)
        try:
            config = load_facebook_config()
            summary = fetch_page_videos(
                config,
                extra_video_ids=_load_recent_video_ids(config.page_id),
                limit=100,
            )
            record_and_compute_time_analytics(config.page_id, summary)
        except Exception:
            continue


_runtime_init_lock = threading.Lock()
_runtime_initialized = False


def _ensure_runtime_initialized() -> None:
    """Run startup MongoDB migration and background sampler once (supports Gunicorn & CLI)."""
    global _runtime_initialized
    with _runtime_init_lock:
        if _runtime_initialized:
            return
        _runtime_initialized = True
        if is_mongo_enabled():
            try:
                migrated = migrate_local_json_to_mongo(BASE_DIR)
                print(
                    f"MongoDB connected ({get_db_status().get('db_name')}) — synced local history: {migrated}"
                )
            except Exception as exc:
                print(f"Warning: MongoDB startup sync failed: {exc}")
        threading.Thread(target=_background_snapshot_sampler, daemon=True).start()


@app.before_request
def _init_on_first_request() -> None:
    _ensure_runtime_initialized()


def main() -> None:
    default_host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
    default_port = int(os.getenv("PORT", "5050"))
    parser = argparse.ArgumentParser(description="Run the YouTube-to-Facebook Studio Web UI.")
    parser.add_argument("--host", default=default_host, help="Host to bind")
    parser.add_argument("--port", type=int, default=default_port, help="Port to bind")
    parser.add_argument("--open", action="store_true", help="Open browser automatically")
    args = parser.parse_args()

    _ensure_runtime_initialized()

    url = f"http://{args.host}:{args.port}"
    print(f"Starting YouTube -> Facebook Studio UI at {url}")
    if args.open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
