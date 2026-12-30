"""Data-driven country registry for TV-Platform (standalone, no FastAPI imports)."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Optional

import httpx

from app.security import MAX_CATALOG_BYTES, safe_fetch_m3u_text

ROOT_DIR = Path(__file__).resolve().parent.parent
COUNTRIES_PATH = ROOT_DIR / "config" / "countries.json"
COUNTRY_CODE_RE = re.compile(r"^[a-z]{2}$")
IPTV_ORG_COUNTRY_URL = "https://iptv-org.github.io/iptv/countries/{code}.m3u"
ALLOWED_EXTRA_PREFIX = "https://iptv-org.github.io/iptv/"
DEFAULT_EXCLUDE_GROUPS = ["Religious", "Shop", "Legislative", "Undefined"]
ALLOWED_SCAN_MODES = frozenset({"all", "smart_cap"})
ALLOWED_COLORS = frozenset({"slate", "sky", "purple", "rose", "emerald", "amber", "teal", "indigo"})

KNOWN_COUNTRIES: dict[str, str] = {
    "RU": "Rusya",
    "AZ": "Azerbaycan",
    "UK": "İngiltere",
    "US": "Amerika",
    "DE": "Almanya",
    "FR": "Fransa",
    "IT": "İtalya",
    "ES": "İspanya",
    "TR": "Türkiye",
    "NL": "Hollanda",
    "BE": "Belçika",
    "AT": "Avusturya",
    "CH": "İsviçre",
    "PL": "Polonya",
    "SE": "İsveç",
    "NO": "Norveç",
    "DK": "Danimarka",
    "FI": "Finlandiya",
    "GR": "Yunanistan",
    "PT": "Portekiz",
    "IE": "İrlanda",
    "CZ": "Çekya",
    "HU": "Macaristan",
    "RO": "Romanya",
    "BG": "Bulgaristan",
    "UA": "Ukrayna",
    "BY": "Belarus",
    "KZ": "Kazakistan",
    "UZ": "Özbekistan",
    "GE": "Gürcistan",
    "AM": "Ermenistan",
    "CA": "Kanada",
    "AU": "Avustralya",
    "NZ": "Yeni Zelanda",
    "JP": "Japonya",
    "KR": "Güney Kore",
    "BR": "Brezilya",
    "MX": "Meksika",
    "AR": "Arjantin",
    "IN": "Hindistan",
    "AE": "BAE",
    "QA": "Katar",
    "IL": "İsrail",
}


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def normalize_country_code(raw: str) -> tuple[str, Optional[str]]:
    """Validate and normalize an ISO-2 country code for iptv-org compatibility.

    Returns (UPPER_CODE, optional_warning). Maps 'GB' -> 'UK'.
    """
    cleaned = (raw or "").strip().lower()
    if not COUNTRY_CODE_RE.fullmatch(cleaned):
        raise ValueError(f"Geçersiz ülke kodu: {raw!r}. Yalnızca 2 harfli ISO kodu kabul edilir (ör. de, fr, tr).")
    if cleaned == "gb":
        return "UK", "iptv-org uyumu için 'GB' kodu 'UK' olarak eşleştirildi."
    return cleaned.upper(), None


def country_source_url(code: str) -> str:
    """Build the strictly whitelisted iptv-org country playlist URL."""
    norm_code, _ = normalize_country_code(code)
    return IPTV_ORG_COUNTRY_URL.format(code=norm_code.lower())


def _clean_str_list(values: Any) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        s = str(item or "").strip()
        if s and s not in seen:
            out.append(s)
            seen.add(s)
    return out


def _validate_extra_sources(raw_extras: Any, code: str) -> list[dict[str, str]]:
    if not raw_extras:
        return []
    out: list[dict[str, str]] = []
    for idx, src in enumerate(raw_extras, start=1):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "").strip()
        if not url:
            continue
        if not url.startswith(ALLOWED_EXTRA_PREFIX):
            raise ValueError(
                f"Güvenlik: {code} extra_sources URL yalnızca {ALLOWED_EXTRA_PREFIX} ile başlayabilir: {url}"
            )
        src_id = str(src.get("id") or f"iptv-org-{code.lower()}-extra-{idx}").strip()
        src_name = str(src.get("name") or f"iptv-org {code} Extra {idx}").strip()
        out.append({"id": src_id, "name": src_name, "url": url})
    return out


def normalize_country_record(raw: dict[str, Any], *, default_order: int = 99) -> tuple[dict[str, Any], Optional[str]]:
    """Validate and fill safe defaults for a single country entry."""
    if not isinstance(raw, dict):
        raise ValueError("Ülke kaydı geçerli bir nesne (dict) olmalıdır.")
    code, warning = normalize_country_code(str(raw.get("code") or ""))
    label = str(raw.get("label") or KNOWN_COUNTRIES.get(code) or code).strip()
    if not label:
        label = code
    scan_mode = str(raw.get("scan_mode") or "smart_cap").strip().lower()
    if scan_mode not in ALLOWED_SCAN_MODES:
        scan_mode = "smart_cap"
    max_scan = int(raw.get("max_scan_candidates") if raw.get("max_scan_candidates") is not None else (0 if scan_mode == "all" else 150))
    max_scan = max(0, min(max_scan, 600))
    tv_limit = int(raw.get("tv_limit") if raw.get("tv_limit") is not None else 30)
    tv_limit = max(0, min(tv_limit, 250))
    order = int(raw.get("order") if raw.get("order") is not None else default_order)
    color = str(raw.get("color") or "slate").strip().lower()
    if color not in ALLOWED_COLORS:
        color = "slate"

    raw_excl_groups = raw.get("exclude_groups")
    if raw_excl_groups is None:
        exclude_groups = list(DEFAULT_EXCLUDE_GROUPS)
    else:
        exclude_groups = _clean_str_list(raw_excl_groups)

    record = {
        "code": code,
        "label": label,
        "enabled": bool(raw.get("enabled", True)),
        "order": order,
        "color": color,
        "scan_mode": scan_mode,
        "max_scan_candidates": max_scan,
        "tv_limit": tv_limit,
        "extra_sources": _validate_extra_sources(raw.get("extra_sources"), code),
        "exclude_groups": exclude_groups,
        "exclude_channels": _clean_str_list(raw.get("exclude_channels")),
        "exclude_name_patterns": _clean_str_list(raw.get("exclude_name_patterns")),
        "pinned_channels": _clean_str_list(raw.get("pinned_channels")),
    }
    return record, warning


def load_countries(path: Path = COUNTRIES_PATH) -> list[dict[str, Any]]:
    """Load and normalize countries from config/countries.json sorted by (order, code)."""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    raw_list = data.get("countries") if isinstance(data, dict) else data
    if not isinstance(raw_list, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for idx, item in enumerate(raw_list, start=1):
        rec, _ = normalize_country_record(item, default_order=idx)
        if rec["code"] in seen_codes:
            continue
        seen_codes.add(rec["code"])
        normalized.append(rec)
    normalized.sort(key=lambda c: (int(c.get("order", 999)), c["code"]))
    return normalized


def save_countries(countries: list[dict[str, Any]], path: Path = COUNTRIES_PATH) -> list[dict[str, Any]]:
    """Validate, re-order, and atomically write config/countries.json."""
    normalized: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for idx, item in enumerate(countries, start=1):
        rec, _ = normalize_country_record(item, default_order=idx)
        if rec["code"] in seen_codes:
            raise ValueError(f"Yinelenen ülke kodu: {rec['code']}")
        seen_codes.add(rec["code"])
        normalized.append(rec)
    normalized.sort(key=lambda c: (int(c.get("order", 999)), c["code"]))
    for idx, rec in enumerate(normalized, start=1):
        rec["order"] = idx
    _atomic_write_json(path, {"countries": normalized})
    return normalized


def get_country_map(countries: Optional[list[dict[str, Any]]] = None) -> dict[str, dict[str, Any]]:
    items = countries if countries is not None else load_countries()
    return {c["code"].upper(): c for c in items if c.get("code")}


def get_country_label_map(countries: Optional[list[dict[str, Any]]] = None) -> dict[str, str]:
    items = countries if countries is not None else load_countries()
    return {c["code"].upper(): str(c.get("label") or c["code"].upper()) for c in items if c.get("code")}


def build_sources_from_countries(
    countries: Optional[list[dict[str, Any]]] = None,
    *,
    enabled_only: bool = True,
) -> list[dict[str, Any]]:
    """Derive official iptv-org source records directly from countries.json."""
    items = countries if countries is not None else load_countries()
    sources: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for rec in items:
        if enabled_only and not rec.get("enabled", True):
            continue
        code = rec["code"].upper()
        primary_url = country_source_url(code)
        if primary_url not in seen_urls:
            sources.append(
                {
                    "id": f"iptv-org-{code.lower()}",
                    "name": f"iptv-org {rec.get('label') or code} (Official Country List)",
                    "country": code,
                    "url": primary_url,
                    "enabled": True,
                    "trusted": True,
                }
            )
            seen_urls.add(primary_url)
        for extra in rec.get("extra_sources") or []:
            ex_url = str(extra.get("url") or "").strip()
            if not ex_url or not ex_url.startswith(ALLOWED_EXTRA_PREFIX) or ex_url in seen_urls:
                continue
            sources.append(
                {
                    "id": str(extra.get("id") or f"iptv-org-{code.lower()}-extra"),
                    "name": str(extra.get("name") or f"iptv-org {code} Extra"),
                    "country": code,
                    "url": ex_url,
                    "enabled": True,
                    "trusted": True,
                }
            )
            seen_urls.add(ex_url)
    return sources


async def verify_country_source(
    client: httpx.AsyncClient,
    code: str,
    *,
    timeout: float = 8.0,
    dns_cache: Optional[dict[str, tuple[bool, str]]] = None,
) -> dict[str, Any]:
    """Verify that the official iptv-org country list returns HTTP 200 and valid #EXTM3U entries."""
    from app.m3u import parse_m3u_catalog

    norm_code, warning = normalize_country_code(code)
    url = country_source_url(norm_code)
    fetch = await safe_fetch_m3u_text(
        client,
        url,
        max_bytes=MAX_CATALOG_BYTES,
        timeout=timeout,
        dns_cache=dns_cache,
    )
    if not fetch.ok or fetch.status_code != 200:
        return {
            "ok": False,
            "code": norm_code,
            "warning": warning,
            "url": url,
            "status_code": fetch.status_code,
            "error": fetch.error or f"http_{fetch.status_code}",
            "entries_count": 0,
            "text": "",
        }
    entries = parse_m3u_catalog(fetch.text, source_id=f"iptv-org-{norm_code.lower()}", country=norm_code)
    if not entries:
        return {
            "ok": False,
            "code": norm_code,
            "warning": warning,
            "url": url,
            "status_code": fetch.status_code,
            "error": "empty_catalog",
            "entries_count": 0,
            "text": "",
        }
    return {
        "ok": True,
        "code": norm_code,
        "warning": warning,
        "url": url,
        "status_code": fetch.status_code,
        "error": "",
        "entries_count": len(entries),
        "text": fetch.text,
    }


