"""MongoDB Atlas persistent storage for Facebook Page analytics, view logs, and uploads."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pymongo import ASCENDING, DESCENDING, MongoClient, UpdateOne
from pymongo.database import Database
from pymongo.errors import PyMongoError

ENV_FILE_PATH = Path(__file__).resolve().parent / ".env"
DEFAULT_DB_NAME = "yt_fb_studio"

_db_lock = threading.Lock()
_client: MongoClient | None = None
_client_uri: str = ""
_indexes_ready: bool = False


def _load_env_if_needed() -> None:
    if not os.getenv("MONGODB_URI") and ENV_FILE_PATH.exists():
        load_dotenv(dotenv_path=ENV_FILE_PATH, override=False)


def get_mongo_uri() -> str:
    _load_env_if_needed()
    return os.getenv("MONGODB_URI", "").strip()


def get_mongo_db_name() -> str:
    _load_env_if_needed()
    return os.getenv("MONGODB_DB_NAME", DEFAULT_DB_NAME).strip() or DEFAULT_DB_NAME


def is_mongo_enabled() -> bool:
    return bool(get_mongo_uri())


def _parse_iso_utc(raw_ts: str | None) -> datetime:
    if not raw_ts:
        return datetime.now(timezone.utc)
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def _get_database() -> Database:
    global _client, _client_uri, _indexes_ready
    uri = get_mongo_uri()
    if not uri:
        raise RuntimeError("MONGODB_URI is not configured in .env")

    with _db_lock:
        if _client is None or _client_uri != uri:
            if _client is not None:
                try:
                    _client.close()
                except Exception:
                    pass
            _client = MongoClient(uri, serverSelectionTimeoutMS=8000, connectTimeoutMS=8000)
            _client_uri = uri
            _indexes_ready = False

        db = _client[get_mongo_db_name()]
        if not _indexes_ready:
            db.analytics_snapshots.create_index(
                [("page_id", ASCENDING), ("ts", ASCENDING)],
                unique=True,
                name="page_ts_unique",
            )
            db.analytics_snapshots.create_index(
                [("page_id", ASCENDING), ("ts_dt", ASCENDING)],
                name="page_ts_dt_idx",
            )
            db.view_update_events.create_index(
                [("page_id", ASCENDING), ("ts", DESCENDING)],
                name="page_event_ts_desc",
            )
            db.view_update_state.create_index([("page_id", ASCENDING)], unique=True, name="page_state_unique")
            db.upload_history.create_index([("page_id", ASCENDING)], unique=True, name="page_upload_unique")
            db.page_analytics_latest.create_index([("page_id", ASCENDING)], unique=True, name="page_latest_unique")
            db.app_settings.create_index([("key", ASCENDING)], unique=True, name="setting_key_unique")
            _indexes_ready = True
        return db


def reset_mongo_client() -> None:
    """Close and reset cached MongoClient (primarily for tests or config changes)."""
    global _client, _client_uri, _indexes_ready
    with _db_lock:
        if _client is not None:
            try:
                _client.close()
            except Exception:
                pass
        _client = None
        _client_uri = ""
        _indexes_ready = False


def get_db_status() -> dict[str, Any]:
    """Return safe MongoDB connection status & document counts (never returns URI/password)."""
    uri = get_mongo_uri()
    db_name = get_mongo_db_name()
    if not uri:
        return {
            "configured": False,
            "connected": False,
            "db_name": db_name,
            "counts": {},
            "error": None,
        }
    try:
        db = _get_database()
        db.command("ping")
        return {
            "configured": True,
            "connected": True,
            "db_name": db_name,
            "counts": {
                "snapshots": db.analytics_snapshots.count_documents({}),
                "view_events": db.view_update_events.count_documents({}),
                "pages_tracked": db.page_analytics_latest.count_documents({}),
                "uploads": db.upload_history.count_documents({}),
            },
            "error": None,
        }
    except Exception as exc:
        return {
            "configured": True,
            "connected": False,
            "db_name": db_name,
            "counts": {},
            "error": str(exc),
        }


# ---------------------------------------------------------------------------
# Analytics Snapshots
# ---------------------------------------------------------------------------

def load_page_snapshots_db(page_id: str, min_dt_utc: datetime | None = None) -> list[dict[str, Any]]:
    db = _get_database()
    query: dict[str, Any] = {"page_id": page_id}
    if min_dt_utc is not None:
        query["ts_dt"] = {"$gte": min_dt_utc.astimezone(timezone.utc)}

    cursor = db.analytics_snapshots.find(
        query,
        {"_id": 0, "page_id": 0, "ts_dt": 0},
    ).sort("ts_dt", ASCENDING)
    return list(cursor)


def append_page_snapshot_db(page_id: str, snap: dict[str, Any]) -> None:
    db = _get_database()
    ts_str = str(snap.get("ts") or "")
    doc = {
        "page_id": page_id,
        "ts": ts_str,
        "ts_dt": _parse_iso_utc(ts_str),
        "total_views": int(snap.get("total_views") or 0),
        "total_post_views": int(snap.get("total_post_views") or 0),
        "total_likes": int(snap.get("total_likes") or 0),
        "total_comments": int(snap.get("total_comments") or 0),
        "page_followers": snap.get("page_followers"),
        "video_views": {str(k): int(v) for k, v in (snap.get("video_views") or {}).items()},
    }
    db.analytics_snapshots.update_one(
        {"page_id": page_id, "ts": ts_str},
        {"$setOnInsert": doc},
        upsert=True,
    )


# ---------------------------------------------------------------------------
# View Update Feed (Change-Only Log + Baseline State)
# ---------------------------------------------------------------------------

def get_view_update_entry_db(page_id: str, max_events: int = 100) -> dict[str, Any] | None:
    db = _get_database()
    state = db.view_update_state.find_one({"page_id": page_id}, {"_id": 0})
    if state is None:
        return None
    events = list(
        db.view_update_events.find(
            {"page_id": page_id},
            {"_id": 0, "page_id": 0, "ts_dt": 0},
        )
        .sort("ts_dt", DESCENDING)
        .limit(max_events)
    )
    return {
        "events": events,
        "last_total_views": state.get("last_total_views"),
        "last_video_views": {str(k): int(v) for k, v in (state.get("last_video_views") or {}).items()},
    }


def seed_view_update_entry_db(
    page_id: str,
    events: list[dict[str, Any]],
    last_total_views: int | None,
    last_video_views: dict[str, int],
) -> None:
    db = _get_database()
    if events:
        ops = []
        for ev in events:
            ts_str = str(ev.get("ts") or "")
            doc = {
                "page_id": page_id,
                "ts": ts_str,
                "ts_dt": _parse_iso_utc(ts_str),
                "time_label": str(ev.get("time_label") or ""),
                "total_views": int(ev.get("total_views") or 0),
                "delta": int(ev.get("delta") or 0),
                "is_baseline": bool(ev.get("is_baseline", False)),
                "changed_videos": list(ev.get("changed_videos") or []),
            }
            ops.append(
                UpdateOne(
                    {"page_id": page_id, "ts": ts_str, "total_views": doc["total_views"]},
                    {"$setOnInsert": doc},
                    upsert=True,
                )
            )
        if ops:
            db.view_update_events.bulk_write(ops, ordered=False)

    db.view_update_state.update_one(
        {"page_id": page_id},
        {
            "$set": {
                "page_id": page_id,
                "last_total_views": last_total_views,
                "last_video_views": {str(k): int(v) for k, v in (last_video_views or {}).items()},
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            }
        },
        upsert=True,
    )


def append_view_update_event_db(
    page_id: str,
    event: dict[str, Any],
    last_total_views: int,
    last_video_views: dict[str, int],
    max_events: int = 100,
) -> list[dict[str, Any]]:
    db = _get_database()
    ts_str = str(event.get("ts") or "")
    doc = {
        "page_id": page_id,
        "ts": ts_str,
        "ts_dt": _parse_iso_utc(ts_str),
        "time_label": str(event.get("time_label") or ""),
        "total_views": int(event.get("total_views") or 0),
        "delta": int(event.get("delta") or 0),
        "is_baseline": bool(event.get("is_baseline", False)),
        "changed_videos": list(event.get("changed_videos") or []),
    }
    db.view_update_events.insert_one(doc)
    db.view_update_state.update_one(
        {"page_id": page_id},
        {
            "$set": {
                "page_id": page_id,
                "last_total_views": int(last_total_views),
                "last_video_views": {str(k): int(v) for k, v in (last_video_views or {}).items()},
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            }
        },
        upsert=True,
    )
    return list(
        db.view_update_events.find(
            {"page_id": page_id},
            {"_id": 0, "page_id": 0, "ts_dt": 0},
        )
        .sort("ts_dt", DESCENDING)
        .limit(max_events)
    )


def clear_view_update_events_db(page_id: str) -> None:
    db = _get_database()
    db.view_update_events.delete_many({"page_id": page_id})


# ---------------------------------------------------------------------------
# Upload History, Latest Page Snapshot & Settings
# ---------------------------------------------------------------------------

def load_recent_video_ids_db(page_id: str) -> list[str]:
    db = _get_database()
    doc = db.upload_history.find_one({"page_id": page_id}, {"_id": 0, "video_ids": 1})
    if not doc:
        return []
    return [str(v) for v in (doc.get("video_ids") or []) if v]


def record_uploaded_video_id_db(page_id: str, video_id: str) -> None:
    if not page_id or not video_id:
        return
    db = _get_database()
    existing = load_recent_video_ids_db(page_id)
    updated = [video_id] + [vid for vid in existing if vid != video_id]
    db.upload_history.update_one(
        {"page_id": page_id},
        {
            "$set": {
                "page_id": page_id,
                "video_ids": updated[:50],
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            }
        },
        upsert=True,
    )


def save_latest_page_payload_db(page_id: str, payload: dict[str, Any]) -> None:
    """Persist latest Page summary, analytics, and per-video views in MongoDB."""
    db = _get_database()
    doc = {
        "page_id": page_id,
        "updated_at": payload.get("updated_at"),
        "counts": payload.get("counts"),
        "analytics": payload.get("analytics"),
        "time_analytics": payload.get("time_analytics"),
        "videos": payload.get("videos"),
        "saved_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    db.page_analytics_latest.update_one(
        {"page_id": page_id},
        {"$set": doc},
        upsert=True,
    )


def load_latest_page_payload_db(page_id: str) -> dict[str, Any] | None:
    db = _get_database()
    doc = db.page_analytics_latest.find_one({"page_id": page_id}, {"_id": 0})
    return doc


def get_app_setting_db(key: str, default: Any = None) -> Any:
    db = _get_database()
    doc = db.app_settings.find_one({"key": key}, {"_id": 0, "value": 1})
    return doc["value"] if doc and "value" in doc else default


def set_app_setting_db(key: str, value: Any) -> None:
    db = _get_database()
    db.app_settings.update_one(
        {"key": key},
        {
            "$set": {
                "key": key,
                "value": value,
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            }
        },
        upsert=True,
    )


# ---------------------------------------------------------------------------
# Idempotent JSON -> MongoDB Migration
# ---------------------------------------------------------------------------

def migrate_local_json_to_mongo(base_dir: Path | None = None) -> dict[str, int]:
    """Import existing local JSON snapshots, view logs, and upload history into MongoDB."""
    root = base_dir or Path(__file__).resolve().parent
    db = _get_database()
    counts = {"snapshots": 0, "view_events": 0, "uploads": 0}

    snaps_path = root / "analytics_snapshots.json"
    if snaps_path.exists():
        try:
            raw_snaps = json.loads(snaps_path.read_text(encoding="utf-8"))
            if isinstance(raw_snaps, dict):
                for pid, items in raw_snaps.items():
                    if not isinstance(items, list):
                        continue
                    ops = []
                    for snap in items:
                        ts_str = str(snap.get("ts") or "")
                        if not ts_str:
                            continue
                        doc = {
                            "page_id": str(pid),
                            "ts": ts_str,
                            "ts_dt": _parse_iso_utc(ts_str),
                            "total_views": int(snap.get("total_views") or 0),
                            "total_post_views": int(snap.get("total_post_views") or 0),
                            "total_likes": int(snap.get("total_likes") or 0),
                            "total_comments": int(snap.get("total_comments") or 0),
                            "page_followers": snap.get("page_followers"),
                            "video_views": {str(k): int(v) for k, v in (snap.get("video_views") or {}).items()},
                        }
                        ops.append(
                            UpdateOne(
                                {"page_id": str(pid), "ts": ts_str},
                                {"$setOnInsert": doc},
                                upsert=True,
                            )
                        )
                    if ops:
                        res = db.analytics_snapshots.bulk_write(ops, ordered=False)
                        counts["snapshots"] += int(res.upserted_count or 0)
        except (OSError, ValueError, PyMongoError):
            pass

    events_path = root / "view_update_log.json"
    if events_path.exists():
        try:
            raw_logs = json.loads(events_path.read_text(encoding="utf-8"))
            if isinstance(raw_logs, dict):
                for pid, entry in raw_logs.items():
                    if not isinstance(entry, dict):
                        continue
                    events = list(entry.get("events") or [])
                    seed_view_update_entry_db(
                        str(pid),
                        events=events,
                        last_total_views=entry.get("last_total_views"),
                        last_video_views=entry.get("last_video_views") or {},
                    )
                    counts["view_events"] += len(events)
        except (OSError, ValueError, PyMongoError):
            pass

    uploads_path = root / "upload_history.json"
    if uploads_path.exists():
        try:
            raw_hist = json.loads(uploads_path.read_text(encoding="utf-8"))
            if isinstance(raw_hist, dict):
                for pid, vids in raw_hist.items():
                    if not isinstance(vids, list):
                        continue
                    existing = set(load_recent_video_ids_db(str(pid)))
                    merged = [str(v) for v in vids if v]
                    for v in existing:
                        if v not in merged:
                            merged.append(v)
                    db.upload_history.update_one(
                        {"page_id": str(pid)},
                        {
                            "$set": {
                                "page_id": str(pid),
                                "video_ids": merged[:50],
                                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
                            }
                        },
                        upsert=True,
                    )
                    counts["uploads"] += len(merged)
        except (OSError, ValueError, PyMongoError):
            pass

    return counts
