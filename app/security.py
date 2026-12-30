"""Security guards for URL validation, SSRF prevention, and bounded HTTP fetching."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx

ALLOWED_SCHEMES = frozenset({"http", "https"})
DEFAULT_TIMEOUT_SECONDS = 4.5
MAX_PLAYLIST_BYTES = 128 * 1024  # 128 KB strict limit for stream .m3u8 checks
MAX_CATALOG_BYTES = 2 * 1024 * 1024  # 2 MB limit for trusted countries.json catalogs
MAX_SEGMENT_PROBE_BYTES = 64 * 1024  # 64 KB limit for codec/speed/size verification (<= 128 KB rule)
MAX_PROXY_SEGMENT_BYTES = 16 * 1024 * 1024  # 16 MB limit for live video proxy segments
MAX_REDIRECTS = 5

CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
LOCAL_IPV6_ULA = ipaddress.ip_network("fc00::/7")
LOCAL_IPV6_LINK = ipaddress.ip_network("fe80::/10")

BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
BLOCKED_SUFFIXES = (".localhost", ".local")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _unwrap_ip(ip_obj: IPAddress) -> IPAddress:
    """Unwrap IPv4-mapped IPv6 addresses so IPv4 checks apply cleanly."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def is_blocked_ip(ip_obj: IPAddress) -> bool:
    """Return True if the IP belongs to a private, loopback, link-local, or reserved block."""
    addr = _unwrap_ip(ip_obj)
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in CGNAT_NET:
        return True
    return False


def is_local_network_ip(ip_str: str) -> bool:
    """Return True only for loopback, RFC1918 private IPv4, or local IPv6 client addresses."""
    if not ip_str:
        return False
    cleaned = ip_str.split("%", 1)[0].strip()
    try:
        addr = _unwrap_ip(ipaddress.ip_address(cleaned))
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address):
        return addr.is_private and not addr.is_link_local
    return (addr in LOCAL_IPV6_ULA) or (addr in LOCAL_IPV6_LINK)


def _check_literal_or_hostname(hostname: str) -> tuple[bool, Optional[str]]:
    """Return (is_allowed, error_code) for syntax/hostname checks before DNS lookup."""
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False, "invalid_host"
    if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_SUFFIXES):
        return False, "ssrf_blocked"
    try:
        ip_obj = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return True, None
    if is_blocked_ip(ip_obj):
        return False, "ssrf_blocked"
    return True, "literal_ok"


async def validate_public_url(
    url: str,
    *,
    dns_cache: Optional[dict[str, tuple[bool, str]]] = None,
    timeout: float = 2.0,
) -> tuple[bool, str]:
    """Validate URL scheme, host syntax, and DNS resolution against SSRF targets."""
    if not url or not isinstance(url, str):
        return False, "invalid_url"

    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False, "invalid_url"

    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False, "invalid_scheme"
    if parsed.username is not None or parsed.password is not None:
        return False, "userinfo_forbidden"

    hostname = parsed.hostname
    if not hostname:
        return False, "invalid_host"

    allowed, status = _check_literal_or_hostname(hostname)
    if not allowed:
        return False, status or "ssrf_blocked"
    if status == "literal_ok":
        return True, "ok"

    cache_key = hostname.strip().lower().rstrip(".")
    if dns_cache is not None and cache_key in dns_cache:
        return dns_cache[cache_key]

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    loop = asyncio.get_running_loop()
    try:
        addrinfo = await asyncio.wait_for(
            loop.getaddrinfo(cache_key, port, type=socket.SOCK_STREAM),
            timeout=max(0.2, timeout),
        )
    except asyncio.TimeoutError:
        result = (False, "dns_timeout")
        if dns_cache is not None:
            dns_cache[cache_key] = result
        return result
    except OSError:
        result = (False, "dns_error")
        if dns_cache is not None:
            dns_cache[cache_key] = result
        return result

    if not addrinfo:
        result = (False, "dns_error")
        if dns_cache is not None:
            dns_cache[cache_key] = result
        return result

    for entry in addrinfo:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            result = (False, "dns_error")
            if dns_cache is not None:
                dns_cache[cache_key] = result
            return result
        if is_blocked_ip(ip_obj):
            result = (False, "ssrf_blocked")
            if dns_cache is not None:
                dns_cache[cache_key] = result
            return result

    result = (True, "ok")
    if dns_cache is not None:
        dns_cache[cache_key] = result
    return result


