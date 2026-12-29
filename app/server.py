"""Local FastAPI server for TV-Platform (web UI, dynamic M3U, failover, closed HLS proxy)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.m3u import generate_playlist_m3u, select_curated_channels
from app.proxy import (
    CORS_HEADERS,
    ProxyTokenStore,
    proxy_channel_asset,
    proxy_channel_manifest,
    strip_asset_ext,
)
from app.scanner import (
    CHANNELS_CONFIG_PATH,
    PLAYLIST_ALL_PATH,
    PLAYLIST_PATH,
    ROOT_DIR,
    STATE_PATH,
    USER_AGENT,
    atomic_write_text,
    load_json,
    run_scan,
)
from app.security import is_local_network_ip

STATIC_DIR = ROOT_DIR / "static"
DEFAULT_PORT = 8088
DEFAULT_REFRESH_INTERVAL_MINUTES = 120


def detect_lan_ip() -> str:
    """Best-effort detection of this computer's LAN IP without sending any packets."""
    for probe_ip in ("192.0.2.1", "10.255.255.255"):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect((probe_ip, 80))  # No actual packet transmitted
                ip = sock.getsockname()[0]
                if ip and not ip.startswith("127."):
                    return ip
            finally:
                sock.close()
        except OSError:
            pass
    # macOS fallback: read active Wi-Fi/Ethernet IPv4 directly
    for iface in ("en0", "en1"):
        try:
            proc = subprocess.run(
                ["ipconfig", "getifaddr", iface],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            ip = (proc.stdout or "").strip()
            if proc.returncode == 0 and ip and not ip.startswith("127."):
                return ip
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        hostname_ip = socket.gethostbyname(socket.gethostname())
        if hostname_ip and not hostname_ip.startswith("127."):
            return hostname_ip
    except OSError:
        pass
    return "127.0.0.1"


def get_curated_limit() -> int:
    cfg = load_json(CHANNELS_CONFIG_PATH, {}) or {}
    settings = cfg.get("settings") or {}
    return int(settings.get("curated_playlist_limit") or 40)


class ServerState:
    def __init__(
        self,
        *,
        lan_mode: bool = False,
        port: int = DEFAULT_PORT,
        auto_refresh_enabled: bool = False,
        auto_refresh_interval_minutes: int = DEFAULT_REFRESH_INTERVAL_MINUTES,
    ) -> None:
        self.lan_mode = lan_mode
        self.port = port
        self.lan_ip = detect_lan_ip()
        self.auto_refresh_enabled = auto_refresh_enabled
        self.auto_refresh_interval_minutes = max(15, min(1440, auto_refresh_interval_minutes))
        self.last_refresh_monotonic = time.monotonic()
        self.scan_lock = asyncio.Lock()
        self.scan_in_progress = False
        self.proxy_store = ProxyTokenStore()
        self.http_client: Optional[httpx.AsyncClient] = None
        self.request_logs: deque[dict[str, Any]] = deque(maxlen=60)
        self.data: dict[str, Any] = self._load_state_file()

    def _load_state_file(self) -> dict[str, Any]:
        loaded = load_json(STATE_PATH, None)
        if isinstance(loaded, dict) and "channels" in loaded:
            return loaded
        return {
            "updated_at": None,
            "scan_duration_seconds": 0,
            "sources": [],
            "summary": {
                "raw_entries_count": 0,
                "total_channels": 0,
                "online_count": 0,
                "geo_blocked_count": 0,
                "offline_count": 0,
                "priority_total": 0,
                "priority_online": 0,
                "resolution_counts": {},
                "duration_seconds": 0,
            },
            "favorites": [],
            "channels": [],
        }

    def reload_from_disk(self) -> None:
        self.data = self._load_state_file()

    def persist(self) -> None:
        curated_limit = get_curated_limit()
        channels = self.data.get("channels") or []
        atomic_write_text(STATE_PATH, json.dumps(self.data, ensure_ascii=False, indent=2) + "\n")
        atomic_write_text(
            PLAYLIST_PATH,
            generate_playlist_m3u(channels, mode="direct", scope="curated", max_curated=curated_limit),
        )
        atomic_write_text(
            PLAYLIST_ALL_PATH,
            generate_playlist_m3u(channels, mode="direct", scope="all"),
        )

    def get_channel(self, channel_id: str) -> Optional[dict[str, Any]]:
        for ch in self.data.get("channels") or []:
            if ch.get("id") == channel_id:
                return ch
        return None

    def get_active_online_source(self, channel_id: str) -> Optional[dict[str, Any]]:
        ch = self.get_channel(channel_id)
        if not ch or ch.get("status") != "online":
            return None
        sources = ch.get("sources") or []
        if not sources:
            return None
        idx = ch.get("active_source_index", 0)
        if 0 <= idx < len(sources) and sources[idx].get("status") == "online":
            return sources[idx]
        for i, src in enumerate(sources):
            if src.get("status") == "online":
                ch["active_source_index"] = i
                return src
        return None

    async def trigger_scan(self, channel_id: Optional[str] = None) -> dict[str, Any]:
        async with self.scan_lock:
            self.scan_in_progress = True
            try:
                new_state = await run_scan(channel_id_filter=channel_id, save=True)
                self.data = new_state
                self.last_refresh_monotonic = time.monotonic()
                if channel_id:
                    self.proxy_store.invalidate_channel(channel_id)
                else:
                    for ch in new_state.get("channels") or []:
                        self.proxy_store.invalidate_channel(ch.get("id", ""))
                return new_state
            finally:
                self.scan_in_progress = False


class RefreshRequest(BaseModel):
    channel_id: Optional[str] = None


class SettingsUpdate(BaseModel):
    auto_refresh_enabled: Optional[bool] = None
    auto_refresh_interval_minutes: Optional[int] = Field(default=None, ge=15, le=1440)


def create_app(
    *,
    lan_mode: bool = False,
    port: int = DEFAULT_PORT,
    auto_refresh_enabled: bool = False,
    auto_refresh_interval_minutes: int = DEFAULT_REFRESH_INTERVAL_MINUTES,
) -> FastAPI:
    state = ServerState(
        lan_mode=lan_mode,
        port=port,
        auto_refresh_enabled=auto_refresh_enabled,
        auto_refresh_interval_minutes=auto_refresh_interval_minutes,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        limits = httpx.Limits(max_connections=80, max_keepalive_connections=40)
        state.http_client = httpx.AsyncClient(
            verify=True,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
            limits=limits,
        )

        stop_event = asyncio.Event()

        async def _auto_refresh_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=30.0)
                    break
                except asyncio.TimeoutError:
                    pass
                if not state.auto_refresh_enabled or state.scan_in_progress:
                    continue
                elapsed = time.monotonic() - state.last_refresh_monotonic
                if elapsed >= state.auto_refresh_interval_minutes * 60:
                    try:
                        await state.trigger_scan()
                    except Exception:
                        pass

        bg_task = asyncio.create_task(_auto_refresh_loop())
        try:
            yield
        finally:
            stop_event.set()
            bg_task.cancel()
            try:
                await bg_task
            except (asyncio.CancelledError, Exception):
                pass
            if state.http_client is not None:
                await state.http_client.aclose()
                state.http_client = None

    app = FastAPI(title="TV-Platform", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.tv = state

    @app.middleware("http")
    async def local_network_guard(request: Request, call_next):
        client_host = request.client.host if request.client else ""
        if client_host != "testclient":
            if state.lan_mode:
                if not is_local_network_ip(client_host):
                    return JSONResponse(status_code=403, content={"detail": "Forbidden: LAN clients only"})
            else:
                if client_host not in ("127.0.0.1", "::1"):
                    return JSONResponse(status_code=403, content={"detail": "Forbidden: localhost only"})

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")

        path = request.url.path
        if not path.startswith("/static/") and path != "/api/logs":
            state.request_logs.append(
                {
                    "time": datetime.now(timezone.utc).isoformat(),
                    "ip": client_host,
                    "method": request.method,
                    "path": path,
                    "status": response.status_code,
                    "ua": (request.headers.get("user-agent") or "")[:120],
                }
            )
        return response

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    def _build_playlist_response(
        request: Request,
        *,
        scope: Literal["curated", "all"],
        mode: Literal["direct", "redirect", "proxy"],
        filename: str = "playlist.m3u",
        country: Optional[str] = None,
    ) -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS_HEADERS)
        channels = state.data.get("channels") or []
        host_header = request.headers.get("host")
        base_url = f"http://{host_header}" if host_header else f"http://{state.lan_ip}:{state.port}"
        body = generate_playlist_m3u(
            channels,
            mode=mode,
            base_url=base_url,
            scope=scope,
            max_curated=get_curated_limit(),
            country=country,
        )
        encoded = body.encode("utf-8")
        headers = {
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "no-store",
            "Content-Length": str(len(encoded)),
            **CORS_HEADERS,
        }
        if request.method == "HEAD":
            return Response(
                content=b"",
                media_type="audio/x-mpegurl; charset=utf-8",
                headers=headers,
            )
        return Response(
            content=encoded,
            media_type="audio/x-mpegurl; charset=utf-8",
            headers=headers,
        )

    @app.api_route("/playlist.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_playlist(
        request: Request,
        scope: Literal["curated", "all"] = Query("curated"),
        mode: Literal["direct", "redirect", "proxy"] = Query("proxy"),
        country: Optional[Literal["RU", "AZ", "UK", "US", "ru", "az", "uk", "us"]] = Query(None),
    ):
        cc = country.upper() if country else None
        filename = "playlist-all.m3u" if scope == "all" else "playlist.m3u"
        return _build_playlist_response(request, scope=scope, mode=mode, filename=filename, country=cc)

    @app.api_route("/tv.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="proxy", filename="tv.m3u")

    @app.api_route("/tv-az.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_az_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="proxy", filename="tv-az.m3u", country="AZ")

    @app.api_route("/tv-ru.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_ru_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="proxy", filename="tv-ru.m3u", country="RU")

    @app.api_route("/tv-uk.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_uk_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="proxy", filename="tv-uk.m3u", country="UK")

    @app.api_route("/tv-us.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_us_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="proxy", filename="tv-us.m3u", country="US")

    @app.api_route("/tv-all.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_all_playlist(request: Request):
        return _build_playlist_response(request, scope="all", mode="proxy", filename="tv-all.m3u")

    @app.api_route("/tv-direct.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_direct_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="direct", filename="tv-direct.m3u")

    @app.api_route("/tv-redirect.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_redirect_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="redirect", filename="tv-redirect.m3u")

    @app.api_route("/tv-proxy.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_proxy_playlist(request: Request):
        return _build_playlist_response(request, scope="curated", mode="proxy", filename="tv.m3u")

    @app.api_route("/tv-proxy-all.m3u", methods=["GET", "HEAD", "OPTIONS"])
    async def get_tv_proxy_all_playlist(request: Request):
        return _build_playlist_response(request, scope="all", mode="proxy", filename="tv-all.m3u")

    @app.api_route("/go/{channel_id}.m3u8", methods=["GET", "HEAD", "OPTIONS"])
    async def redirect_channel_stream(request: Request, channel_id: str):
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS_HEADERS)
        active = state.get_active_online_source(channel_id)
        if active is None or not active.get("url"):
            raise HTTPException(status_code=404, detail="Channel not found or offline")
        return RedirectResponse(
            url=active["url"],
            status_code=302,
            headers={"Cache-Control": "no-store", **CORS_HEADERS},
        )

    @app.get("/api/channels")
    async def list_channels():
        channels = state.data.get("channels") or []
        curated = select_curated_channels(channels, max_count=get_curated_limit())
        return {
            "updated_at": state.data.get("updated_at"),
            "summary": state.data.get("summary") or {},
            "sources": state.data.get("sources") or [],
            "scan_in_progress": state.scan_in_progress,
            "lan_mode": state.lan_mode,
            "lan_ip": state.lan_ip,
            "port": state.port,
            "favorites": state.data.get("favorites") or [],
            "curated_ids": [c["id"] for c in curated],
            "settings": {
                "auto_refresh_enabled": state.auto_refresh_enabled,
                "auto_refresh_interval_minutes": state.auto_refresh_interval_minutes,
            },
            "channels": channels,
        }

    @app.post("/api/refresh")
    async def refresh_channels(payload: Optional[RefreshRequest] = None):
        if state.scan_in_progress:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "detail": "Tarama zaten devam ediyor."},
            )
        ch_id = payload.channel_id if payload else None
        new_state = await state.trigger_scan(channel_id=ch_id)
        return {
            "ok": True,
            "channel_id": ch_id,
            "updated_at": new_state.get("updated_at"),
            "summary": new_state.get("summary"),
        }

    @app.post("/api/channel/{channel_id}/failover")
    async def failover_channel(channel_id: str):
        ch = state.get_channel(channel_id)
        if ch is None:
            raise HTTPException(status_code=404, detail="Channel not found")

        sources = ch.get("sources") or []
        online_indices = [i for i, s in enumerate(sources) if s.get("status") == "online"]

        if len(online_indices) >= 2:
            cur_idx = ch.get("active_source_index", 0)
            if cur_idx in online_indices:
                pos = online_indices.index(cur_idx)
                next_idx = online_indices[(pos + 1) % len(online_indices)]
            else:
                next_idx = online_indices[0]
            ch["active_source_index"] = next_idx
            active = sources[next_idx]
            ch["resolution_label"] = active.get("resolution_label", "Unknown")
            ch["height"] = int(active.get("height") or 0)
            ch["latency_ms"] = int(active.get("latency_ms") or 0)
            ch["using_timezone_fallback"] = bool(active.get("is_timezone_variant", False))
            ch["active_timezone_offset"] = (
                active.get("timezone_offset") if ch["using_timezone_fallback"] else None
            )
            state.proxy_store.invalidate_channel(channel_id)
            state.persist()
            return {
                "ok": True,
                "action": "switched_backup",
                "message": f"Yedek kaynağa geçildi ({next_idx + 1}/{len(online_indices)}).",
                "channel": ch,
            }

        # Only 0 or 1 online source: rescan this single channel to try recovering
        if state.scan_in_progress:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "detail": "Başka bir tarama devam ediyor."},
            )
        await state.trigger_scan(channel_id=channel_id)
        refreshed = state.get_channel(channel_id)
        return {
            "ok": bool(refreshed and refreshed.get("status") == "online"),
            "action": "rescanned",
            "message": (
                "Alternatif yedek yoktu; kanal yeniden tarandı ve aktif."
                if (refreshed and refreshed.get("status") == "online")
                else "Kanal yeniden tarandı ancak şu an çalışan kaynak bulunamadı."
            ),
            "channel": refreshed,
        }

    @app.post("/api/channel/{channel_id}/favorite")
    async def toggle_favorite(channel_id: str):
        ch = state.get_channel(channel_id)
        if ch is None:
            raise HTTPException(status_code=404, detail="Channel not found")
        favs = list(state.data.get("favorites") or [])
        if channel_id in favs:
            favs.remove(channel_id)
            is_fav = False
        else:
            favs.append(channel_id)
            is_fav = True
        state.data["favorites"] = favs
        state.persist()
        return {"ok": True, "channel_id": channel_id, "is_favorite": is_fav, "favorites": favs}

    @app.get("/api/settings")
    async def get_settings():
        return {
            "auto_refresh_enabled": state.auto_refresh_enabled,
            "auto_refresh_interval_minutes": state.auto_refresh_interval_minutes,
            "lan_mode": state.lan_mode,
            "lan_ip": state.lan_ip,
            "port": state.port,
        }

    @app.post("/api/settings")
    async def update_settings(payload: SettingsUpdate):
        if payload.auto_refresh_enabled is not None:
            state.auto_refresh_enabled = payload.auto_refresh_enabled
        if payload.auto_refresh_interval_minutes is not None:
            state.auto_refresh_interval_minutes = payload.auto_refresh_interval_minutes
        return {
            "ok": True,
            "auto_refresh_enabled": state.auto_refresh_enabled,
            "auto_refresh_interval_minutes": state.auto_refresh_interval_minutes,
        }

    @app.get("/api/logs")
    async def get_recent_logs():
        return {"logs": list(state.request_logs)}

    def _public_base(request: Request) -> str:
        host_header = request.headers.get("host")
        return f"http://{host_header}" if host_header else f"http://{state.lan_ip}:{state.port}"

    async def _handle_manifest(request: Request, channel_id: str, *, flatten: bool):
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS_HEADERS)
        active = state.get_active_online_source(channel_id)
        if active is None or not active.get("url"):
            raise HTTPException(status_code=404, detail="Channel is not active")
        if request.method == "HEAD":
            return Response(
                content=b"",
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store", **CORS_HEADERS},
            )
        if state.http_client is None:
            raise HTTPException(status_code=503, detail="HTTP client not initialized")
        return await proxy_channel_manifest(
            state.http_client,
            channel_id,
            active["url"],
            state.proxy_store,
            public_base_url=_public_base(request),
            flatten=flatten,
        )

    async def _handle_asset(
        request: Request,
        channel_id: str,
        asset_id: str,
        *,
        expected_kind: Optional[Literal["playlist", "segment"]] = None,
    ):
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=CORS_HEADERS)
        if state.get_channel(channel_id) is None:
            raise HTTPException(status_code=404, detail="Unknown channel")
        if request.method == "HEAD":
            entry = state.proxy_store.resolve(channel_id, strip_asset_ext(asset_id), expected_kind=expected_kind)
            if entry is None:
                raise HTTPException(status_code=403, detail="Invalid or expired proxy asset ID")
            return Response(
                content=b"",
                media_type="application/vnd.apple.mpegurl" if entry.kind == "playlist" else "video/mp2t",
                headers={"Cache-Control": "no-store", **CORS_HEADERS},
            )
        if state.http_client is None:
            raise HTTPException(status_code=503, detail="HTTP client not initialized")
        return await proxy_channel_asset(
            state.http_client,
            channel_id,
            asset_id,
            state.proxy_store,
            public_base_url=_public_base(request),
            range_header=request.headers.get("range"),
            expected_kind=expected_kind,
        )

    @app.api_route("/api/proxy/{channel_id}/stream.m3u8", methods=["GET", "HEAD", "OPTIONS"])
    async def proxy_stream(request: Request, channel_id: str, flat: int = Query(0)):
        # Default to full master/ABR playlist (preserves channels like NTV on IPTV Smarters);
        # pass ?flat=1 (or use /tv.m3u8) only if flattened single-variant playlist is needed.
        return await _handle_manifest(request, channel_id, flatten=(flat == 1))

    @app.api_route("/api/proxy/{channel_id}/tv.m3u8", methods=["GET", "HEAD", "OPTIONS"])
    async def proxy_tv_stream(request: Request, channel_id: str):
        return await _handle_manifest(request, channel_id, flatten=True)

    @app.api_route("/api/proxy/{channel_id}/pl/{asset_id}", methods=["GET", "HEAD", "OPTIONS"])
    async def proxy_playlist_asset(request: Request, channel_id: str, asset_id: str):
        return await _handle_asset(request, channel_id, asset_id, expected_kind="playlist")

    @app.api_route("/api/proxy/{channel_id}/seg/{asset_id}", methods=["GET", "HEAD", "OPTIONS"])
    async def proxy_segment_asset(request: Request, channel_id: str, asset_id: str):
        return await _handle_asset(request, channel_id, asset_id, expected_kind="segment")

    @app.api_route("/api/proxy/{channel_id}/asset/{token}", methods=["GET", "HEAD", "OPTIONS"])
    async def proxy_asset(request: Request, channel_id: str, token: str):
        return await _handle_asset(request, channel_id, token, expected_kind=None)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run TV-Platform local IPTV server")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to listen on (default {DEFAULT_PORT})")
    parser.add_argument("--lan", action="store_true", help="Allow access from local network (RFC1918) for LG Smart TV")
    parser.add_argument("--auto-refresh", action="store_true", help="Enable periodic background rescans")
    parser.add_argument(
        "--refresh-interval",
        type=int,
        default=DEFAULT_REFRESH_INTERVAL_MINUTES,
        help="Auto-refresh interval in minutes (15-1440, default 120)",
    )
    args = parser.parse_args()

    lan_enabled = bool(args.lan or os.environ.get("TV_PLATFORM_LAN") == "1")
    bind_host = "0.0.0.0" if lan_enabled else "127.0.0.1"
    lan_ip = detect_lan_ip()

    print("\n" + "=" * 68)
    print(f"TV-Platform başlatılıyor -> http://127.0.0.1:{args.port}")
    if lan_enabled:
        print("UYARI: --lan MODU AÇIK (Yerel ağdaki cihazlar erişebilir)")
        print("Güvenlik: Sadece RFC1918 özel ağ ve loopback IP'lerine izin verilir.")
        print(f"LG TV (Karma RU+AZ+UK+US):       http://{lan_ip}:{args.port}/tv.m3u")
        print(f"LG TV (Sadece Rusya):            http://{lan_ip}:{args.port}/tv-ru.m3u")
        print(f"LG TV (Sadece Azerbaycan):       http://{lan_ip}:{args.port}/tv-az.m3u")
        print(f"LG TV (Sadece İngiltere):        http://{lan_ip}:{args.port}/tv-uk.m3u")
        print(f"LG TV (Sadece Amerika):          http://{lan_ip}:{args.port}/tv-us.m3u")
        print(f"LG TV (Tüm Aktif Kanallar):      http://{lan_ip}:{args.port}/tv-all.m3u")
    else:
        print("Güvenli Mod: Yalnızca localhost (127.0.0.1) erişimine açık.")
        print(f"LG TV için yerel ağı açmak isterseniz: --lan parametresi ekleyin.")
    print("=" * 68 + "\n")

    app = create_app(
        lan_mode=lan_enabled,
        port=args.port,
        auto_refresh_enabled=args.auto_refresh,
        auto_refresh_interval_minutes=args.refresh_interval,
    )
    uvicorn.run(
        app,
        host=bind_host,
        port=args.port,
        log_level="info",
        timeout_keep_alive=65,
    )


if __name__ == "__main__":
    main()
