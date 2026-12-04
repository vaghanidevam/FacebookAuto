"""Facebook Page video uploader via Meta Graph API (Resumable Chunked Upload)."""

from __future__ import annotations

import json
import os
import re
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import requests
from dotenv import dotenv_values, load_dotenv

DEFAULT_GRAPH_API_VERSION = "v21.0"
DEFAULT_CHUNK_SIZE_BYTES = 8 * 1024 * 1024  # 8 MB fallback chunk window
ENV_FILE_PATH = Path(__file__).resolve().parent / ".env"


class FacebookUploadError(RuntimeError):
    """Raised when Meta Graph API rejects a request or returns an unexpected response."""


class FacebookNetworkError(FacebookUploadError):
    """Raised when graph.facebook.com cannot be reached due to network/DNS/timeout issues."""


def _format_network_error(exc: Exception) -> str:
    """Redact credentials from network error strings and include resolved IP hint."""
    sanitized = re.sub(r"(access_token|client_secret)=[^&\s'\"]+", r"\1=***", str(exc))
    ip_hint = ""
    try:
        resolved_ip = socket.gethostbyname("graph.facebook.com")
        if resolved_ip == "198.98.54.141":
            ip_hint = (
                " [DNS resolved graph.facebook.com to 198.98.54.141 via router/ISP DNS — "
                "switch Wi-Fi DNS to 8.8.8.8 / 1.1.1.1 and run ipconfig /flushdns]"
            )
        else:
            ip_hint = f" [resolved IP: {resolved_ip}]"
    except OSError:
        pass
    return f"Cannot reach graph.facebook.com (network/DNS/timeout error): {sanitized}{ip_hint}"


def _graph_get(
    url: str,
    params: dict[str, str] | None = None,
    timeout: int = 12,
    session: requests.Session | None = None,
    attempts: int = 3,
) -> requests.Response:
    """Perform a Graph API GET with short retries on transient SSL EOF or connection resets."""
    last_exc: Exception | None = None
    for idx in range(max(1, attempts)):
        try:
            if session is not None:
                return session.get(url, params=params, timeout=timeout)
            return requests.get(url, params=params, timeout=timeout)
        except requests.RequestException as exc:
            last_exc = exc
            if idx + 1 < attempts:
                time.sleep(0.35 * (idx + 1))
                continue
            raise FacebookNetworkError(_format_network_error(exc)) from exc
    assert last_exc is not None
    raise FacebookNetworkError(_format_network_error(last_exc)) from last_exc


@dataclass(frozen=True)
class FacebookConfig:
    """Configuration required to upload videos to a Facebook Page."""

    page_id: str
    access_token: str
    api_version: str = DEFAULT_GRAPH_API_VERSION
    user_access_token: str = ""
    app_id: str = ""
    app_secret: str = ""


@dataclass(frozen=True)
class ManagedPage:
    """A Facebook Page accessible by the configured user/page token."""

    page_id: str
    name: str
    access_token: str
    category: str = ""


@dataclass(frozen=True)
class FacebookUploadResult:
    """Result returned after a completed Facebook Page video upload."""

    video_id: str
    post_url: str
    title: str
    description: str
    published: bool


@dataclass(frozen=True)
class PageVideoItem:
    """Normalized Facebook Page video item with processing, publish, and analytics status."""

    video_id: str
    title: str
    description: str
    created_time: str
    length_seconds: float | None
    picture_url: str
    permalink_url: str
    published: bool
    video_status: str
    publish_status: str
    state: str  # "published" | "in_progress" | "draft" | "error"
    views: int = 0
    post_views: int = 0
    likes_count: int = 0
    comments_count: int = 0


@dataclass(frozen=True)
class PageContentSummary:
    """Aggregated counts, analytics, and items fetched from the Facebook Page."""

    total_uploaded: int
    published_count: int
    in_progress_count: int
    draft_count: int
    error_count: int
    videos: list[PageVideoItem]
    page_followers: int | None = None
    page_fans: int | None = None
    total_views: int = 0
    total_post_views: int = 0
    total_likes: int = 0
    total_comments: int = 0


def _exchange_short_lived_token(
    api_version: str,
    app_id: str,
    app_secret: str,
    short_token: str,
    timeout: int = 12,
) -> str | None:
    """Exchange a short-lived User token for a 60-day long-lived User token."""
    try:
        resp = requests.get(
            f"https://graph.facebook.com/{api_version}/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": app_id,
                "client_secret": app_secret,
                "fb_exchange_token": short_token,
            },
            timeout=timeout,
        )
        if not resp.ok:
            return None
        token = str((resp.json() or {}).get("access_token") or "").strip()
        return token or None
    except requests.RequestException:
        return None