@dataclass(slots=True)
class SafeFetchResult:
    ok: bool
    status_code: int = 0
    final_url: str = ""
    text: str = ""
    error: str = ""
    latency_ms: int = 0
    bytes_read: int = 0


@dataclass(slots=True)
class SegmentProbeResult:
    ok: bool
    status_code: int = 0
    final_url: str = ""
    error: str = ""
    latency_ms: int = 0
    ttfb_ms: int = 0
    bytes_read: int = 0
    throughput_kbps: int = 0
    segment_size_bytes: int = 0
    video_codec: str = "unknown"
    audio_codec: str = "unknown"


def _parse_ts_codecs(data: bytes) -> tuple[str, str]:
    """Extract (video_codec, audio_codec) from the MPEG-TS PMT inside the first 64 KB."""
    if not data or len(data) < 188:
        return "unknown", "unknown"

    # Find first MPEG-TS sync byte alignment
    start = 0
    for i in range(min(len(data) - 188, 188)):
        if data[i] == 0x47 and (i + 188 >= len(data) or data[i + 188] == 0x47):
            start = i
            break

    video_codec = "unknown"
    audio_codec = "unknown"
    stream_types: set[int] = set()

    max_packets = min(64, (len(data) - start) // 188)
    for pkt_idx in range(max_packets):
        off = start + pkt_idx * 188
        if data[off] != 0x47:
            continue
        pusi = (data[off + 1] >> 6) & 1
        afc = (data[off + 3] >> 4) & 3
        pos = off + 4
        if afc in (2, 3):
            if pos >= off + 188:
                continue
            pos += 1 + data[pos]
        if not pusi or pos >= off + 188:
            continue
        pos += 1 + data[pos]  # skip pointer_field
        if pos + 12 >= off + 188 or data[pos] != 0x02:  # PMT table_id
            continue
        sec_len = ((data[pos + 1] & 0x0F) << 8) | data[pos + 2]
        prog_info_len = ((data[pos + 10] & 0x0F) << 8) | data[pos + 11]
        cur = pos + 12 + prog_info_len
        end = min(pos + 3 + sec_len - 4, off + 188)
        while cur + 5 <= end:
            st = data[cur]
            es_info_len = ((data[cur + 3] & 0x0F) << 8) | data[cur + 4]
            stream_types.add(st)
            cur += 5 + es_info_len
        if stream_types:
            break

    if 0x1B in stream_types:
        video_codec = "h264"
    elif 0x24 in stream_types:
        video_codec = "hevc"
    elif 0x02 in stream_types:
        video_codec = "mpeg2"

    if 0x0F in stream_types:
        audio_codec = "aac"
    elif 0x03 in stream_types or 0x04 in stream_types:
        audio_codec = "mp2"
    elif 0x81 in stream_types or 0x06 in stream_types:
        audio_codec = "ac3"

    return video_codec, audio_codec


def _parse_total_segment_size(headers: httpx.Headers) -> int:
    """Parse total segment size from Content-Range or Content-Length."""
    cr = headers.get("content-range", "")
    if "/" in cr:
        total_part = cr.rsplit("/", 1)[-1].strip()
        if total_part.isdigit():
            return int(total_part)
    cl = headers.get("content-length", "").strip()
    if cl.isdigit():
        return int(cl)
    return 0


def _remaining_timeout(deadline: float) -> float:
    return deadline - time.monotonic()


def _starts_with_extm3u(raw: bytes) -> bool:
    """Check whether the initial bytes begin with #EXTM3U (ignoring BOM/leading whitespace)."""
    sample = raw.lstrip(b"\xef\xbb\xbf \t\r\n")
    return sample.startswith(b"#EXTM3U")


async def safe_fetch_m3u_text(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int = MAX_PLAYLIST_BYTES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    dns_cache: Optional[dict[str, tuple[bool, str]]] = None,
) -> SafeFetchResult:
    """Fetch a text-based M3U/M3U8 playlist safely with SSRF checks, byte cap, and #EXTM3U check."""
    started = time.monotonic()
    deadline = started + timeout
    current_url = url.strip()

    for _hop in range(MAX_REDIRECTS + 1):
        rem = _remaining_timeout(deadline)
        if rem <= 0:
            return SafeFetchResult(
                ok=False,
                final_url=current_url,
                error="timeout",
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        ok, reason = await validate_public_url(
            current_url,
            dns_cache=dns_cache,
            timeout=min(2.0, rem),
        )
        if not ok:
            return SafeFetchResult(
                ok=False,
                final_url=current_url,
                error=reason,
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        rem = _remaining_timeout(deadline)
        if rem <= 0:
            return SafeFetchResult(
                ok=False,
                final_url=current_url,
                error="timeout",
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        req_timeout = httpx.Timeout(rem, connect=min(rem, 4.5), read=rem)
        try:
            async with client.stream("GET", current_url, timeout=req_timeout) as resp:
                status = resp.status_code

                if status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        return SafeFetchResult(
                            ok=False,
                            status_code=status,
                            final_url=current_url,
                            error="bad_redirect",
                            latency_ms=int((time.monotonic() - started) * 1000),
                        )
                    current_url = urljoin(current_url, location.strip())
                    continue

                if status in (403, 451):
                    return SafeFetchResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error="geo_blocked",
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )

                if status != 200:
                    return SafeFetchResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error=f"http_{status}",
                        latency_ms=int((time.monotonic() - started) * 1000),
                    )

                buf = bytearray()
                checked_header = False
                async for chunk in resp.aiter_bytes(chunk_size=8192):
                    if _remaining_timeout(deadline) <= 0:
                        return SafeFetchResult(
                            ok=False,
                            status_code=status,
                            final_url=current_url,
                            error="timeout",
                            latency_ms=int((time.monotonic() - started) * 1000),
                            bytes_read=len(buf),
                        )
                    if not chunk:
                        continue
                    remaining_bytes = max_bytes - len(buf)
                    if remaining_bytes <= 0:
                        break
                    buf.extend(chunk[:remaining_bytes])

                    if not checked_header:
                        stripped = bytes(buf).lstrip(b"\xef\xbb\xbf \t\r\n")
                        if len(stripped) >= 7:
                            checked_header = True
                            if not stripped.startswith(b"#EXTM3U"):
                                return SafeFetchResult(
                                    ok=False,
                                    status_code=status,
                                    final_url=current_url,
                                    error="invalid_m3u",
                                    latency_ms=int((time.monotonic() - started) * 1000),
                                    bytes_read=len(buf),
                                )
                    if len(buf) >= max_bytes:
                        break

                if not _starts_with_extm3u(bytes(buf)):
                    return SafeFetchResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error="invalid_m3u",
                        latency_ms=int((time.monotonic() - started) * 1000),
                        bytes_read=len(buf),
                    )

                text = buf.decode("utf-8", errors="replace").lstrip("\ufeff")
                return SafeFetchResult(
                    ok=True,
                    status_code=status,
                    final_url=current_url,
                    text=text,
                    error="",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    bytes_read=len(buf),
                )
        except httpx.TimeoutException:
            return SafeFetchResult(
                ok=False,
                final_url=current_url,
                error="timeout",
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        except httpx.RequestError as exc:
            err_name = type(exc).__name__.lower()
            return SafeFetchResult(
                ok=False,
                final_url=current_url,
                error=f"network_{err_name}",
                latency_ms=int((time.monotonic() - started) * 1000),
            )

    return SafeFetchResult(
        ok=False,
        final_url=current_url,
        error="too_many_redirects",
        latency_ms=int((time.monotonic() - started) * 1000),
    )


async def safe_probe_segment(
    client: httpx.AsyncClient,
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    dns_cache: Optional[dict[str, tuple[bool, str]]] = None,
) -> SegmentProbeResult:
    """Verify the first media segment is reachable using a 1 KB ranged GET request."""
    started = time.monotonic()
    deadline = started + timeout
    current_url = url.strip()

    for _hop in range(MAX_REDIRECTS + 1):
        rem = _remaining_timeout(deadline)
        if rem <= 0:
            return SegmentProbeResult(
                ok=False,
                final_url=current_url,
                error="timeout",
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        ok, reason = await validate_public_url(
            current_url,
            dns_cache=dns_cache,
            timeout=min(2.0, rem),
        )
        if not ok:
            return SegmentProbeResult(
                ok=False,
                final_url=current_url,
                error=reason,
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        rem = _remaining_timeout(deadline)
        if rem <= 0:
            return SegmentProbeResult(
                ok=False,
                final_url=current_url,
                error="timeout",
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        req_timeout = httpx.Timeout(rem, connect=min(rem, 4.5), read=rem)
        headers = {
            "Range": f"bytes=0-{MAX_SEGMENT_PROBE_BYTES - 1}",
            "Accept-Encoding": "identity",
        }
        try:
            async with client.stream("GET", current_url, headers=headers, timeout=req_timeout) as resp:
                ttfb_ms = int((time.monotonic() - started) * 1000)
                status = resp.status_code

                if status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        return SegmentProbeResult(
                            ok=False,
                            status_code=status,
                            final_url=current_url,
                            error="bad_redirect",
                            latency_ms=ttfb_ms,
                            ttfb_ms=ttfb_ms,
                        )
                    current_url = urljoin(current_url, location.strip())
                    continue

                if status in (403, 451):
                    return SegmentProbeResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error="geo_blocked",
                        latency_ms=ttfb_ms,
                        ttfb_ms=ttfb_ms,
                    )

                if status not in (200, 206):
                    return SegmentProbeResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error=f"http_{status}",
                        latency_ms=ttfb_ms,
                        ttfb_ms=ttfb_ms,
                    )

                content_type = resp.headers.get("content-type", "").lower()
                if "text/html" in content_type:
                    return SegmentProbeResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error="soft_error_html",
                        latency_ms=ttfb_ms,
                        ttfb_ms=ttfb_ms,
                    )

                segment_size = _parse_total_segment_size(resp.headers)
                body_started = time.monotonic()
                sample = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=8192):
                    if _remaining_timeout(deadline) <= 0:
                        break
                    if not chunk:
                        continue
                    need = MAX_SEGMENT_PROBE_BYTES - len(sample)
                    sample.extend(chunk[:need])
                    if len(sample) >= MAX_SEGMENT_PROBE_BYTES:
                        break

                now_end = time.monotonic()
                total_ms = int((now_end - started) * 1000)
                if not sample:
                    return SegmentProbeResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error="empty_segment",
                        latency_ms=total_ms,
                        ttfb_ms=ttfb_ms,
                    )

                lead = bytes(sample[:64]).lstrip().lower()
                if lead.startswith(b"<!doctype") or lead.startswith(b"<html"):
                    return SegmentProbeResult(
                        ok=False,
                        status_code=status,
                        final_url=current_url,
                        error="soft_error_html",
                        latency_ms=total_ms,
                        ttfb_ms=ttfb_ms,
                    )

                body_sec = max(now_end - body_started, 0.008)
                throughput_kbps = int((len(sample) * 8) / body_sec / 1000)
                video_codec, audio_codec = _parse_ts_codecs(bytes(sample))

                return SegmentProbeResult(
                    ok=True,
                    status_code=status,
                    final_url=current_url,
                    error="",
                    latency_ms=total_ms,
                    ttfb_ms=ttfb_ms,
                    bytes_read=len(sample),
                    throughput_kbps=throughput_kbps,
                    segment_size_bytes=segment_size,
                    video_codec=video_codec,
                    audio_codec=audio_codec,
                )
        except httpx.TimeoutException:
            return SegmentProbeResult(
                ok=False,
                final_url=current_url,
                error="timeout",
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        except httpx.RequestError as exc:
            err_name = type(exc).__name__.lower()
            return SegmentProbeResult(
                ok=False,
                final_url=current_url,
                error=f"network_{err_name}",
                latency_ms=int((time.monotonic() - started) * 1000),
            )

    return SegmentProbeResult(
        ok=False,
        final_url=current_url,
        error="too_many_redirects",
        latency_ms=int((time.monotonic() - started) * 1000),
    )
