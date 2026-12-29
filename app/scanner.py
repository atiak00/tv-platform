"""Standalone async IPTV scanner and quality analyzer.

Designed with zero FastAPI/Uvicorn imports so it can run directly from the CLI
or be moved to GitHub Actions unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from app.m3u import (
    RawM3UEntry,
    generate_playlist_m3u,
    height_to_label,
    parse_hls_playlist,
    parse_m3u_catalog,
    select_curated_channels,
)
from app.security import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_CATALOG_BYTES,
    MAX_PLAYLIST_BYTES,
    safe_fetch_m3u_text,
    safe_probe_segment,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
DATA_DIR = ROOT_DIR / "data"
SOURCES_PATH = CONFIG_DIR / "sources.json"
CHANNELS_CONFIG_PATH = CONFIG_DIR / "channels_config.json"
STATE_PATH = DATA_DIR / "state.json"
PLAYLIST_PATH = DATA_DIR / "playlist.m3u"
PLAYLIST_ALL_PATH = DATA_DIR / "playlist_all.m3u"

USER_AGENT = "Mozilla/5.0 (compatible; TVPlatformScanner/1.0)"

# Cyrillic -> ASCII transliteration map for clean URL slugs
CYRILLIC_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

PAREN_TAG_RE = re.compile(r"\([^)]*\)")
BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
NON_ALNUM_RE = re.compile(r"[^0-9a-zа-яё+°]+", re.IGNORECASE)
SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
QUALITY_SUFFIX_RE = re.compile(r"\s+(hd|sd|fhd|uhd|4k)\s*$", re.IGNORECASE)
TIMEZONE_TAG_RE = re.compile(r"(?:\(\s*\+(\d{1,2})\s*\)|(?:^|\s)\+(\d{1,2})(?=\s|$|\(|\[))")


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def normalize_channel_name(name: str) -> str:
    """Normalize a channel name for exact alias matching (strips metadata tags)."""
    s = name or ""
    s = BRACKET_TAG_RE.sub(" ", s)
    s = PAREN_TAG_RE.sub(" ", s)
    s = s.lower().replace("ё", "е")
    s = s.replace("-", " ").replace("_", " ").replace("!", "").replace(".", " ").replace("°", "")
    s = re.sub(r"\s+", " ", s).strip()
    s = QUALITY_SUFFIX_RE.sub("", s).strip()
    return NON_ALNUM_RE.sub(" ", s).strip()


def extract_timezone_offset(name: str) -> Optional[str]:
    """Extract (+2), +5, etc. timezone marker if present (ignores +0 and >+12)."""
    raw = name or ""
    for m in TIMEZONE_TAG_RE.finditer(raw):
        val = int(m.group(1) or m.group(2))
        if 1 <= val <= 12:
            return f"+{val}"
    return None


def strip_timezone_tag(name: str) -> str:
    """Remove (+N) or standalone +N timezone tags from a channel name."""
    cleaned = TIMEZONE_TAG_RE.sub(" ", name or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_display_name(name: str) -> str:
    """Strip noisy [Geo-blocked], [Not 24/7], and (1080p) markers for display."""
    s = BRACKET_TAG_RE.sub("", name or "")
    s = re.sub(r"\(\s*\d{3,4}p\s*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    return s or name.strip()


def slugify(text: str) -> str:
    """Convert any Russian/Latin text into a clean ASCII slug."""
    low = (text or "").lower()
    out = []
    for ch in low:
        if ch in CYRILLIC_MAP:
            out.append(CYRILLIC_MAP[ch])
        else:
            out.append(ch)
    ascii_ish = "".join(out)
    slug = SLUG_NON_ALNUM_RE.sub("-", ascii_ish).strip("-")
    return slug or "channel"


def map_group_to_category(group_title: str) -> str:
    """Map iptv-org English group-title values to Turkish UI categories."""
    g = (group_title or "").lower()
    if any(k in g for k in ("news", "business", "legislative")):
        return "Haber"
    if any(k in g for k in ("sport", "auto", "outdoor")):
        return "Spor"
    if any(k in g for k in ("movie", "series", "classic", "comedy")):
        return "Film/Dizi"
    if any(k in g for k in ("documentary", "science", "education", "nature", "travel", "history")):
        return "Belgesel"
    if any(k in g for k in ("culture", "music", "art", "religious")):
        return "Kültür/Müzik"
    if any(k in g for k in ("kids", "animation", "family")):
        return "Çocuk"
    return "Genel"


def build_alias_index(priority_channels: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for item in priority_channels:
        item_country = (item.get("country") or "RU").upper()
        names = [item.get("display_name", "")] + list(item.get("aliases") or [])
        for raw_alias in names:
            norm = normalize_channel_name(raw_alias)
            key = (item_country, norm)
            if norm and key not in index:
                index[key] = item
    return index


def _is_excluded_host(url: str, excluded_hosts: set[str]) -> bool:
    if not excluded_hosts:
        return False
    host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(host == blocked or host.endswith(f".{blocked}") for blocked in excluded_hosts)


def _is_excluded_tvg_country(tvg_id: str, excluded_tvg_countries: set[str]) -> bool:
    if not excluded_tvg_countries or not tvg_id:
        return False
    low = tvg_id.strip().lower()
    return any(f".{cc}@" in low or low.endswith(f".{cc}") for cc in excluded_tvg_countries)


def _is_excluded_group_for_country(
    group_title: str,
    country: str,
    excluded_groups_by_country: dict[str, set[str]],
) -> bool:
    blocked_groups = excluded_groups_by_country.get(country)
    if not blocked_groups or not group_title:
        return False
    tokens = {tok.strip().lower() for tok in group_title.split(";") if tok.strip()}
    return any(tok in blocked_groups for tok in tokens)


def _is_excluded_name_for_country(
    name: str,
    country: str,
    excluded_patterns_by_country: dict[str, list[re.Pattern[str]]],
) -> bool:
    patterns = excluded_patterns_by_country.get(country)
    if not patterns or not name:
        return False
    return any(pat.search(name) for pat in patterns)


def group_entries(
    entries: list[RawM3UEntry],
    priority_channels: list[dict[str, Any]],
    *,
    priority_only: bool = False,
    include_extra: bool = True,
    excluded_channels: Optional[set[str]] = None,
    excluded_hosts: Optional[set[str]] = None,
    excluded_tvg_countries: Optional[set[str]] = None,
    excluded_groups_by_country: Optional[dict[str, list[str]]] = None,
    excluded_name_patterns_by_country: Optional[dict[str, list[str]]] = None,
    priority_only_countries: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """Group catalog entries into logical channels with deduplicated candidate URLs."""
    alias_index = build_alias_index(priority_channels)
    grouped: dict[str, dict[str, Any]] = {}
    seen_urls: set[str] = set()
    excl_ch = {c.strip().lower() for c in (excluded_channels or set()) if c.strip()}
    excl_hosts = {h.strip().lower().rstrip(".") for h in (excluded_hosts or set()) if h.strip()}
    excl_tvg_cc = {cc.strip().lower().lstrip(".") for cc in (excluded_tvg_countries or set()) if cc.strip()}
    prio_only_cc = {c.strip().upper() for c in (priority_only_countries or set()) if c.strip()}
    excl_groups_map: dict[str, set[str]] = {
        cc.strip().upper(): {g.strip().lower() for g in (groups or []) if g.strip()}
        for cc, groups in (excluded_groups_by_country or {}).items()
    }
    excl_patterns_map: dict[str, list[re.Pattern[str]]] = {
        cc.strip().upper(): [re.compile(p, re.IGNORECASE) for p in (pats or []) if p.strip()]
        for cc, pats in (excluded_name_patterns_by_country or {}).items()
    }

    for entry in entries:
        url = entry.url.strip()
        if not url or url in seen_urls:
            continue
        if _is_excluded_host(url, excl_hosts):
            continue
        if _is_excluded_tvg_country(entry.tvg_id, excl_tvg_cc):
            continue

        entry_country = (entry.country or "RU").upper()
        if _is_excluded_group_for_country(entry.group_title, entry_country, excl_groups_map):
            continue
        if _is_excluded_name_for_country(entry.name, entry_country, excl_patterns_map):
            continue

        tz_offset = extract_timezone_offset(entry.name)
        base_name = strip_timezone_tag(entry.name) if tz_offset else entry.name
        norm = normalize_channel_name(base_name)
        matched = alias_index.get((entry_country, norm))
        is_tz_variant = tz_offset is not None

        if matched is not None:
            channel_id = matched["key"]
            display_name = matched["display_name"]
            category = matched["category"]
            country = (matched.get("country") or entry.country or "RU").upper()
            is_priority = True
            priority_rank = int(matched.get("priority", 999))
        else:
            if priority_only or not include_extra or entry_country in prio_only_cc:
                continue
            cleaned_base = clean_display_name(base_name)
            base_slug = slugify(cleaned_base)
            country = (entry.country or "RU").upper()
            # If base channel exists (or will exist), attach +N variant to its pool
            if is_tz_variant and base_slug in grouped:
                channel_id = base_slug
                display_name = grouped[base_slug]["display_name"]
                category = grouped[base_slug]["category"]
                country = grouped[base_slug]["country"]
                is_priority = grouped[base_slug]["is_priority"]
                priority_rank = grouped[base_slug]["priority_rank"]
            elif is_tz_variant:
                channel_id = base_slug
                display_name = cleaned_base
                category = map_group_to_category(entry.group_title)
                is_priority = False
                priority_rank = 1000
            else:
                channel_id = base_slug
                display_name = cleaned_base
                category = map_group_to_category(entry.group_title)
                is_priority = False
                priority_rank = 1000

        if channel_id.lower() in excl_ch:
            continue

        seen_urls.add(url)
        if channel_id not in grouped:
            grouped[channel_id] = {
                "id": channel_id,
                "display_name": display_name,
                "category": category,
                "country": country,
                "is_priority": is_priority,
                "priority_rank": priority_rank,
                "tvg_id": entry.tvg_id,
                "tvg_logo": entry.tvg_logo,
                "group_title_raw": entry.group_title,
                "candidates": [],
            }
        else:
            ch = grouped[channel_id]
            if not ch["tvg_logo"] and entry.tvg_logo:
                ch["tvg_logo"] = entry.tvg_logo
            if not ch["tvg_id"] and entry.tvg_id:
                ch["tvg_id"] = entry.tvg_id

        grouped[channel_id]["candidates"].append(
            {
                "url": url,
                "source_id": entry.source_id,
                "raw_name": entry.name,
                "title_resolution_hint": entry.title_resolution_hint,
                "title_geo_blocked_hint": entry.title_geo_blocked_hint,
                "is_timezone_variant": is_tz_variant,
                "timezone_offset": tz_offset,
            }
        )

    channels = list(grouped.values())
    channels.sort(key=lambda c: (0 if c["is_priority"] else 1, c["priority_rank"], c["display_name"].lower()))
    return channels


def _classify_fetch_error(error: str, status_code: int) -> str:
    if status_code in (403, 451) or error == "geo_blocked":
        return "geo_blocked"
    if error == "timeout":
        return "timeout"
    if error == "ssrf_blocked":
        return "blocked_ssrf"
    if error == "invalid_m3u":
        return "invalid_m3u"
    return "offline"


def _is_raw_ip_host(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip()
        if not host:
            return False
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _evaluate_modernity(
    *,
    status: str,
    segment_verified: bool,
    video_codec: str,
    audio_codec: str,
    has_separate_audio: bool,
    has_mp4a_codec: bool,
    has_codecs_attr: bool,
    is_master: bool,
    variant_count: int,
    min_variant_kbps: int,
    max_variant_kbps: int,
    target_duration: int,
    segment_size_bytes: int,
    segment_ttfb_ms: int,
    segment_latency_ms: int,
    throughput_kbps: int,
    final_url: str,
    height: int = 0,
    country: str = "RU",
) -> tuple[bool, str, int, list[str]]:
    """Classify a probed source as modern Smart-TV-ready (Grade A/B) or legacy/slow (Grade C)."""
    flags: list[str] = []
    if status != "online":
        return False, "C", 0, flags

    eff_audio = audio_codec
    if eff_audio == "unknown" and (has_separate_audio or has_mp4a_codec):
        eff_audio = "aac"

    if eff_audio == "mp2" or video_codec == "mpeg2":
        flags.append("legacy_audio")
    if not segment_verified:
        flags.append("unverified_segment")

    if variant_count <= 1 and segment_size_bytes > int(5.8 * 1024 * 1024):
        flags.append("heavy_single_stream")

    required_kbps = 0
    if variant_count >= 2 and min_variant_kbps > 0:
        required_kbps = min_variant_kbps
    elif max_variant_kbps > 0:
        required_kbps = max_variant_kbps
    elif segment_size_bytes > 0:
        required_kbps = int((segment_size_bytes * 8) / max(target_duration, 4) / 1000)

    is_raw_ip = _is_raw_ip_host(final_url)
    is_az_domain = (country or "RU").upper() == "AZ" and not is_raw_ip
    ttfb_limit = 1800 if is_az_domain else 1500
    lat_limit = 2500 if is_az_domain else 2000
    speed_factor = 0.55 if is_az_domain else 1.15

    slow = False
    if segment_ttfb_ms > ttfb_limit or segment_latency_ms > lat_limit:
        slow = True
    elif throughput_kbps > 0 and required_kbps > 0 and throughput_kbps < int(required_kbps * speed_factor):
        slow = True
    elif is_raw_ip and (0 < throughput_kbps < 2500 or segment_ttfb_ms > 380):
        slow = True
    if slow:
        flags.append("slow_source")

    if is_master and not has_codecs_attr:
        flags.append("missing_codecs_tag")
        if height == 0:
            flags.append("incomplete_master")

    if 0 < segment_size_bytes < 180_000 and target_duration >= 3:
        flags.append("static_or_frozen")

    blocking = {
        "legacy_audio",
        "heavy_single_stream",
        "slow_source",
        "unverified_segment",
        "incomplete_master",
        "static_or_frozen",
    }
    tv_ready = not any(f in blocking for f in flags)

    score = 50
    if eff_audio == "aac":
        score += 20
    elif eff_audio == "mp2":
        score -= 40
    if variant_count >= 2:
        score += 12
    if is_master and has_codecs_attr:
        score += 5
    if not is_raw_ip:
        score += 6
    if segment_size_bytes > 0 and segment_size_bytes <= int(3.5 * 1024 * 1024):
        score += 7
    elif segment_size_bytes > int(5.5 * 1024 * 1024):
        score -= 8
    if throughput_kbps >= 6000:
        score += 8
    elif throughput_kbps >= 3000:
        score += 4
    elif 0 < throughput_kbps < 1500:
        score -= 12
    if segment_ttfb_ms > 0 and segment_ttfb_ms <= 200:
        score += 5
    elif segment_ttfb_ms > 800:
        score -= 8
    if "slow_source" in flags:
        score -= 25
    if "heavy_single_stream" in flags:
        score -= 20
    if "unverified_segment" in flags:
        score -= 30
    score = max(0, min(100, score))

    if tv_ready and score >= 80:
        grade = "A"
    elif tv_ready:
        grade = "B"
    else:
        grade = "C"

    return tv_ready, grade, score, flags


async def probe_candidate(
    client: httpx.AsyncClient,
    candidate: dict[str, Any],
    *,
    timeout: float,
    dns_cache: dict[str, tuple[bool, str]],
    country: str = "RU",
) -> dict[str, Any]:
    """Probe one stream URL: playlist -> best/starter variant -> 64 KB segment codec & speed probe."""
    started = time.monotonic()
    url = candidate["url"]
    hint_height = int(candidate.get("title_resolution_hint") or 0)

    def _result(
        *,
        status: str,
        http_status: int = 0,
        stage: str = "playlist",
        error: str = "",
        width: int = 0,
        height: int = 0,
        bandwidth: int = 0,
        resolution_source: str = "unknown",
        final_url: str = url,
        segment_verified: bool = False,
        latency_ms: Optional[int] = None,
        video_codec: str = "unknown",
        audio_codec: str = "unknown",
        has_separate_audio: bool = False,
        has_mp4a_codec: bool = False,
        has_codecs_attr: bool = False,
        is_master: bool = False,
        variant_count: int = 0,
        min_variant_kbps: int = 0,
        max_variant_kbps: int = 0,
        target_duration: int = 6,
        segment_size_bytes: int = 0,
        segment_ttfb_ms: int = 0,
        segment_latency_ms: int = 0,
        throughput_kbps: int = 0,
    ) -> dict[str, Any]:
        total_ms = latency_ms if latency_ms is not None else int((time.monotonic() - started) * 1000)
        eff_audio = audio_codec
        if eff_audio == "unknown" and (has_separate_audio or has_mp4a_codec):
            eff_audio = "aac"
        tv_ready, tv_grade, tv_score, quality_flags = _evaluate_modernity(
            status=status,
            segment_verified=segment_verified,
            video_codec=video_codec,
            audio_codec=eff_audio,
            has_separate_audio=has_separate_audio,
            has_mp4a_codec=has_mp4a_codec,
            has_codecs_attr=has_codecs_attr,
            is_master=is_master,
            variant_count=variant_count,
            min_variant_kbps=min_variant_kbps,
            max_variant_kbps=max_variant_kbps,
            target_duration=target_duration,
            segment_size_bytes=segment_size_bytes,
            segment_ttfb_ms=segment_ttfb_ms,
            segment_latency_ms=segment_latency_ms,
            throughput_kbps=throughput_kbps,
            final_url=final_url or url,
            height=height,
            country=country,
        )
        return {
            "url": url,
            "final_url": final_url or url,
            "source_id": candidate.get("source_id", ""),
            "raw_name": candidate.get("raw_name", ""),
            "status": status,
            "http_status": http_status,
            "stage": stage,
            "error": error,
            "width": width,
            "height": height,
            "bandwidth": bandwidth,
            "resolution_label": height_to_label(height),
            "resolution_source": resolution_source,
            "latency_ms": total_ms,
            "segment_verified": segment_verified,
            "video_codec": video_codec,
            "audio_codec": eff_audio,
            "variant_count": variant_count,
            "throughput_kbps": throughput_kbps,
            "segment_size_bytes": segment_size_bytes,
            "segment_size_mb": round(segment_size_bytes / (1024 * 1024), 2) if segment_size_bytes > 0 else 0.0,
            "segment_ttfb_ms": segment_ttfb_ms,
            "tv_ready": tv_ready,
            "tv_grade": tv_grade,
            "tv_score": tv_score,
            "quality_flags": quality_flags,
            "is_timezone_variant": bool(candidate.get("is_timezone_variant", False)),
            "timezone_offset": candidate.get("timezone_offset"),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    # 1. Fetch master or media playlist (strict 4.5s timeout, 128 KB cap, SSRF guard, #EXTM3U required)
    pl = await safe_fetch_m3u_text(
        client,
        url,
        max_bytes=MAX_PLAYLIST_BYTES,
        timeout=timeout,
        dns_cache=dns_cache,
    )
    if not pl.ok:
        return _result(
            status=_classify_fetch_error(pl.error, pl.status_code),
            http_status=pl.status_code,
            stage="playlist",
            error=pl.error,
            height=hint_height,
            resolution_source="title_hint" if hint_height else "unknown",
            final_url=pl.final_url,
            latency_ms=pl.latency_ms,
        )

    analysis = parse_hls_playlist(pl.text, pl.final_url)
    if not analysis.is_valid:
        return _result(
            status="invalid_m3u",
            http_status=pl.status_code,
            stage="playlist",
            error="invalid_m3u",
            final_url=pl.final_url,
            latency_ms=pl.latency_ms,
        )

    # 2. If master playlist, keep top resolution metadata while probing a starter rung for TV startup speed
    if analysis.is_master and analysis.variants:
        top_variant = analysis.variants[0]
        v_count = len(analysis.variants)
        positive_bws = [v.bandwidth // 1000 for v in analysis.variants if v.bandwidth > 0]
        min_bw_kbps = min(positive_bws) if positive_bws else 0
        max_bw_kbps = max(positive_bws) if positive_bws else 0

        # Choose fast starter rung (highest resolution variant <= 4.5 Mbps, or lowest variant)
        if v_count >= 2:
            starter_candidates = [v for v in analysis.variants if 0 < v.bandwidth <= 4_500_000]
            starter = starter_candidates[0] if starter_candidates else analysis.variants[-1]
            probe_order = [starter]
            if top_variant.url != starter.url:
                probe_order.append(top_variant)
        else:
            probe_order = analysis.variants[:2]

        last_failure: Optional[dict[str, Any]] = None
        for variant in probe_order:
            var_pl = await safe_fetch_m3u_text(
                client,
                variant.url,
                max_bytes=MAX_PLAYLIST_BYTES,
                timeout=timeout,
                dns_cache=dns_cache,
            )
            if not var_pl.ok:
                last_failure = _result(
                    status=_classify_fetch_error(var_pl.error, var_pl.status_code),
                    http_status=var_pl.status_code,
                    stage="variant",
                    error=var_pl.error,
                    width=top_variant.width,
                    height=top_variant.height,
                    bandwidth=top_variant.bandwidth,
                    resolution_source="manifest" if top_variant.height else "unknown",
                    final_url=pl.final_url,
                    is_master=True,
                    variant_count=v_count,
                )
                continue

            var_analysis = parse_hls_playlist(var_pl.text, var_pl.final_url)
            seg_url = var_analysis.first_segment_url or var_analysis.init_map_url
            if seg_url:
                seg_res = await safe_probe_segment(
                    client,
                    seg_url,
                    timeout=timeout,
                    dns_cache=dns_cache,
                )
                if not seg_res.ok:
                    last_failure = _result(
                        status=_classify_fetch_error(seg_res.error, seg_res.status_code),
                        http_status=seg_res.status_code,
                        stage="segment",
                        error=seg_res.error,
                        width=top_variant.width,
                        height=top_variant.height,
                        bandwidth=top_variant.bandwidth,
                        resolution_source="manifest" if top_variant.height else "unknown",
                        final_url=pl.final_url,
                        is_master=True,
                        variant_count=v_count,
                    )
                    continue
                return _result(
                    status="online",
                    http_status=seg_res.status_code,
                    stage="segment",
                    error="",
                    width=top_variant.width,
                    height=top_variant.height,
                    bandwidth=top_variant.bandwidth,
                    resolution_source="manifest" if top_variant.height else ("title_hint" if hint_height else "unknown"),
                    final_url=pl.final_url,
                    segment_verified=True,
                    latency_ms=pl.latency_ms,
                    video_codec=seg_res.video_codec,
                    audio_codec=seg_res.audio_codec,
                    has_separate_audio=analysis.has_separate_audio,
                    has_mp4a_codec=analysis.has_mp4a_codec,
                    has_codecs_attr=analysis.has_codecs_attr,
                    is_master=True,
                    variant_count=v_count,
                    min_variant_kbps=min_bw_kbps,
                    max_variant_kbps=max_bw_kbps,
                    target_duration=var_analysis.target_duration,
                    segment_size_bytes=seg_res.segment_size_bytes,
                    segment_ttfb_ms=seg_res.ttfb_ms,
                    segment_latency_ms=seg_res.latency_ms,
                    throughput_kbps=seg_res.throughput_kbps,
                )

            return _result(
                status="online",
                http_status=var_pl.status_code,
                stage="variant",
                error="no_segment_url",
                width=top_variant.width,
                height=top_variant.height,
                bandwidth=top_variant.bandwidth,
                resolution_source="manifest" if top_variant.height else ("title_hint" if hint_height else "unknown"),
                final_url=pl.final_url,
                segment_verified=False,
                latency_ms=pl.latency_ms,
                has_separate_audio=analysis.has_separate_audio,
                has_mp4a_codec=analysis.has_mp4a_codec,
                has_codecs_attr=analysis.has_codecs_attr,
                is_master=True,
                variant_count=v_count,
                min_variant_kbps=min_bw_kbps,
                max_variant_kbps=max_bw_kbps,
                target_duration=var_analysis.target_duration,
            )

        if last_failure is not None:
            return last_failure

    # 3. Direct media playlist: verify first segment with 64 KB codec/speed probe
    seg_url = analysis.first_segment_url or analysis.init_map_url
    height = hint_height
    res_source = "title_hint" if hint_height else "unknown"
    if seg_url:
        seg_res = await safe_probe_segment(
            client,
            seg_url,
            timeout=timeout,
            dns_cache=dns_cache,
        )
        if not seg_res.ok:
            return _result(
                status=_classify_fetch_error(seg_res.error, seg_res.status_code),
                http_status=seg_res.status_code,
                stage="segment",
                error=seg_res.error,
                height=height,
                resolution_source=res_source,
                final_url=pl.final_url,
            )
        return _result(
            status="online",
            http_status=seg_res.status_code,
            stage="segment",
            error="",
            height=height,
            resolution_source=res_source,
            final_url=pl.final_url,
            segment_verified=True,
            latency_ms=pl.latency_ms,
            video_codec=seg_res.video_codec,
            audio_codec=seg_res.audio_codec,
            target_duration=analysis.target_duration,
            segment_size_bytes=seg_res.segment_size_bytes,
            segment_ttfb_ms=seg_res.ttfb_ms,
            segment_latency_ms=seg_res.latency_ms,
            throughput_kbps=seg_res.throughput_kbps,
            variant_count=1,
        )

    return _result(
        status="online",
        http_status=pl.status_code,
        stage="playlist",
        error="no_segment_url",
        height=height,
        resolution_source=res_source,
        final_url=pl.final_url,
        segment_verified=False,
        latency_ms=pl.latency_ms,
        variant_count=1,
    )


def _source_sort_key(src: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
    status = src.get("status")
    if status == "online":
        rank = 0
    elif status == "geo_blocked":
        rank = 1
    elif status == "timeout":
        rank = 2
    else:
        rank = 3
    not_ready_penalty = 0 if src.get("tv_ready", False) else 1
    tz_penalty = 1 if src.get("is_timezone_variant", False) else 0
    return (
        rank,
        not_ready_penalty,
        tz_penalty,
        -int(src.get("tv_score") or 0),
        -int(src.get("height") or 0),
        int(src.get("latency_ms") or 999999),
    )


def finalize_channel_record(base: dict[str, Any], probed_sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Rank probed sources for a channel and determine overall channel status and TV readiness."""
    ranked = sorted(probed_sources, key=_source_sort_key)
    online_sources = [s for s in ranked if s.get("status") == "online"]
    geo_sources = [s for s in ranked if s.get("status") == "geo_blocked"]
    has_main_source = any(not s.get("is_timezone_variant", False) for s in ranked)

    if online_sources:
        overall_status = "online"
        primary = online_sources[0]
        active_index = 0
    elif geo_sources:
        overall_status = "geo_blocked"
        primary = geo_sources[0]
        active_index = 0
    else:
        overall_status = "offline"
        primary = ranked[0] if ranked else {}
        active_index = 0

    using_tz_fallback = bool(primary.get("is_timezone_variant", False))
    active_tz_offset = primary.get("timezone_offset") if using_tz_fallback else None
    is_tz_only_channel = (not has_main_source) and not base["is_priority"]

    return {
        "id": base["id"],
        "display_name": base["display_name"],
        "category": base["category"],
        "country": (base.get("country") or "RU").upper(),
        "is_priority": base["is_priority"],
        "priority_rank": base["priority_rank"],
        "tvg_id": base.get("tvg_id", ""),
        "tvg_logo": base.get("tvg_logo", ""),
        "status": overall_status,
        "resolution_label": primary.get("resolution_label", "Unknown"),
        "height": int(primary.get("height") or 0),
        "bandwidth": int(primary.get("bandwidth") or 0),
        "resolution_source": primary.get("resolution_source", "unknown"),
        "latency_ms": int(primary.get("latency_ms") or 0),
        "http_status": int(primary.get("http_status") or 0),
        "stage": primary.get("stage", ""),
        "error": primary.get("error", ""),
        "video_codec": primary.get("video_codec", "unknown"),
        "audio_codec": primary.get("audio_codec", "unknown"),
        "throughput_kbps": int(primary.get("throughput_kbps") or 0),
        "segment_size_mb": float(primary.get("segment_size_mb") or 0.0),
        "segment_ttfb_ms": int(primary.get("segment_ttfb_ms") or 0),
        "tv_ready": bool(primary.get("tv_ready", False)),
        "tv_grade": primary.get("tv_grade", "C"),
        "tv_score": int(primary.get("tv_score") or 0),
        "quality_flags": list(primary.get("quality_flags") or []),
        "active_source_index": active_index,
        "online_source_count": len(online_sources),
        "backup_count": max(0, len(online_sources) - 1),
        "is_timezone_variant": is_tz_only_channel,
        "using_timezone_fallback": using_tz_fallback,
        "active_timezone_offset": active_tz_offset,
        "sources": ranked,
    }