def get_token_expiry_info(config: FacebookConfig, timeout: int = 8) -> dict[str, Any]:
    """Return human-readable expiry metadata for the active Page token."""
    try:
        resp = requests.get(
            f"https://graph.facebook.com/{config.api_version}/debug_token",
            params={"input_token": config.access_token, "access_token": config.access_token},
            timeout=timeout,
        )
        if not resp.ok:
            return {"known": False, "never_expires": False, "label": ""}
        data = (resp.json() or {}).get("data") or {}
        exp = data.get("expires_at")
        if exp == 0:
            return {"known": True, "never_expires": True, "label": "Never expires"}
        if isinstance(exp, (int, float)) and exp > 0:
            ist_tz = timezone(timedelta(hours=5, minutes=30), "IST")
            dt = datetime.fromtimestamp(exp, tz=timezone.utc).astimezone(ist_tz)
            hours_left = (exp - datetime.now(timezone.utc).timestamp()) / 3600.0
            label = (
                f"Expires {dt.strftime('%I:%M %p').lstrip('0')} IST"
                if hours_left < 24
                else f"Expires {dt.strftime('%b %d')} IST"
            )
            return {
                "known": True,
                "never_expires": False,
                "expires_at": int(exp),
                "hours_left": round(hours_left, 1),
                "label": label,
            }
    except requests.RequestException:
        pass
    return {"known": False, "never_expires": False, "label": ""}


def load_facebook_config(env_path: Path | None = None) -> FacebookConfig:
    """Load Facebook credentials from .env; auto-resolve & auto-extend tokens when possible."""
    target_env = env_path or ENV_FILE_PATH
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=True)

    page_id = os.getenv("FB_PAGE_ID", "").strip()
    access_token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    user_access_token = os.getenv("FB_USER_ACCESS_TOKEN", "").strip()
    app_id = os.getenv("FB_APP_ID", "").strip()
    app_secret = os.getenv("FB_APP_SECRET", "").strip()
    api_version = os.getenv("FB_GRAPH_API_VERSION", DEFAULT_GRAPH_API_VERSION).strip() or DEFAULT_GRAPH_API_VERSION

    # On cloud hosts (e.g. Render) or when env vars are missing, load persisted token config from MongoDB
    if env_path is None and (os.getenv("RENDER") or not page_id or not access_token):
        try:
            from db_store import get_app_setting_db, is_mongo_enabled

            if is_mongo_enabled():
                saved_fb = get_app_setting_db("fb_config")
                if isinstance(saved_fb, dict) and saved_fb.get("page_id") and saved_fb.get("access_token"):
                    page_id = str(saved_fb.get("page_id") or page_id).strip()
                    access_token = str(saved_fb.get("access_token") or access_token).strip()
                    user_access_token = str(saved_fb.get("user_access_token") or user_access_token).strip()
                    app_id = str(saved_fb.get("app_id") or app_id).strip()
                    app_secret = str(saved_fb.get("app_secret") or app_secret).strip()
                    api_version = str(saved_fb.get("api_version") or api_version).strip() or DEFAULT_GRAPH_API_VERSION
        except Exception:
            pass

    # Auto-exchange short-lived User token when FB_APP_ID & FB_APP_SECRET are configured
    if user_access_token and app_id and app_secret and (not access_token or not page_id):
        extended = _exchange_short_lived_token(api_version, app_id, app_secret, user_access_token)
        if extended:
            user_access_token = extended

    if user_access_token and (not page_id or not access_token):
        seed = FacebookConfig(
            page_id=page_id,
            access_token=user_access_token,
            api_version=api_version,
            user_access_token=user_access_token,
            app_id=app_id,
            app_secret=app_secret,
        )
        pages = fetch_managed_pages(seed)
        selected = (
            next((p for p in pages if p.page_id == page_id), None)
            if page_id
            else pages[0]
        )
        if selected is None:
            raise ValueError(
                f"FB_PAGE_ID '{page_id}' was not found under FB_USER_ACCESS_TOKEN."
            )
        return save_facebook_config(
            page_id=selected.page_id,
            access_token=selected.access_token,
            api_version=api_version,
            user_access_token=user_access_token,
            app_id=app_id,
            app_secret=app_secret,
            env_path=target_env,
        )

    missing = []
    if not page_id:
        missing.append("FB_PAGE_ID")
    if not access_token:
        missing.append("FB_PAGE_ACCESS_TOKEN")

    if missing:
        joined = ", ".join(missing)
        raise ValueError(
            f"Missing Facebook configuration ({joined}). "
            f"Copy .env.example to .env and fill in your Facebook Page credentials."
        )

    return FacebookConfig(
        page_id=page_id,
        access_token=access_token,
        api_version=api_version,
        user_access_token=user_access_token,
        app_id=app_id,
        app_secret=app_secret,
    )


