"""Closed HLS CORS proxy bound strictly to active channel IDs and deterministic short IDs.

Security & stability guarantees:
  - Manifest endpoints accept only active `channel_id` records from server state.
  - Asset endpoints accept only 16-char HMAC-derived allowlisted IDs generated when rewriting
    an active channel's `.m3u8` playlist (bound to `channel_id` + `kind` + 15-min rolling TTL).
  - Every upstream request and redirect hop passes SSRF validation (`validate_public_url`).
  - Playlists stay capped at 128 KB; media segments have a separate 16 MB streaming cap.
  - Transient upstream errors/timeouts/5xx trigger 2 automatic retries on fresh connections,
    and real failure reasons are logged on a single line.
  - Manifests keep a 4-second last-known-good fallback cache to prevent transient drops on TV.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import AsyncIterator, Literal, Optional
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

from app.m3u import parse_hls_playlist
from app.security import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_PLAYLIST_BYTES,
    MAX_PROXY_SEGMENT_BYTES,
    MAX_REDIRECTS,
    SafeFetchResult,
    safe_fetch_m3u_text,
    validate_public_url,
)

logger = logging.getLogger("uvicorn.error")

AssetKind = Literal["playlist", "segment"]

PROXY_USER_AGENT = "Mozilla/5.0 (compatible; TVPlatformScanner/1.0)"
ASSET_TTL_SECONDS = 900  # 15 minutes rolling allowlist
MANIFEST_FALLBACK_TTL_SECONDS = 4.0
FLATTENED_VARIANT_TTL_SECONDS = 300.0
MANIFEST_TIMEOUT_SECONDS = 8.0
SEGMENT_CONNECT_TIMEOUT = 6.0
SEGMENT_READ_TIMEOUT = 15.0
RETRY_BACKOFFS = (0.20, 0.35)
RETRYABLE_HTTP_STATUSES = frozenset({500, 502, 503, 504})

ALLOWED_ASSET_EXTS = (".m3u8", ".ts", ".m4s", ".mp4", ".aac", ".key", ".vtt")
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "*",
    "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
}
RANGE_HEADER_RE = re.compile(r"^bytes=\d*-\d*$")
URI_ATTR_RE = re.compile(r'URI="([^"]+)"', re.IGNORECASE)
SAFE_SEGMENT_CONTENT_TYPES = (
    "video/",
    "audio/",
    "application/octet-stream",
    "application/mp4",
    "binary/octet-stream",
)


@dataclass(slots=True)
class TokenEntry:
    channel_id: str
    url: str
    kind: AssetKind
    expires_at: float


def strip_asset_ext(asset_id_with_ext: str) -> str:
    """Strip an allowed media/playlist extension from a deterministic asset ID."""
    raw = (asset_id_with_ext or "").strip()
    low = raw.lower()
    for ext in ALLOWED_ASSET_EXTS:
        if low.endswith(ext):
            return raw[: -len(ext)]
    return raw


class ProxyTokenStore:
    """In-memory bounded allowlist with deterministic 16-char IDs and short manifest caches."""

    def __init__(self, *, ttl_seconds: int = ASSET_TTL_SECONDS, max_entries: int = 20000) -> None:
        self._secret = secrets.token_bytes(32)
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._entries: OrderedDict[str, TokenEntry] = OrderedDict()
        # (channel_id, cache_key) -> (rewritten_text, saved_monotonic)
        self._manifest_cache: dict[tuple[str, str], tuple[str, float]] = {}
        # (channel_id, master_url) -> (variant_url, expires_monotonic)
        self._flat_variant_cache: dict[tuple[str, str], tuple[str, float]] = {}
        self._dns_cache: dict[str, tuple[bool, str]] = {}
        self._dns_cache_reset_at: float = time.monotonic() + 300.0

    def get_dns_cache(self) -> dict[str, tuple[bool, str]]:
        now = time.monotonic()
        if now >= self._dns_cache_reset_at or len(self._dns_cache) > 500:
            self._dns_cache.clear()
            self._dns_cache_reset_at = now + 300.0
        return self._dns_cache

    def _evict(self, now: float) -> None:
        while self._entries:
            oldest_key, oldest_entry = next(iter(self._entries.items()))
            if oldest_entry.expires_at <= now or len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            else:
                break

    def _make_id(self, channel_id: str, url: str, kind: AssetKind) -> str:
        msg = f"{channel_id}|{kind}|{url}".encode("utf-8")
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:16]

    def issue(self, channel_id: str, url: str, kind: AssetKind = "segment") -> str:
        """Issue or refresh a deterministic 16-char hex ID (no timestamp, no dots)."""
        now = time.time()
        self._evict(now)
        asset_id = self._make_id(channel_id, url, kind)
        exp = now + self._ttl_seconds
        entry = TokenEntry(channel_id=channel_id, url=url, kind=kind, expires_at=exp)
        if asset_id in self._entries:
            self._entries[asset_id] = entry
            self._entries.move_to_end(asset_id)
        else:
            self._entries[asset_id] = entry
            self._evict(now)
        return asset_id

    def resolve(
        self,
        channel_id: str,
        asset_id_with_ext: str,
        *,
        expected_kind: Optional[AssetKind] = None,
    ) -> Optional[TokenEntry]:
        clean_id = strip_asset_ext(asset_id_with_ext)
        if not clean_id or len(clean_id) != 16:
            return None
        entry = self._entries.get(clean_id)
        if entry is None:
            return None
        if entry.channel_id != channel_id or entry.expires_at <= time.time():
            return None
        if expected_kind is not None and entry.kind != expected_kind:
            return None
        return entry

    def save_manifest(self, channel_id: str, cache_key: str, rewritten_text: str) -> None:
        if len(self._manifest_cache) > 500:
            self._manifest_cache.clear()
        self._manifest_cache[(channel_id, cache_key)] = (rewritten_text, time.monotonic())

    def get_fallback_manifest(
        self,
        channel_id: str,
        cache_key: str,
        *,
        max_age: float = MANIFEST_FALLBACK_TTL_SECONDS,
    ) -> Optional[str]:
        item = self._manifest_cache.get((channel_id, cache_key))
        if item is None:
            return None
        text, saved_at = item
        if time.monotonic() - saved_at <= max_age:
            return text
        return None

    def get_flat_variant(self, channel_id: str, master_url: str) -> Optional[str]:
        item = self._flat_variant_cache.get((channel_id, master_url))
        if item is None:
            return None
        variant_url, expires_at = item
        if time.monotonic() < expires_at:
            return variant_url
        self._flat_variant_cache.pop((channel_id, master_url), None)
        return None

    def save_flat_variant(self, channel_id: str, master_url: str, variant_url: str) -> None:
        self._flat_variant_cache[(channel_id, master_url)] = (
            variant_url,
            time.monotonic() + FLATTENED_VARIANT_TTL_SECONDS,
        )

    def clear_flat_variant(self, channel_id: str, master_url: str) -> None:
        self._flat_variant_cache.pop((channel_id, master_url), None)

    def invalidate_channel(self, channel_id: str) -> None:
        to_remove = [aid for aid, entry in self._entries.items() if entry.channel_id == channel_id]
        for aid in to_remove:
            self._entries.pop(aid, None)
        for key in [k for k in self._manifest_cache if k[0] == channel_id]:
            self._manifest_cache.pop(key, None)
        for key in [k for k in self._flat_variant_cache if k[0] == channel_id]:
            self._flat_variant_cache.pop(key, None)


def _guess_kind(url: str, hint: AssetKind = "segment") -> AssetKind:
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8") or path.endswith(".m3u"):
        return "playlist"
    return hint


def _pick_asset_ext(url: str, kind: AssetKind) -> str:
    if kind == "playlist":
        return ".m3u8"
    path = urlparse(url).path.lower()
    for ext in ALLOWED_ASSET_EXTS:
        if ext != ".m3u8" and path.endswith(ext):
            return ext
    return ".ts"


def _is_retryable_fetch_result(res: SafeFetchResult) -> bool:
    if res.ok:
        return False
    if res.status_code in RETRYABLE_HTTP_STATUSES:
        return True
    if res.error == "timeout" or res.error.startswith("network_"):
        return True
    return False


def _short_url(url: str) -> str:
    return url if len(url) <= 110 else url[:107] + "..."


def _new_fresh_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        verify=True,
        follow_redirects=False,
        headers={"User-Agent": PROXY_USER_AGENT, "Connection": "close"},
    )


async def _fetch_m3u_with_retry(
    client: httpx.AsyncClient,
    channel_id: str,
    url: str,
    store: ProxyTokenStore,
    *,
    kind: str = "playlist",
) -> SafeFetchResult:
    """Fetch an M3U8 playlist with 1 initial try + 2 fresh-connection retries on transient failure."""
    total_attempts = 1 + len(RETRY_BACKOFFS)
    dns_cache = store.get_dns_cache()
    last_res = SafeFetchResult(ok=False, final_url=url, error="unknown")

    for attempt in range(total_attempts):
        if attempt == 0:
            res = await safe_fetch_m3u_text(
                client,
                url,
                max_bytes=MAX_PLAYLIST_BYTES,
                timeout=max(DEFAULT_TIMEOUT_SECONDS, MANIFEST_TIMEOUT_SECONDS),
                dns_cache=dns_cache,
            )
        else:
            async with _new_fresh_client() as fresh_client:
                res = await safe_fetch_m3u_text(
                    fresh_client,
                    url,
                    max_bytes=MAX_PLAYLIST_BYTES,
                    timeout=max(DEFAULT_TIMEOUT_SECONDS, MANIFEST_TIMEOUT_SECONDS),
                    dns_cache=dns_cache,
                )

        if res.ok:
            return res

        last_res = res
        if not _is_retryable_fetch_result(res) or attempt == total_attempts - 1:
            break

        reason = res.error or f"http_{res.status_code}"
        logger.warning(
            "[PROXY RETRY] channel=%s kind=%s attempt=%d/%d reason=%s url=%s",
            channel_id,
            kind,
            attempt + 1,
            total_attempts,
            reason,
            _short_url(url),
        )
        await asyncio.sleep(RETRY_BACKOFFS[attempt])

    return last_res


MEDIA_SEQ_RE = re.compile(r"^#EXT-X-MEDIA-SEQUENCE:(\d+)", re.IGNORECASE)
STREAM_BW_EXACT_RE = re.compile(r"(?<![A-Z-])BANDWIDTH=(\d+)", re.IGNORECASE)
STREAM_RES_EXACT_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)


def _optimize_master_for_fast_start(text: str, *, max_starter_bw: int = 4_500_000) -> str:
    """Strip #EXT-X-INDEPENDENT-SEGMENTS and place a snappy starter rung first without breaking ABR."""
    lines = text.splitlines()
    if not any(ln.strip().startswith("#EXT-X-STREAM-INF:") for ln in lines):
        return text

    prefix: list[str] = []
    variants: list[tuple[str, str, int, int]] = []  # (inf_line, uri_line, bandwidth, height)
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped.startswith("#EXT-X-INDEPENDENT-SEGMENTS"):
            i += 1
            continue
        if stripped.startswith("#EXT-X-STREAM-INF:") and i + 1 < len(lines):
            uri_line = lines[i + 1].strip()
            if uri_line and not uri_line.startswith("#"):
                bw_m = STREAM_BW_EXACT_RE.search(stripped)
                res_m = STREAM_RES_EXACT_RE.search(stripped)
                bw = int(bw_m.group(1)) if bw_m else 0
                h = int(res_m.group(2)) if res_m else 0
                variants.append((lines[i], lines[i + 1], bw, h))
                i += 2
                continue
        prefix.append(lines[i])
        i += 1

    if len(variants) >= 2:
        under_cap = [idx for idx, v in enumerate(variants) if 0 < v[2] <= max_starter_bw]
        if under_cap:
            # Highest resolution variant under the starter bandwidth cap
            starter_idx = max(under_cap, key=lambda idx: (variants[idx][3], variants[idx][2]))
        else:
            starter_idx = min(range(len(variants)), key=lambda idx: variants[idx][2] or 999_999_999)
        if starter_idx != 0:
            starter = variants.pop(starter_idx)
            variants.insert(0, starter)

    out: list[str] = list(prefix)
    for inf_line, uri_line, _, _ in variants:
        out.append(inf_line)
        out.append(uri_line)
    return "\n".join(out) + "\n"


