(() => {
  "use strict";

  const state = {
    channels: [],
    countries: [],
    knownCountries: {},
    countryHealth: {},
    curatedIds: new Set(),
    favorites: new Set(),
    summary: {},
    lanMode: false,
    lanIp: "127.0.0.1",
    port: 8088,
    updatedAt: null,
    activeChannelId: null,
    view: "curated",
    country: "ALL",
    category: "Tümü",
    search: "",
    showTz: false,
    csrfToken: "",
    isAdmin: false,
    scanInProgress: false,
    publishInProgress: false,
    hls: null,
    userVolume: 0.8,
    userMuted: false,
    isSwitchingAudio: false,
    playToken: 0,
    unmuteTimer: null,
    fadeRaf: null,
    playingHandler: null,
  };

  try {
    const savedVol = parseFloat(localStorage.getItem("tv_user_volume"));
    if (!Number.isNaN(savedVol) && savedVol >= 0 && savedVol <= 1) state.userVolume = savedVol;
    const savedMute = localStorage.getItem("tv_user_muted");
    if (savedMute === "1") state.userMuted = true;
  } catch (_err) {
    // Ignore storage errors in private browsing
  }

  const els = {
    statReady: document.getElementById("statReady"),
    statOnline: document.getElementById("statOnline"),
    statGeo: document.getElementById("statGeo"),
    statOffline: document.getElementById("statOffline"),
    readonlyBadge: document.getElementById("readonlyBadge"),
    autoRefreshToggle: document.getElementById("autoRefreshToggle"),
    countriesBtn: document.getElementById("countriesBtn"),
    publishBtn: document.getElementById("publishBtn"),
    refreshBtn: document.getElementById("refreshBtn"),
    lgModalBtn: document.getElementById("lgModalBtn"),
    searchInput: document.getElementById("searchInput"),
    viewTabs: document.getElementById("viewTabs"),
    countryPills: document.getElementById("countryPills"),
    countryInfoBanner: document.getElementById("countryInfoBanner"),
    categoryPills: document.getElementById("categoryPills"),
    showTzToggle: document.getElementById("showTzToggle"),
    channelList: document.getElementById("channelList"),
    lastUpdated: document.getElementById("lastUpdated"),
    lanBadge: document.getElementById("lanBadge"),
    video: document.getElementById("videoPlayer"),
    overlay: document.getElementById("playerOverlay"),
    overlayTitle: document.getElementById("overlayTitle"),
    overlayDesc: document.getElementById("overlayDesc"),
    activeDot: document.getElementById("activeDot"),
    activeName: document.getElementById("activeName"),
    activeRes: document.getElementById("activeRes"),
    activeTz: document.getElementById("activeTz"),
    activeMeta: document.getElementById("activeMeta"),
    favBtn: document.getElementById("favBtn"),
    rescanChannelBtn: document.getElementById("rescanChannelBtn"),
    failoverBtn: document.getElementById("failoverBtn"),
    lgCard: document.getElementById("lgCard"),
    lgModeHint: document.getElementById("lgModeHint"),
    lanIpChip: document.getElementById("lanIpChip"),
    lgUrlGrid: document.getElementById("lgUrlGrid"),
    countriesModal: document.getElementById("countriesModal"),
    closeCountriesModal: document.getElementById("closeCountriesModal"),
    modalPublishBtn: document.getElementById("modalPublishBtn"),
    publishStatusBox: document.getElementById("publishStatusBox"),
    addCountrySelect: document.getElementById("addCountrySelect"),
    addCountryCode: document.getElementById("addCountryCode"),
    addCountryLabel: document.getElementById("addCountryLabel"),
    addCountryTvLimit: document.getElementById("addCountryTvLimit"),
    addCountryScanMode: document.getElementById("addCountryScanMode"),
    addCountryMaxCand: document.getElementById("addCountryMaxCand"),
    previewCountryBtn: document.getElementById("previewCountryBtn"),
    saveCountryBtn: document.getElementById("saveCountryBtn"),
    previewBox: document.getElementById("previewBox"),
    countriesTable: document.getElementById("countriesTable"),
    toast: document.getElementById("toast"),
  };

  let toastTimer = null;

  function showToast(msg, duration = 3000) {
    els.toast.textContent = msg;
    els.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      els.toast.hidden = true;
    }, duration);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function initials(name) {
    const clean = String(name || "?").replace(/[^A-Za-zА-Яа-яЁё0-9 ]/g, "").trim();
    const parts = clean.split(/\s+/).filter(Boolean);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return clean.slice(0, 2).toUpperCase() || "TV";
  }

  function getChannelById(id) {
    return state.channels.find((c) => c.id === id) || null;
  }

  function getCountryCfg(code) {
    const cc = String(code || "RU").toUpperCase();
    return state.countries.find((c) => String(c.code || "").toUpperCase() === cc) || null;
  }

  function statusText(status) {
    if (status === "online") return "Aktif";
    if (status === "geo_blocked") return "Geo-block";
    return "Çevrimdışı";
  }

  function formatDate(iso) {
    if (!iso) return "-";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "-";
    return d.toLocaleString("tr-TR", { hour: "2-digit", minute: "2-digit", day: "2-digit", month: "2-digit" });
  }

  function isHdLabel(label) {
    return label === "1080p" || label === "720p" || label === "4K";
  }

  function adminHeaders(extra = {}) {
    const h = { ...extra };
    if (state.csrfToken) h["X-TV-CSRF-Token"] = state.csrfToken;
    return h;
  }

  function applyAdminVisibility() {
    document.querySelectorAll(".admin-only").forEach((el) => {
      el.hidden = !state.isAdmin;
    });
    if (els.readonlyBadge) {
      els.readonlyBadge.hidden = state.isAdmin || !state.lanMode;
    }
  }

  async function fetchAdminSession() {
    try {
      const resp = await fetch("/api/admin/session", { cache: "no-store" });
      if (resp.ok) {
        const data = await resp.json();
        state.csrfToken = data.csrf_token || "";
        state.isAdmin = Boolean(state.csrfToken);
      } else {
        state.csrfToken = "";
        state.isAdmin = false;
      }
    } catch (_err) {
      state.csrfToken = "";
      state.isAdmin = false;
    }
    applyAdminVisibility();
  }

  async function fetchChannels() {
    const resp = await fetch("/api/channels", { cache: "no-store" });
    if (!resp.ok) throw new Error("Kanal listesi alınamadı");
    const data = await resp.json();

    state.channels = data.channels || [];
    state.countries = data.countries || [];
    state.countryHealth = data.country_health || {};
    state.curatedIds = new Set(data.curated_ids || []);
    state.favorites = new Set(data.favorites || []);
    state.summary = data.summary || {};
    state.lanMode = Boolean(data.lan_mode);
    state.lanIp = data.lan_ip || "127.0.0.1";
    state.port = data.port || 8088;
    state.updatedAt = data.updated_at;
    state.scanInProgress = Boolean(data.scan_in_progress);

    if (els.autoRefreshToggle) {
      els.autoRefreshToggle.checked = Boolean(data.settings && data.settings.auto_refresh_enabled);
    }

    if (state.country !== "ALL" && !state.countries.some((c) => c.code === state.country && c.enabled)) {
      state.country = "ALL";
    }

    applyAdminVisibility();
    syncScanButtons();
    renderTopStats();
    renderCountryPills();
    renderCountryInfoBanner();
    renderLgInfo();
    renderCategories();
    renderChannelList();

    if (state.activeChannelId) {
      updateActiveBar(getChannelById(state.activeChannelId));
    }
  }

  function formatFlags(flags) {
    const map = {
      legacy_audio: "MP2 eski ses",
      slow_source: "Yavaş sunucu",
      heavy_single_stream: "Ağır segment",
      unverified_segment: "Segment doğrulanmadı",
      incomplete_master: "Eksik manifest",
      static_or_frozen: "Donmuş/statik yayın",
    };
    return (flags || []).map((f) => map[f]).filter(Boolean).join(", ");
  }

  function renderTopStats() {
    if (els.statReady) els.statReady.textContent = state.summary.tv_ready_count ?? state.curatedIds.size ?? 0;
    els.statOnline.textContent = state.summary.online_count ?? 0;
    els.statGeo.textContent = state.summary.geo_blocked_count ?? 0;
    els.statOffline.textContent = state.summary.offline_count ?? 0;
    els.lastUpdated.textContent = `Son tarama: ${formatDate(state.updatedAt)}`;

    if (state.lanMode) {
      els.lanBadge.textContent = `LAN Açık (${state.lanIp})`;
      els.lanBadge.className = "lan-badge on";
    } else {
      els.lanBadge.textContent = "Localhost";
      els.lanBadge.className = "lan-badge off";
    }
  }

  function updateRefreshButtonLabel() {
    if (!els.refreshBtn) return;
    if (state.scanInProgress) {
      els.refreshBtn.textContent = "Tarama sürüyor...";
      return;
    }
    if (state.country !== "ALL") {
      const cfg = getCountryCfg(state.country);
      const label = (cfg && cfg.label) || state.country;
      els.refreshBtn.textContent = `${label} Yenile`;
    } else {
      els.refreshBtn.textContent = "Listeyi Şimdi Yenile / Kırıkları Onar";
    }
  }

  function syncScanButtons() {
    const busy = state.scanInProgress;
    if (els.refreshBtn) els.refreshBtn.disabled = busy;
    if (els.rescanChannelBtn) els.rescanChannelBtn.disabled = busy || !state.activeChannelId;
    if (els.countriesTable) {
      els.countriesTable.querySelectorAll('[data-action="scan"]').forEach((btn) => {
        btn.disabled = busy || btn.dataset.countryEnabled === "0";
      });
    }
    updateRefreshButtonLabel();
  }

  function renderCountryInfoBanner() {
    if (!els.countryInfoBanner) return;
    if (state.view !== "curated" || state.country === "ALL") {
      els.countryInfoBanner.hidden = true;
      return;
    }
    const cfg = getCountryCfg(state.country);
    const label = (cfg && cfg.label) || state.country;
    const tvLimit = cfg ? Number(cfg.tv_limit || 0) : 0;
    const tvReadyCount = state.channels.filter(
      (ch) =>
        (ch.country || "RU").toUpperCase() === state.country &&
        ch.status === "online" &&
        Boolean(ch.tv_ready) &&
        (state.showTz || !ch.is_timezone_variant)
    ).length;
    const limitTxt = tvLimit > 0 ? String(tvLimit) : "Sınırsız";
    els.countryInfoBanner.textContent = `${label}: ${tvReadyCount} TV-Hazır · Karma TV limiti: ${limitTxt}`;
    els.countryInfoBanner.hidden = false;
  }

  function renderCountryPills() {
    if (!els.countryPills) return;
    const enabled = state.countries.filter((c) => c.enabled !== false);
    const items = [{ code: "ALL", label: "Tüm Ülkeler" }].concat(
      enabled.map((c) => ({ code: c.code, label: `${c.label} (${c.code})` }))
    );

    els.countryPills.innerHTML = "";
    for (const item of items) {
      const btn = document.createElement("button");
      btn.className = `cat-pill${state.country === item.code ? " active" : ""}`;
      btn.dataset.country = item.code;
      const health = item.code !== "ALL" ? state.countryHealth[item.code] : null;
      const warnDot = health && health.status !== "ok" ? `<span class="pill-warn-dot" title="${escapeHtml(health.warning || "Düşük kanal sayısı")}"></span>` : "";
      btn.innerHTML = `${escapeHtml(item.label)}${warnDot}`;
      btn.addEventListener("click", () => {
        state.country = item.code;
        renderCountryPills();
        renderCountryInfoBanner();
        updateRefreshButtonLabel();
        renderCategories();
        renderChannelList();
      });
      els.countryPills.appendChild(btn);
    }
  }

  function renderLgInfo() {
    const base = `http://${state.lanIp}:${state.port}`;
    els.lanIpChip.textContent = `IP: ${state.lanIp}:${state.port}`;

    const enabled = state.countries.filter((c) => c.enabled !== false);
    const codeList = enabled.map((c) => c.label).join(" + ") || "Aktif Ülkeler";
    const rows = [
      { title: `Önerilen — Karma (${codeList}, TV-Hazır HD)`, url: `${base}/tv.m3u` },
    ];
    for (const c of enabled) {
      const ccLow = String(c.code || "").toLowerCase();
      rows.push({ title: `Sadece ${c.label} Kanalları (TV-Hazır)`, url: `${base}/tv-${ccLow}.m3u` });
    }
    rows.push(
      { title: "Alternatif — Doğrudan Linkler", url: `${base}/tv-direct.m3u` },
      { title: "Tüm Çalışan Kanallar (Proxy Modu)", url: `${base}/tv-all.m3u` }
    );

    els.lgUrlGrid.innerHTML = "";
    for (const row of rows) {
      const div = document.createElement("div");
      div.className = "url-row";
      div.innerHTML = `
        <div>
          <strong>${escapeHtml(row.title)}</strong>
          <code>${escapeHtml(row.url)}</code>
        </div>
        <button class="btn btn-small" type="button">Kopyala</button>
      `;
      div.querySelector("button").addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(row.url);
          showToast("URL panoya kopyalandı!");
        } catch (_err) {
          showToast("Kopyalama başarısız; adresi elle seçip kopyalayabilirsiniz.");
        }
      });
      els.lgUrlGrid.appendChild(div);
    }

    if (state.lanMode) {
      els.lgModeHint.textContent =
        "LAN modu açık — ev ağınızdaki LG Smart TV bu adreslere erişebilir (yönetim yalnızca 127.0.0.1 üzerinden aktiftir).";
    } else {
      els.lgModeHint.textContent =
        "Şu an güvenli localhost modundasınız. LG TV'den bağlanmak için sunucuyu '--lan' parametresiyle başlatın.";
    }
  }

  function getBaseFilteredChannels() {
    const q = state.search.trim().toLowerCase();
    return state.channels.filter((ch) => {
      if (!state.showTz && ch.is_timezone_variant) return false;
      if (state.view === "curated") {
        // On PC web UI show ALL TV-ready channels (tv_limit applies only to combined LG TV /tv.m3u)
        if (ch.status !== "online" || !ch.tv_ready) return false;
      }
      if (state.view === "favorites" && !state.favorites.has(ch.id)) return false;
      if (state.country !== "ALL" && (ch.country || "RU").toUpperCase() !== state.country) return false;
      if (q) {
        const hay = `${ch.display_name || ""} ${ch.category || ""} ${ch.id || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderCategories() {
    const baseList = getBaseFilteredChannels();
    const counts = { "Tümü": baseList.length };
    for (const ch of baseList) {
      const cat = ch.category || "Genel";
      counts[cat] = (counts[cat] || 0) + 1;
    }

    if (state.category !== "Tümü" && !counts[state.category]) {
      state.category = "Tümü";
    }

    const order = ["Tümü", "Genel", "Haber", "Spor", "Film/Dizi", "Belgesel", "Müzik", "Kültür", "Çocuk"];
    const nonZeroCats = Object.keys(counts).filter((c) => c === "Tümü" || counts[c] > 0);
    const sorted = nonZeroCats.sort((a, b) => {
      const ia = order.indexOf(a);
      const ib = order.indexOf(b);
      if (ia !== -1 && ib !== -1) return ia - ib;
      if (ia !== -1) return -1;
      if (ib !== -1) return 1;
      return a.localeCompare(b, "tr");
    });

    els.categoryPills.innerHTML = "";
    for (const cat of sorted) {
      const btn = document.createElement("button");
      btn.className = `cat-pill${cat === state.category ? " active" : ""}`;
      btn.textContent = `${cat} (${counts[cat] || 0})`;
      btn.addEventListener("click", () => {
        state.category = cat;
        renderCategories();
        renderChannelList();
      });
      els.categoryPills.appendChild(btn);
    }
  }

  function getFilteredChannels() {
    const baseList = getBaseFilteredChannels();
    if (state.category === "Tümü") return baseList;
    return baseList.filter((ch) => (ch.category || "Genel") === state.category);
  }

  function renderChannelList() {
    const list = getFilteredChannels();
    if (!list.length) {
      els.channelList.innerHTML = `<div class="empty-state">Filtreye uygun kanal bulunamadı.</div>`;
      return;
    }

    const frag = document.createDocumentFragment();
    for (const ch of list) {
      const item = document.createElement("div");
      item.className = `channel-item${ch.id === state.activeChannelId ? " active" : ""}`;

      const logoHtml = ch.tvg_logo
        ? `<img src="${escapeHtml(ch.tvg_logo)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove();this.parentElement.textContent='${escapeHtml(initials(ch.display_name))}';" />`
        : escapeHtml(initials(ch.display_name));

      const resLabel = ch.resolution_label && ch.resolution_label !== "Unknown" ? ch.resolution_label : "";
      const resBadge = resLabel
        ? `<span class="res-badge${isHdLabel(resLabel) ? " hd" : ""}">${escapeHtml(resLabel)}</span>`
        : "";
      const tzBadge = ch.using_timezone_fallback && ch.active_timezone_offset
        ? `<span class="tz-badge">${escapeHtml(ch.active_timezone_offset)} yedek</span>`
        : "";
      const backupBadge = ch.backup_count > 0
        ? `<span class="backup-badge">+${ch.backup_count} yedek</span>`
        : "";
      const chCountry = (ch.country || "RU").toUpperCase();
      const cCfg = getCountryCfg(chCountry);
      const colorName = (cCfg && cCfg.color) || "slate";
      const countryBadge = `<span class="country-badge color-${escapeHtml(colorName)}">${escapeHtml(chCountry)}</span>`;
      const latTxt = ch.latency_ms ? `${ch.latency_ms} ms` : "";
      const gradeBadge = ch.status === "online"
        ? (ch.tv_ready
          ? `<span class="grade-badge grade-${escapeHtml((ch.tv_grade || "b").toLowerCase())}">${escapeHtml(ch.tv_grade || "B")}</span>`
          : `<span class="grade-badge grade-c">Eski</span>`)
        : "";
      const audioTxt = ch.audio_codec && ch.audio_codec !== "unknown" ? ch.audio_codec.toUpperCase() : "";
      const spdTxt = ch.throughput_kbps ? `${(ch.throughput_kbps / 1000).toFixed(1)} Mbps` : "";
      const flagTxt = !ch.tv_ready ? formatFlags(ch.quality_flags) : "";
      const metaTail = flagTxt || [audioTxt, spdTxt || latTxt || statusText(ch.status)].filter(Boolean).join(" · ");
      const isFav = state.favorites.has(ch.id);
      const starHtml = state.isAdmin
        ? `<button class="star-btn${isFav ? " fav" : ""}" title="Favori">${isFav ? "★" : "☆"}</button>`
        : "";

      item.innerHTML = `
        <div class="ch-logo">${logoHtml}</div>
        <div class="ch-body">
          <div class="ch-name-row">
            <span class="status-dot ${escapeHtml(ch.status)}"></span>
            <span class="ch-name" title="${escapeHtml(ch.display_name)}">${escapeHtml(ch.display_name)}</span>
          </div>
          <div class="ch-meta-row">
            ${countryBadge}
            ${gradeBadge}
            ${resBadge}
            ${tzBadge}
            ${backupBadge}
            <span>${escapeHtml(metaTail)}</span>
          </div>
        </div>
        ${starHtml}
      `;

      item.addEventListener("click", (e) => {
        if (e.target.closest(".star-btn")) return;
        playChannel(ch);
      });

      const starBtn = item.querySelector(".star-btn");
      if (starBtn) {
        starBtn.addEventListener("click", async (e) => {
          e.stopPropagation();
          await toggleFavorite(ch.id);
        });
      }

      frag.appendChild(item);
    }

    els.channelList.innerHTML = "";
    els.channelList.appendChild(frag);
  }

  function showOverlay(title, desc) {
    els.overlayTitle.textContent = title;
    els.overlayDesc.textContent = desc;
    els.overlay.classList.remove("hidden");
  }

  function hideOverlay() {
    els.overlay.classList.add("hidden");
  }

  function cancelAudioTransition() {
    if (state.unmuteTimer !== null) {
      clearTimeout(state.unmuteTimer);
      state.unmuteTimer = null;
    }
    if (state.fadeRaf !== null) {
      cancelAnimationFrame(state.fadeRaf);
      state.fadeRaf = null;
    }
    if (state.playingHandler) {
      els.video.removeEventListener("playing", state.playingHandler);
      state.playingHandler = null;
    }
  }

  function scheduleAudioFadeIn(token) {
    cancelAudioTransition();
    const onPlaying = () => {
      els.video.removeEventListener("playing", onPlaying);
      if (state.playingHandler === onPlaying) state.playingHandler = null;
      if (token !== state.playToken) return;

      // Wait briefly for initial MPEG-TS/AAC frames to settle before restoring audio
      state.unmuteTimer = setTimeout(() => {
        state.unmuteTimer = null;
        if (token !== state.playToken) return;

        const targetVol = Math.max(0, Math.min(1, state.userVolume));
        if (state.userMuted || targetVol === 0) {
          els.video.muted = true;
          els.video.volume = targetVol;
          state.isSwitchingAudio = false;
          return;
        }

        els.video.volume = 0;
        els.video.muted = false;
        const durationMs = 250;
        const startedAt = performance.now();

        const step = (now) => {
          if (token !== state.playToken) {
            state.fadeRaf = null;
            return;
          }
          const t = Math.min(1, (now - startedAt) / durationMs);
          els.video.volume = targetVol * t;
          if (t < 1) {
            state.fadeRaf = requestAnimationFrame(step);
          } else {
            state.fadeRaf = null;
            state.isSwitchingAudio = false;
          }
        };
        state.fadeRaf = requestAnimationFrame(step);
      }, 200);
    };
    state.playingHandler = onPlaying;
    els.video.addEventListener("playing", onPlaying);
  }

  function destroyPlayer() {
    cancelAudioTransition();
    state.isSwitchingAudio = true;

    // Mute and pause FIRST to avoid CoreAudio pop when tearing down MediaSource
    try {
      els.video.muted = true;
      els.video.volume = 0;
      els.video.pause();
    } catch (_err) {}

    if (state.hls) {
      const oldHls = state.hls;
      state.hls = null;
      try { oldHls.stopLoad(); } catch (_err) {}
      try { oldHls.detachMedia(); } catch (_err) {}
      try { oldHls.destroy(); } catch (_err) {}
    }

    try {
      els.video.removeAttribute("src");
      els.video.load();
    } catch (_err) {}
  }

  function updateActiveBar(ch) {
    if (!ch) {
      els.activeDot.className = "status-dot";
      els.activeName.textContent = "Kanal Seçilmedi";
      els.activeRes.hidden = true;
      els.activeTz.hidden = true;
      els.activeMeta.textContent = "Durum, gecikme ve kaynak bilgisi burada görünür.";
      els.favBtn.disabled = true;
      els.rescanChannelBtn.disabled = true;
      els.failoverBtn.disabled = true;
      return;
    }

    els.activeDot.className = `status-dot ${ch.status}`;
    els.activeName.textContent = ch.display_name;

    if (ch.resolution_label && ch.resolution_label !== "Unknown") {
      els.activeRes.textContent = ch.resolution_label;
      els.activeRes.className = `res-badge${isHdLabel(ch.resolution_label) ? " hd" : ""}`;
      els.activeRes.hidden = false;
    } else {
      els.activeRes.hidden = true;
    }

    if (ch.using_timezone_fallback && ch.active_timezone_offset) {
      els.activeTz.textContent = `${ch.active_timezone_offset} saat dilimi yedeği`;
      els.activeTz.hidden = false;
    } else {
      els.activeTz.hidden = true;
    }

    const totalSources = (ch.sources || []).length;
    const onlineCount = ch.online_source_count || 0;
    const activeNum = Math.min((ch.active_source_index || 0) + 1, Math.max(totalSources, 1));
    const lat = ch.latency_ms ? `${ch.latency_ms} ms` : "-";
    const audioInfo = ch.audio_codec && ch.audio_codec !== "unknown" ? ch.audio_codec.toUpperCase() : "";
    const spdInfo = ch.throughput_kbps ? `${(ch.throughput_kbps / 1000).toFixed(1)} Mbps` : "";
    const gradeInfo = ch.status === "online" ? `Not: ${ch.tv_ready ? ch.tv_grade : "Eski"}` : "";
    const flagInfo = ch.status === "online" && !ch.tv_ready ? formatFlags(ch.quality_flags) : "";
    els.activeMeta.textContent =
      [ch.category, statusText(ch.status), gradeInfo, audioInfo, spdInfo, `Kaynak ${activeNum}/${onlineCount || totalSources}`, `Gecikme: ${lat}`, flagInfo]
        .filter(Boolean)
        .join(" · ") +
      (ch.error && ch.status !== "online" ? ` · Hata: ${ch.error}` : "");

    const isFav = state.favorites.has(ch.id);
    els.favBtn.textContent = isFav ? "★ Favorilerde" : "☆ Favori";
    els.favBtn.disabled = false;
    els.rescanChannelBtn.disabled = false;
    els.failoverBtn.disabled = false;
  }

  function playChannel(ch) {
    const token = ++state.playToken;
    state.activeChannelId = ch.id;
    renderChannelList();
    updateActiveBar(ch);
    destroyPlayer();

    if (ch.status !== "online") {
      state.isSwitchingAudio = false;
      showOverlay(
        `${ch.display_name} (${statusText(ch.status)})`,
        "Bu kanal şu an erişilebilir değil. 'Kanalı Yenile' ile tekrar deneyebilirsiniz."
      );
      return;
    }

    const streamUrl = `/api/proxy/${encodeURIComponent(ch.id)}/stream.m3u8?t=${Date.now()}`;
    hideOverlay();
    scheduleAudioFadeIn(token);

    if (window.Hls && window.Hls.isSupported()) {
      const hls = new window.Hls({
        enableWorker: true,
        lowLatencyMode: false,
        backBufferLength: 60,
        maxBufferLength: 30,
      });
      state.hls = hls;
      hls.on(window.Hls.Events.MEDIA_ATTACHED, () => {
        if (token !== state.playToken || state.hls !== hls) return;
        hls.loadSource(streamUrl);
      });
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        if (token !== state.playToken || state.hls !== hls) return;
        els.video.play().catch(() => {});
      });
      hls.on(window.Hls.Events.ERROR, (_ev, data) => {
        if (token !== state.playToken || state.hls !== hls) return;
        if (data && data.fatal) {
          cancelAudioTransition();
          state.isSwitchingAudio = false;
          showOverlay(
            "Yayın oynatılamadı",
            "Akış yanıt vermedi veya kesildi. 'Yedek Kaynağa Geç' butonunu deneyebilirsiniz."
          );
        }
      });
      hls.attachMedia(els.video);
    } else if (els.video.canPlayType("application/vnd.apple.mpegurl")) {
      els.video.src = streamUrl;
      els.video.play().catch(() => {});
    } else {
      cancelAudioTransition();
      state.isSwitchingAudio = false;
      showOverlay("Desteklenmeyen Tarayıcı", "Tarayıcınız HLS oynatmayı desteklemiyor.");
    }
  }

  async function toggleFavorite(channelId) {
    const resp = await fetch(`/api/channel/${encodeURIComponent(channelId)}/favorite`, {
      method: "POST",
      headers: adminHeaders(),
    });
    if (!resp.ok) {
      showToast("Favori güncellenemedi.");
      return;
    }
    const data = await resp.json();
    state.favorites = new Set(data.favorites || []);
    renderChannelList();
    if (state.activeChannelId === channelId) {
      updateActiveBar(getChannelById(channelId));
    }
  }

  async function refreshList(channelId = null, countryCode = null) {
    if (state.scanInProgress) {
      showToast("Bir tarama zaten devam ediyor.");
      return;
    }
    state.scanInProgress = true;
    syncScanButtons();

    const bodyPayload = {};
    if (channelId) bodyPayload.channel_id = channelId;
    else if (countryCode) bodyPayload.country = countryCode;

    try {
      const resp = await fetch("/api/refresh", {
        method: "POST",
        headers: adminHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(bodyPayload),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showToast(data.detail || "Tarama başlatılamadı.");
        return;
      }
      await fetchChannels();
      if (els.countriesModal && !els.countriesModal.hidden) {
        renderCountriesTable();
      }
      if (channelId) {
        showToast("Kanal yeniden tarandı.");
        if (state.activeChannelId === channelId) {
          const updated = getChannelById(channelId);
          if (updated && updated.status === "online") playChannel(updated);
        }
      } else if (countryCode) {
        const cfg = getCountryCfg(countryCode);
        const h = state.countryHealth[String(countryCode).toUpperCase()];
        const label = (cfg && cfg.label) || countryCode;
        const readyN = h ? h.tv_ready : 0;
        showToast(`${label} yenilendi: ${readyN} TV-Hazır kanal.`);
      } else {
        showToast(`Tarama bitti: ${data.summary?.online_count ?? 0} aktif kanal.`);
      }
    } catch (_err) {
      showToast("Sunucuya ulaşılamadı.");
    } finally {
      state.scanInProgress = false;
      syncScanButtons();
    }
  }

  async function triggerFailover() {
    if (!state.activeChannelId) return;
    els.failoverBtn.disabled = true;
    els.failoverBtn.textContent = "Geçiliyor...";
    try {
      const resp = await fetch(`/api/channel/${encodeURIComponent(state.activeChannelId)}/failover`, {
        method: "POST",
        headers: adminHeaders(),
      });
      const data = await resp.json();
      showToast(data.message || "İşlem tamamlandı.");
      await fetchChannels();
      const updated = getChannelById(state.activeChannelId);
      if (updated) {
        playChannel(updated);
      }
    } catch (_err) {
      showToast("Failover sırasında hata oluştu.");
    } finally {
      els.failoverBtn.textContent = "Yedek Kaynağa Geç";
      els.failoverBtn.disabled = false;
    }
  }

  function setPublishStatus(text, kind = "info") {
    if (!els.publishStatusBox) return;
    if (!text) {
      els.publishStatusBox.hidden = true;
      els.publishStatusBox.textContent = "";
      return;
    }
    els.publishStatusBox.hidden = false;
    els.publishStatusBox.className = `publish-status ${kind}`;
    els.publishStatusBox.textContent = text;
  }

  async function triggerPublish() {
    if (state.publishInProgress || !state.isAdmin) return;
    state.publishInProgress = true;
    const origTop = els.publishBtn ? els.publishBtn.textContent : "";
    const origModal = els.modalPublishBtn ? els.modalPublishBtn.textContent : "";
    if (els.publishBtn) {
      els.publishBtn.disabled = true;
      els.publishBtn.textContent = "Gönderiliyor...";
    }
    if (els.modalPublishBtn) {
      els.modalPublishBtn.disabled = true;
      els.modalPublishBtn.textContent = "Gönderiliyor...";
    }
    setPublishStatus("Yapılandırma gizlilik kontrolünden geçirilip GitHub'a gönderiliyor...", "info");

    try {
      const resp = await fetch("/api/publish", {
        method: "POST",
        headers: adminHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ trigger_workflow: true }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        const msg = data.detail || data.message || "Yayınlama başarısız.";
        setPublishStatus(`Hata: ${msg}`, "error");
        showToast(msg, 4500);
      } else {
        const msg = data.message || "Tamamlandı.";
        setPublishStatus(msg, "ok");
        showToast(msg, 4000);
      }
    } catch (_err) {
      setPublishStatus("Sunucuya ulaşılamadı.", "error");
      showToast("Sunucuya ulaşılamadı.");
    } finally {
      state.publishInProgress = false;
      if (els.publishBtn) {
        els.publishBtn.disabled = false;
        els.publishBtn.textContent = origTop;
      }
      if (els.modalPublishBtn) {
        els.modalPublishBtn.disabled = false;
        els.modalPublishBtn.textContent = origModal;
      }
    }
  }

  function populateCountryDropdown() {
    els.addCountrySelect.innerHTML = `<option value="">— Seçiniz veya elle yazın —</option>`;
    const entries = Object.entries(state.knownCountries).sort((a, b) => a[1].localeCompare(b[1], "tr"));
    const existing = new Set(state.countries.map((c) => c.code));
    for (const [code, label] of entries) {
      const opt = document.createElement("option");
      opt.value = code;
      opt.textContent = `${label} (${code})${existing.has(code) ? " — ekli" : ""}`;
      els.addCountrySelect.appendChild(opt);
    }
  }

  function renderCountriesTable() {
    els.countriesTable.innerHTML = "";
    for (const rec of state.countries) {
      const h = state.countryHealth[rec.code] || null;
      const healthHtml = h
        ? `<span class="health-pill ${escapeHtml(h.status)}">${escapeHtml(h.status === "ok" ? "OK" : h.status === "empty_alert" ? "BOŞ!" : "DÜŞÜK")} · ${h.tv_ready}/${h.online}</span>`
        : `<span class="health-pill ok">Henüz taranmadı</span>`;

      const row = document.createElement("div");
      row.className = "country-row";
      row.innerHTML = `
        <div class="country-row-top">
          <div class="country-row-title">
            <span class="country-badge color-${escapeHtml(rec.color || "slate")}">${escapeHtml(rec.code)}</span>
            <strong>${escapeHtml(rec.label)}</strong>
            ${healthHtml}
          </div>
          <div class="country-row-actions">
            <label class="inline-check"><input type="checkbox" data-field="enabled" ${rec.enabled ? "checked" : ""} /> Aktif</label>
            <button class="btn btn-small btn-secondary" data-action="scan" data-country-enabled="${rec.enabled ? "1" : "0"}" ${!rec.enabled || state.scanInProgress ? "disabled" : ""}>Tara</button>
            <button class="btn btn-small btn-primary" data-action="save">Kaydet</button>
            <button class="btn btn-small btn-danger" data-action="delete">Sil</button>
          </div>
        </div>
        <div class="country-row-fields">
          <label><span>Grup Adı</span><input type="text" data-field="label" value="${escapeHtml(rec.label)}" /></label>
          <label><span>Sıra</span><input type="number" data-field="order" min="1" max="999" value="${rec.order}" /></label>
          <label><span>TV Limit</span><input type="number" data-field="tv_limit" min="0" max="250" value="${rec.tv_limit}" /></label>
          <label><span>Mod</span>
            <select data-field="scan_mode">
              <option value="smart_cap" ${rec.scan_mode === "smart_cap" ? "selected" : ""}>smart_cap</option>
              <option value="all" ${rec.scan_mode === "all" ? "selected" : ""}>all</option>
            </select>
          </label>
          <label><span>Aday Kotası</span><input type="number" data-field="max_scan_candidates" min="0" max="600" value="${rec.max_scan_candidates}" /></label>
        </div>
        <div class="country-row-wide">
          <label><span>Sabitlenen Kanallar (pinned, virgülle)</span><input type="text" data-field="pinned_channels" value="${escapeHtml((rec.pinned_channels || []).join(", "))}" /></label>
          <label><span>Hariç Tutulan Kanallar (exclude, virgülle)</span><input type="text" data-field="exclude_channels" value="${escapeHtml((rec.exclude_channels || []).join(", "))}" /></label>
        </div>
      `;

      row.querySelector('[data-action="scan"]').addEventListener("click", () => {
        refreshList(null, rec.code);
      });

      row.querySelector('[data-action="save"]').addEventListener("click", async () => {
        const splitCsv = (v) => String(v || "").split(",").map((s) => s.trim()).filter(Boolean);
        const payload = {
          label: row.querySelector('[data-field="label"]').value.trim(),
          enabled: row.querySelector('[data-field="enabled"]').checked,
          order: parseInt(row.querySelector('[data-field="order"]').value, 10) || rec.order,
          tv_limit: parseInt(row.querySelector('[data-field="tv_limit"]').value, 10) || 0,
          scan_mode: row.querySelector('[data-field="scan_mode"]').value,
          max_scan_candidates: parseInt(row.querySelector('[data-field="max_scan_candidates"]').value, 10) || 0,
          pinned_channels: splitCsv(row.querySelector('[data-field="pinned_channels"]').value),
          exclude_channels: splitCsv(row.querySelector('[data-field="exclude_channels"]').value),
        };
        const resp = await fetch(`/api/countries/${encodeURIComponent(rec.code)}`, {
          method: "PATCH",
          headers: adminHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.detail || "Güncelleme başarısız.");
          return;
        }
        state.countries = data.countries || state.countries;
        renderCountriesTable();
        populateCountryDropdown();
        await fetchChannels();
        showToast(`${rec.code} güncellendi.`);
      });

      row.querySelector('[data-action="delete"]').addEventListener("click", async () => {
        if (!window.confirm(`${rec.label} (${rec.code}) ülkesini listeden silmek istediğinize emin misiniz?`)) return;
        const resp = await fetch(`/api/countries/${encodeURIComponent(rec.code)}`, {
          method: "DELETE",
          headers: adminHeaders(),
        });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.detail || "Silme başarısız.");
          return;
        }
        state.countries = data.countries || [];
        renderCountriesTable();
        populateCountryDropdown();
        await fetchChannels();
        showToast(`${rec.code} silindi.`);
      });

      els.countriesTable.appendChild(row);
    }
  }

  async function openCountriesModal() {
    if (!state.isAdmin) return;
    els.countriesModal.hidden = false;
    setPublishStatus("");
    try {
      const resp = await fetch("/api/countries", { cache: "no-store" });
      if (!resp.ok) {
        showToast("Ülke listesi yüklenemedi.");
        return;
      }
      const data = await resp.json();
      state.countries = data.countries || [];
      state.knownCountries = data.known_countries || {};
      populateCountryDropdown();
      renderCountriesTable();
    } catch (_err) {
      showToast("Ülke listesi yüklenemedi.");
    }
  }

  async function runCountryPreview() {
    const code = (els.addCountryCode.value || els.addCountrySelect.value || "").trim();
    if (!code) {
      showToast("Önce bir ülke kodu seçin veya yazın.");
      return;
    }
    els.previewCountryBtn.disabled = true;
    els.previewCountryBtn.textContent = "Test ediliyor...";
    els.previewBox.hidden = false;
    els.previewBox.className = "preview-box";
    els.previewBox.textContent = "iptv-org kataloğu doğrulanıyor ve en iyi 12 aday test ediliyor...";

    try {
      const resp = await fetch("/api/countries/preview", {
        method: "POST",
        headers: adminHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({
          code,
          label: els.addCountryLabel.value.trim() || null,
          scan_mode: els.addCountryScanMode.value,
          max_scan_candidates: parseInt(els.addCountryMaxCand.value, 10) || 150,
          sample_probe_limit: 12,
        }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        els.previewBox.className = "preview-box error";
        els.previewBox.textContent = `Doğrulama başarısız: ${data.detail || data.error || "bilinmeyen hata"}`;
        return;
      }
      const warnLine = data.warning ? `<div style="color:#fde047;margin-bottom:4px;">⚠ ${escapeHtml(data.warning)}</div>` : "";
      const itemsHtml = (data.sample_channels || [])
        .map((c) => {
          const st = c.tv_ready ? `TV-Hazır (${c.tv_grade})` : statusText(c.status);
          return `<li><span>${escapeHtml(c.display_name)}</span><span>${escapeHtml(st)} · ${escapeHtml(c.resolution_label)}</span></li>`;
        })
        .join("");
      els.previewBox.className = "preview-box";
      els.previewBox.innerHTML = `
        ${warnLine}
        <div><b>${escapeHtml(data.label)} (${escapeHtml(data.code)})</b> — HTTP ${data.status_code} · Ham: ${data.raw_entries} → Filtre: ${data.after_filter_count} → Seçilen: ${data.selected_candidates} · Örnek Test: <b>${data.sample_tv_ready}/${data.sampled_count} TV-Hazır</b> (${data.sample_online} aktif)</div>
        <ul class="preview-list">${itemsHtml}</ul>
      `;
    } catch (_err) {
      els.previewBox.className = "preview-box error";
      els.previewBox.textContent = "Ön izleme sırasında sunucu hatası oluştu.";
    } finally {
      els.previewCountryBtn.disabled = false;
      els.previewCountryBtn.textContent = "Ön İzle / Test Et";
    }
  }

  async function saveNewCountry() {
    const code = (els.addCountryCode.value || els.addCountrySelect.value || "").trim();
    if (!code) {
      showToast("Önce bir ülke kodu seçin veya yazın.");
      return;
    }
    els.saveCountryBtn.disabled = true;
    els.saveCountryBtn.textContent = "Doğrulanıyor...";
    try {
      const resp = await fetch("/api/countries", {
        method: "POST",
        headers: adminHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({
          code,
          label: els.addCountryLabel.value.trim() || null,
          tv_limit: parseInt(els.addCountryTvLimit.value, 10) || 30,
          scan_mode: els.addCountryScanMode.value,
          max_scan_candidates: parseInt(els.addCountryMaxCand.value, 10) || 150,
          enabled: true,
        }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        showToast(data.detail || "Ülke eklenemedi.", 4000);
        return;
      }
      state.countries = data.countries || [];
      renderCountriesTable();
      populateCountryDropdown();
      await fetchChannels();
      els.addCountryCode.value = "";
      els.addCountryLabel.value = "";
      els.addCountrySelect.value = "";
      const warnMsg = data.warning ? ` (${data.warning})` : "";
      showToast(`${data.country.label} (${data.country.code}) eklendi${warnMsg}. Taramak için 'Listeyi Şimdi Yenile' kullanabilirsiniz.`, 4500);
    } catch (_err) {
      showToast("Ülke eklenirken hata oluştu.");
    } finally {
      els.saveCountryBtn.disabled = false;
      els.saveCountryBtn.textContent = "Kaydet & Ekle";
    }
  }

  // Event bindings
  els.searchInput.addEventListener("input", () => {
    state.search = els.searchInput.value;
    renderCategories();
    renderChannelList();
  });

  els.viewTabs.addEventListener("click", (e) => {
    const btn = e.target.closest(".tab");
    if (!btn) return;
    state.view = btn.dataset.view;
    els.viewTabs.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === btn));
    renderCountryInfoBanner();
    renderCategories();
    renderChannelList();
  });

  els.showTzToggle.addEventListener("change", () => {
    state.showTz = els.showTzToggle.checked;
    renderCountryInfoBanner();
    renderCategories();
    renderChannelList();
  });

  els.refreshBtn.addEventListener("click", () => {
    refreshList(null, state.country !== "ALL" ? state.country : null);
  });
  els.rescanChannelBtn.addEventListener("click", () => {
    if (state.activeChannelId) refreshList(state.activeChannelId);
  });
  els.failoverBtn.addEventListener("click", triggerFailover);
  els.favBtn.addEventListener("click", () => {
    if (state.activeChannelId) toggleFavorite(state.activeChannelId);
  });

  els.autoRefreshToggle.addEventListener("change", async () => {
    const enabled = els.autoRefreshToggle.checked;
    const resp = await fetch("/api/settings", {
      method: "POST",
      headers: adminHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ auto_refresh_enabled: enabled }),
    });
    if (resp.ok) {
      showToast(enabled ? "Otomatik yenileme açıldı (2 saat)." : "Otomatik yenileme kapatıldı.");
    }
  });

  els.lgModalBtn.addEventListener("click", () => {
    els.lgCard.scrollIntoView({ behavior: "smooth", block: "center" });
  });

  if (els.countriesBtn) els.countriesBtn.addEventListener("click", openCountriesModal);
  if (els.closeCountriesModal) {
    els.closeCountriesModal.addEventListener("click", () => {
      els.countriesModal.hidden = true;
    });
  }
  if (els.countriesModal) {
    els.countriesModal.addEventListener("click", (e) => {
      if (e.target === els.countriesModal) els.countriesModal.hidden = true;
    });
  }
  if (els.publishBtn) els.publishBtn.addEventListener("click", triggerPublish);
  if (els.modalPublishBtn) els.modalPublishBtn.addEventListener("click", triggerPublish);
  if (els.addCountrySelect) {
    els.addCountrySelect.addEventListener("change", () => {
      const code = els.addCountrySelect.value;
      if (code) {
        els.addCountryCode.value = code.toLowerCase();
        els.addCountryLabel.value = state.knownCountries[code] || "";
      }
    });
  }
  if (els.previewCountryBtn) els.previewCountryBtn.addEventListener("click", runCountryPreview);
  if (els.saveCountryBtn) els.saveCountryBtn.addEventListener("click", saveNewCountry);

  els.video.addEventListener("volumechange", () => {
    if (state.isSwitchingAudio) return;
    state.userVolume = els.video.volume;
    state.userMuted = els.video.muted;
    try {
      localStorage.setItem("tv_user_volume", String(state.userVolume));
      localStorage.setItem("tv_user_muted", state.userMuted ? "1" : "0");
    } catch (_err) {}
  });

  // Boot: fetch session silently first so admin buttons only show on localhost
  fetchAdminSession().finally(() => {
    fetchChannels().catch(() => {
      els.channelList.innerHTML = `<div class="empty-state">Veriler yüklenemedi. Önce 'Listeyi Şimdi Yenile' butonuna basın.</div>`;
    });
  });
})();
