"""M3U catalog and HLS playlist parser/generator helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin

ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
RES_TITLE_RE = re.compile(r"\((\d{3,4})p\)", re.IGNORECASE)
STREAM_RES_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
STREAM_BW_RE = re.compile(r"(?:AVERAGE-)?BANDWIDTH=(\d+)", re.IGNORECASE)
MAP_URI_RE = re.compile(r'URI="([^"]+)"', re.IGNORECASE)


def height_to_label(height: int) -> str:
    """Convert vertical pixel height into a human-friendly resolution label."""
    if height >= 2160:
        return "4K"
    if height >= 1080:
        return "1080p"
    if height >= 720:
        return "720p"
    if height >= 540:
        return "540p"
    if height >= 480:
        return "480p"
    if height > 0:
        return "SD"
    return "Unknown"


@dataclass(slots=True)
class RawM3UEntry:
    name: str
    url: str
    tvg_id: str = ""
    tvg_logo: str = ""
    group_title: str = ""
    source_id: str = ""
    country: str = "RU"
    title_resolution_hint: int = 0
    title_geo_blocked_hint: bool = False


@dataclass(slots=True)
class HlsVariant:
    url: str
    bandwidth: int = 0
    width: int = 0
    height: int = 0
    resolution_label: str = "Unknown"


@dataclass(slots=True)
class HlsAnalysis:
    is_valid: bool
    is_master: bool = False
    variants: list[HlsVariant] = field(default_factory=list)
    first_segment_url: Optional[str] = None
    init_map_url: Optional[str] = None
    has_separate_audio: bool = False
    has_mp4a_codec: bool = False
    has_codecs_attr: bool = False
    has_independent_segments: bool = False
    target_duration: int = 6


def _split_extinf_header_and_name(line: str) -> tuple[str, str]:
    """Split an #EXTINF line on the first comma outside double quotes."""
    payload = line[8:] if line.startswith("#EXTINF:") else line
    in_quotes = False
    escaped = False
    for idx, ch in enumerate(payload):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if ch == "," and not in_quotes:
            return payload[:idx], payload[idx + 1 :].strip()
    return payload, ""


def parse_m3u_catalog(text: str, source_id: str = "", country: str = "RU") -> list[RawM3UEntry]:
    """Parse a catalog M3U file into RawM3UEntry records."""
    if not text:
        return []
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped.startswith("#EXTM3U"):
        return []

    entries: list[RawM3UEntry] = []
    pending_meta: Optional[tuple[str, dict[str, str]]] = None

    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            header_part, name = _split_extinf_header_and_name(line)
            attrs = {m.group(1).lower(): m.group(2).strip() for m in ATTR_RE.finditer(header_part)}
            pending_meta = (name, attrs)
            continue
        if line.startswith("#"):
            # Ignore #EXTVLCOPT, #EXTGRP, comments, etc.
            continue

        if pending_meta is None:
            continue

        name, attrs = pending_meta
        pending_meta = None
        if not (line.startswith("http://") or line.startswith("https://")):
            continue

        res_match = RES_TITLE_RE.search(name)
        res_hint = int(res_match.group(1)) if res_match else 0
        geo_hint = "[geo-blocked]" in name.lower()

        entries.append(
            RawM3UEntry(
                name=name or attrs.get("tvg-id") or "Unknown Channel",
                url=line,
                tvg_id=attrs.get("tvg-id", ""),
                tvg_logo=attrs.get("tvg-logo", ""),
                group_title=attrs.get("group-title", ""),
                source_id=source_id,
                country=(country or "RU").upper(),
                title_resolution_hint=res_hint,
                title_geo_blocked_hint=geo_hint,
            )
        )

    return entries


