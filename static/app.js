(() => {
  "use strict";

  const state = {
    channels: [],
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
    hls: null,
  };

  const els = {
    statReady: document.getElementById("statReady"),
    statOnline: document.getElementById("statOnline"),
    statGeo: document.getElementById("statGeo"),
    statOffline: document.getElementById("statOffline"),
    autoRefreshToggle: document.getElementById("autoRefreshToggle"),
    refreshBtn: document.getElementById("refreshBtn"),
    lgModalBtn: document.getElementById("lgModalBtn"),
    searchInput: document.getElementById("searchInput"),
    viewTabs: document.getElementById("viewTabs"),
    countryPills: document.getElementById("countryPills"),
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
    urlCuratedRedirect: document.getElementById("urlCuratedRedirect"),
    urlRu: document.getElementById("urlRu"),
    urlAz: document.getElementById("urlAz"),
    urlUk: document.getElementById("urlUk"),
    urlUs: document.getElementById("urlUs"),
    urlCuratedDirect: document.getElementById("urlCuratedDirect"),
    urlAllRedirect: document.getElementById("urlAllRedirect"),
    toast: document.getElementById("toast"),
  };

  let toastTimer = null;

  function showToast(msg, duration = 2800) {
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

  async function fetchChannels() {
    const resp = await fetch("/api/channels", { cache: "no-store" });
    if (!resp.ok) throw new Error("Kanal listesi alınamadı");
    const data = await resp.json();

    state.channels = data.channels || [];
    state.curatedIds = new Set(data.curated_ids || []);
    state.favorites = new Set(data.favorites || []);
    state.summary = data.summary || {};
    state.lanMode = Boolean(data.lan_mode);
    state.lanIp = data.lan_ip || "127.0.0.1";
    state.port = data.port || 8088;
    state.updatedAt = data.updated_at;

    els.autoRefreshToggle.checked = Boolean(data.settings && data.settings.auto_refresh_enabled);
    renderTopStats();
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

  function renderLgInfo() {
    const base = `http://${state.lanIp}:${state.port}`;
    els.lanIpChip.textContent = `IP: ${state.lanIp}:${state.port}`;
    els.urlCuratedRedirect.textContent = `${base}/tv.m3u`;
    if (els.urlRu) els.urlRu.textContent = `${base}/tv-ru.m3u`;
    if (els.urlAz) els.urlAz.textContent = `${base}/tv-az.m3u`;
    if (els.urlUk) els.urlUk.textContent = `${base}/tv-uk.m3u`;
    if (els.urlUs) els.urlUs.textContent = `${base}/tv-us.m3u`;
    els.urlCuratedDirect.textContent = `${base}/tv-direct.m3u`;
    els.urlAllRedirect.textContent = `${base}/tv-all.m3u`;

    if (state.lanMode) {
      els.lgModeHint.textContent =
        "LAN modu açık — ev ağınızdaki LG Smart TV bu adreslere doğrudan erişebilir (sadece yerel ağ IP'leri kabul edilir).";
    } else {
      els.lgModeHint.textContent =
        "Şu an güvenli localhost modundasınız. LG TV'den bağlanmak için sunucuyu '--lan' parametresiyle başlatın.";
    }
  }

  function renderCategories() {
    const cats = new Set(["Tümü"]);
    for (const ch of state.channels) {
      if (ch.category) cats.add(ch.category);
    }
    const order = ["Tümü", "Genel", "Haber", "Spor", "Film/Dizi", "Belgesel", "Kültür/Müzik", "Çocuk"];
    const sorted = Array.from(cats).sort((a, b) => {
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
      btn.textContent = cat;
      btn.addEventListener("click", () => {
        state.category = cat;
        renderCategories();
        renderChannelList();
      });
      els.categoryPills.appendChild(btn);
    }
  }

  function getFilteredChannels() {
    const q = state.search.trim().toLowerCase();
    return state.channels.filter((ch) => {
      if (!state.showTz && ch.is_timezone_variant) return false;
      if (state.view === "curated" && !state.curatedIds.has(ch.id)) return false;
      if (state.view === "favorites" && !state.favorites.has(ch.id)) return false;
      if (state.country !== "ALL" && (ch.country || "RU").toUpperCase() !== state.country) return false;
      if (state.category !== "Tümü" && ch.category !== state.category) return false;
      if (q) {
        const hay = `${ch.display_name || ""} ${ch.category || ""} ${ch.id || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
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
      const countryClass = chCountry === "AZ" ? " az" : (chCountry === "UK" ? " uk" : (chCountry === "US" ? " us" : ""));
      const countryBadge = `<span class="country-badge${countryClass}">${escapeHtml(chCountry)}</span>`;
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
        <button class="star-btn${isFav ? " fav" : ""}" title="Favori">${isFav ? "★" : "☆"}</button>
      `;

      item.addEventListener("click", (e) => {
        if (e.target.closest(".star-btn")) return;
        playChannel(ch);
      });

      item.querySelector(".star-btn").addEventListener("click", async (e) => {
        e.stopPropagation();
        await toggleFavorite(ch.id);
      });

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

  function destroyPlayer() {
    if (state.hls) {
      state.hls.destroy();
      state.hls = null;
    }
    els.video.pause();
    els.video.removeAttribute("src");
    els.video.load();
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
    state.activeChannelId = ch.id;
    renderChannelList();
    updateActiveBar(ch);
    destroyPlayer();

    if (ch.status !== "online") {
      showOverlay(
        `${ch.display_name} (${statusText(ch.status)})`,
        "Bu kanal şu an erişilebilir değil. 'Kanalı Yenile' ile tekrar deneyebilirsiniz."
      );
      return;
    }

    const streamUrl = `/api/proxy/${encodeURIComponent(ch.id)}/stream.m3u8?t=${Date.now()}`;
    hideOverlay();

    if (window.Hls && window.Hls.isSupported()) {
      const hls = new window.Hls({
        enableWorker: true,
        lowLatencyMode: false,
        backBufferLength: 60,
        maxBufferLength: 30,
      });
      state.hls = hls;
      hls.loadSource(streamUrl);
      hls.attachMedia(els.video);
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        els.video.play().catch(() => {});
      });
      hls.on(window.Hls.Events.ERROR, (_ev, data) => {
        if (data && data.fatal) {
          showOverlay(
            "Yayın oynatılamadı",
            "Akış yanıt vermedi veya kesildi. 'Yedek Kaynağa Geç' butonunu deneyebilirsiniz."
          );
        }
      });
    } else if (els.video.canPlayType("application/vnd.apple.mpegurl")) {
      els.video.src = streamUrl;
      els.video.play().catch(() => {});
    } else {
      showOverlay("Desteklenmeyen Tarayıcı", "Tarayıcınız HLS oynatmayı desteklemiyor.");
    }
  }

  async function toggleFavorite(channelId) {
    const resp = await fetch(`/api/channel/${encodeURIComponent(channelId)}/favorite`, { method: "POST" });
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

  async function refreshList(channelId = null) {
    const targetBtn = channelId ? els.rescanChannelBtn : els.refreshBtn;
    const origText = targetBtn.textContent;
    targetBtn.disabled = true;
    targetBtn.textContent = channelId ? "Taranıyor..." : "Tarama sürüyor...";

    try {
      const resp = await fetch("/api/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(channelId ? { channel_id: channelId } : {}),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showToast(data.detail || "Tarama başlatılamadı.");
        return;
      }
      await fetchChannels();
      showToast(channelId ? "Kanal yeniden tarandı." : `Tarama bitti: ${data.summary?.online_count ?? 0} aktif kanal.`);
      if (channelId && state.activeChannelId === channelId) {
        const updated = getChannelById(channelId);
        if (updated && updated.status === "online") playChannel(updated);
      }
    } catch (_err) {
      showToast("Sunucuya ulaşılamadı.");
    } finally {
      targetBtn.textContent = origText;
      targetBtn.disabled = false;
    }
  }

  async function triggerFailover() {
    if (!state.activeChannelId) return;
    els.failoverBtn.disabled = true;
    els.failoverBtn.textContent = "Geçiliyor...";
    try {
      const resp = await fetch(`/api/channel/${encodeURIComponent(state.activeChannelId)}/failover`, {
        method: "POST",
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

  // Event bindings
  els.searchInput.addEventListener("input", () => {
    state.search = els.searchInput.value;
    renderChannelList();
  });

  els.viewTabs.addEventListener("click", (e) => {
    const btn = e.target.closest(".tab");
    if (!btn) return;
    state.view = btn.dataset.view;
    els.viewTabs.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === btn));
    renderChannelList();
  });

  if (els.countryPills) {
    els.countryPills.addEventListener("click", (e) => {
      const btn = e.target.closest(".cat-pill");
      if (!btn) return;
      state.country = btn.dataset.country || "ALL";
      els.countryPills.querySelectorAll(".cat-pill").forEach((p) => p.classList.toggle("active", p === btn));
      renderChannelList();
    });
  }

  els.showTzToggle.addEventListener("change", () => {
    state.showTz = els.showTzToggle.checked;
    renderChannelList();
  });

  els.refreshBtn.addEventListener("click", () => refreshList(null));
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
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_refresh_enabled: enabled }),
    });
    if (resp.ok) {
      showToast(enabled ? "Otomatik yenileme açıldı (2 saat)." : "Otomatik yenileme kapatıldı.");
    }
  });

  els.lgModalBtn.addEventListener("click", () => {
    els.lgCard.scrollIntoView({ behavior: "smooth", block: "center" });
  });

  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const targetId = btn.getAttribute("data-copy-target");
      const text = document.getElementById(targetId)?.textContent || "";
      if (!text || text === "-") return;
      try {
        await navigator.clipboard.writeText(text);
        showToast("URL panoya kopyalandı!");
      } catch (_err) {
        showToast("Kopyalama başarısız; adresi elle seçip kopyalayabilirsiniz.");
      }
    });
  });

  fetchChannels().catch(() => {
    els.channelList.innerHTML = `<div class="empty-state">Veriler yüklenemedi. Önce 'Listeyi Şimdi Yenile' butonuna basın.</div>`;
  });
})();