def add_country_record(
    raw_code: str,
    *,
    label: Optional[str] = None,
    enabled: bool = True,
    scan_mode: str = "smart_cap",
    max_scan_candidates: int = 150,
    tv_limit: int = 30,
    color: str = "teal",
    exclude_groups: Optional[list[str]] = None,
    exclude_channels: Optional[list[str]] = None,
    exclude_name_patterns: Optional[list[str]] = None,
    pinned_channels: Optional[list[str]] = None,
    path: Path = COUNTRIES_PATH,
) -> tuple[dict[str, Any], Optional[str]]:
    """Add a new country entry to config/countries.json."""
    code, warning = normalize_country_code(raw_code)
    existing = load_countries(path)
    if any(c["code"] == code for c in existing):
        raise ValueError(f"{code} ülkesi zaten listede mevcut.")
    next_order = max((int(c.get("order", 0)) for c in existing), default=0) + 1
    rec, _ = normalize_country_record(
        {
            "code": code,
            "label": label or KNOWN_COUNTRIES.get(code) or code,
            "enabled": enabled,
            "order": next_order,
            "color": color,
            "scan_mode": scan_mode,
            "max_scan_candidates": max_scan_candidates,
            "tv_limit": tv_limit,
            "exclude_groups": list(DEFAULT_EXCLUDE_GROUPS) if exclude_groups is None else exclude_groups,
            "exclude_channels": exclude_channels or [],
            "exclude_name_patterns": exclude_name_patterns or [],
            "pinned_channels": pinned_channels or [],
            "extra_sources": [],
        },
        default_order=next_order,
    )
    existing.append(rec)
    save_countries(existing, path)
    return rec, warning