def parse_hls_playlist(text: str, base_url: str) -> HlsAnalysis:
    """Analyze an HLS playlist (master or media) and extract variants or first segment."""
    if not text:
        return HlsAnalysis(is_valid=False)
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped.startswith("#EXTM3U"):
        return HlsAnalysis(is_valid=False)

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    variants: list[HlsVariant] = []
    first_segment_url: Optional[str] = None
    init_map_url: Optional[str] = None

    pending_variant: Optional[tuple[int, int, int]] = None
    expect_segment_uri = False
    has_separate_audio = False
    has_mp4a_codec = False
    has_codecs_attr = False
    has_independent_segments = False
    target_duration = 6

    for line in lines:
        if line.startswith("#EXT-X-INDEPENDENT-SEGMENTS"):
            has_independent_segments = True
            continue

        if line.startswith("#EXT-X-TARGETDURATION:"):
            raw_td = line.split(":", 1)[1].strip()
            try:
                target_duration = max(1, int(float(raw_td)))
            except ValueError:
                pass
            continue

        if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line.upper():
            has_separate_audio = True
            continue

        if line.startswith("#EXT-X-STREAM-INF:"):
            upper_line = line.upper()
            if "CODECS=" in upper_line:
                has_codecs_attr = True
            if "MP4A" in upper_line:
                has_mp4a_codec = True
            res_m = STREAM_RES_RE.search(line)
            width = int(res_m.group(1)) if res_m else 0
            height = int(res_m.group(2)) if res_m else 0
            # Pick highest bandwidth attribute found (prefer BANDWIDTH over AVERAGE-BANDWIDTH)
            bw_exact = re.search(r"(?<![A-Z-])BANDWIDTH=(\d+)", line, re.IGNORECASE)
            bw_any = bw_exact or STREAM_BW_RE.search(line)
            bandwidth = int(bw_any.group(1)) if bw_any else 0
            pending_variant = (bandwidth, width, height)
            continue

        if line.startswith("#EXT-X-MAP:") and init_map_url is None:
            map_m = MAP_URI_RE.search(line)
            if map_m:
                init_map_url = urljoin(base_url, map_m.group(1).strip())
            continue

        if line.startswith("#EXTINF:"):
            expect_segment_uri = True
            continue

        if line.startswith("#"):
            continue

        abs_url = urljoin(base_url, line)
        if pending_variant is not None:
            bandwidth, width, height = pending_variant
            pending_variant = None
            variants.append(
                HlsVariant(
                    url=abs_url,
                    bandwidth=bandwidth,
                    width=width,
                    height=height,
                    resolution_label=height_to_label(height),
                )
            )
            continue

        if expect_segment_uri and first_segment_url is None:
            first_segment_url = abs_url
            expect_segment_uri = False

    if variants:
        variants.sort(key=lambda v: (v.height, v.width, v.bandwidth), reverse=True)
        return HlsAnalysis(
            is_valid=True,
            is_master=True,
            variants=variants,
            first_segment_url=first_segment_url,
            init_map_url=init_map_url,
            has_separate_audio=has_separate_audio,
            has_mp4a_codec=has_mp4a_codec,
            has_codecs_attr=has_codecs_attr,
            has_independent_segments=has_independent_segments,
            target_duration=target_duration,
        )

    return HlsAnalysis(
        is_valid=True,
        is_master=False,
        variants=[],
        first_segment_url=first_segment_url,
        init_map_url=init_map_url,
        has_separate_audio=has_separate_audio,
        has_mp4a_codec=has_mp4a_codec,
        has_codecs_attr=has_codecs_attr,
        has_independent_segments=has_independent_segments,
        target_duration=target_duration,
    )


def _escape_m3u_attr(value: str) -> str:
    return (value or "").replace('"', "'").replace("\n", " ").replace("\r", " ").strip()


def select_curated_channels(
    channels: list[dict],
    max_count: int = 350,
    *,
    country: Optional[str] = None,
) -> list[dict]:
    """Select the cleanest modern Smart-TV-ready channels (no MP2 legacy audio, no slow/heavy streams)."""
    want_country = country.upper() if country else None

    eligible = [
        ch
        for ch in channels
        if ch.get("status") == "online"
        and ch.get("tv_ready", True)
        and not ch.get("is_timezone_variant", False)
        and (ch.get("sources") or [])
        and (want_country is None or (ch.get("country") or "RU").upper() == want_country)
    ]

    def _prio_key(c: dict) -> tuple:
        return (
            int(c.get("priority_rank", 999)),
            1 if c.get("using_timezone_fallback") else 0,
            -int(c.get("tv_score") or 0),
            -int(c.get("height") or 0),
            int(c.get("latency_ms") or 999999),
        )

    def _extra_key(c: dict) -> tuple:
        return (
            1 if c.get("using_timezone_fallback") else 0,
            0 if c.get("tv_grade") == "A" else 1,
            -int(c.get("tv_score") or 0),
            0 if int(c.get("height") or 0) >= 1080 else (1 if int(c.get("height") or 0) >= 720 else 2),
            int(c.get("latency_ms") or 999999),
            (c.get("display_name") or "").lower(),
        )

    def _pick_country(pool: list[dict], limit: int) -> list[dict]:
        prio = sorted([c for c in pool if c.get("is_priority")], key=_prio_key)
        ext = sorted([c for c in pool if not c.get("is_priority")], key=_extra_key)
        picked: list[dict] = []
        seen: set[str] = set()
        for ch in prio + ext:
            cid = ch.get("id", "")
            if cid and cid not in seen:
                picked.append(ch)
                seen.add(cid)
            if len(picked) >= limit:
                break
        return picked

    if want_country is not None:
        return _pick_country(eligible, max_count)

    # Combined /tv.m3u: order RU -> AZ -> UK (within max_count), priority channels first within each
    ru_pool = [c for c in eligible if (c.get("country") or "RU").upper() not in ("AZ", "UK")]
    az_pool = [c for c in eligible if (c.get("country") or "RU").upper() == "AZ"]
    uk_pool = [c for c in eligible if (c.get("country") or "RU").upper() == "UK"]
    ru_selected = _pick_country(ru_pool, max_count)
    remaining = max(0, max_count - len(ru_selected))
    az_selected = _pick_country(az_pool, remaining)
    remaining = max(0, remaining - len(az_selected))
    uk_selected = _pick_country(uk_pool, remaining)
    return ru_selected + az_selected + uk_selected