def has_facebook_config(env_path: Path | None = None) -> bool:
    """Return True if FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN are configured."""
    try:
        load_facebook_config(env_path=env_path)
        return True
    except ValueError:
        return False


def save_facebook_config(
    page_id: str,
    access_token: str,
    api_version: str = DEFAULT_GRAPH_API_VERSION,
    user_access_token: str | None = None,
    app_id: str | None = None,
    app_secret: str | None = None,
    env_path: Path | None = None,
) -> FacebookConfig:
    """Persist Facebook Page credentials to .env and reload environment."""
    clean_page_id = page_id.strip()
    clean_token = access_token.strip()
    clean_version = api_version.strip() or DEFAULT_GRAPH_API_VERSION
    if not clean_page_id or not clean_token:
        raise ValueError("Both FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN are required.")

    target_env = env_path or ENV_FILE_PATH
    existing_kv = dotenv_values(target_env) if target_env.exists() else {}
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=True)
    clean_user_token = (
        os.getenv("FB_USER_ACCESS_TOKEN", "").strip()
        if user_access_token is None
        else user_access_token.strip()
    )
    clean_app_id = os.getenv("FB_APP_ID", "").strip() if app_id is None else app_id.strip()
    clean_app_secret = os.getenv("FB_APP_SECRET", "").strip() if app_secret is None else app_secret.strip()

    fb_keys = {
        "FB_PAGE_ID",
        "FB_PAGE_ACCESS_TOKEN",
        "FB_USER_ACCESS_TOKEN",
        "FB_APP_ID",
        "FB_APP_SECRET",
        "FB_GRAPH_API_VERSION",
    }
    lines = [
        f"FB_PAGE_ID={clean_page_id}",
        f"FB_PAGE_ACCESS_TOKEN={clean_token}",
    ]
    if clean_user_token:
        lines.append(f"FB_USER_ACCESS_TOKEN={clean_user_token}")
    if clean_app_id:
        lines.append(f"FB_APP_ID={clean_app_id}")
    if clean_app_secret:
        lines.append(f"FB_APP_SECRET={clean_app_secret}")
    lines.append(f"FB_GRAPH_API_VERSION={clean_version}")

    for extra_key, extra_val in existing_kv.items():
        if extra_key not in fb_keys and extra_val is not None and str(extra_val).strip():
            lines.append(f"{extra_key}={str(extra_val).strip()}")

    target_env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if not clean_user_token:
        os.environ.pop("FB_USER_ACCESS_TOKEN", None)
    load_dotenv(dotenv_path=target_env, override=True)
    if env_path is None or target_env == ENV_FILE_PATH:
        try:
            from db_store import is_mongo_enabled, set_app_setting_db

            if is_mongo_enabled():
                set_app_setting_db(
                    "fb_config",
                    {
                        "page_id": clean_page_id,
                        "access_token": clean_token,
                        "user_access_token": clean_user_token,
                        "app_id": clean_app_id,
                        "app_secret": clean_app_secret,
                        "api_version": clean_version,
                    },
                )
        except Exception:
            pass
    return FacebookConfig(
        page_id=clean_page_id,
        access_token=clean_token,
        api_version=clean_version,
        user_access_token=clean_user_token,
        app_id=clean_app_id,
        app_secret=clean_app_secret,
    )


def format_tags_as_hashtags(tags: str | Iterable[str] | None) -> list[str]:
    """Convert raw tags (comma-separated string or iterable) into clean #hashtags."""
    if not tags:
        return []

    raw_items: list[str]
    if isinstance(tags, str):
        raw_items = [part.strip() for part in re.split(r"[,;\n]+", tags) if part.strip()]
    else:
        raw_items = [str(part).strip() for part in tags if str(part).strip()]

    hashtags: list[str] = []
    seen_lower: set[str] = set()
    for item in raw_items:
        cleaned = re.sub(r"[^A-Za-z0-9_]", "", item.lstrip("#"))
        if not cleaned:
            continue
        hashtag = f"#{cleaned}"
        lowered = hashtag.lower()
        if lowered not in seen_lower:
            seen_lower.add(lowered)
            hashtags.append(hashtag)
    return hashtags