def _compute_summary(channels: list[dict[str, Any]], raw_entries_count: int, duration_sec: float) -> dict[str, Any]:
    online = [c for c in channels if c["status"] == "online"]
    tv_ready = [c for c in online if c.get("tv_ready")]
    filtered_legacy = [c for c in online if not c.get("tv_ready")]
    geo = [c for c in channels if c["status"] == "geo_blocked"]
    offline = [c for c in channels if c["status"] == "offline"]
    priority = [c for c in channels if c["is_priority"]]
    priority_online = [c for c in priority if c["status"] == "online"]

    res_counts: dict[str, int] = {}
    for ch in online:
        lbl = ch.get("resolution_label") or "Unknown"
        res_counts[lbl] = res_counts.get(lbl, 0) + 1

    country_counts: dict[str, dict[str, int]] = {}
    for ch in channels:
        cc = (ch.get("country") or "RU").upper()
        bucket = country_counts.setdefault(cc, {"total": 0, "online": 0, "tv_ready": 0, "geo_blocked": 0, "offline": 0})
        bucket["total"] += 1
        st = ch.get("status")
        if st == "online":
            bucket["online"] += 1
            if ch.get("tv_ready"):
                bucket["tv_ready"] += 1
        elif st == "geo_blocked":
            bucket["geo_blocked"] += 1
        else:
            bucket["offline"] += 1

    return {
        "raw_entries_count": raw_entries_count,
        "total_channels": len(channels),
        "online_count": len(online),
        "tv_ready_count": len(tv_ready),
        "filtered_legacy_count": len(filtered_legacy),
        "geo_blocked_count": len(geo),
        "offline_count": len(offline),
        "priority_total": len(priority),
        "priority_online": len(priority_online),
        "resolution_counts": res_counts,
        "country_counts": country_counts,
        "duration_seconds": round(duration_sec, 2),
    }