def generate_playlist_m3u(
    channels: list[dict],
    *,
    mode: str = "direct",
    base_url: Optional[str] = None,
    scope: str = "curated",
    max_curated: int = 350,
    country: Optional[str] = None,
) -> str:
    """Generate a clean #EXTM3U playlist containing working channels.

    scope:
      - "curated": clean modern TV-ready HD channels (RU + AZ + UK by default)
      - "all": all currently online channels (deduplicated)
    mode:
      - "direct": active upstream stream URL
      - "redirect": {base_url}/go/{channel_id}.m3u8 (instant failover without reloading list)
      - "proxy": {base_url}/api/proxy/{channel_id}/stream.m3u8 (closed Mac proxy for LG webOS/Smarters)
    country:
      - None: all countries; "RU", "AZ", or "UK": filter to that country
    """
    lines = ["#EXTM3U"]
    clean_base = (base_url or "").rstrip("/")
    want_country = country.upper() if country else None

    if scope == "curated":
        target_channels = select_curated_channels(channels, max_count=max_curated, country=want_country)
    else:
        target_channels = [
            ch
            for ch in channels
            if ch.get("status") == "online"
            and (want_country is None or (ch.get("country") or "RU").upper() == want_country)
        ]

    seen_ids: set[str] = set()
    for ch in target_channels:
        if ch.get("status") != "online":
            continue
        channel_id = ch.get("id", "")
        if not channel_id or channel_id in seen_ids:
            continue

        sources = ch.get("sources") or []
        idx = ch.get("active_source_index", 0)
        if not sources or not (0 <= idx < len(sources)):
            continue
        active = sources[idx]
        if active.get("status") != "online":
            online_alt = next((s for s in sources if s.get("status") == "online"), None)
            if online_alt is None:
                continue
            active = online_alt

        if mode == "proxy" and clean_base:
            stream_url = f"{clean_base}/api/proxy/{channel_id}/stream.m3u8"
        elif mode == "redirect" and clean_base:
            stream_url = f"{clean_base}/go/{channel_id}.m3u8"
        else:
            stream_url = active.get("url", "")
        if not stream_url:
            continue

        seen_ids.add(channel_id)
        tvg_id = _escape_m3u_attr(ch.get("tvg_id", ""))
        tvg_logo = _escape_m3u_attr(ch.get("tvg_logo", ""))
        ch_country = (ch.get("country") or "RU").upper()
        raw_group = ch.get("category", "Genel")
        if ch_country == "AZ":
            group_label = "Azerbaycan"
        elif ch_country == "UK":
            group_label = "İngiltere"
        else:
            group_label = raw_group
        group = _escape_m3u_attr(group_label)
        name = _escape_m3u_attr(ch.get("display_name", channel_id))
        res_label = active.get("resolution_label") or ch.get("resolution_label") or ""
        tz_note = f" ({active.get('timezone_offset')})" if active.get("is_timezone_variant") and active.get("timezone_offset") else ""
        res_note = f" [{res_label}]" if res_label and res_label != "Unknown" else ""
        display_title = f"{name}{tz_note}{res_note}"

        lines.append(
            f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-logo="{tvg_logo}" group-title="{group}",{display_title}'
        )
        lines.append(stream_url)

    return "\n".join(lines) + "\n"