def update_country_record(
    raw_code: str,
    updates: dict[str, Any],
    *,
    path: Path = COUNTRIES_PATH,
) -> tuple[dict[str, Any], Optional[str]]:
    """Update fields on an existing country entry in config/countries.json."""
    code, warning = normalize_country_code(raw_code)
    existing = load_countries(path)
    target_idx = next((i for i, c in enumerate(existing) if c["code"] == code), None)
    if target_idx is None:
        raise KeyError(f"{code} ülkesi bulunamadı.")
    merged = dict(existing[target_idx])
    for key in (
        "label",
        "enabled",
        "order",
        "color",
        "scan_mode",
        "max_scan_candidates",
        "tv_limit",
        "exclude_groups",
        "exclude_channels",
        "exclude_name_patterns",
        "pinned_channels",
    ):
        if key in updates and updates[key] is not None:
            merged[key] = updates[key]
    rec, _ = normalize_country_record(merged, default_order=existing[target_idx].get("order", 99))
    existing[target_idx] = rec
    save_countries(existing, path)
    return rec, warning


def remove_country_record(raw_code: str, *, path: Path = COUNTRIES_PATH) -> tuple[dict[str, Any], Optional[str]]:
    """Remove a country entry from config/countries.json."""
    code, warning = normalize_country_code(raw_code)
    existing = load_countries(path)
    target = next((c for c in existing if c["code"] == code), None)
    if target is None:
        raise KeyError(f"{code} ülkesi bulunamadı.")
    remaining = [c for c in existing if c["code"] != code]
    save_countries(remaining, path)
    return target, warning