def _has_separate_audio_track(text: str) -> bool:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line.upper():
            return True
    return False


def _trim_oldest_live_segment(text: str) -> str:
    """Drop the oldest segment from a live media playlist with >=4 segments to avoid 404 expiry.

    Preserves playlist-wide #EXT-X-KEY / #EXT-X-MAP tags and increments #EXT-X-MEDIA-SEQUENCE by +1.
    """
    lines = text.splitlines()
    if any(ln.strip().startswith("#EXT-X-STREAM-INF:") for ln in lines):
        return text
    if any(ln.strip().startswith("#EXT-X-ENDLIST") for ln in lines):
        return text

    extinf_indices = [i for i, ln in enumerate(lines) if ln.strip().startswith("#EXTINF:")]
    if len(extinf_indices) < 4:
        return text

    first_extinf = extinf_indices[0]
    drop_indices: set[int] = {first_extinf}

    # Drop #EXT-X-PROGRAM-DATE-TIME immediately preceding the first #EXTINF (never KEY/MAP)
    if first_extinf > 0 and lines[first_extinf - 1].strip().startswith("#EXT-X-PROGRAM-DATE-TIME:"):
        drop_indices.add(first_extinf - 1)

    # Drop the segment URI line right after the first #EXTINF
    uri_idx = None
    for j in range(first_extinf + 1, len(lines)):
        s = lines[j].strip()
        if not s:
            continue
        if s.startswith("#"):
            # Don't accidentally drop past a second segment header
            if s.startswith("#EXTINF:"):
                break
            continue
        uri_idx = j
        break
    if uri_idx is None:
        return text
    drop_indices.add(uri_idx)

    out_lines: list[str] = []
    for idx, ln in enumerate(lines):
        if idx in drop_indices:
            continue
        stripped = ln.strip()
        m = MEDIA_SEQ_RE.match(stripped)
        if m:
            out_lines.append(f"#EXT-X-MEDIA-SEQUENCE:{int(m.group(1)) + 1}")
        else:
            out_lines.append(ln)
    return "\n".join(out_lines) + "\n"


