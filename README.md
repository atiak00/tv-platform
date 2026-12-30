# TV-Platform — Güvenli Yerel IPTV Yönetim & İzleme Platformu

Kişisel (ticari olmayan) kullanım için geliştirilmiş, yalnızca güvenilir açık kaynak M3U listelerini (`iptv-org`) kullanan, SSRF korumalı ve kapalı CORS proxy'li yerel IPTV platformu.

---

## Hızlı Başlangıç

### 1. Sadece Bu Bilgisayarda İzleme (Varsayılan Güvenli Mod — `127.0.0.1`)
```bash
.venv/bin/python -m app.server
```
Tarayıcıdan açın: `http://127.0.0.1:8088`

### 2. LG Smart TV ile Ev Ağından İzleme (`--lan` Modu)
```bash
.venv/bin/python -m app.server --lan
```
- Açılışta konsolda yerel IP adresiniz (`http://<YEREL_IP>:8088`) ve uyarı banner'ı görünür.
- Güvenlik: `--lan` modu açıkken bile yalnızca özel ev ağı IP'leri (RFC1918: `10.x`, `172.16-31.x`, `192.168.x`) ve `127.0.0.1` kabul edilir.
- İsterseniz arka planda otomatik yenilemeyi başlangıçta açabilirsiniz:
  ```bash
  .venv/bin/python -m app.server --lan --auto-refresh --refresh-interval 120
  ```

### 3. Tarayıcıyı (Scanner) Tek Başına Çalıştırma
`app/scanner.py` modülü FastAPI/Uvicorn bağımlılığı içermez; ileride doğrudan GitHub Actions üzerine taşınabilir:
```bash
.venv/bin/python -m app.scanner
```
Çıktılar:
- `data/state.json` — Tüm kanal havuzu, birincil/yedek kaynaklar, gecikme, çözünürlük ve favoriler
- `data/playlist.m3u` — Temiz, tekrarsız, saat dilimi varyantsız **en iyi ~30–40 aktif HD/öncelikli kanal**
- `data/playlist_all.m3u` — Çalışan tüm kanallar

---

## LG Smart TV (webOS — SS IPTV / IPTV Stream Player) Bağlantısı

Bilgisayar ve LG TV aynı Wi-Fi/LAN ağında olmalıdır. Sunucuyu `--lan` ile başlattıktan sonra TV uygulamanıza **Harici Liste (External Playlist)** olarak aşağıdaki kısa adreslerden birini tek seferlik girin:

1. **Önerilen (Karma Rusya + Azerbaycan + İngiltere + Amerika — TV-Hazır HD Proxy Modu):**
   ```
   http://<YEREL_IP>:8088/tv.m3u
   ```
   Kanallar IPTV Smarters içinde 4 temiz ülke grubunda toplanır: **`Rusya`**, **`Azerbaycan`**, **`İngiltere`** ve **`Amerika`**.

2. **Sadece Rusya Kanalları (TV-Hazır):**
   ```
   http://<YEREL_IP>:8088/tv-ru.m3u
   ```

3. **Sadece Azerbaycan Kanalları (TV-Hazır):**
   ```
   http://<YEREL_IP>:8088/tv-az.m3u
   ```

4. **Sadece İngiltere Kanalları (TV-Hazır):**
   ```
   http://<YEREL_IP>:8088/tv-uk.m3u
   ```

5. **Sadece Amerika Kanalları (TV-Hazır):**
   ```
   http://<YEREL_IP>:8088/tv-us.m3u
   ```

6. **Tüm Çalışan Kanallar (Proxy Modu):**
   ```
   http://<YEREL_IP>:8088/tv-all.m3u
   ```

7. **Alternatif (Doğrudan Linkler):**
   ```
   http://<YEREL_IP>:8088/tv-direct.m3u
   ```

*(Eski adresler olan `/tv-proxy.m3u`, `/tv-proxy-all.m3u`, `/tv-redirect.m3u` ve `/playlist.m3u` de desteklenir.)*

