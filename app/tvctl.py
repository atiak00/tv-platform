"""Standalone CLI tool (`tvctl`) for managing TV-Platform countries, scans, and publishing.

Has zero FastAPI/Uvicorn imports so it runs cleanly both locally and in GitHub Actions.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Optional

import httpx

from app.countries import (
    COUNTRIES_PATH,
    KNOWN_COUNTRIES,
    add_country_record,
    load_countries,
    normalize_country_code,
    remove_country_record,
    update_country_record,
    verify_country_source,
)
from app.publish import publish_config_changes
from app.scanner import (
    CHANNELS_CONFIG_PATH,
    USER_AGENT,
    load_json,
    preview_country,
    print_scan_report,
    publish_static_site,
    run_scan,
)


def _split_csv(raw: Optional[str]) -> Optional[list[str]]:
    if raw is None:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _cmd_list(args: argparse.Namespace) -> int:
    path = Path(args.countries_file) if args.countries_file else COUNTRIES_PATH
    countries = load_countries(path)
    if not countries:
        print("Kayıtlı ülke bulunamadı.")
        return 0
    header = f"{'#':>2}  {'Kod':<4} {'Etiket':<14} {'Durum':<8} {'Mod':<10} {'Cap':>4} {'TV Lim':>6}  {'Sabitlenen'}"
    print(header)
    print("-" * len(header))
    for rec in countries:
        status = "Aktif" if rec.get("enabled", True) else "Pasif"
        cap = str(rec.get("max_scan_candidates") or 0) if rec.get("scan_mode") == "smart_cap" else "all"
        pinned = len(rec.get("pinned_channels") or [])
        print(
            f"{rec.get('order', 0):>2}  {rec['code']:<4} {rec['label']:<14} {status:<8} "
            f"{rec.get('scan_mode', 'smart_cap'):<10} {cap:>4} {rec.get('tv_limit', 0):>6}  {pinned}"
        )
    return 0


def _cmd_preview(args: argparse.Namespace) -> int:
    try:
        res = asyncio.run(
            preview_country(
                args.code,
                label=args.label,
                scan_mode=args.scan_mode,
                max_scan_candidates=args.max_candidates,
                sample_probe_limit=args.limit,
            )
        )
    except ValueError as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 2

    if res.get("warning"):
        print(f"[UYARI] {res['warning']}")
    if not res.get("ok"):
        print(
            f"HATA: {res.get('code')} doğrulanamadı ({res.get('url')} -> {res.get('error')})",
            file=sys.stderr,
        )
        return 1

    print(
        f"Ön İzleme OK: {res['label']} ({res['code']}) | HTTP {res['status_code']} | "
        f"Ham: {res['raw_entries']} -> Filtre: {res['after_filter_count']} -> Seçilen: {res['selected_candidates']}"
    )
    print(
        f"Örnek Test ({res['sampled_count']} kanal): "
        f"Aktif: {res['sample_online']} | TV-Hazır (A/B): {res['sample_tv_ready']}"
    )
    for ch in res.get("sample_channels") or []:
        st = "TV-Hazır" if ch["tv_ready"] else ch["status"]
        print(
            f"  - {ch['display_name']:<28} {ch['category']:<13} "
            f"{st:<11} {ch['tv_grade']} | {ch['resolution_label']:<8} | {(ch['audio_codec'] or '-').upper()}"
        )
    return 0


async def _verify_code(code: str) -> dict:
    headers = {"User-Agent": USER_AGENT}
    async with httpx.AsyncClient(verify=True, follow_redirects=False, headers=headers) as client:
        return await verify_country_source(client, code, timeout=8.0)


def _cmd_add(args: argparse.Namespace) -> int:
    path = Path(args.countries_file) if args.countries_file else COUNTRIES_PATH
    try:
        norm_code, norm_warn = normalize_country_code(args.code)
    except ValueError as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 2

    if norm_warn:
        print(f"[UYARI] {norm_warn}")

    if not args.no_verify:
        verify = asyncio.run(_verify_code(norm_code))
        if not verify["ok"]:
            print(
                f"HATA: iptv-org listesi doğrulanamadı ({verify['url']} -> {verify['error']})",
                file=sys.stderr,
            )
            return 1
        print(f"iptv-org doğrulandı: {verify['url']} ({verify['entries_count']} kayıt)")

    try:
        rec, add_warn = add_country_record(
            norm_code,
            label=args.label,
            enabled=not args.disabled,
            scan_mode=args.scan_mode,
            max_scan_candidates=args.max_candidates,
            tv_limit=args.tv_limit,
            color=args.color,
            pinned_channels=_split_csv(args.pinned),
            exclude_channels=_split_csv(args.exclude_channels),
            exclude_groups=_split_csv(args.exclude_groups),
            path=path,
        )
    except ValueError as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 1

    if add_warn and add_warn != norm_warn:
        print(f"[UYARI] {add_warn}")
    print(f"Eklendi: {rec['label']} ({rec['code']}) | mod={rec['scan_mode']} | tv_limit={rec['tv_limit']}")
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    path = Path(args.countries_file) if args.countries_file else COUNTRIES_PATH
    updates = {}
    if args.label is not None:
        updates["label"] = args.label
    if args.tv_limit is not None:
        updates["tv_limit"] = args.tv_limit
    if args.scan_mode is not None:
        updates["scan_mode"] = args.scan_mode
    if args.max_candidates is not None:
        updates["max_scan_candidates"] = args.max_candidates
    if args.order is not None:
        updates["order"] = args.order
    if args.color is not None:
        updates["color"] = args.color
    if args.enable:
        updates["enabled"] = True
    elif args.disable:
        updates["enabled"] = False
    if args.pinned is not None:
        updates["pinned_channels"] = _split_csv(args.pinned)
    if args.exclude_channels is not None:
        updates["exclude_channels"] = _split_csv(args.exclude_channels)
    if args.exclude_groups is not None:
        updates["exclude_groups"] = _split_csv(args.exclude_groups)

    try:
        rec, warn = update_country_record(args.code, updates, path=path)
    except (ValueError, KeyError) as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 1

    if warn:
        print(f"[UYARI] {warn}")
    print(f"Güncellendi: {rec['label']} ({rec['code']}) | aktif={rec['enabled']} | tv_limit={rec['tv_limit']}")
    return 0


def _cmd_set_enabled(code: str, enabled: bool, countries_file: Optional[str]) -> int:
    path = Path(countries_file) if countries_file else COUNTRIES_PATH
    try:
        rec, warn = update_country_record(code, {"enabled": enabled}, path=path)
    except (ValueError, KeyError) as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 1
    if warn:
        print(f"[UYARI] {warn}")
    st = "aktifleştirildi" if enabled else "pasife alındı"
    print(f"{rec['label']} ({rec['code']}) {st}.")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    path = Path(args.countries_file) if args.countries_file else COUNTRIES_PATH
    try:
        removed, warn = remove_country_record(args.code, path=path)
    except (ValueError, KeyError) as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 1
    if warn:
        print(f"[UYARI] {warn}")
    print(f"Kaldırıldı: {removed['label']} ({removed['code']})")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    state = asyncio.run(
        run_scan(
            country_filter=args.country,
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
        print(f"[FAIL-SAFE] Aktif kanal ({online_count}) < {args.min_online}", file=sys.stderr)
        return 2
    if args.min_tv_ready > 0 and tv_ready_count < args.min_tv_ready:
        print(f"[FAIL-SAFE] TV-Hazır kanal ({tv_ready_count}) < {args.min_tv_ready}", file=sys.stderr)
        return 2
    if args.publish_dir:
        ch_cfg = load_json(CHANNELS_CONFIG_PATH, {}) or {}
        max_curated = int((ch_cfg.get("settings") or {}).get("curated_playlist_limit") or 500)
        publish_static_site(state, Path(args.publish_dir), max_curated=max_curated)
        print(f"Statik çıktı üretildi: {args.publish_dir}")
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    res = publish_config_changes(
        trigger_workflow=not args.no_workflow,
        commit_message=args.message,
    )
    if not res.get("ok"):
        print(f"HATA ({res.get('error')}): {res.get('detail')}", file=sys.stderr)
        return 1
    print(res.get("message") or "Yayınlama tamamlandı.")
    if res.get("workflow_detail"):
        print(res["workflow_detail"])
    return 0


def _parse_optional_int(raw: str, name: str) -> Optional[int]:
    val = (raw or "").strip()
    if not val:
        return None
    try:
        return int(val)
    except ValueError as exc:
        raise ValueError(f"{name} geçerli bir tam sayı olmalıdır: {raw!r}") from exc


def _cmd_apply_env(args: argparse.Namespace) -> int:
    """Apply a country change strictly from environment variables (safe for GitHub Actions)."""
    path = Path(args.countries_file) if args.countries_file else COUNTRIES_PATH
    action = (os.environ.get("TV_ACTION") or "").strip().lower()
    raw_code = (os.environ.get("TV_COUNTRY_CODE") or "").strip()
    raw_label = (os.environ.get("TV_LABEL") or "").strip()
    raw_tv_limit = (os.environ.get("TV_TV_LIMIT") or "").strip()
    raw_scan_mode = (os.environ.get("TV_SCAN_MODE") or "").strip().lower()
    raw_max_cand = (os.environ.get("TV_MAX_CANDIDATES") or "").strip()
    raw_pinned = os.environ.get("TV_PINNED_CHANNELS")
    raw_excl_ch = os.environ.get("TV_EXCLUDE_CHANNELS")

    if action not in {"add", "update", "enable", "disable", "remove"}:
        print(f"HATA: Geçersiz TV_ACTION: {action!r}", file=sys.stderr)
        return 2

    try:
        norm_code, norm_warn = normalize_country_code(raw_code)
        tv_limit = _parse_optional_int(raw_tv_limit, "TV_TV_LIMIT")
        max_cand = _parse_optional_int(raw_max_cand, "TV_MAX_CANDIDATES")
    except ValueError as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 2

    if raw_scan_mode and raw_scan_mode not in {"smart_cap", "all"}:
        print(f"HATA: Geçersiz TV_SCAN_MODE: {raw_scan_mode!r}", file=sys.stderr)
        return 2

    if norm_warn:
        print(f"[UYARI] {norm_warn}")

    if action == "add":
        if not args.no_verify:
            verify = asyncio.run(_verify_code(norm_code))
            if not verify["ok"]:
                print(
                    f"HATA: iptv-org listesi doğrulanamadı ({verify['url']} -> {verify['error']})",
                    file=sys.stderr,
                )
                return 1
            print(f"iptv-org doğrulandı: {verify['url']} ({verify['entries_count']} kayıt)")
        try:
            rec, _ = add_country_record(
                norm_code,
                label=raw_label or KNOWN_COUNTRIES.get(norm_code) or norm_code,
                enabled=True,
                scan_mode=raw_scan_mode or "smart_cap",
                max_scan_candidates=max_cand if max_cand is not None else 150,
                tv_limit=tv_limit if tv_limit is not None else 30,
                pinned_channels=_split_csv(raw_pinned) if raw_pinned is not None else [],
                exclude_channels=_split_csv(raw_excl_ch) if raw_excl_ch is not None else [],
                path=path,
            )
        except ValueError as exc:
            print(f"HATA: {exc}", file=sys.stderr)
            return 1
        print(f"Eklendi: {rec['label']} ({rec['code']}) | mod={rec['scan_mode']} | tv_limit={rec['tv_limit']}")
        return 0

    if action == "remove":
        try:
            removed, _ = remove_country_record(norm_code, path=path)
        except (ValueError, KeyError) as exc:
            print(f"HATA: {exc}", file=sys.stderr)
            return 1
        print(f"Kaldırıldı: {removed['label']} ({removed['code']})")
        return 0

    if action in {"enable", "disable"}:
        try:
            rec, _ = update_country_record(norm_code, {"enabled": action == "enable"}, path=path)
        except (ValueError, KeyError) as exc:
            print(f"HATA: {exc}", file=sys.stderr)
            return 1
        print(f"Güncellendi: {rec['label']} ({rec['code']}) | enabled={rec['enabled']}")
        return 0

    updates: dict = {}
    if raw_label:
        updates["label"] = raw_label
    if tv_limit is not None:
        updates["tv_limit"] = tv_limit
    if raw_scan_mode:
        updates["scan_mode"] = raw_scan_mode
    if max_cand is not None:
        updates["max_scan_candidates"] = max_cand
    if raw_pinned is not None and raw_pinned.strip():
        updates["pinned_channels"] = _split_csv(raw_pinned)
    if raw_excl_ch is not None and raw_excl_ch.strip():
        updates["exclude_channels"] = _split_csv(raw_excl_ch)
    if not updates:
        print("HATA: 'update' işlemi için en az bir alan verilmelidir.", file=sys.stderr)
        return 2
    try:
        rec, _ = update_country_record(norm_code, updates, path=path)
    except (ValueError, KeyError) as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 1
    print(f"Güncellendi: {rec['label']} ({rec['code']}) | mod={rec['scan_mode']} | tv_limit={rec['tv_limit']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tvctl", description="TV-Platform ülke ve yayın yönetim aracı")
    parser.add_argument("--countries-file", default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="Kayıtlı ülkeleri listele")
    p_list.set_defaults(func=_cmd_list)

    p_prev = sub.add_parser("preview", help="Ülkeyi kaydetmeden iptv-org'dan ön izle")
    p_prev.add_argument("code", help="ISO-2 ülke kodu (ör. de, fr, tr)")
    p_prev.add_argument("--label", default=None)
    p_prev.add_argument("--limit", type=int, default=12)
    p_prev.add_argument("--scan-mode", choices=["smart_cap", "all"], default="smart_cap")
    p_prev.add_argument("--max-candidates", type=int, default=150)
    p_prev.set_defaults(func=_cmd_preview)

    p_add = sub.add_parser("add", help="Yeni ülke ekle")
    p_add.add_argument("code", help="ISO-2 ülke kodu (ör. de, fr, tr)")
    p_add.add_argument("--label", default=None)
    p_add.add_argument("--tv-limit", type=int, default=30)
    p_add.add_argument("--scan-mode", choices=["smart_cap", "all"], default="smart_cap")
    p_add.add_argument("--max-candidates", type=int, default=150)
    p_add.add_argument("--color", default="teal")
    p_add.add_argument("--pinned", default=None, help="Virgülle ayrılmış sabitlenen kanallar")
    p_add.add_argument("--exclude-channels", default=None, help="Virgülle ayrılmış hariç tutulan kanallar")
    p_add.add_argument("--exclude-groups", default=None, help="Virgülle ayrılmış hariç tutulan gruplar")
    p_add.add_argument("--disabled", action="store_true")
    p_add.add_argument("--no-verify", action="store_true")
    p_add.set_defaults(func=_cmd_add)

    p_upd = sub.add_parser("update", help="Mevcut ülkeyi güncelle")
    p_upd.add_argument("code")
    p_upd.add_argument("--label", default=None)
    p_upd.add_argument("--tv-limit", type=int, default=None)
    p_upd.add_argument("--scan-mode", choices=["smart_cap", "all"], default=None)
    p_upd.add_argument("--max-candidates", type=int, default=None)
    p_upd.add_argument("--order", type=int, default=None)
    p_upd.add_argument("--color", default=None)
    p_upd.add_argument("--pinned", default=None)
    p_upd.add_argument("--exclude-channels", default=None)
    p_upd.add_argument("--exclude-groups", default=None)
    grp = p_upd.add_mutually_exclusive_group()
    grp.add_argument("--enable", action="store_true")
    grp.add_argument("--disable", action="store_true")
    p_upd.set_defaults(func=_cmd_update)

    p_en = sub.add_parser("enable", help="Ülkeyi aktifleştir")
    p_en.add_argument("code")
    p_en.set_defaults(func=lambda a: _cmd_set_enabled(a.code, True, a.countries_file))

    p_dis = sub.add_parser("disable", help="Ülkeyi pasife al")
    p_dis.add_argument("code")
    p_dis.set_defaults(func=lambda a: _cmd_set_enabled(a.code, False, a.countries_file))

    p_rm = sub.add_parser("remove", help="Ülkeyi sil")
    p_rm.add_argument("code")
    p_rm.set_defaults(func=_cmd_remove)

    p_scan = sub.add_parser("scan", help="Tüm veya tek ülkeyi tara")
    p_scan.add_argument("--country", default=None)
    p_scan.add_argument("--min-online", type=int, default=0)
    p_scan.add_argument("--min-tv-ready", type=int, default=0)
    p_scan.add_argument("--publish-dir", default=None)
    p_scan.set_defaults(func=_cmd_scan)

    p_pub = sub.add_parser("publish", help="config/countries.json değişikliğini güvenle GitHub'a gönder")
    p_pub.add_argument("--no-workflow", action="store_true")
    p_pub.add_argument("-m", "--message", default=None)
    p_pub.set_defaults(func=_cmd_publish)

    p_env = sub.add_parser("apply-env", help="Ortam değişkenlerinden güvenli ülke güncellemesi (GitHub Actions)")
    p_env.add_argument("--no-verify", action="store_true")
    p_env.set_defaults(func=_cmd_apply_env)

    return parser


def main(argv: Optional[list[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