def build_post_description(
    description: str,
    tags: str | Iterable[str] | None = None,
) -> str:
    """Combine a video description with formatted hashtags without duplicating existing ones."""
    base = description.strip()
    hashtags = format_tags_as_hashtags(tags)
    if not hashtags:
        return base

    existing_lower = {m.lower() for m in re.findall(r"#[A-Za-z0-9_]+", base)}
    new_hashtags = [tag for tag in hashtags if tag.lower() not in existing_lower]
    if not new_hashtags:
        return base

    tag_line = " ".join(new_hashtags)
    return f"{base}\n\n{tag_line}" if base else tag_line


def _parse_graph_response(response: requests.Response) -> dict[str, Any]:
    """Decode Graph API JSON response and raise a descriptive error on failure."""
    try:
        payload = response.json()
    except ValueError as exc:
        if not response.ok:
            raise FacebookUploadError(
                f"Meta Graph API HTTP {response.status_code}: {response.text[:300]}"
            ) from exc
        raise FacebookUploadError("Meta Graph API returned non-JSON response.") from exc

    if not response.ok or "error" in payload:
        err = payload.get("error") or {}
        message = err.get("message") or response.text[:300]
        code = err.get("code")
        subcode = err.get("error_subcode")
        hint = ""
        if code == 190:
            hint = " (Your FB_PAGE_ACCESS_TOKEN may be invalid or expired.)"
        elif code in (200, 10):
            hint = (
                " (Check that your token has pages_manage_posts, pages_read_engagement, "
                "and pages_show_list permissions for this Page.)"
            )
        raise FacebookUploadError(
            f"Meta Graph API error (HTTP {response.status_code}, code={code}, subcode={subcode}): "
            f"{message}{hint}"
        )

    return payload


def verify_page_credentials(
    config: FacebookConfig,
    timeout: int = 10,
    env_path: Path | None = None,
) -> tuple[str, str]:
    """Verify Page ID and Access Token; auto-refresh Page token from User token if needed."""
    url = f"https://graph.facebook.com/{config.api_version}/{config.page_id}"
    response = _graph_get(
        url,
        params={"fields": "id,name", "access_token": config.access_token},
        timeout=timeout,
    )

    try:
        data = _parse_graph_response(response)
        return str(data.get("id") or config.page_id), str(data.get("name") or "Unknown Page")
    except FacebookUploadError:
        if not config.user_access_token:
            raise
        # If Page token expired/changed, try refreshing it from FB_USER_ACCESS_TOKEN
        seed = FacebookConfig(
            page_id=config.page_id,
            access_token=config.user_access_token,
            api_version=config.api_version,
            user_access_token=config.user_access_token,
        )
        pages = fetch_managed_pages(seed, timeout=timeout)
        matched = next((p for p in pages if p.page_id == config.page_id), None) or pages[0]
        save_facebook_config(
            page_id=matched.page_id,
            access_token=matched.access_token,
            api_version=config.api_version,
            user_access_token=config.user_access_token,
            env_path=env_path,
        )
        return matched.page_id, matched.name


def normalize_plain_labels(tags: str | Iterable[str] | None, max_items: int = 10) -> list[str]:
    """Normalize comma-separated or list tags into unique plain-text custom_labels."""
    if not tags:
        return []
    if isinstance(tags, str):
        raw_items = [part.strip() for part in re.split(r"[,;\n]+", tags) if part.strip()]
    else:
        raw_items = [str(part).strip() for part in tags if str(part).strip()]

    labels: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        cleaned = item.lstrip("#").strip()[:100]
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            labels.append(cleaned)
            if len(labels) >= max_items:
                break
    return labels


def search_facebook_content_tags(
    config: FacebookConfig,
    query: str,
    limit: int = 12,
    timeout: int = 10,
) -> list[dict[str, Any]]:
    """Search official Facebook interest/topic IDs for video content_tags."""
    clean_q = query.strip()
    if not clean_q:
        return []
    token = config.user_access_token or config.access_token
    resp = _graph_get(
        f"https://graph.facebook.com/{config.api_version}/search",
        params={
            "type": "adinterest",
            "q": clean_q,
            "limit": str(limit),
            "access_token": token,
        },
        timeout=timeout,
    )

    payload = _parse_graph_response(resp)
    results: list[dict[str, Any]] = []
    for item in payload.get("data") or []:
        tid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if tid and name:
            results.append(
                {
                    "id": tid,
                    "name": name,
                    "topic": str(item.get("topic") or ""),
                    "audience": item.get("audience_size_upper_bound"),
                }
            )
    return results