def rewrite_hls_playlist(
    text: str,
    base_url: str,
    channel_id: str,
    store: ProxyTokenStore,
    *,
    public_base_url: str = "",
    strip_independent_segments: bool = False,
) -> str:
    """Rewrite HLS playlist URIs into deterministic `/pl/{id}.m3u8` and `/seg/{id}{ext}` paths."""
    out_lines: list[str] = []
    next_uri_is_playlist = False
    clean_base = (public_base_url or "").rstrip("/")

    def _make_asset_path(raw_uri: str, hint: AssetKind) -> str:
        abs_url = urljoin(base_url, raw_uri.strip())
        if not (abs_url.startswith("http://") or abs_url.startswith("https://")):
            return raw_uri
        kind = _guess_kind(abs_url, hint)
        ext = _pick_asset_ext(abs_url, kind)
        asset_id = store.issue(channel_id, abs_url, kind=kind)
        bucket = "pl" if kind == "playlist" else "seg"
        return f"{clean_base}/api/proxy/{channel_id}/{bucket}/{asset_id}{ext}"

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            out_lines.append("")
            continue

        if strip_independent_segments and line.startswith("#EXT-X-INDEPENDENT-SEGMENTS"):
            continue

        if line.startswith("#EXT-X-STREAM-INF:"):
            next_uri_is_playlist = True
            out_lines.append(line)
            continue

        if line.startswith("#EXT-X-I-FRAME-STREAM-INF:") or line.startswith("#EXT-X-MEDIA:"):
            rewritten = URI_ATTR_RE.sub(
                lambda m: f'URI="{_make_asset_path(m.group(1), "playlist")}"',
                line,
            )
            out_lines.append(rewritten)
            continue

        if line.startswith("#EXT-X-KEY:") or line.startswith("#EXT-X-MAP:"):
            rewritten = URI_ATTR_RE.sub(
                lambda m: f'URI="{_make_asset_path(m.group(1), "segment")}"',
                line,
            )
            out_lines.append(rewritten)
            continue

        if line.startswith("#"):
            out_lines.append(line)
            continue

        hint: AssetKind = "playlist" if next_uri_is_playlist else "segment"
        next_uri_is_playlist = False
        out_lines.append(_make_asset_path(line, hint))

    return "\n".join(out_lines) + "\n"