async def run_scan(
    *,
    concurrency: Optional[int] = None,
    timeout: Optional[float] = None,
    priority_only: bool = False,
    limit: Optional[int] = None,
    channel_id_filter: Optional[str] = None,
    save: bool = True,
    min_online: int = 0,
    min_tv_ready: int = 0,
) -> dict[str, Any]:
    """Run a full (or single-channel) live scan and persist state.json & playlist.m3u."""
    started = time.monotonic()

    sources_cfg = load_json(SOURCES_PATH, {"sources": []})
    ch_cfg = load_json(CHANNELS_CONFIG_PATH, {"settings": {}, "priority_channels": []})
    settings = ch_cfg.get("settings") or {}
    priority_channels = ch_cfg.get("priority_channels") or []

    max_conc = int(concurrency or settings.get("max_concurrency") or 12)
    max_conc = max(1, min(max_conc, 15))
    req_timeout = float(timeout or settings.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    req_timeout = max(1.0, min(req_timeout, DEFAULT_TIMEOUT_SECONDS))
    include_extra = bool(settings.get("include_extra_working_channels", True))
    excluded_channels = set(settings.get("excluded_channels") or [])
    excluded_hosts = set(settings.get("excluded_hosts") or [])
    excluded_tvg_countries = set(settings.get("excluded_tvg_countries") or [])
    excluded_groups_by_country = dict(settings.get("excluded_groups_by_country") or {})
    excluded_name_patterns_by_country = dict(settings.get("excluded_name_patterns_by_country") or {})
    priority_only_countries = set(settings.get("priority_only_countries") or [])

    existing_state = load_json(STATE_PATH, {}) or {}
    existing_favorites = list(existing_state.get("favorites") or [])

    dns_cache: dict[str, tuple[bool, str]] = {}
    all_entries: list[RawM3UEntry] = []
    source_reports: list[dict[str, Any]] = []

    headers = {"User-Agent": USER_AGENT}
    limits = httpx.Limits(max_connections=max_conc * 2, max_keepalive_connections=max_conc)

    async with httpx.AsyncClient(verify=True, follow_redirects=False, headers=headers, limits=limits) as client:
        for src in sources_cfg.get("sources") or []:
            if not src.get("enabled", True):
                continue
            src_id = src.get("id", "custom")
            src_url = src.get("url", "").strip()
            if not src_url:
                continue

            fetch = await safe_fetch_m3u_text(
                client,
                src_url,
                max_bytes=MAX_CATALOG_BYTES,
                timeout=max(req_timeout, 8.0),
                dns_cache=dns_cache,
            )
            if fetch.ok:
                parsed = parse_m3u_catalog(fetch.text, source_id=src_id, country=src.get("country", "RU"))
                all_entries.extend(parsed)
                source_reports.append(
                    {
                        "id": src_id,
                        "url": src_url,
                        "ok": True,
                        "status_code": fetch.status_code,
                        "entries_count": len(parsed),
                        "bytes_read": fetch.bytes_read,
                    }
                )
            else:
                source_reports.append(
                    {
                        "id": src_id,
                        "url": src_url,
                        "ok": False,
                        "status_code": fetch.status_code,
                        "error": fetch.error,
                        "entries_count": 0,
                    }
                )

        channels_to_scan = group_entries(
            all_entries,
            priority_channels,
            priority_only=priority_only,
            include_extra=include_extra,
            excluded_channels=excluded_channels,
            excluded_hosts=excluded_hosts,
            excluded_tvg_countries=excluded_tvg_countries,
            excluded_groups_by_country=excluded_groups_by_country,
            excluded_name_patterns_by_country=excluded_name_patterns_by_country,
            priority_only_countries=priority_only_countries,
        )

        if channel_id_filter:
            channels_to_scan = [c for c in channels_to_scan if c["id"] == channel_id_filter]
        elif limit is not None and limit > 0:
            channels_to_scan = channels_to_scan[:limit]

        sem = asyncio.Semaphore(max_conc)

        async def _probe_with_sem(ch_idx: int, cand: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            async with sem:
                res = await probe_candidate(
                    client,
                    cand,
                    timeout=req_timeout,
                    dns_cache=dns_cache,
                    country=channels_to_scan[ch_idx].get("country", "RU"),
                )
                return ch_idx, res

        tasks = [
            _probe_with_sem(idx, cand)
            for idx, ch in enumerate(channels_to_scan)
            for cand in ch["candidates"]
        ]
        probe_results: list[list[dict[str, Any]]] = [[] for _ in channels_to_scan]
        if tasks:
            for ch_idx, res in await asyncio.gather(*tasks):
                probe_results[ch_idx].append(res)

    scanned_records = [
        finalize_channel_record(ch, probe_results[idx])
        for idx, ch in enumerate(channels_to_scan)
    ]

    # Merge if scanning a single channel
    if channel_id_filter and existing_state.get("channels"):
        merged_map = {c["id"]: c for c in existing_state["channels"]}
        for rec in scanned_records:
            merged_map[rec["id"]] = rec
        final_channels = list(merged_map.values())
    else:
        final_channels = scanned_records

    status_order = {"online": 0, "geo_blocked": 1, "offline": 2}
    final_channels.sort(
        key=lambda c: (
            status_order.get(c["status"], 3),
            0 if c["is_priority"] else 1,
            c["priority_rank"],
            -int(c.get("height") or 0),
            int(c.get("latency_ms") or 999999),
            c["display_name"].lower(),
        )
    )

    duration = time.monotonic() - started
    summary = _compute_summary(final_channels, len(all_entries), duration)

    state = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "scan_duration_seconds": round(duration, 2),
        "sources": source_reports,
        "summary": summary,
        "favorites": existing_favorites,
        "channels": final_channels,
    }

    online_n = int(summary.get("online_count") or 0)
    tv_ready_n = int(summary.get("tv_ready_count") or 0)
    passes_failsafe = (min_online <= 0 or online_n >= min_online) and (min_tv_ready <= 0 or tv_ready_n >= min_tv_ready)

    if save and passes_failsafe:
        curated_limit = int(settings.get("curated_playlist_limit") or 500)
        atomic_write_text(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        curated_text = generate_playlist_m3u(
            final_channels,
            mode="direct",
            scope="curated",
            max_curated=curated_limit,
        )
        all_text = generate_playlist_m3u(
            final_channels,
            mode="direct",
            scope="all",
        )
        atomic_write_text(PLAYLIST_PATH, curated_text)
        atomic_write_text(PLAYLIST_ALL_PATH, all_text)

    return state


def _truncate(text: str, width: int) -> str:
    s = str(text)
    return s if len(s) <= width else s[: width - 1] + "…"


def print_scan_report(state: dict[str, Any], *, max_extra_rows: int = 35) -> None:
    """Print a readable terminal summary of modern TV-ready channels and filtered legacy/slow ones."""
    summary = state.get("summary") or {}
    channels = state.get("channels") or []

    print("\n" + "=" * 98)
    print("TV-PLATFORM MODERN KALİTE & TARAMA ÖZETİ")
    print("=" * 98)
    for src in state.get("sources") or []:
        mark = "OK" if src.get("ok") else f"HATA ({src.get('error') or src.get('status_code')})"
        print(f"Kaynak [{src.get('id')}]: {mark} | {src.get('entries_count', 0)} ham kayıt")

    res_counts = summary.get("resolution_counts") or {}
    res_str = ", ".join(f"{k}: {v}" for k, v in sorted(res_counts.items())) or "yok"
    print(
        f"Toplam: {summary.get('total_channels', 0)} | "
        f"Aktif: {summary.get('online_count', 0)} | "
        f"TV-Hazır (A/B): {summary.get('tv_ready_count', 0)} | "
        f"Ayıklanan Eski/Yavaş: {summary.get('filtered_legacy_count', 0)} | "
        f"Geo-block: {summary.get('geo_blocked_count', 0)} | "
        f"Kapalı: {summary.get('offline_count', 0)}"
    )
    print(f"Çözünürlük dağılımı: {res_str} | Tarama süresi: {summary.get('duration_seconds', 0):.2f} sn")

    curated = select_curated_channels(channels, max_count=500)
    print(f"\n--- TV-HAZIR MODERN HD ANA LİSTE (/tv.m3u, RU + AZ + UK + US) ({len(curated)}) ---")
    header = f"{'#':>3}  {'Ülke':<4} {'Kanal':<25} {'Kategori':<13} {'Not':<4} {'Çözünürlük':<10} {'Ses':<6} {'Hız':>7} {'Boyut':>7}  {'TTFB'}"
    print(header)
    print("-" * len(header))
    for i, ch in enumerate(curated[:50], start=1):
        spd = f"{(ch.get('throughput_kbps') or 0) / 1000:.1f}M" if ch.get("throughput_kbps") else "-"
        sz = f"{ch.get('segment_size_mb', 0):.1f}MB" if ch.get("segment_size_mb") else "-"
        ttfb = f"{ch.get('segment_ttfb_ms', 0)}ms" if ch.get("segment_ttfb_ms") else "-"
        print(
            f"{i:>3}  {(ch.get('country') or 'RU'):<4} "
            f"{_truncate(ch['display_name'], 25):<25} "
            f"{_truncate(ch['category'], 13):<13} "
            f"{ch.get('tv_grade', 'C'):<4} "
            f"{ch.get('resolution_label', 'Unknown'):<10} "
            f"{(ch.get('audio_codec') or '-').upper():<6} "
            f"{spd:>7} {sz:>7}  {ttfb}"
        )

    az_all = [c for c in channels if (c.get("country") or "RU").upper() == "AZ"]
    if az_all:
        print(f"\n--- AZERBAYCAN KANALLARI DETAY ({len(az_all)}) ---")
        for i, ch in enumerate(az_all, start=1):
            st = ch.get("status")
            if st == "online" and ch.get("tv_ready"):
                note = f"TV-Hazır ({ch.get('tv_grade')}) | {(ch.get('audio_codec') or '-').upper()} | {ch.get('resolution_label')} | {(ch.get('throughput_kbps') or 0)/1000:.1f}M | {ch.get('segment_size_mb', 0):.1f}MB"
            elif st == "online":
                note = f"Ayıklanan ({', '.join(ch.get('quality_flags') or [])}) | {(ch.get('audio_codec') or '-').upper()} | {ch.get('segment_size_mb', 0):.1f}MB"
            elif st == "geo_blocked":
                note = f"Geo-block ({ch.get('http_status') or ch.get('stage')})"
            else:
                note = f"Kapalı ({ch.get('error') or ch.get('http_status')})"
            print(f"{i:>3}  {_truncate(ch['display_name'], 26):<26} {_truncate(ch['category'], 13):<13} {note}")

    uk_all = [c for c in channels if (c.get("country") or "RU").upper() == "UK"]
    if uk_all:
        uk_online = [c for c in uk_all if c.get("status") == "online"]
        uk_ready = [c for c in uk_online if c.get("tv_ready")]
        uk_geo = [c for c in uk_all if c.get("status") == "geo_blocked"]
        print(
            f"\n--- İNGİLTERE (UK) KANALLARI DETAY "
            f"(Toplam: {len(uk_all)} | Aktif: {len(uk_online)} | TV-Hazır: {len(uk_ready)} | Geo-block: {len(uk_geo)}) ---"
        )
        shown_uk = sorted(
            uk_online,
            key=lambda c: (0 if c.get("tv_ready") else 1, 0 if c.get("is_priority") else 1, int(c.get("priority_rank") or 999), -int(c.get("height") or 0), int(c.get("latency_ms") or 999999)),
        )
        for i, ch in enumerate(shown_uk, start=1):
            if ch.get("tv_ready"):
                note = f"TV-Hazır ({ch.get('tv_grade')}) | {(ch.get('audio_codec') or '-').upper()} | {ch.get('resolution_label')} | {(ch.get('throughput_kbps') or 0)/1000:.1f}M | {ch.get('segment_size_mb', 0):.1f}MB"
            else:
                note = f"Ayıklanan ({', '.join(ch.get('quality_flags') or [])}) | {(ch.get('audio_codec') or '-').upper()} | {ch.get('resolution_label')} | {ch.get('segment_size_mb', 0):.1f}MB"
            print(f"{i:>3}  {_truncate(ch['display_name'], 28):<28} {_truncate(ch['category'], 13):<13} {note}")

    us_all = [c for c in channels if (c.get("country") or "RU").upper() == "US"]
    if us_all:
        us_online = [c for c in us_all if c.get("status") == "online"]
        us_ready = [c for c in us_online if c.get("tv_ready")]
        us_geo = [c for c in us_all if c.get("status") == "geo_blocked"]
        print(
            f"\n--- AMERİKA (US) KANALLARI DETAY "
            f"(Toplam: {len(us_all)} | Aktif: {len(us_online)} | TV-Hazır: {len(us_ready)} | Geo-block: {len(us_geo)}) ---"
        )
        shown_us = sorted(
            us_online,
            key=lambda c: (0 if c.get("tv_ready") else 1, 0 if c.get("is_priority") else 1, int(c.get("priority_rank") or 999), -int(c.get("height") or 0), int(c.get("latency_ms") or 999999)),
        )
        for i, ch in enumerate(shown_us, start=1):
            if ch.get("tv_ready"):
                note = f"TV-Hazır ({ch.get('tv_grade')}) | {(ch.get('audio_codec') or '-').upper()} | {ch.get('resolution_label')} | {(ch.get('throughput_kbps') or 0)/1000:.1f}M | {ch.get('segment_size_mb', 0):.1f}MB"
            else:
                note = f"Ayıklanan ({', '.join(ch.get('quality_flags') or [])}) | {(ch.get('audio_codec') or '-').upper()} | {ch.get('resolution_label')} | {ch.get('segment_size_mb', 0):.1f}MB"
            print(f"{i:>3}  {_truncate(ch['display_name'], 28):<28} {_truncate(ch['category'], 13):<13} {note}")

    filtered = [c for c in channels if c["status"] == "online" and not c.get("tv_ready", True) and c.get("is_priority")]
    filtered_extra = [c for c in channels if c["status"] == "online" and not c.get("tv_ready", True) and not c.get("is_priority")]
    shown_filtered = filtered + filtered_extra[:15]
    print(f"\n--- OTOMATİK AYIKLANAN ESKİ / YAVAŞ / AĞIR KANALLAR (Öncelikli + ilk 15) ({len(shown_filtered)}) ---")
    if not shown_filtered:
        print("(Kayıt yok)")
    else:
        for i, ch in enumerate(shown_filtered, start=1):
            flags = ", ".join(ch.get("quality_flags") or [])
            print(
                f"{i:>3}  {_truncate(ch['display_name'], 26):<26} "
                f"{_truncate(ch['category'], 13):<13} "
                f"{(ch.get('audio_codec') or '-').upper():<6} "
                f"TTFB={ch.get('segment_ttfb_ms', 0):>4}ms  "
                f"Boyut={ch.get('segment_size_mb', 0):.1f}MB  "
                f"Sebep: {flags}"
            )


def publish_static_site(
    state: dict[str, Any],
    publish_dir: Path,
    *,
    max_curated: int = 500,
) -> None:
    """Write clean direct-mode playlists and a minimal status page for GitHub Pages."""
    publish_dir.mkdir(parents=True, exist_ok=True)
    channels = state.get("channels") or []
    summary = state.get("summary") or {}
    updated_at = state.get("updated_at") or datetime.now(timezone.utc).isoformat()

    atomic_write_text(publish_dir / ".nojekyll", "")
    tv_text = generate_playlist_m3u(channels, mode="direct", scope="curated", max_curated=max_curated)
    tv_az_text = generate_playlist_m3u(channels, mode="direct", scope="curated", max_curated=max_curated, country="AZ")
    tv_ru_text = generate_playlist_m3u(channels, mode="direct", scope="curated", max_curated=max_curated, country="RU")
    tv_uk_text = generate_playlist_m3u(channels, mode="direct", scope="curated", max_curated=max_curated, country="UK")
    tv_us_text = generate_playlist_m3u(channels, mode="direct", scope="curated", max_curated=max_curated, country="US")
    tv_all_text = generate_playlist_m3u(channels, mode="direct", scope="all")

    atomic_write_text(publish_dir / "tv.m3u", tv_text)
    atomic_write_text(publish_dir / "tv-az.m3u", tv_az_text)
    atomic_write_text(publish_dir / "tv-ru.m3u", tv_ru_text)
    atomic_write_text(publish_dir / "tv-uk.m3u", tv_uk_text)
    atomic_write_text(publish_dir / "tv-us.m3u", tv_us_text)
    atomic_write_text(publish_dir / "tv-all.m3u", tv_all_text)

    status_payload = {
        "updated_at": updated_at,
        "summary": summary,
        "counts": {
            "tv_m3u": sum(1 for ln in tv_text.splitlines() if ln.startswith("#EXTINF:")),
            "tv_az_m3u": sum(1 for ln in tv_az_text.splitlines() if ln.startswith("#EXTINF:")),
            "tv_ru_m3u": sum(1 for ln in tv_ru_text.splitlines() if ln.startswith("#EXTINF:")),
            "tv_uk_m3u": sum(1 for ln in tv_uk_text.splitlines() if ln.startswith("#EXTINF:")),
            "tv_us_m3u": sum(1 for ln in tv_us_text.splitlines() if ln.startswith("#EXTINF:")),
            "tv_all_m3u": sum(1 for ln in tv_all_text.splitlines() if ln.startswith("#EXTINF:")),
        },
    }
    atomic_write_text(
        publish_dir / "status.json",
        json.dumps(status_payload, ensure_ascii=False, indent=2) + "\n",
    )

    cc = summary.get("country_counts") or {}
    ru_cc = cc.get("RU") or {}
    az_cc = cc.get("AZ") or {}
    uk_cc = cc.get("UK") or {}
    us_cc = cc.get("US") or {}
    counts = status_payload["counts"]

    html = f"""<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TV-Platform — Güncel M3U Listeleri</title>
  <style>
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0c0f14; color: #e8edf5; }}
    .wrap {{ max-width: 720px; margin: 40px auto; padding: 24px; background: #131822; border: 1px solid #252e40; border-radius: 12px; }}
    h1 {{ margin: 0 0 8px; font-size: 20px; }}
    .muted {{ color: #8b97ad; font-size: 13px; margin-bottom: 20px; }}
    .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-bottom: 20px; }}
    .stat {{ background: #0c0f14; border: 1px solid #252e40; border-radius: 8px; padding: 12px; }}
    .stat b {{ display: block; font-size: 20px; color: #6ee7b7; }}
    .stat span {{ font-size: 12px; color: #8b97ad; }}
    .links {{ display: flex; flex-direction: column; gap: 8px; }}
    a.item {{ display: flex; justify-content: space-between; padding: 12px 14px; background: #1a2130; border: 1px solid #252e40; border-radius: 8px; color: #93c5fd; text-decoration: none; font-weight: 600; }}
    a.item:hover {{ border-color: #3b82f6; }}
    a.item span {{ color: #cbd5e1; font-weight: 400; font-size: 13px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>TV-Platform — Otomatik M3U Listeleri</h1>
    <div class="muted">Son tarama (UTC): {updated_at} · Standart TLS + AAC TV-Hazır filtreli</div>
    <div class="stats">
      <div class="stat"><b>{summary.get("online_count", 0)}</b><span>Toplam Aktif</span></div>
      <div class="stat"><b>{summary.get("tv_ready_count", 0)}</b><span>TV-Hazır (A/B)</span></div>
      <div class="stat"><b>{ru_cc.get("tv_ready", 0)}/{ru_cc.get("online", 0)}</b><span>RU TV-Hazır / Aktif</span></div>
      <div class="stat"><b>{az_cc.get("tv_ready", 0)}/{az_cc.get("online", 0)}</b><span>AZ TV-Hazır / Aktif</span></div>
      <div class="stat"><b>{uk_cc.get("tv_ready", 0)}/{uk_cc.get("online", 0)}</b><span>UK TV-Hazır / Aktif</span></div>
      <div class="stat"><b>{us_cc.get("tv_ready", 0)}/{us_cc.get("online", 0)}</b><span>US TV-Hazır / Aktif</span></div>
    </div>
    <div class="links">
      <a class="item" href="tv.m3u">tv.m3u <span>Karma RU + AZ + UK + US TV-Hazır ({counts["tv_m3u"]} kanal)</span></a>
      <a class="item" href="tv-az.m3u">tv-az.m3u <span>Sadece Azerbaycan TV-Hazır ({counts["tv_az_m3u"]} kanal)</span></a>
      <a class="item" href="tv-ru.m3u">tv-ru.m3u <span>Sadece Rusya TV-Hazır ({counts["tv_ru_m3u"]} kanal)</span></a>
      <a class="item" href="tv-uk.m3u">tv-uk.m3u <span>Sadece İngiltere TV-Hazır ({counts["tv_uk_m3u"]} kanal)</span></a>
      <a class="item" href="tv-us.m3u">tv-us.m3u <span>Sadece Amerika TV-Hazır ({counts["tv_us_m3u"]} kanal)</span></a>
      <a class="item" href="tv-all.m3u">tv-all.m3u <span>Tüm Aktif Kanallar ({counts["tv_all_m3u"]} kanal)</span></a>
    </div>
  </div>
</body>
</html>
"""
    atomic_write_text(publish_dir / "index.html", html)


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe async IPTV M3U scanner and quality analyzer")
    parser.add_argument("--concurrency", type=int, default=12, help="Max concurrent connections (1-15)")
    parser.add_argument("--timeout", type=float, default=4.5, help="Per-check timeout in seconds (max 4.5)")
    parser.add_argument("--priority-only", action="store_true", help="Scan only priority channels from config")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of grouped channels to scan")
    parser.add_argument("--channel-id", type=str, default=None, help="Rescan only a single channel ID")
    parser.add_argument("--publish-dir", type=str, default=None, help="Emit static Pages playlists into directory")
    parser.add_argument("--min-online", type=int, default=0, help="Fail-safe minimum active channel count")
    parser.add_argument("--min-tv-ready", type=int, default=0, help="Fail-safe minimum TV-ready channel count")
    args = parser.parse_args()

    state = asyncio.run(
        run_scan(
            concurrency=args.concurrency,
            timeout=args.timeout,
            priority_only=args.priority_only,
            limit=args.limit,
            channel_id_filter=args.channel_id,
            save=True,
            min_online=args.min_online,
            min_tv_ready=args.min_tv_ready,
        )
    )
    print_scan_report(state)

    summary = state.get("summary") or {}
    online_count = int(summary.get("online_count") or 0)
    tv_ready_count = int(summary.get("tv_ready_count") or 0)

    if args.min_online > 0 and online_count < args.min_online:
        print(
            f"\n[FAIL-SAFE] Aktif kanal sayısı ({online_count}) alt sınırın ({args.min_online}) altında. "
            "Yayın durduruldu; mevcut liste korunuyor.",
            file=sys.stderr,
        )
        sys.exit(2)

    if args.min_tv_ready > 0 and tv_ready_count < args.min_tv_ready:
        print(
            f"\n[FAIL-SAFE] TV-Hazır kanal sayısı ({tv_ready_count}) alt sınırın ({args.min_tv_ready}) altında. "
            "Yayın durduruldu; mevcut liste korunuyor.",
            file=sys.stderr,
        )
        sys.exit(2)

    if args.publish_dir:
        ch_cfg = load_json(CHANNELS_CONFIG_PATH, {}) or {}
        max_curated = int((ch_cfg.get("settings") or {}).get("curated_playlist_limit") or 500)
        publish_static_site(state, Path(args.publish_dir), max_curated=max_curated)
        print(f"\nStatik GitHub Pages çıktısı üretildi: {args.publish_dir}")


if __name__ == "__main__":
    main()