def upload_video_to_facebook_page(
    video_path: Path,
    config: FacebookConfig,
    title: str = "",
    description: str = "",
    tags: str | Iterable[str] | None = None,
    content_tags: Iterable[str] | None = None,
    custom_labels: Iterable[str] | None = None,
    published: bool = True,
    progress_callback: Callable[[int, int], None] | None = None,
) -> FacebookUploadResult:
    """Upload a local video file to a Facebook Page using Meta's Resumable Upload API."""
    if not video_path.exists() or not video_path.is_file():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    file_size = video_path.stat().st_size
    if file_size <= 0:
        raise ValueError(f"Video file is empty: {video_path}")

    endpoint = f"https://graph-video.facebook.com/{config.api_version}/{config.page_id}/videos"
    final_description = build_post_description(description, tags)

    with requests.Session() as session:
        # Phase 1: Initialize resumable upload session
        start_resp = session.post(
            endpoint,
            data={
                "upload_phase": "start",
                "file_size": str(file_size),
                "access_token": config.access_token,
            },
            timeout=60,
        )
        start_data = _parse_graph_response(start_resp)
        video_id = str(start_data.get("video_id") or "")
        session_id = str(start_data.get("upload_session_id") or "")
        if not video_id or not session_id:
            raise FacebookUploadError(
                f"Meta start phase did not return video_id/upload_session_id: {start_data}"
            )

        start_offset = int(start_data.get("start_offset", 0))
        end_offset = int(
            start_data.get("end_offset", min(file_size, DEFAULT_CHUNK_SIZE_BYTES))
        )

        # Phase 2: Stream file chunks sequentially
        with video_path.open("rb") as fh:
            while start_offset < file_size:
                if end_offset <= start_offset:
                    end_offset = min(file_size, start_offset + DEFAULT_CHUNK_SIZE_BYTES)
                chunk_len = min(end_offset - start_offset, file_size - start_offset)
                if chunk_len <= 0:
                    break

                fh.seek(start_offset)
                chunk_bytes = fh.read(chunk_len)
                if not chunk_bytes:
                    break

                transfer_resp = session.post(
                    endpoint,
                    data={
                        "upload_phase": "transfer",
                        "upload_session_id": session_id,
                        "start_offset": str(start_offset),
                        "access_token": config.access_token,
                    },
                    files={
                        "video_file_chunk": (
                            video_path.name,
                            chunk_bytes,
                            "application/octet-stream",
                        )
                    },
                    timeout=300,
                )
                transfer_data = _parse_graph_response(transfer_resp)
                next_start = int(transfer_data.get("start_offset", start_offset + len(chunk_bytes)))
                next_end = int(
                    transfer_data.get(
                        "end_offset", min(file_size, next_start + DEFAULT_CHUNK_SIZE_BYTES)
                    )
                )

                if next_start <= start_offset:
                    next_start = start_offset + len(chunk_bytes)

                start_offset = next_start
                end_offset = next_end

                if progress_callback:
                    progress_callback(min(start_offset, file_size), file_size)

        # Phase 3: Finalize and publish (or save as unpublished draft)
        finish_payload: dict[str, str] = {
            "upload_phase": "finish",
            "upload_session_id": session_id,
            "published": "true" if published else "false",
            "access_token": config.access_token,
        }
        if not published:
            finish_payload["unpublished_content_type"] = "DRAFT"
        if title.strip():
            finish_payload["title"] = title.strip()
        if final_description:
            finish_payload["description"] = final_description

        clean_content_tags = [str(t).strip() for t in (content_tags or ()) if str(t).strip().isdigit()]
        if clean_content_tags:
            finish_payload["content_tags"] = json.dumps(clean_content_tags)

        clean_custom_labels = normalize_plain_labels(custom_labels)
        if clean_custom_labels:
            finish_payload["custom_labels"] = json.dumps(clean_custom_labels)

        finish_resp = session.post(endpoint, data=finish_payload, timeout=120)
        finish_data = _parse_graph_response(finish_resp)
        if not finish_data.get("success", True):
            raise FacebookUploadError(f"Meta finish phase reported failure: {finish_data}")

    post_url = f"https://www.facebook.com/{config.page_id}/videos/{video_id}/"
    return FacebookUploadResult(
        video_id=video_id,
        post_url=post_url,
        title=title.strip(),
        description=final_description,
        published=published,
    )