def _manifest_response(content: str) -> Response:
    return Response(
        content=content,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store", **CORS_HEADERS},
    )


def _raise_or_fallback_manifest(
    channel_id: str,
    cache_key: str,
    res: SafeFetchResult,
    store: ProxyTokenStore,
) -> Response:
    reason = res.error or f"http_{res.status_code}"
    if _is_retryable_fetch_result(res):
        fallback = store.get_fallback_manifest(channel_id, cache_key, max_age=MANIFEST_FALLBACK_TTL_SECONDS)
        if fallback is not None:
            logger.warning(
                "[PROXY FALLBACK] channel=%s reason=%s serving_cached_manifest=true",
                channel_id,
                reason,
            )
            return _manifest_response(fallback)

    logger.error(
        "[PROXY 502] channel=%s kind=manifest reason=%s status=%s url=%s",
        channel_id,
        reason,
        res.status_code,
        _short_url(res.final_url),
    )
    status = 502
    if res.status_code in (403, 451):
        status = 403
    elif res.status_code == 404:
        status = 404
    elif res.error == "timeout":
        status = 504
    elif res.error in ("ssrf_blocked", "invalid_scheme", "userinfo_forbidden"):
        status = 403
    raise HTTPException(status_code=status, detail=f"Upstream playlist unavailable ({reason})")


