"""MCP tools for Medusa anime automation."""

from __future__ import annotations

import argparse
import asyncio
import difflib
import logging
import os
import re
import textwrap
import unicodedata
from datetime import date
from typing import Any, Literal, cast
from urllib.parse import urljoin

import httpx
from fastmcp import FastMCP
from pydantic import StrictBool

Season = Literal["WINTER", "SPRING", "SUMMER", "FALL"]
AnimeSource = Literal["myanimelist", "livechart"]
SeasonalSort = Literal["anime_num_list_users", "anime_score"]

DEFAULT_TIMEOUT = float(os.getenv("MEDUSA_TIMEOUT", "30"))
DEFAULT_MCP_HOST = os.getenv("MCP_HOST", "0.0.0.0")
DEFAULT_MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
DEFAULT_ROOT_DIR = os.getenv("MEDUSA_DEFAULT_ANIME_ROOT_DIR", "/media/videos/Anime")
DEFAULT_INITIAL_RELEASE_GROUP = os.getenv("MEDUSA_DEFAULT_INITIAL_RELEASE_GROUP", "SubsPlease")
DEFAULT_RELEASE_GROUP_FALLBACK_DAYS = int(
    os.getenv("MEDUSA_DEFAULT_RELEASE_GROUP_FALLBACK_DAYS", "7")
)

CHIBI_SPINOFF_TITLE_KEYWORDS = [" wan!", " chibi", " mini", " petit", " puchi"]
CHIBI_SPINOFF_SYNOPSIS_KEYWORDS = ["chibi", "spin-off", "spinoff", "gag"]
KIDS_GENRES = {"kids"}
BOYS_LOVE_GENRES = {"boys love", "shounen ai"}
MUSIC_STORY_ALLOWLIST_TITLE_KEYWORDS = ["oshi no ko", "k-on", "bocchi the rock", "beck"]
IDOL_MUSIC_FRANCHISE_TITLE_KEYWORDS = [
    "22/7",
    "aikatsu",
    "bang dream",
    "d4dj",
    "ensemble stars",
    "hypnosis mic",
    "idolish7",
    "idolmaster",
    "idolm@ster",
    "love live",
    "pretty rhythm",
    "pripara",
    "project sekai",
    "selection project",
    "uta no prince",
    "utapri",
    "wake up, girls",
]
NOT_FIRST_SEASON_SYNOPSIS_PATTERNS = [
    re.compile(r"^(second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|final) season\b"),
    re.compile(r"^sequel to\b"),
    re.compile(r"^continuation of\b"),
    re.compile(r"^final part of\b"),
]
NOT_FIRST_SEASON_TITLE_PATTERNS = [
    re.compile(r"\bseason\s*[2-9]\b"),
    re.compile(r"\b[2-9](?:nd|rd|th)\s+season\b"),
    re.compile(r"\bpart\s*[2-9]\b"),
    re.compile(r"\b(?:ii|iii|iv|v|vi|vii|viii|ix|x)\b"),
    re.compile(r"\b[2-9]\s*$"),
]

REVIEW_INSTRUCTIONS = """Review these seasonal anime candidates for Daniel.

Be conservative: only mark `add` when the show is a strong fit from the available title, genres, popularity, and synopsis.
Use `maybe` for borderline or unclear shows. Use `skip` for shows that look like poor fits.
Do not override hard filter exclusions; this review is for already-filtered candidates.
Daniel can still add missed shows later through the single-anime add flow.

Return JSON shaped like:
[
  {
    "animeId": 12345,
    "aiDecision": "add|maybe|skip",
    "aiReason": "short reason"
  }
]
"""


def _csv_env(name: str) -> list[str]:
    return [value.strip() for value in os.getenv(name, "").split(",") if value.strip()]


mcp = FastMCP(
    "mcp-medusa",
)

logger = logging.getLogger(__name__)


class MedusaError(RuntimeError):
    """Raised when Medusa returns an API error."""


def _settings() -> tuple[str, str | None]:
    base_url = os.getenv("MEDUSA_URL", "").strip()
    if not base_url:
        raise MedusaError("MEDUSA_URL is required")

    api_key = os.getenv("MEDUSA_API_KEY", "").strip() or None
    return base_url.rstrip("/") + "/", api_key