def _classify_video_state(raw: dict[str, Any]) -> tuple[str, str, str]:
    """Derive (state, video_status, publish_status) from Graph API video payload."""
    status_obj = raw.get("status") or {}
    video_status = str(status_obj.get("video_status") or "unknown").lower()
    uploading_status = str((status_obj.get("uploading_phase") or {}).get("status") or "").lower()
    processing_status = str((status_obj.get("processing_phase") or {}).get("status") or "").lower()
    publishing_phase = status_obj.get("publishing_phase") or {}
    publish_status = str(publishing_phase.get("publish_status") or "").lower()
    published_flag = bool(raw.get("published"))

    if video_status == "error" or "error" in (uploading_status, processing_status):
        return "error", video_status, publish_status or "error"

    if (
        video_status in ("processing", "uploading")
        or uploading_status in ("in_progress", "not_started")
        or processing_status in ("in_progress", "not_started")
    ):
        return "in_progress", video_status, publish_status or "processing"

    if published_flag or publish_status == "published":
        return "published", video_status, publish_status or "published"

    return "draft", video_status, publish_status or "draft"


def _normalize_page_video(raw: dict[str, Any], page_id: str) -> PageVideoItem:
    """Convert raw Graph API video JSON into a PageVideoItem."""
    video_id = str(raw.get("id") or "")
    permalink = str(raw.get("permalink_url") or "")
    if permalink.startswith("/"):
        permalink = f"https://www.facebook.com{permalink}"
    elif not permalink and video_id:
        permalink = f"https://www.facebook.com/{page_id}/videos/{video_id}/"

    state, video_status, publish_status = _classify_video_state(raw)
    raw_len = raw.get("length")
    likes_summary = (raw.get("likes") or {}).get("summary") or {}
    comments_summary = (raw.get("comments") or {}).get("summary") or {}
    return PageVideoItem(
        video_id=video_id,
        title=str(raw.get("title") or "").strip() or "(Untitled Video)",
        description=str(raw.get("description") or "").strip(),
        created_time=str(raw.get("created_time") or ""),
        length_seconds=float(raw_len) if raw_len is not None else None,
        picture_url=str(raw.get("picture") or ""),
        permalink_url=permalink,
        published=bool(raw.get("published")),
        video_status=video_status,
        publish_status=publish_status,
        state=state,
        views=int(raw.get("views") or 0),
        post_views=int(raw.get("post_views") or 0),
        likes_count=int(likes_summary.get("total_count") or 0),
        comments_count=int(comments_summary.get("total_count") or 0),
    )


def fetch_page_videos(
    config: FacebookConfig,
    extra_video_ids: Iterable[str] | None = None,
    limit: int = 100,
    timeout: int = 15,
) -> PageContentSummary:
    """Fetch uploaded videos and analytics from the Facebook Page."""
    fields = (
        "id,title,description,published,status,created_time,permalink_url,length,picture,"
        "views,post_views,likes.summary(true).limit(0),comments.summary(true).limit(0)"
    )
    next_url: str | None = f"https://graph.facebook.com/{config.api_version}/{config.page_id}/videos"
    next_params: dict[str, str] | None = {
        "type": "uploaded",
        "fields": fields,
        "limit": str(min(50, limit)),
        "access_token": config.access_token,
    }

    raw_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    page_followers: int | None = None
    page_fans: int | None = None

    with requests.Session() as session:
        try:
            page_resp = session.get(
                f"https://graph.facebook.com/{config.api_version}/{config.page_id}",
                params={
                    "fields": "id,fan_count,followers_count",
                    "access_token": config.access_token,
                },
                timeout=timeout,
            )
            if page_resp.ok:
                page_data = page_resp.json()
                if page_data.get("followers_count") is not None:
                    page_followers = int(page_data["followers_count"])
                if page_data.get("fan_count") is not None:
                    page_fans = int(page_data["fan_count"])
        except requests.RequestException:
            pass

        while next_url and len(raw_items) < limit:
            resp = _graph_get(next_url, params=next_params, timeout=timeout, session=session)

            payload = _parse_graph_response(resp)
            for item in payload.get("data") or []:
                vid = str(item.get("id") or "")
                if vid and vid not in seen_ids:
                    seen_ids.add(vid)
                    raw_items.append(item)
                    if len(raw_items) >= limit:
                        break

            paging = payload.get("paging") or {}
            next_url = paging.get("next")
            next_params = None  # paging.next already embeds query params & token

        # Also check any locally tracked recent video IDs (e.g. newly uploaded drafts/processing)
        for extra_id in extra_video_ids or ():
            vid = str(extra_id).strip()
            if not vid or vid in seen_ids:
                continue
            try:
                resp = session.get(
                    f"https://graph.facebook.com/{config.api_version}/{vid}",
                    params={"fields": fields, "access_token": config.access_token},
                    timeout=timeout,
                )
                if resp.ok:
                    item = resp.json()
                    if item.get("id"):
                        seen_ids.add(str(item["id"]))
                        raw_items.append(item)
            except requests.RequestException:
                continue

    videos = [_normalize_page_video(item, config.page_id) for item in raw_items]
    videos.sort(key=lambda v: v.created_time, reverse=True)

    published_count = sum(1 for v in videos if v.state == "published")
    in_progress_count = sum(1 for v in videos if v.state == "in_progress")
    draft_count = sum(1 for v in videos if v.state == "draft")
    error_count = sum(1 for v in videos if v.state == "error")

    return PageContentSummary(
        total_uploaded=len(videos),
        published_count=published_count,
        in_progress_count=in_progress_count,
        draft_count=draft_count,
        error_count=error_count,
        videos=videos,
        page_followers=page_followers,
        page_fans=page_fans,
        total_views=sum(v.views for v in videos),
        total_post_views=sum(v.post_views for v in videos),
        total_likes=sum(v.likes_count for v in videos),
        total_comments=sum(v.comments_count for v in videos),
    )


