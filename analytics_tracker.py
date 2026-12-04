"""Time-windowed Facebook Page analytics (Today & Last Hour upload/view tracking)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from db_store import (
    append_page_snapshot_db,
    append_view_update_event_db,
    clear_view_update_events_db,
    get_view_update_entry_db,
    is_mongo_enabled,
    load_page_snapshots_db,
    seed_view_update_entry_db,
)
from facebook_uploader import PageContentSummary

DEFAULT_SNAPSHOTS_PATH = Path(__file__).resolve().parent / "analytics_snapshots.json"
DEFAULT_EVENTS_PATH = Path(__file__).resolve().parent / "view_update_log.json"
MIN_SNAPSHOT_INTERVAL_SECONDS = 60  # Store at most one snapshot per minute per Page
RETENTION_DAYS = 14
MAX_VIEW_EVENTS = 100
IST_TZ = timezone(timedelta(hours=5, minutes=30), "IST")

_snapshot_lock = threading.Lock()


def parse_fb_timestamp(raw_ts: str) -> datetime | None:
    """Parse Facebook ISO timestamp (e.g. 2026-12-03T08:46:19+0000) to aware datetime."""
    if not raw_ts:
        return None
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _load_snapshots_map(path: Path) -> dict[str, list[dict[str, Any]]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_snapshots_map(path: Path, data: dict[str, list[dict[str, Any]]]) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _build_snapshot(summary: PageContentSummary, now_utc: datetime) -> dict[str, Any]:
    return {
        "ts": now_utc.isoformat(),
        "total_views": summary.total_views,
        "total_post_views": summary.total_post_views,
        "total_likes": summary.total_likes,
        "total_comments": summary.total_comments,
        "page_followers": summary.page_followers,
        "video_views": {v.video_id: v.views for v in summary.videos if v.video_id},
    }


def _pick_baseline(
    snapshots: list[dict[str, Any]],
    cutoff_utc: datetime,
    mode: str,
) -> dict[str, Any] | None:
    """Find baseline snapshot for today (earliest >= cutoff) or 1h (closest <= or oldest >=)."""
    parsed: list[tuple[datetime, dict[str, Any]]] = []
    for snap in snapshots:
        dt = parse_fb_timestamp(str(snap.get("ts") or ""))
        if dt is not None:
            parsed.append((dt.astimezone(timezone.utc), snap))
    if not parsed:
        return None
    parsed.sort(key=lambda item: item[0])

    if mode == "today":
        for dt, snap in parsed:
            if dt >= cutoff_utc:
                return snap
        return parsed[-1]

    # mode == "1h": prefer the latest snapshot at or before (now - 1h),
    # otherwise fall back to the earliest snapshot within the last hour.
    before_or_at = [item for item in parsed if item[0] <= cutoff_utc]
    if before_or_at:
        return before_or_at[-1][1]
    return parsed[0][1]


def _format_local_hhmm(iso_ts: str | None) -> str:
    if not iso_ts:
        return ""
    dt = parse_fb_timestamp(iso_ts)
    if dt is None:
        return ""
    return f"{dt.astimezone(IST_TZ).strftime('%I:%M %p').lstrip('0')} IST"


def _compute_chart_series(
    raw_page_snaps: list[dict[str, Any]],
    summary: PageContentSummary,
    now_local: datetime,
    hours_count: int = 12,
    days_count: int = 7,
) -> dict[str, list[dict[str, Any]]]:
    """Build hourly (last 12h) and daily (last 7d) series from snapshots and uploads."""
    local_tz = now_local.tzinfo
    parsed_snaps: list[tuple[datetime, dict[str, Any]]] = []
    for snap in raw_page_snaps:
        dt = parse_fb_timestamp(str(snap.get("ts") or ""))
        if dt is not None:
            parsed_snaps.append((dt.astimezone(local_tz), snap))
    parsed_snaps.sort(key=lambda item: item[0])

    # Pre-bucket video uploads by local hour and local date
    uploads_by_hour: dict[datetime, list[int]] = {}
    uploads_by_day: dict[Any, list[int]] = {}
    for video in summary.videos:
        created = parse_fb_timestamp(video.created_time)
        if created is None:
            continue
        c_local = created.astimezone(local_tz)
        h_key = c_local.replace(minute=0, second=0, microsecond=0)
        uploads_by_hour.setdefault(h_key, []).append(video.views)
        uploads_by_day.setdefault(c_local.date(), []).append(video.views)

    # Hourly buckets (last N hours including current hour)
    current_hour_start = now_local.replace(minute=0, second=0, microsecond=0)
    hourly: list[dict[str, Any]] = []
    for offset in range(hours_count - 1, -1, -1):
        h_start = current_hour_start - timedelta(hours=offset)
        h_end = h_start + timedelta(hours=1)
        snaps_in_h = [s for dt, s in parsed_snaps if h_start <= dt < h_end]
        prev_snaps = [s for dt, s in parsed_snaps if dt < h_start]

        if snaps_in_h:
            end_views = int(snaps_in_h[-1].get("total_views") or 0)
            base_views = int(
                (prev_snaps[-1] if prev_snaps else snaps_in_h[0]).get("total_views") or 0
            )
            views_gained = max(0, end_views - base_views)
            has_data = True
        else:
            end_views = None
            views_gained = 0
            has_data = False

        h_uploads = uploads_by_hour.get(h_start, [])
        label = h_start.strftime("%I %p").lstrip("0")
        hourly.append(
            {
                "label": label,
                "full_label": h_start.strftime("%b %d, %I:%M %p IST"),
                "views_gained": views_gained,
                "total_views": end_views,
                "uploads": len(h_uploads),
                "upload_views": sum(h_uploads),
                "has_data": has_data,
            }
        )

    # Daily buckets (last N days including today)
    today_date = now_local.date()
    daily: list[dict[str, Any]] = []
    for offset in range(days_count - 1, -1, -1):
        d_date = today_date - timedelta(days=offset)
        snaps_in_d = [s for dt, s in parsed_snaps if dt.date() == d_date]
        prev_snaps = [s for dt, s in parsed_snaps if dt.date() < d_date]

        if snaps_in_d:
            end_views = int(snaps_in_d[-1].get("total_views") or 0)
            base_views = int(
                (prev_snaps[-1] if prev_snaps else snaps_in_d[0]).get("total_views") or 0
            )
            views_gained = max(0, end_views - base_views)
            has_data = True
        else:
            end_views = None
            views_gained = 0
            has_data = False

        d_uploads = uploads_by_day.get(d_date, [])
        daily.append(
            {
                "label": d_date.strftime("%b %d"),
                "full_label": d_date.strftime("%Y-%m-%d"),
                "views_gained": views_gained,
                "total_views": end_views,
                "uploads": len(d_uploads),
                "upload_views": sum(d_uploads),
                "has_data": has_data,
            }
        )

    return {"hourly": hourly, "daily": daily}


def _format_hour_12(hour_24: int) -> str:
    dt = datetime(2026, 1, 1, hour_24, 0)
    return dt.strftime("%I %p").lstrip("0")


def _compute_performance_analysis(
    raw_page_snaps: list[dict[str, Any]],
    summary: PageContentSummary,
    now_local: datetime,
) -> dict[str, Any]:
    """Analyze which posting hours, watch hours, and weekdays perform best by views."""
    local_tz = now_local.tzinfo

    # 1. Group uploaded videos by local posting hour (0-23) and weekday
    hour_buckets: dict[int, list[Any]] = {h: [] for h in range(24)}
    weekday_buckets: dict[int, list[Any]] = {d: [] for d in range(7)}
    top_candidates: list[dict[str, Any]] = []

    for video in summary.videos:
        created = parse_fb_timestamp(video.created_time)
        c_local = created.astimezone(local_tz) if created else None
        if c_local is not None:
            hour_buckets[c_local.hour].append(video)
            weekday_buckets[c_local.weekday()].append(video)

        eng_rate = (
            round(((video.likes_count + video.comments_count) / video.views) * 100, 2)
            if video.views > 0
            else 0.0
        )
        top_candidates.append(
            {
                "video_id": video.video_id,
                "title": video.title,
                "views": video.views,
                "post_views": video.post_views,
                "likes_count": video.likes_count,
                "comments_count": video.comments_count,
                "engagement_rate": eng_rate,
                "upload_hour_label": f"{_format_hour_12(c_local.hour)} IST" if c_local else "",
                "upload_day_label": c_local.strftime("%a, %b %d") if c_local else "",
                "permalink_url": video.permalink_url,
            }
        )

    top_candidates.sort(key=lambda v: v["views"], reverse=True)

    hourly_perf: list[dict[str, Any]] = []
    best_posting_hour: dict[str, Any] | None = None

    for hour in range(24):
        vids = hour_buckets[hour]
        count = len(vids)
        tot_views = sum(v.views for v in vids)
        tot_likes = sum(v.likes_count for v in vids)
        tot_comments = sum(v.comments_count for v in vids)
        avg_views = round(tot_views / count) if count else 0
        eng_rate = round(((tot_likes + tot_comments) / tot_views) * 100, 2) if tot_views > 0 else 0.0
        label = _format_hour_12(hour)
        row = {
            "hour": hour,
            "label": label,
            "full_label": f"{label} IST ({count} {'video' if count == 1 else 'videos'})",
            "video_count": count,
            "total_views": tot_views,
            "avg_views": avg_views,
            "total_likes": tot_likes,
            "total_comments": tot_comments,
            "engagement_rate": eng_rate,
            "uploads": count,
            "has_data": count > 0,
            "is_best": False,
        }
        hourly_perf.append(row)
        if count > 0 and (
            best_posting_hour is None
            or avg_views > best_posting_hour["avg_views"]
            or (avg_views == best_posting_hour["avg_views"] and tot_views > best_posting_hour["total_views"])
        ):
            best_posting_hour = dict(row)

    if best_posting_hour is not None:
        hourly_perf[best_posting_hour["hour"]]["is_best"] = True
        best_posting_hour["label"] = f"{best_posting_hour['label']} IST"

    # 2. Best weekday by avg views
    weekday_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    best_weekday: dict[str, Any] | None = None
    for wd in range(7):
        vids = weekday_buckets[wd]
        if not vids:
            continue
        tot_views = sum(v.views for v in vids)
        avg_views = round(tot_views / len(vids))
        candidate = {
            "day": weekday_names[wd],
            "video_count": len(vids),
            "total_views": tot_views,
            "avg_views": avg_views,
        }
        if best_weekday is None or avg_views > best_weekday["avg_views"]:
            best_weekday = candidate

    # 3. Best live watch-growth hour from snapshots
    parsed_snaps: list[tuple[datetime, int]] = []
    for snap in raw_page_snaps:
        dt = parse_fb_timestamp(str(snap.get("ts") or ""))
        if dt is not None:
            parsed_snaps.append((dt.astimezone(local_tz), int(snap.get("total_views") or 0)))
    parsed_snaps.sort(key=lambda item: item[0])

    watch_gains_by_hour: dict[int, int] = {}
    watch_gains_by_date_hour: dict[str, dict[str, int]] = {}
    for idx in range(1, len(parsed_snaps)):
        dt_curr, views_curr = parsed_snaps[idx]
        _, views_prev = parsed_snaps[idx - 1]
        gain = max(0, views_curr - views_prev)
        if gain > 0:
            watch_gains_by_hour[dt_curr.hour] = watch_gains_by_hour.get(dt_curr.hour, 0) + gain
            date_key = dt_curr.strftime("%Y-%m-%d")
            hour_key = str(dt_curr.hour)
            day_map = watch_gains_by_date_hour.setdefault(date_key, {})
            day_map[hour_key] = day_map.get(hour_key, 0) + gain

    best_watch_hour: dict[str, Any] | None = None
    if watch_gains_by_hour:
        peak_h, peak_gain = max(watch_gains_by_hour.items(), key=lambda kv: kv[1])
        best_watch_hour = {
            "hour": peak_h,
            "label": f"{_format_hour_12(peak_h)} IST",
            "views_gained": peak_gain,
        }

    total_vids = len(summary.videos)
    avg_per_video = round(summary.total_views / total_vids) if total_vids else 0
    overall_eng = (
        round(((summary.total_likes + summary.total_comments) / summary.total_views) * 100, 2)
        if summary.total_views > 0
        else 0.0
    )

    return {
        "best_posting_hour": best_posting_hour,
        "best_watch_hour": best_watch_hour,
        "best_weekday": best_weekday,
        "overall": {
            "avg_views_per_video": avg_per_video,
            "engagement_rate": overall_eng,
        },
        "hourly_performance": hourly_perf,
        "top_videos": top_candidates[:5],
        "watch_gains_by_date_hour": watch_gains_by_date_hour,
    }


def record_and_compute_time_analytics(
    page_id: str,
    summary: PageContentSummary,
    snapshots_path: Path | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, int]]]:
    """Record snapshot if due and compute Today & Last-1h uploads and view gains."""
    target_path = snapshots_path or DEFAULT_SNAPSHOTS_PATH
    now_local = now.astimezone(IST_TZ) if now else datetime.now(IST_TZ)
    now_utc = now_local.astimezone(timezone.utc)
    today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_local.astimezone(timezone.utc)
    one_hour_ago_utc = now_utc - timedelta(hours=1)
    day_ago_utc = now_utc - timedelta(hours=24)

    # 1. Compute upload & view totals for videos published Today / Last 1h / Last 24h
    uploaded_today_count = 0
    uploaded_today_views = 0
    uploaded_1h_count = 0
    uploaded_1h_views = 0
    uploaded_24h_count = 0
    uploaded_24h_views = 0

    for video in summary.videos:
        created = parse_fb_timestamp(video.created_time)
        if created is None:
            continue
        created_local = created.astimezone(now_local.tzinfo)
        created_utc = created.astimezone(timezone.utc)
        if created_local.date() == now_local.date():
            uploaded_today_count += 1
            uploaded_today_views += video.views
        if created_utc >= one_hour_ago_utc:
            uploaded_1h_count += 1
            uploaded_1h_views += video.views
        if created_utc >= day_ago_utc:
            uploaded_24h_count += 1
            uploaded_24h_views += video.views

    # 2. Load snapshots, record a new one if >= interval elapsed, and compute deltas
    retention_cutoff = now_utc - timedelta(days=RETENTION_DAYS)
    use_mongo = snapshots_path is None and is_mongo_enabled()
    with _snapshot_lock:
        if use_mongo:
            raw_page_snaps = load_page_snapshots_db(page_id, min_dt_utc=retention_cutoff)
            should_append = True
            if raw_page_snaps:
                last_dt = parse_fb_timestamp(str(raw_page_snaps[-1].get("ts") or ""))
                if last_dt and (now_utc - last_dt).total_seconds() < MIN_SNAPSHOT_INTERVAL_SECONDS:
                    should_append = False
            if should_append:
                new_snap = _build_snapshot(summary, now_utc)
                append_page_snapshot_db(page_id, new_snap)
                raw_page_snaps.append(new_snap)
        else:
            all_snaps = _load_snapshots_map(target_path)
            raw_page_snaps = [
                s
                for s in (all_snaps.get(page_id) or [])
                if (dt := parse_fb_timestamp(str(s.get("ts") or ""))) and dt >= retention_cutoff
            ]

            should_append = True
            if raw_page_snaps:
                last_dt = parse_fb_timestamp(str(raw_page_snaps[-1].get("ts") or ""))
                if last_dt and (now_utc - last_dt).total_seconds() < MIN_SNAPSHOT_INTERVAL_SECONDS:
                    should_append = False

            if should_append:
                raw_page_snaps.append(_build_snapshot(summary, now_utc))
                all_snaps[page_id] = raw_page_snaps
                _save_snapshots_map(target_path, all_snaps)

    baseline_today = _pick_baseline(raw_page_snaps, today_start_utc, mode="today")
    baseline_1h = _pick_baseline(raw_page_snaps, one_hour_ago_utc, mode="1h")

    def _delta(curr: int, base_snap: dict[str, Any] | None, key: str) -> int:
        if not base_snap or base_snap.get(key) is None:
            return 0
        return max(0, int(curr) - int(base_snap[key]))

    followers_curr = summary.page_followers or 0
    followers_gain_today = (
        max(0, followers_curr - int(baseline_today["page_followers"]))
        if baseline_today and baseline_today.get("page_followers") is not None and summary.page_followers is not None
        else 0
    )

    per_video_deltas: dict[str, dict[str, int]] = {}
    today_vid_map = (baseline_today or {}).get("video_views") or {}
    one_h_vid_map = (baseline_1h or {}).get("video_views") or {}
    for video in summary.videos:
        base_today_v = int(today_vid_map.get(video.video_id, video.views))
        base_1h_v = int(one_h_vid_map.get(video.video_id, video.views))
        per_video_deltas[video.video_id] = {
            "views_gain_today": max(0, video.views - base_today_v),
            "views_gain_1h": max(0, video.views - base_1h_v),
        }

    charts = _compute_chart_series(raw_page_snaps, summary, now_local)
    performance = _compute_performance_analysis(raw_page_snaps, summary, now_local)
    time_analytics = {
        "uploaded_today_count": uploaded_today_count,
        "uploaded_today_views": uploaded_today_views,
        "uploaded_1h_count": uploaded_1h_count,
        "uploaded_1h_views": uploaded_1h_views,
        "uploaded_24h_count": uploaded_24h_count,
        "uploaded_24h_views": uploaded_24h_views,
        "views_gain_today": _delta(summary.total_views, baseline_today, "total_views"),
        "likes_gain_today": _delta(summary.total_likes, baseline_today, "total_likes"),
        "followers_gain_today": followers_gain_today,
        "since_today": _format_local_hhmm((baseline_today or {}).get("ts")),
        "views_gain_1h": _delta(summary.total_views, baseline_1h, "total_views"),
        "likes_gain_1h": _delta(summary.total_likes, baseline_1h, "total_likes"),
        "since_1h": _format_local_hhmm((baseline_1h or {}).get("ts")),
        "charts": charts,
        "performance": performance,
    }
    return time_analytics, per_video_deltas


def _seed_events_from_snapshots(
    page_snaps: list[dict[str, Any]],
    video_titles: dict[str, str],
) -> tuple[list[dict[str, Any]], int | None, dict[str, int]]:
    """Convert historical snapshots into change-only view update events."""
    events: list[dict[str, Any]] = []
    prev_total: int | None = None
    prev_map: dict[str, int] = {}

    for snap in page_snaps:
        curr_total = int(snap.get("total_views") or 0)
        curr_map = {str(k): int(v) for k, v in (snap.get("video_views") or {}).items()}
        ts_raw = str(snap.get("ts") or "")
        dt = parse_fb_timestamp(ts_raw)
        time_label = f"{dt.astimezone(IST_TZ).strftime('%I:%M:%S %p').lstrip('0')} IST" if dt else ts_raw

        if prev_total is None:
            events.insert(
                0,
                {
                    "ts": ts_raw,
                    "time_label": time_label,
                    "total_views": curr_total,
                    "delta": 0,
                    "is_baseline": True,
                    "changed_videos": [],
                },
            )
        else:
            changed_videos = []
            for vid, new_v in curr_map.items():
                old_v = prev_map.get(vid, new_v)
                if new_v != old_v:
                    changed_videos.append(
                        {
                            "video_id": vid,
                            "title": video_titles.get(vid) or f"Video {vid}",
                            "prev_views": old_v,
                            "new_views": new_v,
                            "delta": new_v - old_v,
                        }
                    )
            changed_videos.sort(key=lambda c: abs(c["delta"]), reverse=True)
            total_delta = curr_total - prev_total
            if total_delta != 0 or changed_videos:
                events.insert(
                    0,
                    {
                        "ts": ts_raw,
                        "time_label": time_label,
                        "total_views": curr_total,
                        "delta": total_delta,
                        "is_baseline": False,
                        "changed_videos": changed_videos[:5],
                    },
                )

        prev_total = curr_total
        prev_map = curr_map

    return events[:MAX_VIEW_EVENTS], prev_total, prev_map


def record_view_update_event(
    page_id: str,
    summary: PageContentSummary,
    events_path: Path | None = None,
    snapshots_path: Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Log an update event ONLY when total_views or any video's view count changes."""
    target_events_path = events_path or DEFAULT_EVENTS_PATH
    target_snaps_path = snapshots_path or DEFAULT_SNAPSHOTS_PATH
    now_local = now.astimezone(IST_TZ) if now else datetime.now(IST_TZ)
    now_utc = now_local.astimezone(timezone.utc)
    time_label = f"{now_local.strftime('%I:%M:%S %p').lstrip('0')} IST"

    video_titles = {v.video_id: v.title for v in summary.videos if v.video_id}
    curr_map = {v.video_id: v.views for v in summary.videos if v.video_id}
    curr_total = int(summary.total_views)

    use_mongo = events_path is None and snapshots_path is None and is_mongo_enabled()

    with _snapshot_lock:
        if use_mongo:
            entry = get_view_update_entry_db(page_id, max_events=MAX_VIEW_EVENTS)
            if entry is None:
                raw_snaps = load_page_snapshots_db(page_id)
                if raw_snaps:
                    events, prev_total, prev_map = _seed_events_from_snapshots(raw_snaps, video_titles)
                else:
                    events, prev_total, prev_map = [], None, {}
                seed_view_update_entry_db(page_id, events, prev_total, prev_map)
                entry = {
                    "events": events,
                    "last_total_views": prev_total,
                    "last_video_views": prev_map,
                }
        else:
            all_logs = _load_snapshots_map(target_events_path)
            entry = all_logs.get(page_id)

            if not isinstance(entry, dict):
                all_snaps = _load_snapshots_map(target_snaps_path)
                raw_snaps = all_snaps.get(page_id) or []
                if raw_snaps:
                    events, prev_total, prev_map = _seed_events_from_snapshots(raw_snaps, video_titles)
                else:
                    events, prev_total, prev_map = [], None, {}
                entry = {
                    "events": events,
                    "last_total_views": prev_total,
                    "last_video_views": prev_map,
                }
                all_logs[page_id] = entry

        events = list(entry.get("events") or [])
        prev_total = entry.get("last_total_views")
        prev_map = {str(k): int(v) for k, v in (entry.get("last_video_views") or {}).items()}

        if prev_total is None:
            baseline_event = {
                "ts": now_utc.isoformat(),
                "time_label": time_label,
                "total_views": curr_total,
                "delta": 0,
                "is_baseline": True,
                "changed_videos": [],
            }
            if use_mongo:
                return append_view_update_event_db(
                    page_id, baseline_event, curr_total, curr_map, max_events=MAX_VIEW_EVENTS
                )
            events.insert(0, baseline_event)
            entry["events"] = events[:MAX_VIEW_EVENTS]
            entry["last_total_views"] = curr_total
            entry["last_video_views"] = curr_map
            all_logs[page_id] = entry
            _save_snapshots_map(target_events_path, all_logs)
            return entry["events"]

        total_delta = curr_total - int(prev_total)
        changed_videos = []
        for vid, new_v in curr_map.items():
            old_v = prev_map.get(vid, new_v)
            if new_v != old_v:
                changed_videos.append(
                    {
                        "video_id": vid,
                        "title": video_titles.get(vid) or f"Video {vid}",
                        "prev_views": old_v,
                        "new_views": new_v,
                        "delta": new_v - old_v,
                    }
                )
        changed_videos.sort(key=lambda c: abs(c["delta"]), reverse=True)

        if total_delta != 0 or changed_videos:
            new_event = {
                "ts": now_utc.isoformat(),
                "time_label": time_label,
                "total_views": curr_total,
                "delta": total_delta,
                "is_baseline": False,
                "changed_videos": changed_videos[:5],
            }
            if use_mongo:
                return append_view_update_event_db(
                    page_id, new_event, curr_total, curr_map, max_events=MAX_VIEW_EVENTS
                )
            events.insert(0, new_event)
            entry["events"] = events[:MAX_VIEW_EVENTS]
            entry["last_total_views"] = curr_total
            entry["last_video_views"] = curr_map
            all_logs[page_id] = entry
            _save_snapshots_map(target_events_path, all_logs)

        return list(entry.get("events") or [])


def clear_view_update_events(
    page_id: str,
    events_path: Path | None = None,
) -> None:
    """Clear stored view update events for a Page while preserving current baseline."""
    target_events_path = events_path or DEFAULT_EVENTS_PATH
    with _snapshot_lock:
        if events_path is None and is_mongo_enabled():
            clear_view_update_events_db(page_id)
            return
        all_logs = _load_snapshots_map(target_events_path)
        entry = all_logs.get(page_id)
        if isinstance(entry, dict):
            entry["events"] = []
            all_logs[page_id] = entry
            _save_snapshots_map(target_events_path, all_logs)