def _headers(api_key: str | None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-Api-Key"] = api_key
    return headers


def _api_url(path: str) -> str:
    base_url, _ = _settings()
    web_root = os.getenv("MEDUSA_WEB_ROOT", "").strip().strip("/")
    prefix = f"{web_root}/api/v2/" if web_root else "api/v2/"
    return urljoin(base_url, prefix + path.lstrip("/"))


def _unwrap_response(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _filter_fields(item: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    if not fields:
        return item
    return {field: item.get(field) for field in fields}


def _csv_param(values: list[str] | None) -> str | None:
    if not values:
        return None
    return ",".join(str(value).strip() for value in values if str(value).strip()) or None


def _filter_payload(payload: Any, fields: list[str] | None) -> Any:
    if not fields:
        return payload

    if isinstance(payload, list):
        return [
            _filter_fields(item, fields) if isinstance(item, dict) else item for item in payload
        ]

    if isinstance(payload, dict):
        if isinstance(payload.get("items"), list):
            filtered = dict(payload)
            filtered["items"] = [
                _filter_fields(item, fields) if isinstance(item, dict) else item
                for item in payload["items"]
            ]
            return filtered
        return _filter_fields(payload, fields)

    return payload


def _items_from_payload(payload: Any) -> list[dict[str, Any]]:
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("results", "items", "anime"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    raise MedusaError(f"unexpected Medusa payload shape: {type(payload).__name__}")


def _current_anime_season(today: date | None = None) -> tuple[int, Season]:
    today = today or date.today()
    if today.month in (1, 2, 3):
        return today.year, "WINTER"
    if today.month in (4, 5, 6):
        return today.year, "SPRING"
    if today.month in (7, 8, 9):
        return today.year, "SUMMER"
    return today.year, "FALL"


def _normalize_season(season: str | None) -> Season | None:
    if season is None:
        return None

    normalized = season.strip().upper()
    if normalized in ("WINTER", "SPRING", "SUMMER", "FALL"):
        return cast(Season, normalized)

    raise MedusaError("season must be one of: WINTER, SPRING, SUMMER, FALL")


def _normalize_anime_source(source: str) -> AnimeSource:
    normalized = source.strip().lower()
    if normalized in ("myanimelist", "livechart"):
        return cast(AnimeSource, normalized)

    raise MedusaError("source must be one of: myanimelist, livechart")


def _normalize_seasonal_sort(source_sort: str) -> SeasonalSort:
    normalized = source_sort.strip().lower()
    if normalized in ("anime_num_list_users", "anime_score"):
        return cast(SeasonalSort, normalized)

    raise MedusaError("source_sort must be one of: anime_num_list_users, anime_score")


def _parse_status_name(status: str) -> int:
    """Convert a status string (e.g. 'wanted') to Medusa's numeric episode status."""
    try:
        status_id = int(status)
    except (TypeError, ValueError):
        status_id = None

    if status_id is not None:
        return status_id

    status_lower = status.strip().lower()
    status_map = {
        "wanted": 3,
        "skipped": 5,
        "ignored": 7,
        "downloaded": 4,
        "archived": 6,
        "snatched": 2,
        "unaired": 1,
        "failed": 11,
        "subtitled": 10,
        "unset": -1,
    }
    if status_lower in status_map:
        return status_map[status_lower]

    raise MedusaError(f"Unknown status: {status!r}. Valid: {', '.join(sorted(status_map.keys()))}")


def _parse_quality_names(names: list[str] | None, *, label: str) -> list[int] | None:
    """Convert human-readable quality names (e.g. '1080p BluRay') to Medusa
    numeric quality values.

    Returns None only when input is None (omit the field).  An empty list is
    preserved as [] so callers can keep an explicit clear distinct from an
    omission (MCP-02)."""
    if names is None:
        return None
    if isinstance(names, str) or not isinstance(names, (list, tuple)):
        raise MedusaError(f"{label} qualities must be a list of quality names")
    quality_map = {
        "N/A": 0,
        "Unknown": 1,
        "SDTV": 2,
        "SD DVD": 4,
        "720p HDTV": 8,
        "RawHD": 16,
        "1080p HDTV": 32,
        "720p WEB-DL": 64,
        "1080p WEB-DL": 128,
        "720p BluRay": 256,
        "1080p BluRay": 512,
        "4K UHD TV": 1024,
        "8K UHD TV": 8192,
        "4K UHD WEB-DL": 2048,
        "8K UHD WEB-DL": 16384,
        "4K UHD BluRay": 4096,
        "8K UHD BluRay": 32768,
    }
    result: list[int] = []
    for name in names:
        if not isinstance(name, str):
            raise MedusaError(
                f"{label} quality names must be strings, got {type(name).__name__}"
            )
        value = quality_map.get(name)
        if value is None:
            raise MedusaError(
                f"Unknown quality name: {name!r}. Valid: {', '.join(sorted(quality_map.keys()))}"
            )
        result.append(value)
    return result


async def _request(method: str, path: str, **kwargs: Any) -> Any:
    _, api_key = _settings()
    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, headers=_headers(api_key)) as client:
        response = await client.request(method, _api_url(path), **kwargs)

    try:
        payload = response.json()
    except ValueError:
        payload = response.text

    if path == "config/system/schedulers":
        if response.status_code != 200:
            raise MedusaError(f"Medusa scheduler HTTP error {response.status_code}")
        # The scoped endpoint returns a bare list. Never unwrap an error envelope.
        return payload
    if path == "internal/searchIndexersForShowName":
        if response.status_code != 200:
            raise MedusaError(f"Medusa search HTTP error {response.status_code}")
        # Unwrapping data would discard errors reported by the outer envelope.
        if isinstance(payload, dict) and ("error" in payload or "errors" in payload):
            raise MedusaError("malformed search response with error metadata")
    if response.status_code >= 400:
        message = payload
        if isinstance(payload, dict):
            message = payload.get("error") or payload.get("message") or payload
        raise MedusaError(f"Medusa API error {response.status_code}: {message}")

    return _unwrap_response(payload)


def _is_valid_queue_counts(length: Any) -> bool:
    return (
        isinstance(length, dict)
        and bool(length)
        and all(
            isinstance(bucket, str) and bool(bucket) and bucket == bucket.strip()
            and type(count) is int and count >= 0
            for bucket, count in length.items()
        )
    )


def _scheduler_issue_summary(schedulers: dict[str, Any]) -> str | None:
    """Return a human-readable summary of any scheduler issues, or None if healthy."""
    issues: list[str] = []
    for key, info in schedulers.items():
        name = info.get("name", key)
        if not info.get("isAlive"):
            issues.append(f"{name}: thread is DEAD — needs restart")
        elif info.get("isEnabled") and not info.get("isAlive"):
            issues.append(f"{name}: enabled but thread not alive")
    if issues:
        return " | ".join(issues)

    show_queue = schedulers.get("showQueue", {})
    if (
        show_queue.get("isAlive")
        and show_queue.get("isEnabled")
        and show_queue.get("queueLength", 0) > 0
    ):
        return (
            f"ShowQueue has {show_queue['queueLength']} pending items (may be processing or stuck)"
        )

    return None


def _normalize_title(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _title_values(item: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("displayTitle", "titleRomanji", "titleEnglish", "titleJapanese", "directoryName"):
        value = item.get(key)
        if value:
            values.append(str(value))

    synonyms = item.get("titleSynonyms")
    if isinstance(synonyms, list):
        values.extend(str(value) for value in synonyms if value)

    return values


def _candidate_score(query: str, item: dict[str, Any], rank: int) -> float:
    normalized_query = _normalize_title(query)
    if not normalized_query:
        return 0.0

    best = 0.0
    for title in _title_values(item):
        normalized_title = _normalize_title(title)
        if not normalized_title:
            continue
        if normalized_title == normalized_query:
            best = max(best, 100.0)
        elif normalized_query in normalized_title:
            best = max(best, 92.0)
        elif normalized_title in normalized_query:
            best = max(best, 88.0)
        else:
            best = max(
                best,
                difflib.SequenceMatcher(None, normalized_query, normalized_title).ratio() * 100,
            )

    rank_bonus = max(0.0, 8.0 - (rank * 2.0))
    return min(100.0, best + rank_bonus)


def _has_exact_title_match(query: str, item: dict[str, Any]) -> bool:
    normalized_query = _normalize_title(query)
    return bool(normalized_query) and any(
        _normalize_title(title) == normalized_query for title in _title_values(item)
    )


async def _anime_details(anime_id: int, source: str) -> dict[str, Any]:
    payload = await _request(
        "GET", "anime/details", params={"id": anime_id, "source": _normalize_anime_source(source)}
    )
    if not isinstance(payload, dict):
        raise MedusaError(f"unexpected anime details payload shape: {type(payload).__name__}")
    return payload


async def _search_anime(query: str, source: str, limit: int) -> list[dict[str, Any]]:
    query_source = _normalize_anime_source(source)
    payload = await _request(
        "GET",
        "anime/search",
        params={"q": query, "source": query_source, "includeDetails": "true", "limit": limit},
    )
    items = _items_from_payload(payload)

    candidates: list[dict[str, Any]] = []
    for rank, item in enumerate(items[:limit]):
        candidates.append(
            {
                **item,
                "resolutionScore": round(_candidate_score(query, item, rank), 2),
                "exactTitleMatch": _has_exact_title_match(query, item),
                "searchRank": rank + 1,
            }
        )
    return candidates


def _confident_match(
    candidates: list[dict[str, Any]], min_score: float, score_gap: float
) -> dict[str, Any] | None:
    if not candidates:
        return None

    first = candidates[0]
    first_score = float(first.get("resolutionScore") or 0)
    second_score = float(candidates[1].get("resolutionScore") or 0) if len(candidates) > 1 else 0

    if first.get("exactTitleMatch"):
        return first
    if first_score >= min_score and first_score - second_score >= score_gap:
        return first
    return None


def _compact_anime_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "animeId": item.get("animeId") or item.get("malId"),
        "displayTitle": item.get("displayTitle")
        or item.get("titleEnglish")
        or item.get("titleRomanji"),
        "titleRomanji": item.get("titleRomanji"),
        "titleEnglish": item.get("titleEnglish"),
        "animeType": item.get("animeType"),
        "year": item.get("year"),
        "status": item.get("status"),
        "matched": item.get("matched"),
        "url": item.get("url"),
    }


def _summarize_synopsis(value: Any, max_chars: int) -> str | None:
    if not value:
        return None
    text = " ".join(str(value).split())
    if len(text) <= max_chars:
        return text
    return textwrap.shorten(text, width=max_chars, placeholder="...")


def _details_summary(details: dict[str, Any], max_synopsis_chars: int) -> dict[str, Any]:
    url = details.get("url")
    return {
        "animeId": details.get("animeId") or details.get("malId"),
        "displayTitle": details.get("displayTitle"),
        "titleRomanji": details.get("titleRomanji"),
        "titleEnglish": details.get("titleEnglish"),
        "titleJapanese": details.get("titleJapanese"),
        "titleSynonyms": details.get("titleSynonyms") or [],
        "animeType": details.get("animeType"),
        "year": details.get("year"),
        "season": details.get("season"),
        "status": details.get("status"),
        "episodes": details.get("episodes") or details.get("episodeInfo"),
        "score": details.get("score"),
        "numListUsers": details.get("numListUsers"),
        "genres": details.get("genres") or [],
        "studios": details.get("studios") or [],
        "matched": details.get("matched"),
        "match": details.get("match"),
        "synopsis": _summarize_synopsis(details.get("synopsis"), max_synopsis_chars),
        "imageUrl": details.get("imageUrl"),
        "url": url,
        "malUrl": url,
    }


def _normalized_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return " ".join(_normalized_text(item) for item in value)
    return str(value).casefold()


def _title_text(item: dict[str, Any]) -> str:
    return " ".join(
        _normalized_text(item.get(key)) for key in ("displayTitle", "titleRomanji", "titleEnglish")
    )


def _genre_set(item: dict[str, Any]) -> set[str]:
    return {_normalized_text(genre) for genre in item.get("genres", [])}


def _hard_exclusion_reasons(item: dict[str, Any], min_num_list_users: int) -> list[dict[str, str]]:
    reasons: list[dict[str, str]] = []
    genres = _genre_set(item)
    title = f" {_title_text(item)} "
    synopsis = _normalized_text(item.get("synopsis"))
    anime_type = _normalized_text(item.get("animeType"))
    num_list_users = item.get("numListUsers")

    if min_num_list_users > 0 and (num_list_users is None or num_list_users < min_num_list_users):
        reasons.append(
            {
                "ruleId": "exclude_low_num_list_users",
                "reason": f"numListUsers is below {min_num_list_users}.",
                "source": "source_data",
            }
        )
    if anime_type != "tv":
        reasons.append(
            {"ruleId": "exclude_non_tv", "reason": "Anime type is not TV.", "source": "source_data"}
        )
    if any(pattern.search(synopsis) for pattern in NOT_FIRST_SEASON_SYNOPSIS_PATTERNS) or any(
        pattern.search(title) for pattern in NOT_FIRST_SEASON_TITLE_PATTERNS
    ):
        reasons.append(
            {
                "ruleId": "exclude_not_first_season",
                "reason": "Title/synopsis indicates this is not the first season or part.",
                "source": "source_data",
            }
        )
    if genres & KIDS_GENRES:
        reasons.append(
            {
                "ruleId": "exclude_kids",
                "reason": "Genre indicates anime aimed at kids.",
                "source": "source_data",
            }
        )
    if genres & BOYS_LOVE_GENRES:
        reasons.append(
            {
                "ruleId": "exclude_boys_love",
                "reason": "Genre indicates boys love.",
                "source": "source_data",
            }
        )

    is_allowlisted_music_story = any(
        keyword in title for keyword in MUSIC_STORY_ALLOWLIST_TITLE_KEYWORDS
    )
    has_music_genre = "music" in genres
    has_idol_genre = any("idol" in genre for genre in genres)
    has_idol_music_franchise_title = any(
        keyword in title for keyword in IDOL_MUSIC_FRANCHISE_TITLE_KEYWORDS
    )
    if (
        not is_allowlisted_music_story
        and has_music_genre
        and (has_idol_genre or has_idol_music_franchise_title)
    ):
        reasons.append(
            {
                "ruleId": "exclude_idol_music_franchise",
                "reason": "Music/idol franchise pattern; excludes idol-adjacent media franchise entries, not all music anime.",
                "source": "heuristic",
            }
        )

    title_has_chibi_pattern = any(keyword in title for keyword in CHIBI_SPINOFF_TITLE_KEYWORDS)
    synopsis_has_chibi_pattern = any(
        keyword in synopsis for keyword in CHIBI_SPINOFF_SYNOPSIS_KEYWORDS
    )
    is_comedy = "comedy" in genres
    is_sequel_or_spinoff = "season" in synopsis or "spin-off" in synopsis or "spinoff" in synopsis
    if title_has_chibi_pattern or (
        synopsis_has_chibi_pattern and is_comedy and is_sequel_or_spinoff
    ):
        reasons.append(
            {
                "ruleId": "exclude_chibi_spinoff",
                "reason": "Title/synopsis pattern suggests a chibi or gag spin-off.",
                "source": "heuristic",
            }
        )

    return reasons


def _classify_seasonal_candidate(item: dict[str, Any], min_num_list_users: int) -> dict[str, Any]:
    reasons = _hard_exclusion_reasons(item, min_num_list_users)
    return {**item, "filterDecision": "skip" if reasons else "candidate", "filterReasons": reasons}


def _compact_review_item(item: dict[str, Any]) -> dict[str, Any]:
    synopsis = " ".join(str(item.get("synopsis") or "").split())
    if len(synopsis) > 700:
        synopsis = synopsis[:697].rstrip() + "..."
    return {
        "animeId": item.get("animeId") or item.get("malId"),
        "displayTitle": item.get("displayTitle"),
        "titleRomanji": item.get("titleRomanji"),
        "titleEnglish": item.get("titleEnglish"),
        "year": item.get("year"),
        "animeType": item.get("animeType"),
        "genres": item.get("genres") or [],
        "numListUsers": item.get("numListUsers"),
        "synopsis": synopsis,
        "url": item.get("url"),
    }


@mcp.tool()
async def diagnose_release_groups(
    series_slug: str,
    season: int = 1,
    episode: int = 1,
    max_retries: int = 3,
    retry_delay_seconds: float = 5.0,
) -> dict[str, Any]:
    """Diagnose release group issues for a series by comparing config vs available releases.

    Checks provider cache first; if empty, triggers a manual search and retries.
    Returns a structured diagnosis with recommendation.

    Args:
        series_slug: Series slug (e.g. "tvdb1234").
        season: Season number to check (default: 1).
        episode: Episode number to check (default: 1).
        max_retries: How many times to retry when a search is in progress (default: 3).
        retry_delay_seconds: Seconds to wait between retries (default: 5.0).
    """
    import asyncio

    result: dict[str, Any] = {}
    for attempt in range(max_retries + 1):
        result = await _request(
            "POST",
            f"series/{series_slug}/release/diagnose",
            json={"season": season, "episode": episode},
        )

        if not isinstance(result, dict):
            raise MedusaError(f"unexpected diagnose payload shape: {type(result).__name__}")

        search_triggered = result.get("searchTriggered", False)
        diagnosis = result.get("diagnosis", {})
        diagnosis_code = diagnosis.get("code") if isinstance(diagnosis, dict) else None

        # If search is still in progress and we have retries left, wait and retry
        if diagnosis_code == "search_in_progress" and search_triggered and attempt < max_retries:
            await asyncio.sleep(retry_delay_seconds)
            continue

        return result

    # Should not reach here, but if all retries exhausted:
    return {
        "config": result.get("config", {}),
        "episode": result.get("episode", {}),
        "availableGroups": [],
        "searchTriggered": True,
        "diagnosis": {
            "code": "search_timed_out",
            "summary": f"Search still in progress after {max_retries} retries. Try again later.",
            "recommendation": None,
        },
    }


@mcp.tool()
async def update_release_groups(
    series_slug: str,
    whitelist: list[str] | None = None,
    blacklist: list[str] | None = None,
    fallback_groups: list[str] | None = None,
    fallback_days: int | None = None,
) -> dict[str, Any]:
    """Update release group configuration for a series.

    Sends PATCH /api/v2/series/{slug} with the specified config.release.* fields.
    Only the provided fields are changed; omitted fields are left as-is.

    Args:
        series_slug: Series slug (e.g. "tvdb1234").
        whitelist: Whitelisted release groups.
        blacklist: Blacklisted release groups.
        fallback_groups: Anime release group fallback list (in priority order).
        fallback_days: Days before falling back to the next group.
    """
    release: dict[str, Any] = {}
    if whitelist is not None:
        release["whitelist"] = whitelist
    if blacklist is not None:
        release["blacklist"] = blacklist
    if fallback_groups is not None:
        release["fallbackGroups"] = fallback_groups
    if fallback_days is not None:
        release["fallbackDays"] = fallback_days

    if not release:
        raise MedusaError(
            "at least one of whitelist, blacklist, fallback_groups, or fallback_days must be provided"
        )

    return await _request("PATCH", f"series/{series_slug}", json={"config": {"release": release}})


@mcp.tool()
async def get_aliases(
    series_slug: str,
    season: int | None = None,
) -> list[dict[str, Any]]:
    """List scene exceptions (aliases) for a series.

    Scene exceptions are alternative episode/release titles that Medusa
    recognizes when searching. This tool reads them; use create_alias to add new ones.

    Args:
        series_slug: Series slug (e.g. "tvdb1234").
        season: Optional season number to filter by.
    """
    params: dict[str, Any] = {"series": series_slug}
    if season is not None:
        params["season"] = season

    result = await _request("GET", "alias", params=params)
    if isinstance(result, list):
        return result
    raise MedusaError(f"unexpected alias list shape: {type(result).__name__}")


@mcp.tool()
async def create_alias(
    series_slug: str,
    name: str,
    season: int | None = None,
) -> dict[str, Any]:
    """Create a local scene exception (alias) for a series.

    This enables Medusa to recognize an alternative release title when searching,
    allowing it to match releases that use a different naming scheme.
    Only local (user-managed) scene exceptions can be created via this tool.

    Args:
        series_slug: Series slug (e.g. "tvdb1234").
        name: The alternative title to add as a scene exception.
        season: Optional season number. If omitted, applies to all seasons.
    """
    body: dict[str, Any] = {
        "series": series_slug,
        "name": name,
        "type": "local",
    }
    if season is not None:
        body["season"] = season

    return await _request("POST", "alias", json=body)


@mcp.tool()
async def delete_alias(alias_id: int) -> None:
    """Delete a scene exception (alias) by ID.

    Args:
        alias_id: The alias ID to delete.
    """
    await _request("DELETE", f"alias/{alias_id}")


@mcp.tool()
async def scheduler_status() -> dict[str, Any]:
    """Return Medusa scheduler and queue status.

    Shows whether each scheduler thread is alive, enabled, and currently active.
    Useful for diagnosing stuck queues."""
    schedulers = await _request("GET", "config/system/schedulers")
    if not isinstance(schedulers, list) or not schedulers:
        raise MedusaError("Expected a non-empty scheduler list")

    queue_info: dict[str, Any] = {}
    for s in schedulers:
        if not isinstance(s, dict) or "error" in s or "errors" in s:
            raise MedusaError("Invalid scheduler entry")
        key = s.get("key")
        name = s.get("name")
        if not isinstance(key, str) or not key.strip() or key != key.strip() or key in queue_info:
            raise MedusaError("Invalid or duplicate scheduler key")
        if not isinstance(name, str) or not name.strip():
            raise MedusaError("Invalid scheduler name")

        # Uninitialized threads carry only key and name; retain their DEAD warning.
        if s.keys() != {"key", "name"}:
            enabled = s.get("isEnabled")
            active = s.get("isActive")
            length = s.get("queueLength")
            if not isinstance(s.get("isAlive"), bool):
                raise MedusaError("Invalid scheduler thread status")
            if not isinstance(enabled, bool) and not (key == "backlog" and enabled == "Paused"):
                raise MedusaError("Invalid scheduler enabled status")
            if "isActive" not in s or (active is not None and not isinstance(active, bool)):
                raise MedusaError("Invalid scheduler activity")
            if key == "showQueue":
                if type(length) is not int or length < 0:
                    raise MedusaError("Invalid scheduler queue length")
            elif key in {"searchQueue", "forcedSearchQueue", "snatchQueue", "postProcessQueue"}:
                if not _is_valid_queue_counts(length):
                    raise MedusaError("Invalid scheduler queue length")
            elif key.endswith("Queue"):
                if not ((type(length) is int and length >= 0) or _is_valid_queue_counts(length)):
                    raise MedusaError("Invalid scheduler queue length")
            elif length is not None:
                raise MedusaError("Invalid scheduler queue length")
        queue_info[key] = {
            "name": name,
            "isAlive": s.get("isAlive"),
            "isEnabled": s.get("isEnabled"),
            "isActive": s.get("isActive"),
            "queueLength": s.get("queueLength", 0),
        }

    return {
        "schedulers": queue_info,
        "issueSummary": _scheduler_issue_summary(queue_info),
    }


def _validate_priority_target(directory: str, resource: str) -> None:
    # Validate raw components, never normalize traversal or consult the MCP host's filesystem.
    root = "/data/medusa/"
    if not directory.startswith(root):
        raise MedusaError("Priority requires a dedicated directory under /data/medusa/")
    folders = directory[len(root):].split("/")
    for part in [*folders, resource]:
        if (not part or not part.isprintable() or part != part.strip()
                or part.startswith((".", "_FAILED_", "_UNDERSIZED_", "_UNPACK_", "_unpack"))
                or part in ("@eaDir", "#recycle") or any(c in part for c in '/\\:*?<>|"')):
            raise MedusaError("Unsafe priority directory or resource name")
    if (any(re.fullmatch(r"sample\d*", part, re.I) for part in folders)
            or re.search(r"(^|[\W_])sample\d*[\W_]|extras?\.[^.]+$", resource, re.I)
            or re.fullmatch(r"RARBG(\.(com|to))?\.(avi|mp4)", resource, re.I)
            or "." not in resource or resource.rpartition(".")[2].lower() not in {
                "3gp", "asf", "avi", "divx", "dvr-ms", "f4v", "flv", "m2ts", "m4v", "mkv",
                "mov", "mp4", "mpeg", "mpg", "ogm", "ogv", "rmvb", "tp", "ts", "vob", "webm",
                "wmv", "wtv",
            }):
        raise MedusaError("Priority requires one video basename, not a sample or extra")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys")
    return result


async def _priority_postprocess(body: dict[str, Any]) -> dict[str, Any]:
    # _request unwraps envelopes and loses HTTP status. Both matter for this opt-in.
    url = _api_url("postprocess/priority-v1")
    _, api_key = _settings()
    async with httpx.AsyncClient(
        timeout=DEFAULT_TIMEOUT, headers=_headers(api_key), follow_redirects=False,
    ) as client:
        try:
            probe = await client.get(url)
            capability = probe.json(object_pairs_hook=_unique_object)
            key = "singleResourcePriorityVersion"
            if (probe.status_code != 200 or capability != {key: 1}
                    or type(capability[key]) is not int):
                raise ValueError("Unsupported priority version")
        except (httpx.HTTPError, ValueError) as exc:
            raise MedusaError("Single-resource priority v1 not verified; nothing submitted") from exc

        unknown = "Priority submission unconfirmed. Do not retry; check the Medusa queue."
        try:
            response = await client.post(url, json=body)
            if response.status_code == 409:
                raise MedusaError("Priority job conflict (409). Do not retry; check the Medusa queue.")
            payload = response.json(object_pairs_hook=_unique_object)
        except (httpx.HTTPError, ValueError) as exc:
            raise MedusaError(unknown) from exc

    # The v1 producer emits only these fields. Never infer acceptance from a
    # contradictory envelope, even when the nested queue item looks valid.
    if not isinstance(payload, dict) or payload.keys() - {"status", "message", "queueItem"}:
        raise MedusaError(unknown)
    status = payload.get("status")
    if response.status_code == 201 and status == "success":
        outcome = "queued"
    elif response.status_code == 202 and status in ("already_queued", "already_running"):
        outcome = status
    else:
        raise MedusaError(unknown)

    item = payload.get("queueItem")
    if not isinstance(item, dict) or not isinstance(item.get("identifier"), str):
        raise MedusaError(unknown)
    config = item.get("config")
    if (not item["identifier"].strip() or not isinstance(config, dict)
            or config.get("path") != body["proc_dir"] or config.get("resource_name") != body["resource"]
            or config.get("proc_type") != "manual" or config.get("process_method") != "copy"
            or config.get("is_priority") is not True or config.get("force") is not body["force"]
            or config.get("delete_on") is not False or config.get("failed") is not False):
        raise MedusaError(unknown)
    return {"outcome": outcome, "completed": False, "queueItem": item}


@mcp.tool()
async def postprocess(
    directory: str = "/data/medusa",
    process_type: Literal["auto", "manual", "failed"] = "auto",
    force_replace: StrictBool = False,
    process_method: str = "copy",
    is_priority: StrictBool = False,
    resource: str | None = None,
) -> dict[str, Any]:
    """Queue post-processing. Acceptance does not confirm import or replacement.

    Args:
        directory: Staging path inside Medusa, not the MCP host.
        process_type: auto, manual or failed. Priority always uses manual, never failed.
        force_replace: Skip processing history only; does not bypass the library freeze.
        process_method: copy or move; only copy for priority.
        is_priority: Explicitly authorize replacement for one staged video. Requires
            a dedicated subdirectory under /data/medusa containing only that file.
        resource: Exact video basename, required only for priority. Never retry an
            uncertain submission; inspect the queue and installed episode first.
    """
    if type(is_priority) is not bool or type(force_replace) is not bool:
        raise MedusaError("is_priority and force_replace must be JSON booleans")
    body: dict[str, Any] = {
        "proc_dir": directory,
        "proc_type": process_type,
        "force": force_replace,
        "process_method": process_method,
    }
    if is_priority:
        if not resource or process_type not in ("auto", "manual") or process_method != "copy":
            raise MedusaError("Priority requires one named resource and manual copy")
        _validate_priority_target(directory, resource)
        body.update(proc_type="manual", resource=resource, is_priority=True)
        return await _priority_postprocess(body)
    if resource is not None:
        raise MedusaError("Resource targeting requires priority; refusing a directory scan")
    return await _request("POST", "postprocess", json=body)


def _known_indexer_name(name: Any) -> str:
    # Failure metadata can contain arbitrary upstream exception text.
    return name if isinstance(name, str) and name.lower() in {
        "tvdb", "tvdbv2", "tvmaze", "tmdb", "imdb"
    } else "unknown"


def _tvdb_search_failures(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract per-indexer failures from a search payload, sanitizing errors."""
    raw = payload.get("failedIndexers")
    if not isinstance(raw, list):
        raise MedusaError("invalid failedIndexers in Medusa search response")
    failures: list[dict[str, Any]] = []
    for entry in raw:
        if (not isinstance(entry, dict) or type(entry.get("indexerId")) is not int
                or entry["indexerId"] <= 0 or not isinstance(entry.get("indexerName"), str)):
            raise MedusaError("invalid failedIndexers entry in Medusa search response")
        failures.append(
            {
                "indexerId": entry.get("indexerId"),
                "indexerName": _known_indexer_name(entry["indexerName"]),
                "error": ("Indexer initialization failed" if entry.get("error") == "Indexer initialization failed"
                          else "Indexer search failed"),
            }
        )
    return failures


def _legacy_existing_show(value: Any) -> dict[str, Any] | None:
    """Map the legacy slot-8 association ([indexerName, seriesId] or false)."""
    if value is False or value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return {"indexerName": value[0], "seriesId": value[1]}
    raise MedusaError("malformed legacy TVDB association")


def _parse_tvdb_search_payload(payload: Any) -> dict[str, Any]:
    """Reject ambiguous empty searches and preserve structured failure categories."""
    if not isinstance(payload, dict):
        raise MedusaError(f"unexpected search payload shape: {type(payload).__name__}")
    if "error" in payload or "errors" in payload:
        raise MedusaError("malformed search response with error metadata")
    raw_results = payload.get("results")
    if not isinstance(raw_results, list):
        raise MedusaError("missing results list in Medusa search response")

    results: list[dict[str, Any]] = []
    version = payload.get("responseVersion", 1)
    if type(version) is not int or version not in (1, 2):
        raise MedusaError("Unsupported search response version")
    if version == 2:
        for entry in raw_results:
            if not isinstance(entry, dict) or "id" not in entry or "seriesName" not in entry:
                raise MedusaError("malformed result entry in v2 Medusa search response")
            results.append(
                {
                    "indexer": entry.get("indexer"),
                    "indexerId": entry.get("indexerId"),
                    "url": entry.get("url"),
                    "tvdbId": entry.get("id"),
                    "title": entry.get("seriesName"),
                    "firstAired": entry.get("firstAired"),
                    "network": entry.get("network"),
                    "overview": entry.get("overview"),
                    "sanitizedTitle": entry.get("sanitizedTitle"),
                    "existingShow": entry.get("existingShow"),
                }
            )
        failures = _tvdb_search_failures(payload)
    else:
        for entry in raw_results:
            if not isinstance(entry, (list, tuple)) or len(entry) < 9:
                raise MedusaError(
                    "unexpected legacy search result shape: expected 9 positional fields"
                )
            url_prefix = entry[2] if isinstance(entry[2], str) else ""
            results.append(
                {
                    "indexer": entry[0],
                    "indexerId": entry[1],
                    "url": url_prefix + str(entry[3]) if url_prefix else None,
                    "tvdbId": entry[3],
                    "title": entry[4],
                    "firstAired": entry[5],
                    "network": entry[6],
                    # Legacy slot 7 is the sanitized title, NOT an overview.
                    "overview": None,
                    "sanitizedTitle": entry[7],
                    "existingShow": _legacy_existing_show(entry[8]),
                }
            )
        failures = _tvdb_search_failures(payload) if "failedIndexers" in payload else []
        if not results and not failures:
            raise MedusaError("Legacy Medusa cannot confirm an empty search; upgrade Medusa")

    if version == 2 or "partialFailure" in payload:
        if payload.get("partialFailure") is not bool(failures):
            raise MedusaError("inconsistent search failure metadata")
    for row in results:
        if (type(row["tvdbId"]) is not int or row["tvdbId"] <= 0
                or type(row["indexerId"]) is not int or row["indexerId"] != 1
                or not isinstance(row["title"], str) or not row["title"].strip()):
            raise MedusaError("malformed TVDB match identity")
        for field in ("url", "firstAired", "network", "overview", "sanitizedTitle"):
            if row[field] is not None and not isinstance(row[field], str):
                raise MedusaError("malformed TVDB match metadata")
        row["indexer"] = _known_indexer_name(row["indexer"])
        existing = row["existingShow"]
        if existing is not None:
            if (not isinstance(existing, dict) or type(existing.get("seriesId")) is not int
                    or existing["seriesId"] <= 0 or not isinstance(existing.get("indexerName"), str)):
                raise MedusaError("malformed TVDB association")
            row["existingShow"] = {"indexerName": _known_indexer_name(existing["indexerName"]),
                                   "seriesId": existing["seriesId"]}
    status = "ok" if not failures else ("partial" if results else "failed")
    return {"status": status, "results": results, "failedIndexers": failures}


@mcp.tool()
async def search_tvdb(
    query: str,
    language: str = "en",
    detailed: bool = False,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Search TVDB by name for IDs usable with add_series.

    Default: list of matches; incomplete searches raise instead of silently
    returning a partial or empty list. Set detailed=true for status (ok,
    partial, failed), results and failedIndexers. Ambiguous legacy empty
    responses and malformed responses raise in either mode.
    """
    try:
        payload = await _request(
            "GET",
            "internal/searchIndexersForShowName",
            params={"query": query, "indexerId": "1", "language": language, "responseVersion": "2"},
        )
    except httpx.HTTPError:
        raise MedusaError("TVDB search transport failed") from None
    outcome = _parse_tvdb_search_payload(payload)
    if detailed:
        return outcome
    if outcome["status"] == "failed":
        raise MedusaError("TVDB search failed on all indexers; use detailed=true for details")
    if outcome["status"] == "partial":
        raise MedusaError("TVDB search returned partial results; use detailed=true for details")
    return outcome["results"]


@mcp.tool()
async def add_series(
    tvdb_id: int,
    root_dir: str,
    anime: bool = True,
    status: str = "wanted",
    language: str | None = None,
    show_dir: str | None = None,
    scene: bool = False,
    paused: bool = False,
    allowed_qualities: list[str] | None = None,
    preferred_qualities: list[str] | None = None,
) -> Any:
    """Add a series to Medusa directly by TVDB ID via POST /api/v2/series.

    Use this as a fallback when add_anime fails due to AniDB-to-TVDB mapping
    issues.  First find the correct TVDB ID with search_tvdb, then add it
    here.  This bypasses anime resolution entirely and adds via the standard
    series endpoint.

    quality values: "N/A", "Unknown", "SDTV", "SD DVD",
    "720p HDTV", "RawHD", "1080p HDTV", "720p WEB-DL", "1080p WEB-DL",
    "720p BluRay", "1080p BluRay", "4K UHD TV", "8K UHD TV",
    "4K UHD WEB-DL", "8K UHD WEB-DL", "4K UHD BluRay", "8K UHD BluRay".
    When omitted, Medusa's global quality defaults are used."""
    numeric_status = _parse_status_name(status)
    options: dict[str, Any] = {
        "status": numeric_status,
        "rootDir": root_dir,
        "anime": anime,
        "scene": scene,
        "paused": paused,
    }
    if language:
        options["language"] = language
    if show_dir:
        options["showDir"] = show_dir
    allowed = _parse_quality_names(allowed_qualities, label="allowed")
    preferred = _parse_quality_names(preferred_qualities, label="preferred")
    if allowed or preferred:
        options["quality"] = {
            "allowed": allowed or [],
            "preferred": preferred or [],
        }

    body: dict[str, Any] = {
        "id": {"tvdb": str(tvdb_id)},
        "options": options,
    }
    return await _request("POST", "series", json=body)


@mcp.tool()
async def set_episode_status(
    series_slug: str,
    episodes: list[str],
    status: str = "wanted",
) -> dict[str, Any]:
    """Set episode statuses for a series via PATCH /api/v2/episodes/{series_slug}.

    Use when TVDB metadata is out of sync with actual episode status and
    Medusa is not downloading episodes that should be available.  Set affected
    episodes to "wanted" to force Medusa to search for them.

    Uses the same PATCH endpoint as the Medusa Web UI, so it can change
    UNAIRED episodes to WANTED unlike the internal bulk-update endpoint.

    Args:
        series_slug: Series slug (e.g. "tvdb370761").
        episodes: Episode slugs (e.g. ["s01e01", "s01e02"]).
        status: Target status string ("wanted", "skipped", "ignored").
    """
    numeric_status = _parse_status_name(status)
    body = {ep_slug: {"status": numeric_status} for ep_slug in episodes}
    return await _request("PATCH", f"series/{series_slug}/episodes", json=body)


@mcp.tool()
async def force_search(
    series_slug: str,
    episodes: list[str],
) -> Any:
    """Force a manual search for specific episodes via PUT /api/v2/search/manual.

    Queues a manual search that actively queries providers and snatches matching
    releases.  Use after setting episode status to "wanted" when you want to
    immediately search for and download episodes.

    Args:
        series_slug: Series slug (e.g. "tvdb370761").
        episodes: Episode slugs (e.g. ["s01e01", "s01e02"]).
    """
    body = {"showSlug": series_slug, "episodes": episodes}
    return await _request("PUT", "search/manual", json=body)


async def _series_qualities(path: str) -> dict[str, Any]:
    series = await _request("GET", path)
    config = series.get("config") if isinstance(series, dict) else None
    qualities = config.get("qualities") if isinstance(config, dict) else None
    return qualities if isinstance(qualities, dict) else {}


def _usable_allowed(values: Any) -> bool:
    # Medusa encodes allowed qualities as individual bits in the low 16 bits.
    return isinstance(values, list) and bool(values) and all(
        type(q) is int and 0 < q <= 32768 and not (q & (q - 1)) for q in values
    )


@mcp.tool()
async def update_series_quality(
    series_slug: str,
    allowed_qualities: list[str] | None = None,
    preferred_qualities: list[str] | None = None,
) -> Any:
    """Update allowed and/or preferred qualities for an existing series.

    Sends PATCH /api/v2/series/{slug} with config.qualities.* fields.
    Only the provided fields are changed; omitted fields are left as-is.
    Pass an empty list to explicitly clear preferred_qualities; passing no
    arguments at all is never a clear.  An empty allowed_qualities list is
    rejected because it would leave the series unable to download anything.

    quality values: "Unknown", "SDTV", "SD DVD",
    "720p HDTV", "RawHD", "1080p HDTV", "720p WEB-DL", "1080p WEB-DL",
    "720p BluRay", "1080p BluRay", "4K UHD TV", "8K UHD TV",
    "4K UHD WEB-DL", "8K UHD WEB-DL", "4K UHD BluRay", "8K UHD BluRay".

    Args:
        series_slug: Series slug (e.g. "tvdb370761").
        allowed_qualities: Quality names for the allowed list.
        preferred_qualities: Quality names for the preferred list.
            Pass [] to clear the preferred list.
    """
    if allowed_qualities is None and preferred_qualities is None:
        raise MedusaError(
            "At least one of allowed_qualities or preferred_qualities must be provided"
        )
    config: dict[str, Any] = {}
    allowed = _parse_quality_names(allowed_qualities, label="allowed")
    preferred = _parse_quality_names(preferred_qualities, label="preferred")
    if allowed is not None and not allowed:
        raise MedusaError(
            "allowed_qualities cannot be cleared with an empty list; "
            "a series must keep at least one allowed quality to download. "
            "To clear only the preferred list, pass preferred_qualities=[]."
        )
    if (allowed and 0 in allowed) or (preferred and 0 in preferred):
        raise MedusaError("N/A is not a selectable quality; use [] to clear preferred qualities")
    path = f"series/{series_slug}"
    expected_allowed = allowed
    if preferred == [] and allowed is None:
        expected_allowed = (await _series_qualities(path)).get("allowed")
        if not _usable_allowed(expected_allowed):
            raise MedusaError("Cannot clear preferred without a usable allowed quality list")
    if allowed is not None:
        config["config.qualities.allowed"] = allowed
    if preferred is not None:
        config["config.qualities.preferred"] = preferred
    result = await _request("PATCH", path, json=config)
    if preferred == []:
        try:
            current = await _series_qualities(path)
        except (httpx.HTTPError, MedusaError) as exc:
            raise MedusaError("Quality clear not confirmed; check the series before retrying") from exc
        actual = current.get("allowed")
        if (current.get("preferred") != [] or not _usable_allowed(actual)
                or set(actual or []) != set(expected_allowed or [])):
            raise MedusaError("Quality clear not confirmed; check the series before retrying")
    return result


@mcp.tool()
async def organize_season_folders(
    series_slug: str,
) -> dict[str, Any]:
    """Move episodes into Season XX/ subdirectories without renaming files.

    Enables season folders on the series and moves all downloaded episode
    files into Season XX/ subdirectories, preserving original filenames.
    Also moves associated files (subtitles, etc.).

    Use this when:
    - A multi-season anime has all files in a flat directory
    - Plex is missing episodes due to poor multi-season-in-one-folder support
    - A second season was added years later to a show originally added flat

    Calls POST /api/v2/series/{slug}/operation with
    type=ORGANIZE_SEASON_FOLDERS.
    """
    payload = await _request(
        "POST",
        f"series/{series_slug}/operation",
        json={"type": "ORGANIZE_SEASON_FOLDERS"},
    )
    if not isinstance(payload, dict):
        raise MedusaError(f"Unexpected response: {type(payload).__name__}")
    return payload


@mcp.tool()
async def add_anime(
    anime_id: int,
    root_dir: str,
    source: str = "myanimelist",
    anime: bool = True,
    scene: bool = False,
    status: str = "wanted",
    initial_release_group: str | None = None,
    fallback_release_groups: list[str] | None = None,
    release_group_fallback_days: int = 7,
    directory_name: str | None = None,
    language: str | None = None,
) -> Any:
    """Add an anime series to Medusa via /api/v2/anime/add.

    Note: Some anime may fail with "no name on TVDBv2" due to
    AniDB→TVDB ID mapping issues. As a workaround, use search_tvdb to find
    the correct TVDB ID, then add_series to add it directly."""
    body: dict[str, Any] = {
        "anime_id": anime_id,
        "source": _normalize_anime_source(source),
        "root_dir": root_dir,
        "anime": anime,
        "scene": scene,
        "status": status,
        "release_group_fallback_days": release_group_fallback_days,
    }

    optional_values = {
        "initial_release_group": initial_release_group,
        "fallback_release_groups": fallback_release_groups,
        "directory_name": directory_name,
        "language": language,
    }
    body.update(
        {key: value for key, value in optional_values.items() if value not in (None, "", [])}
    )

    return await _request("POST", "anime/add", json=body)


ANIME_IDENTITY_VERSION = 1
ANIME_ADD_OUTCOMES = frozenset({
    "already_exists",
    "ready_to_add",
    "needs_review",
    "mapping_failed",
    "queued",
    "already_queued",
    "invalid",
    "not_found",
    "error",
})


def _positive_id(value: Any) -> bool:
    return type(value) is int and value > 0


def _anime_add_error(
    outcome: str, reason: str, message: str, **fields: Any
) -> dict[str, Any]:
    return {
        **fields,
        "outcome": outcome,
        "action": outcome,
        "success": False,
        "matched": False,
        "reason": reason,
        "error": message,
    }


def _valid_anime_add_result(result: Any, anime_id: int, allowed: frozenset[str]) -> bool:
    if not isinstance(result, dict) or result.get("animeId") != anime_id:
        return False
    outcome = result.get("outcome")
    if not isinstance(outcome, str) or outcome not in allowed:
        return False
    if outcome in {"ready_to_add", "queued"}:
        return _positive_id(result.get("tvdbId"))
    if outcome == "already_exists":
        match = result.get("match")
        return isinstance(match, dict) and all(
            isinstance(match.get(field), str) and match[field] for field in ("slug", "title")
        )
    return True


async def _bulk_add_request(
    items: list[dict[str, Any]],
    source: str,
    root_dir: str,
    initial_release_group: str | None,
    release_group_fallback_days: int,
    fallback_release_groups: list[str] | None,
    execute: bool,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "source": _normalize_anime_source(source),
        "root_dir": root_dir,
        "anime": True,
        "scene": False,
        "status": "wanted",
        "release_group_fallback_days": release_group_fallback_days,
    }
    optional_defaults = {
        "initial_release_group": initial_release_group,
        "fallback_release_groups": fallback_release_groups,
    }
    defaults.update(
        {key: value for key, value in optional_defaults.items() if value not in (None, "", [])}
    )

    async def request(batch: list[dict[str, Any]], *, dry_run: bool) -> list[dict[str, Any]]:
        def errors(reason: str, message: str) -> list[dict[str, Any]]:
            return [
                _anime_add_error("error", reason, message, animeId=item["anime_id"])
                for item in batch
            ]

        try:
            payload = await _request(
                "POST",
                "anime/bulk-add",
                json={
                    "defaults": defaults,
                    "items": batch,
                    "dry_run": dry_run,
                    "verify": False,
                    "identity_version": ANIME_IDENTITY_VERSION,
                },
            )
        except (MedusaError, httpx.RequestError) as exc:
            if dry_run:
                return errors("identity_preflight_failed", f"No adds sent: {exc}")
            return errors("write_unconfirmed", f"Could not confirm the add request: {exc}")

        version = payload.get("identityVersion") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or type(version) is not int or version != ANIME_IDENTITY_VERSION:
            if dry_run:
                return errors(
                    "unsupported_identity_version",
                    "Medusa did not advertise anime identityVersion 1; no adds sent.",
                )
            return errors("write_unconfirmed", "Medusa did not confirm identityVersion 1 for the add request.")

        results = payload.get("results")
        allowed = ANIME_ADD_OUTCOMES - ({"queued"} if dry_run else {"ready_to_add"})
        if not isinstance(results, list) or len(results) != len(batch) or any(
            not _valid_anime_add_result(result, item["anime_id"], allowed)
            for item, result in zip(batch, results)
        ):
            if dry_run:
                return errors("invalid_identity_response", "Invalid Medusa identity results; no adds sent.")
            return errors("write_unconfirmed", "Invalid Medusa identity results for the add request.")
        return results

    # Older servers ignore identity_version. A versioned dry run, never a write,
    # is how we discover support. Replay only ready items and let Medusa recheck.
    results = await request(items, dry_run=True)
    ready_indices = [i for i, result in enumerate(results) if result["outcome"] == "ready_to_add"]
    if execute and ready_indices:
        written = await request([items[i] for i in ready_indices], dry_run=False)
        for i, result in zip(ready_indices, written):
            results[i] = result
    return {
        "dryRun": not execute,
        "requested": len(items),
        "successes": sum(1 for result in results if result.get("success")),
        "failures": sum(1 for result in results if not result.get("success")),
        "results": results,
    }


async def _verify_anime_series(tvdb_id: int, attempts: int, delay_seconds: float) -> dict[str, Any] | None:
    slug = f"tvdb{tvdb_id}"
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(delay_seconds)
        try:
            series = await _request("GET", f"series/{slug}")
        except (MedusaError, httpx.RequestError):
            continue
        ids = series.get("id") if isinstance(series, dict) else None
        if isinstance(ids, dict) and ids.get("slug") == slug:
            return {"slug": slug, "title": series.get("title")}
    return None


@mcp.tool()
async def seasonal_anime(
    year: int | None = None,
    season: str | None = None,
    source: str = "myanimelist",
    source_sort: str = "anime_num_list_users",
    page: int = 1,
    limit: int = 10,
    fields: list[str] | None = None,
) -> Any:
    """Query a paginated seasonal anime page from Medusa, optionally returning only selected fields.

    Season, source, and source_sort are case-insensitive.
    """
    default_year, default_season = _current_anime_season()
    query_year = year or default_year
    query_season = _normalize_season(season) or default_season
    query_source = _normalize_anime_source(source)
    query_source_sort = _normalize_seasonal_sort(source_sort)

    params: dict[str, Any] = {
        "year": query_year,
        "season": query_season,
        "source": query_source,
        "sourceSort": query_source_sort,
        "page": page,
        "limit": limit,
    }
    if fields:
        params["fields"] = _csv_param(fields)

    payload = await _request("GET", "anime/seasonal", params=params)
    return _filter_payload(payload, fields)


@mcp.tool()
async def resolve_anime_title(
    title: str,
    source: str = "myanimelist",
    limit: int = 10,
    min_score: float = 88.0,
    score_gap: float = 8.0,
    fields: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve an anime title to MAL candidates with match/ambiguous/no_match decision."""
    candidates = await _search_anime(title, source, limit)
    if fields:
        fields_with_resolution = [*fields, "resolutionScore", "exactTitleMatch", "searchRank"]
        candidates = [_filter_fields(candidate, fields_with_resolution) for candidate in candidates]

    match = _confident_match(candidates, min_score, score_gap)
    return {
        "query": title,
        "source": _normalize_anime_source(source),
        "decision": "match" if match else "ambiguous" if candidates else "no_match",
        "match": match,
        "candidates": candidates,
    }


@mcp.tool()
async def anime_info(
    title: str | None = None,
    mal_id: int | None = None,
    source: str = "myanimelist",
    limit: int = 10,
    min_score: float = 88.0,
    score_gap: float = 8.0,
    max_synopsis_chars: int = 700,
) -> dict[str, Any]:
    """Return compact anime details and Medusa presence by title or MAL ID. Does not add anime."""
    query_source = _normalize_anime_source(source)
    anime_id: int | None = mal_id
    resolution: dict[str, Any] | None = None

    if anime_id is None:
        if not title:
            raise MedusaError("provide title or mal_id")
        resolved = await resolve_anime_title(title, query_source, limit, min_score, score_gap)
        if resolved["decision"] != "match":
            return resolved
        resolution = resolved
        resolved_match: dict[str, Any] = resolved.get("match") or {}
        anime_id = resolved_match.get("animeId") or resolved_match.get("malId")

    if not isinstance(anime_id, int):
        raise MedusaError("resolved match did not include an integer MAL ID")

    summary = _details_summary(await _anime_details(anime_id, query_source), max_synopsis_chars)
    if resolution is not None:
        summary["resolution"] = {
            "decision": resolution["decision"],
            "match": _compact_anime_summary(resolution.get("match") or {}),
        }

    # ---- enrich matched block with series config ----
    raw_match: dict[str, Any] | None = summary.get("match")
    if summary.get("matched") and raw_match and raw_match.get("slug"):
        try:
            series_data = await _request("GET", f"series/{raw_match['slug']}")
            if isinstance(series_data, dict):
                config = series_data.get("config", {})
                summary["match"] = {
                    **raw_match,
                    "seasonFolders": config.get("seasonFolders"),
                    "paused": config.get("paused"),
                    "showStatus": series_data.get("status"),
                }
        except MedusaError:
            pass  # series endpoint unavailable — leave match as-is

    return summary


@mcp.tool()
async def seasonal_candidates(
    year: int | None = None,
    season: str | None = None,
    source: str = "myanimelist",
    source_sort: str = "anime_num_list_users",
    limit: int = 25,
    max_pages: int = 3,
    min_num_list_users: int = 3000,
    include_skipped: bool = False,
    fields: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch server-filtered seasonal anime candidates and apply residual preference heuristics."""
    default_year, default_season = _current_anime_season()
    query_year = year or default_year
    query_season = _normalize_season(season) or default_season
    query_source = _normalize_anime_source(source)
    query_source_sort = _normalize_seasonal_sort(source_sort)

    requested_fields = fields
    server_fields = set(fields or []) | {
        "animeId",
        "malId",
        "displayTitle",
        "titleRomanji",
        "titleEnglish",
        "animeType",
        "genres",
        "numListUsers",
        "synopsis",
        "url",
        "matched",
    }
    params: dict[str, Any] = {
        "year": query_year,
        "season": query_season,
        "source": query_source,
        "sourceSort": query_source_sort,
        "page": 1,
        "limit": limit,
        "animeType": "TV",
        "minNumListUsers": min_num_list_users,
        "excludeGenres": "Kids,Boys Love",
        "matched": "false",
        "firstSeasonOnly": "true",
        "fields": _csv_param(sorted(server_fields)),
    }

    all_items: list[dict[str, Any]] = []
    last_payload: dict[str, Any] | None = None
    for page in range(1, max_pages + 1):
        params["page"] = page
        payload = await _request("GET", "anime/seasonal", params=params)
        if isinstance(payload, dict):
            last_payload = payload
        items = _items_from_payload(payload)
        if not items:
            break
        all_items.extend(items)
        if isinstance(payload, dict) and payload.get("hasNextPage") is False:
            break
        if len(items) < limit:
            break

    # Medusa now handles the expensive/common filters server-side. Keep local
    # classification for residual OpenClaw-specific heuristics, such as chibi
    # spin-offs and idol-franchise exclusions.
    classified = [_classify_seasonal_candidate(item, min_num_list_users) for item in all_items]
    candidates = [item for item in classified if item["filterDecision"] == "candidate"]
    skipped = [item for item in classified if item["filterDecision"] == "skip"]
    output_items = classified if include_skipped else candidates
    output_items = cast(list[dict[str, Any]], _filter_payload(output_items, requested_fields))
    return {
        "year": query_year,
        "season": query_season,
        "source": query_source,
        "serverFiltered": True,
        "total": len(all_items),
        "serverTotal": last_payload.get("total") if last_payload else None,
        "candidateCount": len(candidates),
        "skippedCount": len(skipped),
        "items": output_items,
    }


@mcp.tool()
async def prepare_seasonal_review(
    items: list[dict[str, Any]], max_items: int | None = None
) -> dict[str, Any]:
    """Compact seasonal candidates into an AI review packet."""
    candidates = [
        _compact_review_item(item)
        for item in items
        if isinstance(item, dict) and item.get("filterDecision") != "skip"
    ]
    if max_items is not None:
        candidates = candidates[:max_items]
    return {
        "instructions": REVIEW_INSTRUCTIONS,
        "decisionField": "aiDecision",
        "allowedDecisions": ["add", "maybe", "skip"],
        "candidates": candidates,
    }


@mcp.tool()
async def resolve_and_add_anime(
    title: str | None = None,
    mal_id: int | None = None,
    source: str = "myanimelist",
    root_dir: str = DEFAULT_ROOT_DIR,
    initial_release_group: str | None = DEFAULT_INITIAL_RELEASE_GROUP,
    release_group_fallback_days: int = DEFAULT_RELEASE_GROUP_FALLBACK_DAYS,
    fallback_release_groups: list[str] | None = None,
    directory_name: str | None = None,
    limit: int = 10,
    min_score: float = 88.0,
    score_gap: float = 8.0,
    verify_attempts: int = 6,
    verify_delay_seconds: float = 5.0,
    execute: bool = False,
) -> dict[str, Any]:
    """Resolve one anime and report its add outcome. Dry-run unless execute is true.

    Act on outcome, not title similarity: already_exists means skip (see match.slug);
    ready_to_add means execute only if authorized; needs_review means show candidates
    without adding; mapping_failed means use a confirmed TVDB ID with add_series.
    queued and already_queued are not proof of installation or episode downloads.
    """
    try:
        query_source = _normalize_anime_source(source)
    except MedusaError as exc:
        return _anime_add_error("invalid", "invalid_source", str(exc))
    catalog_match: dict[str, Any] = {}
    candidates: list[dict[str, Any]] = []

    if mal_id is not None:
        # An explicit ID goes straight to the identity-aware endpoint. The
        # legacy anime details match is not evidence of library identity.
        anime_id = mal_id
        if not _positive_id(anime_id):
            return _anime_add_error("invalid", "invalid_anime_id", "mal_id must be a positive integer.")
    else:
        if not title or not title.strip():
            return _anime_add_error("invalid", "missing_anime_query", "Provide title or mal_id.")
        try:
            resolution = await resolve_anime_title(title, query_source, limit, min_score, score_gap)
        except (MedusaError, httpx.RequestError) as exc:
            return _anime_add_error("error", "catalog_search_failed", str(exc))
        if resolution["decision"] != "match":
            if resolution["decision"] == "ambiguous":
                return _anime_add_error(
                    "needs_review", "ambiguous_catalog_title", "Select a catalog candidate by ID.", **resolution,
                )
            return _anime_add_error(
                "not_found", "catalog_title_not_found", "No catalog candidates found.", **resolution,
            )
        catalog_match = resolution.get("match") or {}
        candidates = resolution.get("candidates") or []
        anime_id = catalog_match.get("animeId")
        if anime_id is None:
            anime_id = catalog_match.get("malId")
        if not _positive_id(anime_id):
            return _anime_add_error(
                "error", "invalid_catalog_result", "Resolved candidate did not include a valid anime ID.",
                candidates=candidates,
            )

    bulk_item: dict[str, Any] = {"anime_id": anime_id}
    if directory_name:
        bulk_item["directory_name"] = directory_name

    add_arguments: dict[str, Any] = {
        "anime_id": anime_id,
        "source": query_source,
        "root_dir": root_dir,
        "anime": True,
        "scene": False,
        "status": "wanted",
        "initial_release_group": initial_release_group,
        "release_group_fallback_days": release_group_fallback_days,
        "fallback_release_groups": fallback_release_groups,
        "directory_name": directory_name,
    }
    plan = {
        "decision": "execute" if execute else "dry_run",
        "addArguments": add_arguments,
    }
    if candidates:
        plan["candidates"] = candidates

    add_result = await _bulk_add_request(
        [bulk_item],
        query_source,
        root_dir,
        initial_release_group,
        release_group_fallback_days,
        fallback_release_groups,
        execute=execute,
    )
    result = add_result["results"][0]
    outcome = result["outcome"]
    catalog_summary = _compact_anime_summary(
        catalog_match or {"animeId": anime_id, "displayTitle": result.get("displayTitle")}
    )
    catalog_summary["matched"] = result.get("matched", False)
    series_match = result.get("match")
    response: dict[str, Any] = {
        **plan,
        "addResult": add_result,
        "result": result,
        "outcome": outcome,
        "success": bool(result.get("success")),
        "matched": result.get("matched", False),
        "match": {**catalog_summary, **(series_match if isinstance(series_match, dict) else {})},
    }
    for field in ("tvdbId", "reason", "error", "candidates"):
        if field in result:
            response[field] = result[field]

    tvdb_id = result.get("tvdbId")
    if execute and outcome in {"queued", "already_queued"} and _positive_id(tvdb_id) and verify_attempts > 0:
        verified_match = await _verify_anime_series(tvdb_id, verify_attempts, verify_delay_seconds)
        response["verified"] = verified_match is not None
        if verified_match is not None:
            response["matched"] = True
            response["match"] = {**response["match"], **verified_match, "matched": True}
        else:
            response["verificationHint"] = (
                f"Add queued; tvdb{tvdb_id} was not confirmed during polling. "
                "It may still be pending. Use scheduler_status to check the queue."
            )

    return response


@mcp.tool()
async def bulk_add_anime(
    items: list[dict[str, Any]],
    source: str = "myanimelist",
    root_dir: str = DEFAULT_ROOT_DIR,
    initial_release_group: str | None = DEFAULT_INITIAL_RELEASE_GROUP,
    release_group_fallback_days: int = DEFAULT_RELEASE_GROUP_FALLBACK_DAYS,
    fallback_release_groups: list[str] | None = None,
    decision_field: str | None = None,
    allowed_decisions: list[str] | None = None,
    max_items: int | None = None,
    pause_seconds: float = 0.0,
    verify_attempts: int = 6,
    verify_delay_seconds: float = 5.0,
    execute: bool = False,
) -> dict[str, Any]:
    """Dry-run or add multiple anime items; skips filterDecision=skip.

    Read each results[].outcome as in resolve_and_add_anime. With execute=true,
    only items that pass the dry-run as ready_to_add are submitted. already_exists
    and already_queued are skips; needs_review and mapping_failed need follow-up.
    """
    # Kept for backward-compatible MCP schemas; bulk adds report queue outcomes.
    _ = (pause_seconds, verify_attempts, verify_delay_seconds)
    query_source = _normalize_anime_source(source)
    allowed = {value.casefold() for value in (allowed_decisions or ["add"])}

    def include(item: dict[str, Any]) -> bool:
        if item.get("filterDecision") == "skip":
            return False
        if not decision_field:
            return True
        return str(item.get(decision_field, "")).casefold() in allowed

    selected = [item for item in items if isinstance(item, dict) and include(item)]
    if max_items is not None:
        selected = selected[:max_items]

    request_items: list[dict[str, Any]] = []
    local_failures: dict[int, dict[str, Any]] = {}
    for index, item in enumerate(selected):
        anime_id = item.get("animeId")
        if anime_id is None:
            anime_id = item.get("malId")
        title = (
            item.get("displayTitle")
            or item.get("titleEnglish")
            or item.get("titleRomanji")
            or anime_id
            or "(untitled)"
        )
        if not _positive_id(anime_id):
            local_failures[index] = _anime_add_error(
                "invalid", "invalid_anime_id", "Provide a positive integer animeId/malId.",
                title=title, animeId=anime_id, dryRun=not execute,
            )
            continue

        request_item: dict[str, Any] = {"anime_id": anime_id}
        directory_name = item.get("directoryName") or item.get("directory_name")
        if directory_name:
            request_item["directory_name"] = directory_name
        request_items.append(request_item)

    if request_items:
        response = await _bulk_add_request(
            request_items,
            query_source,
            root_dir,
            initial_release_group,
            release_group_fallback_days,
            fallback_release_groups,
            execute=execute,
        )
    else:
        response = {
            "dryRun": not execute,
            "requested": 0,
            "successes": 0,
            "failures": 0,
            "results": [],
        }

    remote_results = iter(response["results"])
    results = [
        local_failures[i] if i in local_failures else next(remote_results)
        for i in range(len(selected))
    ]
    return {
        **response,
        "execute": execute,
        "count": len(results),
        "successes": sum(1 for item in results if item.get("success")),
        "failures": sum(1 for item in results if not item.get("success")),
        "results": results,
    }


def _transport_security_kwargs() -> dict[str, Any]:
    """Build fastmcp 3.x host-origin protection kwargs from env.

    fastmcp 3.x replaces the old mcp.server.transport_security
    TransportSecuritySettings with `allowed_hosts` / `allowed_origins`
    on the HTTP/SSE transport. DNS-rebinding protection stays OFF by
    default (matches prior behavior); set MCP_ALLOWED_HOSTS /
    MCP_ALLOWED_ORIGINS (comma-separated) to enable.
    """
    kwargs: dict[str, Any] = {}
    allowed_hosts = _csv_env("MCP_ALLOWED_HOSTS")
    allowed_origins = _csv_env("MCP_ALLOWED_ORIGINS")
    if allowed_hosts:
        kwargs["allowed_hosts"] = allowed_hosts
    if allowed_origins:
        kwargs["allowed_origins"] = allowed_origins
    return kwargs


def _run_dual(host: str, port: int) -> None:
    """Serve SSE (/sse + /messages/) and Streamable HTTP (/mcp) from one process.

    Some MCP clients only speak Streamable HTTP; others still depend on the
    legacy SSE transport. FastMCP builds one Starlette app per transport, so
    this composes both apps' routes into a single app and nests their
    lifespans — Streamable HTTP first, because its lifespan starts the
    session-manager task group that the /mcp route depends on.
    """
    from contextlib import asynccontextmanager

    import uvicorn
    from starlette.applications import Starlette

    security = _transport_security_kwargs()
    sse_app = mcp.http_app(transport="sse", **security)
    http_app = mcp.http_app(transport="http", **security)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with http_app.router.lifespan_context(http_app):
            async with sse_app.router.lifespan_context(sse_app):
                yield

    app = Starlette(routes=[*sse_app.routes, *http_app.routes], lifespan=lifespan)
    logger.info(
        "Dual transport on %s:%s — SSE at /sse, Streamable HTTP at /mcp", host, port
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP server for Medusa")
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse", "http", "streamable-http", "dual"),
        default=os.getenv("MCP_TRANSPORT", "stdio"),
        help="'dual' serves both SSE (/sse, /messages/) and Streamable HTTP (/mcp)",
    )
    parser.add_argument("--host", default=DEFAULT_MCP_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_MCP_PORT)
    args = parser.parse_args()

    if args.transport == "dual":
        _run_dual(args.host, args.port)
        return

    # fastmcp 3.x takes host/port as run() kwargs, but ONLY for the
    # http/sse/streamable-http transports. stdio's run_stdio_async rejects
    # them, so only pass them for non-stdio transports.
    run_kwargs: dict[str, Any] = {}
    if args.transport in {"sse", "http", "streamable-http"}:
        run_kwargs["host"] = args.host
        run_kwargs["port"] = args.port
        run_kwargs.update(_transport_security_kwargs())

    mcp.run(transport=args.transport, **run_kwargs)


if __name__ == "__main__":
    main()