def fetch_video_insights(
    config: FacebookConfig,
    video_id: str,
    timeout: int = 12,
) -> dict[str, Any]:
    """Fetch deep video_insights metrics for a video (requires read_insights permission)."""
    resp = _graph_get(
        f"https://graph.facebook.com/{config.api_version}/{video_id}/video_insights",
        params={"access_token": config.access_token},
        timeout=timeout,
    )

    payload = _parse_graph_response(resp)
    metrics: dict[str, Any] = {}
    for item in payload.get("data") or []:
        name = item.get("name")
        values = item.get("values") or []
        if name and values:
            metrics[str(name)] = {
                "title": str(item.get("title") or name),
                "value": values[0].get("value"),
            }
    return metrics


def fetch_managed_pages(config: FacebookConfig, timeout: int = 12) -> list[ManagedPage]:
    """Fetch all Facebook Pages managed by FB_USER_ACCESS_TOKEN (or fall back to active Page)."""
    token_for_accounts = config.user_access_token or config.access_token
    next_url: str | None = f"https://graph.facebook.com/{config.api_version}/me/accounts"
    next_params: dict[str, str] | None = {
        "fields": "id,name,category,access_token",
        "limit": "100",
        "access_token": token_for_accounts,
    }

    pages: list[ManagedPage] = []
    seen_ids: set[str] = set()

    if config.user_access_token:
        with requests.Session() as session:
            while next_url:
                resp = _graph_get(next_url, params=next_params, timeout=timeout, session=session)

                payload = _parse_graph_response(resp)
                for item in payload.get("data") or []:
                    pid = str(item.get("id") or "").strip()
                    ptok = str(item.get("access_token") or "").strip()
                    if pid and pid not in seen_ids and ptok:
                        seen_ids.add(pid)
                        pages.append(
                            ManagedPage(
                                page_id=pid,
                                name=str(item.get("name") or f"Page {pid}"),
                                access_token=ptok,
                                category=str(item.get("category") or ""),
                            )
                        )
                next_url = (payload.get("paging") or {}).get("next")
                next_params = None

        if pages:
            return pages

    # Fallback when only a single Page token is configured
    pid, pname = verify_page_credentials(config, timeout=timeout)
    return [
        ManagedPage(
            page_id=pid,
            name=pname,
            access_token=config.access_token,
            category="",
        )
    ]


def switch_active_page(page_id: str, env_path: Path | None = None) -> ManagedPage:
    """Switch the active Facebook Page in .env to the selected Page ID."""
    target_id = page_id.strip()
    if not target_id:
        raise ValueError("Please select a valid Facebook Page ID.")

    config = load_facebook_config(env_path=env_path)
    pages = fetch_managed_pages(config)
    selected = next((p for p in pages if p.page_id == target_id), None)
    if selected is None:
        raise ValueError(
            f"Facebook Page ID '{target_id}' was not found under your configured .env credentials."
        )

    save_facebook_config(
        page_id=selected.page_id,
        access_token=selected.access_token,
        api_version=config.api_version,
        user_access_token=config.user_access_token,
        env_path=env_path,
    )
    return selected