async def proxy_channel_manifest(
    client: httpx.AsyncClient,
    channel_id: str,
    target_url: str,
    store: ProxyTokenStore,
    *,
    public_base_url: str = "",
    flatten: bool = False,
) -> Response:
    """Fetch an active channel's playlist (max 128 KB), optionally flattening master->media for TV."""
    cache_key = f"{target_url}|flat={int(flatten)}"

    if flatten:
        cached_variant = store.get_flat_variant(channel_id, target_url)
        if cached_variant:
            var_res = await _fetch_m3u_with_retry(
                client,
                channel_id,
                cached_variant,
                store,
                kind="tv_variant",
            )
            if var_res.ok:
                media_text = _trim_oldest_live_segment(var_res.text)
                rewritten = rewrite_hls_playlist(
                    media_text,
                    var_res.final_url,
                    channel_id,
                    store,
                    public_base_url=public_base_url,
                    strip_independent_segments=True,
                )
                store.save_manifest(channel_id, cache_key, rewritten)
                return _manifest_response(rewritten)
            if var_res.status_code in (403, 404, 451) or var_res.error == "invalid_m3u":
                store.clear_flat_variant(channel_id, target_url)
            else:
                return _raise_or_fallback_manifest(channel_id, cache_key, var_res, store)

    res = await _fetch_m3u_with_retry(
        client,
        channel_id,
        target_url,
        store,
        kind="manifest",
    )
    if not res.ok:
        return _raise_or_fallback_manifest(channel_id, cache_key, res, store)

    if flatten and not _has_separate_audio_track(res.text):
        analysis = parse_hls_playlist(res.text, res.final_url)
        if analysis.is_master and analysis.variants:
            best_variant = analysis.variants[0]
            var_res = await _fetch_m3u_with_retry(
                client,
                channel_id,
                best_variant.url,
                store,
                kind="tv_variant",
            )
            if var_res.ok:
                store.save_flat_variant(channel_id, target_url, best_variant.url)
                media_text = _trim_oldest_live_segment(var_res.text)
                rewritten = rewrite_hls_playlist(
                    media_text,
                    var_res.final_url,
                    channel_id,
                    store,
                    public_base_url=public_base_url,
                    strip_independent_segments=True,
                )
                store.save_manifest(channel_id, cache_key, rewritten)
                return _manifest_response(rewritten)
            return _raise_or_fallback_manifest(channel_id, cache_key, var_res, store)

    source_text = _trim_oldest_live_segment(res.text) if flatten else _optimize_master_for_fast_start(res.text)
    rewritten = rewrite_hls_playlist(
        source_text,
        res.final_url,
        channel_id,
        store,
        public_base_url=public_base_url,
        strip_independent_segments=True,
    )
    store.save_manifest(channel_id, cache_key, rewritten)
    return _manifest_response(rewritten)