### Adım Adım Kurulum
- **IPTV Smarters (LG webOS):** `Add User` → `Load Your Playlist or File/URL` → `M3U URL` → `http://<YEREL_IP>:8088/tv.m3u` girin ve **Add User** deyin.
- **SS IPTV (LG Content Store'da ücretsiz):** Uygulamayı aç → Ayarlar (dişli) → İçerik → **Harici Oynatma Listeleri** → Ekle → `http://<YEREL_IP>:8088/tv.m3u` yazıp Kaydet.
- İlk bağlantıda macOS güvenlik duvarı sorarsa Python gelen bağlantılarına izin verin.

---

## GitHub Pages (Bilgisayar Kapalıyken LG TV İzleme)

GitHub Actions (`update-playlists.yml`) her **6 saatte bir** ve manuel tetikleme ile resmi `iptv-org` listelerini tarar; `verify=True` standart CA doğrulaması, `AAC` kodek ve hız filtresinden geçen güncel listeleri **GitHub Pages** üzerinden (repo geçmişini şişirmeden `upload-pages-artifact` + `deploy-pages` ile) yayınlar:

- **Karma (RU + AZ + UK + US TV-Hazır):** `https://atiak00.github.io/tv-platform/tv.m3u`
- **Sadece Rusya (TV-Hazır):** `https://atiak00.github.io/tv-platform/tv-ru.m3u`
- **Sadece Azerbaycan (TV-Hazır):** `https://atiak00.github.io/tv-platform/tv-az.m3u`
- **Sadece İngiltere (TV-Hazır):** `https://atiak00.github.io/tv-platform/tv-uk.m3u`
- **Sadece Amerika (TV-Hazır):** `https://atiak00.github.io/tv-platform/tv-us.m3u`
- **Tüm Aktif Kanallar:** `https://atiak00.github.io/tv-platform/tv-all.m3u`
- **Tarama Durumu:** `https://atiak00.github.io/tv-platform/status.json`

> Not: GitHub Actions sunucuları ABD lokasyonunda çalışır; canlı proxy çalıştırmadığından listeler doğrudan akış linkleri içerir. Boş/bozuk liste üretilirse fail-safe kilidi (`--min-online 15 --min-tv-ready 10`) yayını durdurur ve önceki çalışan listeyi korur.

---

## Güvenlik ve Mimari Özeti

- **İzole ortam:** Tüm Python paketleri (`fastapi`, `uvicorn`, `httpx`) `.venv/` içindedir.
- **SSRF & İndirme koruması (`app/security.py`):**
  - Yalnızca `http://` ve `https://` şemalarına izin verir.
  - Her istek ve redirect adımında DNS çözümleyip `localhost`, loopback, RFC1918 özel bloklar, link-local ve rezerve IP'leri reddeder.
  - Tarayıcıda en fazla **4.5 sn timeout** ve `.m3u8` için **128 KB** okuma limiti uygular; `#EXTM3U` ile başlamayan yanıtları reddeder.
- **Sahte pozitif önlemi (`app/scanner.py`):** Master `.m3u8` 200 dönse bile en yüksek kaliteli alt playlist'i ve ilk segmenti (`Range: bytes=0-1023`) hızlıca doğrulayarak 403 Geo-block / kırık akışları eler.
- **Saat dilimi temizliği:** `+1..+9` varyantları varsayılan listede gizlenir; Kiril ve Latin isimler (`Россия 1` / `Russia-1`) aynı kanal havuzunda birleşir. Ana `+0` akışı kapalıysa çalışan bir `+N` varyantı otomatik yedek olarak devreye girer.
- **Kapalı HLS Proxy (`app/proxy.py`):** Keyfi URL kabul etmez. Yalnızca aktif `channel_id` ve manifest rewrite sırasında üretilen kısa ömürlü HMAC imzalı asset token'ları üzerinden çalışır. Alt playlist'lerde **128 KB**, video segmentlerinde **16 MB** limit uygular.
- **Sıfır dış CDN / telemetri:** `static/vendor/hls.min.js` resmi sabit sürümden yerelde sunulur:
  - Sürüm: `hls.js@1.5.18`
  - SHA-256: `5ff2d714de30be428fc77b13e01db9a4b4cf015e9b4d6b3e8864b65d3d7d3ed7`

---

## Ülke Yönetimi (`countries.json`, Web Panel & `tvctl` CLI)

Tüm aktif ülkeler tek merkezde **`config/countries.json`** dosyasında tutulur (eski `config/sources.json` kaldırıldı).

### Web Arayüzü ("Ülkeler" Sekmesi)
- Yalnızca **`127.0.0.1`** üzerinden girildiğinde görünür (`--lan` üzerinden gelen cihazlar otomatik olarak **Salt-Okunur (LAN)** modunda açılır).
- **Ön İzle / Test Et** ile herhangi bir resmi `iptv-org` ülkesi (`DE`, `FR`, `IT`, `TR` vb. — `GB` otomatik `UK` eşleştirilir) kaydetmeden canlı test edilir.
- **GitHub'a Gönder** butonu yalnızca `config/countries.json` (ve değiştiyse `config/channels_config.json`) dosyasını gizlilik kontrolü + güvenli `rebase` ile gönderip GitHub Actions taramasını tetikler.

### Terminal Aracı (`./tvctl`)
```bash
./tvctl list
./tvctl preview de --limit 12
./tvctl add de --label "Almanya" --tv-limit 30
./tvctl disable de
./tvctl enable de
./tvctl update de --tv-limit 25
./tvctl remove de
./tvctl scan --country de
./tvctl publish
```

### GitHub Actions Üzerinden Ülke Ekleme (`manage-countries.yml`)
Bilgisayar kapalıyken GitHub → **Actions** → **Manage Countries** → **Run workflow** formundan ülke ekleyip çıkarabilirsiniz. Rutin 6 saatlik `update-playlists.yml` yalnızca `contents: read` yetkisiyle çalışır; `contents: write` yetkisi yalnızca manuel `manage-countries.yml` dosyasındadır ve tüm girdiler `env:` üzerinden `app.tvctl apply-env` modülüne güvenli olarak geçirilir.

---

## Yapılandırma

- `config/countries.json`: Tek merkez ülke kayıt defteri (`RU`, `AZ`, `UK`, `US` ve sonradan ekleyeceğiniz tüm ülkeler; `tv_limit`, `scan_mode`, `max_scan_candidates`, `pinned_channels`, `exclude_groups`, `exclude_channels`, `extra_sources`).
- `config/channels_config.json`: Öncelikli kanal alias eşleştirmeleri, `timeout_seconds` (`4.5`) ve `curated_playlist_limit` (`500`).