def update_facebook_token(
    token: str,
    app_id: str | None = None,
    app_secret: str | None = None,
    preferred_page_id: str | None = None,
    env_path: Path | None = None,
    timeout: int = 12,
) -> dict[str, Any]:
    """Validate a pasted User or Page token, auto-extend if App ID/Secret exist, and save to .env."""
    clean_token = (token or "").strip()
    if not clean_token:
        raise ValueError("Please paste a valid Facebook access token.")

    target_env = env_path or ENV_FILE_PATH
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=True)

    clean_app_id = os.getenv("FB_APP_ID", "").strip() if app_id is None else app_id.strip()
    clean_app_secret = os.getenv("FB_APP_SECRET", "").strip() if app_secret is None else app_secret.strip()
    target_page_id = (preferred_page_id or os.getenv("FB_PAGE_ID", "")).strip()
    api_version = os.getenv("FB_GRAPH_API_VERSION", DEFAULT_GRAPH_API_VERSION).strip() or DEFAULT_GRAPH_API_VERSION

    candidate_token = clean_token
    was_extended = False
    if clean_app_id and clean_app_secret:
        extended = _exchange_short_lived_token(
            api_version,
            clean_app_id,
            clean_app_secret,
            clean_token,
            timeout=timeout,
        )
        if extended:
            candidate_token = extended
            was_extended = extended != clean_token

    # Try resolving as a User Access Token first via /me/accounts
    pages: list[ManagedPage] = []
    accounts_error: FacebookUploadError | None = None
    try:
        resp = _graph_get(
            f"https://graph.facebook.com/{api_version}/me/accounts",
            params={
                "fields": "id,name,category,access_token",
                "limit": "100",
                "access_token": candidate_token,
            },
            timeout=timeout,
        )
        payload = _parse_graph_response(resp)
        for item in payload.get("data") or []:
            pid = str(item.get("id") or "").strip()
            ptok = str(item.get("access_token") or "").strip()
            if pid and ptok:
                pages.append(
                    ManagedPage(
                        page_id=pid,
                        name=str(item.get("name") or f"Page {pid}"),
                        access_token=ptok,
                        category=str(item.get("category") or ""),
                    )
                )
    except FacebookNetworkError:
        raise
    except FacebookUploadError as exc:
        accounts_error = exc

    if pages:
        matched = next((p for p in pages if p.page_id == target_page_id), None) or pages[0]
        saved_cfg = save_facebook_config(
            page_id=matched.page_id,
            access_token=matched.access_token,
            api_version=api_version,
            user_access_token=candidate_token,
            app_id=clean_app_id,
            app_secret=clean_app_secret,
            env_path=env_path,
        )
        expiry = get_token_expiry_info(saved_cfg, timeout=min(timeout, 8))
        return {
            "ok": True,
            "token_kind": "user",
            "extended_with_app": was_extended,
            "page_id": matched.page_id,
            "page_name": matched.name,
            "total_pages": len(pages),
            "token_expiry": expiry,
        }

    # If caller pasted a Page Access Token directly, /me/accounts fails with code=100 on Page node
    if accounts_error is not None and "code=190" in str(accounts_error):
        raise accounts_error

    try:
        me_resp = _graph_get(
            f"https://graph.facebook.com/{api_version}/me",
            params={"fields": "id,name,category", "access_token": candidate_token},
            timeout=timeout,
        )
        me_data = _parse_graph_response(me_resp)
    except FacebookNetworkError:
        raise
    except FacebookUploadError as exc:
        raise (accounts_error or exc)

    me_id = str(me_data.get("id") or "").strip()
    me_name = str(me_data.get("name") or f"Page {me_id}").strip()
    if me_id and me_data.get("category"):
        saved_cfg = save_facebook_config(
            page_id=me_id,
            access_token=candidate_token,
            api_version=api_version,
            user_access_token="",
            app_id=clean_app_id,
            app_secret=clean_app_secret,
            env_path=env_path,
        )
        expiry = get_token_expiry_info(saved_cfg, timeout=min(timeout, 8))
        return {
            "ok": True,
            "token_kind": "page",
            "extended_with_app": was_extended,
            "page_id": me_id,
            "page_name": me_name,
            "total_pages": 1,
            "token_expiry": expiry,
        }

    if accounts_error is not None:
        raise accounts_error
    raise FacebookUploadError(
        "Token succeeded on /me but returned 0 Facebook Pages. Ensure pages_show_list and pages_manage_posts permissions are enabled."
    )