def _is_playlist_response(url: str, content_type: str, hint_kind: AssetKind) -> bool:
    ctype = (content_type or "").lower()
    if "mpegurl" in ctype:
        return True
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8") or path.endswith(".m3u"):
        return True
    return hint_kind == "playlist"


def _sanitize_media_content_type(content_type: str) -> str:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if any(ctype.startswith(prefix) for prefix in SAFE_SEGMENT_CONTENT_TYPES):
        return ctype
    return "application/octet-stream"


async def _open_segment_stream_once(
    active_client: httpx.AsyncClient,
    start_url: str,
    req_headers: dict[str, str],
    dns_cache: dict[str, tuple[bool, str]],
) -> tuple[Optional[httpx.Response], int, str, str]:
    """Open an upstream segment/playlist stream checking SSRF on every redirect hop.

    Returns (response_if_ok, http_status, error_reason, final_url).
    """
    current_url = start_url
    req_timeout = httpx.Timeout(
        connect=SEGMENT_CONNECT_TIMEOUT,
        read=SEGMENT_READ_TIMEOUT,
        write=SEGMENT_READ_TIMEOUT,
        pool=SEGMENT_CONNECT_TIMEOUT,
    )

    for _hop in range(MAX_REDIRECTS + 1):
        ok, reason = await validate_public_url(current_url, dns_cache=dns_cache, timeout=2.5)
        if not ok:
            return None, 403, reason, current_url

        req = active_client.build_request("GET", current_url, headers=req_headers, timeout=req_timeout)
        try:
            resp = await active_client.send(req, stream=True)
        except httpx.TimeoutException as exc:
            return None, 0, f"timeout_{type(exc).__name__}", current_url
        except httpx.RequestError as exc:
            return None, 0, f"network_{type(exc).__name__}", current_url

        status = resp.status_code
        if status in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            await resp.aclose()
            if not location:
                return None, status, "bad_redirect", current_url
            current_url = urljoin(current_url, location.strip())
            continue

        if status not in (200, 206):
            await resp.aclose()
            return None, status, f"http_{status}", current_url

        return resp, status, "", current_url

    return None, 0, "too_many_redirects", current_url


