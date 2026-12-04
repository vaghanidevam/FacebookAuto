"""Extract and categorize search suggestions (Popular vs Other) from screenshots via Windows OCR."""

from __future__ import annotations

import json
import os
import re
import shutil
import statistics
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from facebook_uploader import format_tags_as_hashtags

OCR_SCRIPT_PATH = Path(__file__).resolve().parent / "ocr_helper.ps1"

NOISE_EXACT = {
    "your group",
    "your page",
    "your profile",
    "recent",
    "recent searches",
    "sponsored",
    "see all",
    "clear",
    "edit",
}

POPULAR_MARKERS = {
    "popular now",
    "popular",
    "trending now",
    "trending",
}


@dataclass(frozen=True)
class ScreenshotSuggestions:
    """Categorized titles and tags extracted from a search-suggestion screenshot."""

    popular: list[str]
    others: list[str]
    all_suggestions: list[str]
    popular_hashtags: list[str]
    other_hashtags: list[str]
    all_hashtags: list[str]


def run_windows_ocr(image_path: Path) -> list[dict[str, Any]]:
    """Run Windows native OCR via PowerShell and return bounding-boxed text lines."""
    if os.name != "nt" or not shutil.which("powershell"):
        raise RuntimeError(
            "Screenshot OCR uses Windows native OCR and is only available when running locally on Windows."
        )
    if not image_path.exists():
        raise FileNotFoundError(f"Image file not found: {image_path}")
    if not OCR_SCRIPT_PATH.exists():
        raise FileNotFoundError(f"OCR helper script not found: {OCR_SCRIPT_PATH}")

    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(OCR_SCRIPT_PATH),
            "-ImagePath",
            str(image_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "Windows OCR failed.")

    raw_out = proc.stdout.strip()
    if not raw_out:
        return []

    parsed = json.loads(raw_out)
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return parsed
    return []


def _is_noise_line(text: str) -> bool:
    lowered = text.strip().lower()
    if len(lowered) <= 2:
        return True
    if lowered in NOISE_EXACT:
        return True
    if any(token in lowered for token in ("http://", "https://", "www.", ".com/", "faceboo", "youtube.")):
        return True
    return False


def _clean_phrase(text: str) -> str:
    # Remove stray leading/trailing non-alphanumeric cursor glyphs like '|'
    cleaned = re.sub(r"^[|\[\]•·\-]+\s*", "", text.strip())
    cleaned = re.sub(r"\s*[|]+$", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_ocr_suggestion_lines(raw_lines: list[dict[str, Any]]) -> ScreenshotSuggestions:
    """Group OCR lines into Popular-now vs Other search suggestions."""
    normalized: list[dict[str, Any]] = []
    for item in raw_lines:
        text = _clean_phrase(str(item.get("text") or ""))
        if not text:
            continue
        normalized.append(
            {
                "x": float(item.get("x") or 0.0),
                "y": float(item.get("y") or 0.0),
                "h": float(item.get("h") or 0.0),
                "text": text,
            }
        )

    normalized.sort(key=lambda row: (row["y"], row["x"]))

    # Find dominant X column from multi-word lines so right-edge fragments can be ignored
    multi_word_xs = [row["x"] for row in normalized if " " in row["text"] and not _is_noise_line(row["text"])]
    dominant_x = statistics.median(multi_word_xs) if multi_word_xs else None

    entries: list[dict[str, Any]] = []
    for row in normalized:
        text = row["text"]
        lowered = text.lower()

        if lowered in POPULAR_MARKERS:
            if entries:
                entries[-1]["popular"] = True
            continue

        if _is_noise_line(text):
            continue

        if dominant_x is not None and row["x"] > dominant_x + 220 and len(text) <= 6:
            continue

        entries.append({"text": text, "y": row["y"], "popular": False})

    # Drop the top typed query box line if it's an incomplete prefix of suggestions below it
    if len(entries) >= 3:
        first_clean = re.sub(r"[^a-z0-9 ]", "", entries[0]["text"].lower()).strip()
        prefix_probe = first_clean[:-1] if len(first_clean) > 4 else first_clean
        matches_below = sum(
            1
            for e in entries[1:]
            if prefix_probe and e["text"].lower().startswith(prefix_probe)
        )
        if matches_below >= 2 and entries[0]["text"].lower() not in {e["text"].lower() for e in entries[1:]}:
            # Only drop if the top line isn't already identical to a real suggestion
            entries = entries[1:]

    popular: list[str] = []
    others: list[str] = []
    seen: set[str] = set()

    for entry in entries:
        phrase = entry["text"]
        key = phrase.lower()
        if key in seen:
            continue
        seen.add(key)
        if entry["popular"]:
            popular.append(phrase)
        else:
            others.append(phrase)

    all_suggestions = popular + others
    return ScreenshotSuggestions(
        popular=popular,
        others=others,
        all_suggestions=all_suggestions,
        popular_hashtags=format_tags_as_hashtags(popular),
        other_hashtags=format_tags_as_hashtags(others),
        all_hashtags=format_tags_as_hashtags(all_suggestions),
    )


def extract_suggestions_from_image(image_path: Path) -> ScreenshotSuggestions:
    """Run Windows OCR on an image and return separated Popular vs Other suggestions."""
    raw_lines = run_windows_ocr(image_path)
    return parse_ocr_suggestion_lines(raw_lines)