async def proxy_channel_asset(
    client: httpx.AsyncClient,
    channel_id: str,
    asset_id: str,
    store: ProxyTokenStore,
    *,
    public_base_url: str = "",
    range_header: Optional[str] = None,
    expected_kind: Optional[AssetKind] = None,
) -> Response:
    """Proxy an allowlisted sub-playlist (128 KB cap + fallback) or segment (16 MB cap + retry)."""
    entry = store.resolve(channel_id, asset_id, expected_kind=expected_kind)
    if entry is None:
        raise HTTPException(status_code=403, detail="Invalid or expired proxy asset ID")

    # Playlists use dedicated retry + fallback cache path
    if entry.kind == "playlist":
        cache_key = f"pl|{entry.url}"
        res = await _fetch_m3u_with_retry(client, channel_id, entry.url, store, kind="sub_playlist")
        if not res.ok:
            return _raise_or_fallback_manifest(channel_id, cache_key, res, store)
        rewritten = rewrite_hls_playlist(
            res.text,
            res.final_url,
            channel_id,
            store,
            public_base_url=public_base_url,
        )
        store.save_manifest(channel_id, cache_key, rewritten)
        return _manifest_response(rewritten)

    # Segments: generous 15s read timeout, 2 fresh-connection retries, direct zero-buffer streaming
    req_headers: dict[str, str] = {"Accept-Encoding": "identity"}
    if range_header:
        cleaned_range = range_header.strip()
        if RANGE_HEADER_RE.match(cleaned_range):
            req_headers["Range"] = cleaned_range

    dns_cache = store.get_dns_cache()
    total_attempts = 1 + len(RETRY_BACKOFFS)
    resp: Optional[httpx.Response] = None
    owned_client: Optional[httpx.AsyncClient] = None
    last_status = 0
    last_reason = "unknown"
    final_url = entry.url

    for attempt in range(total_attempts):
        temp_client: Optional[httpx.AsyncClient] = None
        if attempt == 0:
            active_client = client
        else:
            temp_client = _new_fresh_client()
            active_client = temp_client

        got_resp, status, reason, final_url = await _open_segment_stream_once(
            active_client,
            entry.url,
            req_headers,
            dns_cache,
        )
        if got_resp is not None:
            resp = got_resp
            last_status = status
            owned_client = temp_client
            break

        if temp_client is not None:
            await temp_client.aclose()

        last_status = status
        last_reason = reason
        is_retryable = (
            status in RETRYABLE_HTTP_STATUSES
            or reason.startswith("timeout_")
            or reason.startswith("network_")
        )
        if not is_retryable or attempt == total_attempts - 1:
            break

        logger.warning(
            "[PROXY RETRY] channel=%s kind=segment attempt=%d/%d reason=%s url=%s",
            channel_id,
            attempt + 1,
            total_attempts,
            reason,
            _short_url(entry.url),
        )
        await asyncio.sleep(RETRY_BACKOFFS[attempt])

    if resp is None:
        logger.error(
            "[PROXY 502] channel=%s kind=segment reason=%s status=%s url=%s",
            channel_id,
            last_reason,
            last_status,
            _short_url(final_url),
        )
        if last_status in (403, 451):
            raise HTTPException(status_code=403, detail=f"Upstream forbidden ({last_reason})")
        if last_status == 404:
            raise HTTPException(status_code=404, detail="Upstream segment not found")
        if last_reason.startswith("timeout_"):
            raise HTTPException(status_code=504, detail=f"Upstream timeout ({last_reason})")
        if last_reason in ("ssrf_blocked", "invalid_scheme", "userinfo_forbidden"):
            raise HTTPException(status_code=403, detail=f"Blocked upstream target ({last_reason})")
        raise HTTPException(status_code=502, detail=f"Upstream segment failed ({last_reason})")

    ctype = resp.headers.get("content-type", "")
    # Defensive check: if upstream unexpectedly served an m3u8 playlist on a segment route
    if _is_playlist_response(final_url, ctype, "segment"):
        try:
            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=8192):
                if not chunk:
                    continue
                rem = MAX_PLAYLIST_BYTES - len(buf)
                if rem <= 0:
                    raise HTTPException(status_code=502, detail="Playlist exceeds 128 KB limit")
                buf.extend(chunk[:rem])
                if len(buf) >= MAX_PLAYLIST_BYTES:
                    raise HTTPException(status_code=502, detail="Playlist exceeds 128 KB limit")
        finally:
            await resp.aclose()
            if owned_client is not None:
                await owned_client.aclose()

        lead = bytes(buf).lstrip(b"\xef\xbb\xbf \t\r\n")
        if not lead.startswith(b"#EXTM3U"):
            raise HTTPException(status_code=502, detail="Upstream did not return a valid #EXTM3U playlist")
        text = buf.decode("utf-8", errors="replace").lstrip("\ufeff")
        rewritten = rewrite_hls_playlist(text, final_url, channel_id, store, public_base_url=public_base_url)
        return _manifest_response(rewritten)

    resp_headers: dict[str, str] = {"Cache-Control": "public, max-age=120", **CORS_HEADERS}
    has_content_encoding = bool(resp.headers.get("content-encoding"))
    content_len_hdr = resp.headers.get("content-length")
    if content_len_hdr and not has_content_encoding:
        try:
            content_len = int(content_len_hdr)
            if content_len > MAX_PROXY_SEGMENT_BYTES:
                await resp.aclose()
                if owned_client is not None:
                    await owned_client.aclose()
                raise HTTPException(status_code=502, detail="Segment exceeds 16 MB limit")
            if content_len >= 0:
                resp_headers["Content-Length"] = str(content_len)
        except ValueError:
            pass

    if last_status == 206:
        content_range = resp.headers.get("content-range")
        if content_range:
            resp_headers["Content-Range"] = content_range
    accept_ranges = resp.headers.get("accept-ranges")
    if accept_ranges:
        resp_headers["Accept-Ranges"] = accept_ranges

    safe_ctype = _sanitize_media_content_type(ctype)

    async def _stream_bounded() -> AsyncIterator[bytes]:
        total = 0
        try:
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_PROXY_SEGMENT_BYTES:
                    break
                yield chunk
        finally:
            await resp.aclose()
            if owned_client is not None:
                await owned_client.aclose()

    return StreamingResponse(
        _stream_bounded(),
        status_code=last_status,
        media_type=safe_ctype,
        headers=resp_headers,
    )
