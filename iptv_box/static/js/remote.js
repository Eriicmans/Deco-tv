let currentView = "agenda"; // "agenda" | "channels"
let allChannels = [];
let allGroups = [];
let favorites = new Set();
let activeGroup = "__ALL__";
let agendaData = null;
let agendaLoading = false;
let liveScores = {};
let activeDayId = "";
let activeSport = "__ALL__";
let onlyPlayable = true;
let searchQuery = "";
let currentStatus = null;
let isDraggingVol = false;

const elList = document.getElementById("channelList");
const elChips = document.getElementById("chips");
const elSearch = document.getElementById("searchInput");
const elClear = document.getElementById("clearSearch");
const elViewToggleBtn = document.getElementById("viewToggleBtn");
const elAgendaControls = document.getElementById("agendaControls");
const elTodayLabel = document.getElementById("todayLabel");
const elPlayableToggle = document.getElementById("playableToggle");
const elCountPill = document.getElementById("countPill");
const elVolSlider = document.getElementById("volSlider");
const elVolVal = document.getElementById("volVal");
const elMuteBtn = document.getElementById("muteBtn");
const elRefresh = document.getElementById("refreshBtn");
const elHelpBtn = document.getElementById("helpBtn");
const elHelpLabel = document.getElementById("helpLabel");
const elPowerBtn = document.getElementById("powerBtn");
const elPowerModal = document.getElementById("powerModal");
const elSuspendActionBtn = document.getElementById("suspendActionBtn");
const elPoweroffActionBtn = document.getElementById("poweroffActionBtn");
const elCancelPowerBtn = document.getElementById("cancelPowerBtn");
const elAutoSuspendOverlay = document.getElementById("autoSuspendOverlay");
const elAsRingFg = document.getElementById("asRingFg");
const elAsCount = document.getElementById("asCount");
const elAsReason = document.getElementById("asReason");
const AS_RING_CIRCUMFERENCE = 2 * Math.PI * 64;
let autoSuspendCancelling = false;
let autoSuspendDeadlineMs = 0;
let autoSuspendWarnTotal = 60;
let autoSuspendTickTimer = null;
const elAudioBtn = document.getElementById("audioBtn");
const elAudioDropdown = document.getElementById("audioDropdown");
const elAudioTrackList = document.getElementById("audioTrackList");
const elAudioTrackCount = document.getElementById("audioTrackCount");
let audioMenuOpen = false;

function showToast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("show"), 2600);
}

async function api(path, method = "GET", body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  return res.json();
}

function initials(name) {
  return (name || "TV").replace(/[^A-Za-z0-9 ]/g, "").trim().slice(0, 3).toUpperCase() || "TV";
}

function getEventMinutes(ev) {
  const m = /^(\d{2}):(\d{2})$/.exec(ev.time || "");
  if (!m) return null;
  return parseInt(m[1], 10) * 60 + parseInt(m[2], 10);
}

function getActiveTodayEvents() {
  if (!agendaData || !agendaData.ok) return [];
  const now = new Date();
  const nowMins = now.getHours() * 60 + now.getMinutes();
  // Ocultar eventos ya terminados (empezados hace más de 2h15m)
  const cutoffMins = nowMins - 135;
  const firstDayId = (agendaData.days && agendaData.days.length) ? agendaData.days[0].id : "";
  return (agendaData.events || []).filter(ev => {
    if (firstDayId && ev.day_id !== firstDayId) return false;
    const sc = liveScores[ev.uid];
    if (sc && sc.state === "post") return false;
    if (sc && sc.state === "in") return true;
    const evMins = getEventMinutes(ev);
    if (evMins !== null && evMins < cutoffMins) return false;
    return true;
  });
}

function updateCountPill() {
  if (currentView === "agenda") {
    if (agendaData && agendaData.ok) {
      const active = getActiveTodayEvents();
      const n = onlyPlayable ? active.filter(e => e.has_playable).length : active.length;
      elCountPill.textContent = `${n} partidos`;
    } else {
      elCountPill.textContent = "Agenda";
    }
  } else {
    const n = currentStatus ? currentStatus.channel_count : allChannels.length;
    elCountPill.textContent = `${n} canales`;
  }
}

function setView(view) {
  currentView = view === "channels" ? "channels" : "agenda";
  const isChannels = currentView === "channels";
  elViewToggleBtn.classList.toggle("active", isChannels);
  elViewToggleBtn.setAttribute("aria-pressed", isChannels ? "true" : "false");
  elViewToggleBtn.title = isChannels ? "Volver a la agenda deportiva" : "Ver lista de canales por categoría";
  elAgendaControls.style.display = isChannels ? "none" : "flex";
  const elHeroTitle = document.getElementById("heroTitle");
  if (elHeroTitle) elHeroTitle.textContent = isChannels ? "Tus Canales" : "Agenda de Hoy";
  elSearch.placeholder = isChannels
    ? "Buscar canal (LaLiga, DAZN, F1, TDT...)"
    : "Buscar partido, equipo, competición o canal...";
  updateCountPill();
  if (!isChannels) {
    renderDayTabs();
  }
  renderChips();
  renderList();
  window.scrollTo({ top: 0, behavior: "instant" });
}

function renderDayTabs() {
  if (!agendaData || !agendaData.days || !agendaData.days.length) {
    elTodayLabel.textContent = "Hoy";
    return;
  }
  const d = agendaData.days[0];
  elTodayLabel.textContent = d.full_title
    ? d.full_title.replace(/^Partidos de\s+/i, "").replace(/^./, c => c.toUpperCase())
    : (d.label || "Hoy");
}

function renderChips() {
  if (currentView === "agenda") {
    const active = getActiveTodayEvents().filter(e => !onlyPlayable || e.has_playable);
    const presentSports = new Set(active.map(e => e.sport));
    const sports = ((agendaData && agendaData.sports) ? agendaData.sports : []).filter(sp => presentSports.has(sp));
    if (activeSport !== "__ALL__" && !presentSports.has(activeSport)) {
      activeSport = "__ALL__";
    }
    const items = [
      { id: "__ALL__", label: "Todos" },
      ...sports.map(sp => ({ id: sp, label: sp }))
    ];
    elChips.innerHTML = items.map(it =>
      `<button class="chip ${activeSport === it.id ? "active" : ""}" data-g="${escapeHtml(it.id)}">${escapeHtml(it.label)}</button>`
    ).join("");
    elChips.querySelectorAll(".chip").forEach(btn => {
      btn.onclick = () => {
        activeSport = btn.dataset.g;
        renderChips();
        renderList();
      };
    });
    return;
  }

  const items = [
    { id: "__FAV__", label: "★ Favoritos" },
    { id: "__ALL__", label: "Todos" },
    ...allGroups.map(g => ({ id: g, label: g }))
  ];
  elChips.innerHTML = items.map(it =>
    `<button class="chip ${activeGroup === it.id ? "active" : ""}" data-g="${escapeHtml(it.id)}">${escapeHtml(it.label)}</button>`
  ).join("");
  elChips.querySelectorAll(".chip").forEach(btn => {
    btn.onclick = () => {
      activeGroup = btn.dataset.g;
      renderChips();
      renderList();
    };
  });
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

function isMatchLikelyNow(ev) {
  const evMins = getEventMinutes(ev);
  if (evMins === null) return false;
  const now = new Date();
  const nowMins = now.getHours() * 60 + now.getMinutes();
  const diff = nowMins - evMins;
  return diff >= -10 && diff <= 125;
}

function renderAgenda() {
  if (agendaLoading && !agendaData) {
    elList.innerHTML = `<div class="empty">Cargando agenda deportiva...</div>`;
    return;
  }
  if (!agendaData || !agendaData.ok) {
    const err = (agendaData && agendaData.error) ? escapeHtml(agendaData.error) : "No se pudo cargar la agenda deportiva.";
    elList.innerHTML = `<div class="empty">${err}<br><br><button class="chip active" onclick="loadAgenda(true)">Reintentar</button></div>`;
    return;
  }

  const q = searchQuery.trim().toLowerCase();
  const events = getActiveTodayEvents().filter(ev => {
    if (onlyPlayable && !ev.has_playable) return false;
    if (activeSport !== "__ALL__" && ev.sport !== activeSport) return false;
    if (q) {
      const hay = [
        ev.title, ev.home, ev.away, ev.competition, ev.round, ev.sport,
        ...(ev.playable_channels || []).map(c => c.name),
        ...(ev.other_channels || [])
      ].join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (!events.length) {
    elList.innerHTML = `<div class="empty">${
      onlyPlayable
        ? "No quedan más partidos hoy disponibles en el deco con este filtro.<br>Prueba a desactivar «En el deco» o abrir la lista de canales."
        : "No quedan más partidos hoy con este filtro."
    }</div>`;
    return;
  }

  const activeId = currentStatus && currentStatus.channel ? currentStatus.channel.id : null;
  const st = currentStatus ? currentStatus.state : "idle";
  const isPlayingAny = Boolean(activeId && st !== "idle" && st !== "error");

  elList.innerHTML = events.map(ev => {
    const playChs = ev.playable_channels || [];
    const otherChs = ev.other_channels || [];
    const isEvPlaying = isPlayingAny && playChs.some(c => c.id === activeId);
    const nowFlag = isMatchLikelyNow(ev);
    const compText = [ev.competition, ev.round].filter(Boolean).join(" · ");
    const sc = liveScores[ev.uid] || null;

    let scoreBadgeHtml = "";
    if (sc && sc.badge) {
      if (sc.state === "in") {
        scoreBadgeHtml = `<span class="score-badge live"><span class="score-dot"></span>${escapeHtml(sc.badge)}</span>`;
      } else if (sc.state === "post") {
        scoreBadgeHtml = `<span class="score-badge final">${escapeHtml(sc.badge)}</span>`;
      }
    }

    let teamsHtml = "";
    if (ev.type === "match" && ev.away) {
      const hLogo = ev.home_logo ? `<img class="team-logo" src="${escapeHtml(ev.home_logo)}" loading="lazy" alt="" onerror="this.remove()">` : "";
      const aLogo = ev.away_logo ? `<img class="team-logo" src="${escapeHtml(ev.away_logo)}" loading="lazy" alt="" onerror="this.remove()">` : "";
      const scoreCls = sc ? (sc.state === "in" ? "live" : "final") : "";
      const hScoreHtml = sc ? `<span class="score-pill ${scoreCls}">${escapeHtml(sc.home_score)}</span>` : "";
      const aScoreHtml = sc ? `<span class="score-pill ${scoreCls}">${escapeHtml(sc.away_score)}</span>` : "";
      teamsHtml = `
        <div class="team-row">
          <span class="team-part">${hLogo}<span class="team-name">${escapeHtml(ev.home)}</span></span>
          ${hScoreHtml}
        </div>
        <div class="team-row">
          <span class="team-part">${aLogo}<span class="team-name">${escapeHtml(ev.away)}</span></span>
          ${aScoreHtml}
        </div>
      `;
    } else {
      teamsHtml = `<span>${escapeHtml(ev.title)}</span>`;
    }

    const playBtns = playChs.map(c => {
      const cur = isPlayingAny && c.id === activeId;
      const logo = c.logo ? `<img src="${escapeHtml(c.logo)}" loading="lazy" alt="" onerror="this.remove()">` : "";
      const opts = c.options_count > 1 ? `<span class="play-ch-opts">${c.options_count} opc</span>` : "";
      return `
        <button class="play-ch-btn ${cur ? "active" : ""}" type="button" onclick="playAgendaChannel('${escapeHtml(c.id)}', '${escapeHtml(ev.uid)}')">
          <span class="play-ch-icon" aria-hidden="true">▶</span>
          ${logo}
          <span>${escapeHtml(c.name)}</span>
          ${opts}
        </button>
      `;
    }).join("");

    const otherTags = !playChs.length
      ? otherChs.slice(0, 3).map(n => `<span class="other-ch-tag">${escapeHtml(n)}</span>`).join("")
      : "";

    const isLiveCard = Boolean((sc && sc.state === "in") || (!sc && nowFlag));
    return `
      <article class="match-card ${isLiveCard ? "live" : ""} ${isEvPlaying ? "playing" : ""} ${!ev.has_playable ? "unavailable" : ""}">
        <div class="match-meta">
          <div class="match-meta-left">
            <span class="match-time ${isLiveCard ? "now" : ""}">${escapeHtml(ev.time || "--:--")}</span>
            ${scoreBadgeHtml}
            <span class="match-comp">${escapeHtml(compText)}</span>
          </div>
          <span class="match-sport">${escapeHtml(ev.sport)}</span>
        </div>
        <div class="match-teams">${teamsHtml}</div>
        <div class="match-channels">${playBtns}${otherTags}</div>
      </article>
    `;
  }).join("");
}

function renderList() {
  if (currentView === "agenda") {
    renderAgenda();
    return;
  }
  renderChannelsList();
}

function renderChannelsList() {
  const q = searchQuery.trim().toLowerCase();
  const filtered = allChannels.filter(ch => {
    if (activeGroup === "__FAV__" && !favorites.has(ch.id)) return false;
    if (activeGroup !== "__ALL__" && activeGroup !== "__FAV__" && ch.group !== activeGroup) return false;
    if (q && !ch.name.toLowerCase().includes(q) && !ch.group.toLowerCase().includes(q)) return false;
    return true;
  });

  if (!filtered.length) {
    elList.innerHTML = `<div class="empty">${
      activeGroup === "__FAV__"
        ? "Aún no tienes favoritos. Pulsa ★ en cualquier canal."
        : "No se encontraron canales con ese filtro."
    }</div>`;
    return;
  }

  const activeId = currentStatus && currentStatus.channel ? currentStatus.channel.id : null;
  const st = currentStatus ? currentStatus.state : "idle";

  elList.innerHTML = filtered.map(ch => {
    const isActive = activeId === ch.id && st !== "idle" && st !== "error";
    const isFav = favorites.has(ch.id);
    const badge = isActive
      ? (st === "connecting"
          ? '<span class="live-badge connecting">Conectando</span>'
          : '<span class="live-badge">En directo</span>')
      : "";
    const logoHtml = ch.logo
      ? `<img src="${escapeHtml(ch.logo)}" loading="lazy" alt="" onerror="this.remove()">`
      : escapeHtml(initials(ch.name));

    return `
      <div class="channel ${isActive ? "active" : ""}" onclick="playChannel('${escapeHtml(ch.id)}')">
        <div class="logo-box">${logoHtml}</div>
        <div class="ch-info">
          <div class="ch-name">${escapeHtml(ch.name)}</div>
          <div class="ch-sub"><span>${escapeHtml(ch.group)}</span>${badge}</div>
        </div>
        <button class="fav-btn ${isFav ? "is-fav" : ""}" onclick="event.stopPropagation(); toggleFav('${escapeHtml(ch.id)}')" aria-label="Favorito">
          ${isFav ? "★" : "☆"}
        </button>
      </div>
    `;
  }).join("");
}

function renderStatus(st) {
  currentStatus = st;
  const dot = document.getElementById("aceDot");
  dot.className = "dot " + (st.acestream_ok ? "ok" : "bad");
  updateCountPill();

  if (st.favorites) {
    favorites = new Set(st.favorites);
  }

  const nowLogo = document.getElementById("nowLogo");
  const nowTitle = document.getElementById("nowTitle");
  const nowStatus = document.getElementById("nowStatus");
  const pauseBtn = document.getElementById("pauseBtn");
  const sibWrap = document.getElementById("siblings");

  const elApp = document.querySelector(".app");
  const elDock = document.getElementById("dock");
  const showDock = Boolean(st.channel && st.state !== "idle");
  if (elDock) elDock.classList.toggle("hidden", !showDock);
  if (elApp) elApp.classList.toggle("has-dock", showDock);
  if (!showDock) closeAudioMenu();

  if (showDock) {
    const activeEv = st.event && st.event.title ? st.event : null;
    nowTitle.textContent = activeEv ? activeEv.title : st.channel.name;
    nowLogo.innerHTML = st.channel.logo
      ? `<img src="${escapeHtml(st.channel.logo)}" alt="" onerror="this.remove()">`
      : escapeHtml(initials(st.channel.name));
    const baseMsg = st.message || (st.state === "playing" ? "En directo" : "Conectando...");
    const asInfo = st.auto_suspend || {};
    let graceSuffix = "";
    if (asInfo.phase === "grace" && asInfo.seconds_to_warning > 0) {
      const s = asInfo.seconds_to_warning;
      const lbl = s >= 60 ? `${Math.ceil(s / 60)} min` : `${s}s`;
      graceSuffix = ` · Auto-suspensión en ${lbl}`;
    }
    nowStatus.textContent = (activeEv ? `${st.channel.name} · ${baseMsg}` : baseMsg) + graceSuffix;
    nowStatus.className = "now-status " + (
      st.state === "error" ? "error" : st.state === "connecting" ? "connecting" : "live"
    );
    if (pauseBtn) pauseBtn.textContent = st.state === "paused" ? "Seguir" : "Pausa";

    if (st.siblings && st.siblings.length > 1) {
      sibWrap.innerHTML = st.siblings.map((s, idx) => {
        const labelMatch = s.name.match(/(opci[oó]n\s*\d+|1080p|720p|\*+)/i);
        const shortLabel = labelMatch ? labelMatch[0].toUpperCase() : `Señal ${idx + 1}`;
        const cur = s.id === st.channel.id;
        return `<button class="sib-pill ${cur ? "active" : ""}" onclick="playChannel('${escapeHtml(s.id)}', null, true)">${escapeHtml(shortLabel)}</button>`;
      }).join("");
    } else {
      sibWrap.innerHTML = "";
    }
  } else {
    nowLogo.textContent = "TV";
    nowTitle.textContent = "En espera";
    nowStatus.textContent = st.acestream_ok
      ? "Toca un canal para lanzarlo en la tele"
      : "Motor Ace Stream no responde";
    nowStatus.className = "now-status " + (st.acestream_ok ? "" : "error");
    if (pauseBtn) pauseBtn.textContent = "Pausa";
    sibWrap.innerHTML = "";
  }

  if (!isDraggingVol) {
    elVolSlider.value = st.volume;
    elVolVal.textContent = `${st.volume}%`;
  }
  elMuteBtn.textContent = st.muted ? "🔇" : "🔊";
  elRefresh.classList.toggle("spinning", Boolean(st.refreshing));
  elHelpBtn.classList.toggle("active", Boolean(st.help_active));
  elHelpLabel.textContent = "Ayuda";

  updateAutoSuspendUI(st.auto_suspend);
}

function paintAutoSuspendRing(remainingSec, totalSec) {
  const clamped = Math.max(0, Math.ceil(remainingSec));
  const total = Math.max(1, totalSec || 180);
  const ratio = Math.max(0, Math.min(1, remainingSec / total));
  const mins = Math.floor(clamped / 60);
  const secs = clamped % 60;
  elAsCount.textContent = mins > 0 ? `${mins}:${String(secs).padStart(2, "0")}` : String(clamped);
  const unitEl = elAutoSuspendOverlay.querySelector(".as-count-unit");
  if (unitEl) unitEl.textContent = mins > 0 ? "restantes" : "segundos";
  elAsRingFg.style.strokeDasharray = AS_RING_CIRCUMFERENCE.toFixed(2);
  elAsRingFg.style.strokeDashoffset = (AS_RING_CIRCUMFERENCE * (1 - ratio)).toFixed(2);
  elAutoSuspendOverlay.classList.toggle("urgent", clamped <= 30 && clamped > 15);
  elAutoSuspendOverlay.classList.toggle("critical", clamped <= 15);
}

function stopAutoSuspendLocalTick() {
  if (autoSuspendTickTimer) {
    clearInterval(autoSuspendTickTimer);
    autoSuspendTickTimer = null;
  }
}

function updateAutoSuspendUI(info) {
  const isWarning = Boolean(info && info.phase === "warning" && !autoSuspendCancelling);
  if (!isWarning) {
    stopAutoSuspendLocalTick();
    elAutoSuspendOverlay.classList.remove("open", "urgent", "critical");
    return;
  }

  closePowerModal();
  closeAudioMenu();
  const rem = Math.max(0, Number(info.remaining_seconds) || 0);
  autoSuspendWarnTotal = Math.max(1, Number(info.warning_seconds) || 60);
  autoSuspendDeadlineMs = Date.now() + rem * 1000;

  const reason = info.reason ? `${info.reason} ha terminado.` : "El partido ha terminado y el canal sigue abierto.";
  elAsReason.textContent = reason;
  paintAutoSuspendRing(rem, autoSuspendWarnTotal);
  elAutoSuspendOverlay.classList.add("open");

  if (!autoSuspendTickTimer) {
    autoSuspendTickTimer = setInterval(() => {
      const left = Math.max(0, (autoSuspendDeadlineMs - Date.now()) / 1000);
      paintAutoSuspendRing(left, autoSuspendWarnTotal);
    }, 250);
  }
}

async function cancelAutoSuspendFromOverlay() {
  if (autoSuspendCancelling) return;
  autoSuspendCancelling = true;
  stopAutoSuspendLocalTick();
  elAutoSuspendOverlay.classList.remove("open", "urgent", "critical");
  showToast("Suspensión automática cancelada");
  try {
    await api("/api/auto-suspend/cancel", "POST", {});
    await pollStatus();
  } catch (_) {
  } finally {
    autoSuspendCancelling = false;
  }
}

async function loadChannels() {
  const data = await api("/api/channels");
  allChannels = data.channels || [];
  allGroups = data.groups || [];
  favorites = new Set(data.favorites || []);
  updateCountPill();
  if (currentView === "channels") {
    renderChips();
    renderList();
  }
}

async function loadAgenda(force = false) {
  agendaLoading = true;
  if (currentView === "agenda" && !agendaData) {
    renderAgenda();
  }
  try {
    agendaData = await api(force ? "/api/agenda?force=1" : "/api/agenda");
  } catch (_) {
    if (!agendaData) {
      agendaData = { ok: false, error: "Error conectando con la agenda deportiva" };
    }
  } finally {
    agendaLoading = false;
  }
  updateCountPill();
  if (currentView === "agenda") {
    renderDayTabs();
    renderChips();
    renderAgenda();
  }
  loadLiveScores(force);
}

async function loadLiveScores(force = false) {
  if (document.hidden && !force) return;
  if (currentView !== "agenda" && !force) return;
  try {
    const res = await api(force ? "/api/scores?force=1" : "/api/scores");
    if (res && res.ok && res.scores) {
      liveScores = res.scores;
      updateCountPill();
      if (currentView === "agenda") {
        renderChips();
        renderAgenda();
      }
    }
  } catch (_) {}
}

async function pollStatus() {
  try {
    const prevId = currentStatus && currentStatus.channel ? currentStatus.channel.id : null;
    const prevState = currentStatus ? currentStatus.state : null;
    const st = await api("/api/status");
    renderStatus(st);
    const nextId = st.channel ? st.channel.id : null;
    if (prevId !== nextId || prevState !== st.state) {
      renderList();
    }
  } catch (_) {}
}

function playAgendaChannel(channelId, eventUid) {
  let evInfo = null;
  if (agendaData && Array.isArray(agendaData.events)) {
    const ev = agendaData.events.find(e => e.uid === eventUid);
    if (ev) {
      const title = (ev.type === "match" && ev.away)
        ? `${ev.home} vs ${ev.away}`
        : (ev.title || "");
      if (title) {
        evInfo = {
          uid: ev.uid || "",
          title,
          competition: ev.competition || "",
          sport: ev.sport || "",
          home: ev.home || "",
          away: ev.away || "",
          home_logo: ev.home_logo || "",
          away_logo: ev.away_logo || "",
        };
      }
    }
  }
  return playChannel(channelId, evInfo, false);
}

async function playChannel(id, eventInfo = null, preserveEvent = false) {
  closeAudioMenu();
  const label = (eventInfo && eventInfo.title)
    ? `Cargando ${eventInfo.title}...`
    : "Enviando canal a la tele...";
  showToast(label);
  const payload = { id };
  if (eventInfo) payload.event = eventInfo;
  if (preserveEvent) payload.preserve_event = true;
  await api("/api/play", "POST", payload);
  await pollStatus();
  renderList();
}

async function stopPlay() {
  closeAudioMenu();
  await api("/api/stop", "POST", {});
  await pollStatus();
  renderList();
}

async function togglePause() {
  await api("/api/pause", "POST", {});
  await pollStatus();
}

function closeAudioMenu() {
  if (!audioMenuOpen) return;
  audioMenuOpen = false;
  if (elAudioDropdown) elAudioDropdown.classList.remove("open");
  if (elAudioBtn) {
    elAudioBtn.classList.remove("audio-open");
    elAudioBtn.setAttribute("aria-expanded", "false");
  }
}

async function toggleAudioMenu(ev) {
  if (ev) ev.stopPropagation();
  if (audioMenuOpen) {
    closeAudioMenu();
    return;
  }

  audioMenuOpen = true;
  elAudioDropdown.classList.add("open");
  elAudioBtn.classList.add("audio-open");
  elAudioBtn.setAttribute("aria-expanded", "true");
  elAudioTrackCount.textContent = "";
  elAudioTrackList.innerHTML = `<div class="audio-dd-empty">Cargando pistas...</div>`;

  try {
    const data = await api("/api/audio");
    if (!audioMenuOpen) return;
    if (!data.playing) {
      elAudioTrackList.innerHTML = `<div class="audio-dd-empty">Reproduce un canal para elegir la pista de audio</div>`;
      return;
    }
    const tracks = data.tracks || [];
    if (!tracks.length) {
      elAudioTrackList.innerHTML = `<div class="audio-dd-empty">No hay pistas de audio disponibles</div>`;
      return;
    }
    elAudioTrackCount.textContent = `${tracks.length}`;
    elAudioTrackList.innerHTML = tracks.map(t => `
      <button class="audio-option ${t.selected ? "selected" : ""}" type="button" role="menuitemradio" aria-checked="${t.selected ? "true" : "false"}" onclick="selectAudioTrack(${Number(t.id)})">
        <span class="audio-option-main">
          <span class="audio-option-label">${escapeHtml(t.label)}</span>
          ${t.meta ? `<span class="audio-option-meta">${escapeHtml(t.meta)}</span>` : ""}
        </span>
        ${t.selected ? `<span class="audio-option-check" aria-hidden="true">✓</span>` : ""}
      </button>
    `).join("");
  } catch (_) {
    if (audioMenuOpen) {
      elAudioTrackList.innerHTML = `<div class="audio-dd-empty">No se pudieron cargar las pistas</div>`;
    }
  }
}

async function selectAudioTrack(trackId) {
  closeAudioMenu();
  try {
    const r = await api("/api/audio", "POST", { id: trackId });
    if (r.ok && r.audio) {
      showToast(`Audio: ${r.audio}`);
    } else {
      showToast(r.error || "No se pudo cambiar la pista de audio");
    }
  } catch (_) {
    showToast("Error cambiando la pista de audio");
  }
}

document.addEventListener("click", (e) => {
  if (!audioMenuOpen) return;
  if (!elAudioDropdown.contains(e.target) && !elAudioBtn.contains(e.target)) {
    closeAudioMenu();
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && audioMenuOpen) {
    closeAudioMenu();
  }
});

async function zap(dir) {
  closeAudioMenu();
  await api("/api/zap", "POST", { dir });
  await pollStatus();
  renderList();
}

async function toggleFav(id) {
  const res = await api("/api/favorite", "POST", { id });
  if (res.favorites) favorites = new Set(res.favorites);
  renderList();
}

async function toggleMute() {
  const next = !(currentStatus && currentStatus.muted);
  await api("/api/volume", "POST", { mute: next });
  await pollStatus();
}

elVolSlider.addEventListener("input", () => {
  isDraggingVol = true;
  elVolVal.textContent = `${elVolSlider.value}%`;
});
elVolSlider.addEventListener("change", async () => {
  isDraggingVol = false;
  await api("/api/volume", "POST", { level: Number(elVolSlider.value) });
  await pollStatus();
});

elSearch.addEventListener("input", () => {
  searchQuery = elSearch.value;
  elClear.classList.toggle("visible", searchQuery.length > 0);
  renderList();
});
elClear.addEventListener("click", () => {
  elSearch.value = "";
  searchQuery = "";
  elClear.classList.remove("visible");
  renderList();
  elSearch.focus();
});

elViewToggleBtn.addEventListener("click", () => {
  setView(currentView === "agenda" ? "channels" : "agenda");
});

elPlayableToggle.addEventListener("click", () => {
  onlyPlayable = !onlyPlayable;
  elPlayableToggle.classList.toggle("active", onlyPlayable);
  updateCountPill();
  renderChips();
  renderAgenda();
});

elRefresh.addEventListener("click", async () => {
  elRefresh.classList.add("spinning");
  showToast("Actualizando canales y agenda deportiva...");
  const res = await api("/api/refresh", "POST", {});
  await loadChannels();
  await loadAgenda(true);
  elRefresh.classList.remove("spinning");
  if (res.ok) {
    showToast(`Actualizado (${res.count || allChannels.length} canales)`);
  } else {
    showToast("Agenda actualizada; error al refrescar canales");
  }
});

elHelpBtn.addEventListener("click", async () => {
  const isOn = Boolean(currentStatus && currentStatus.help_active);
  const msg = isOn
    ? "¿Desactivar la asistencia remota (Ayuda OFF) para ahorrar recursos?"
    : "¿Activar la asistencia remota (Ayuda ON) para poder arreglar el Deco TV desde fuera?";
  if (!confirm(msg)) {
    return;
  }
  elHelpLabel.textContent = isOn ? "Cerrando..." : "Activando...";
  try {
    const res = await api("/api/help", "POST", { action: isOn ? "stop" : "start" });
    if (res.ok) {
      showToast(res.active ? "Ayuda remota activada (deco-tv)" : "Ayuda remota desactivada");
    } else {
      showToast(res.error || "No se pudo cambiar el estado de ayuda");
    }
  } catch (_) {
    showToast("Error al cambiar el estado de ayuda remota");
  }
  await pollStatus();
});

function closePowerModal() {
  elPowerModal.classList.remove("open");
}

elPowerBtn.addEventListener("click", () => {
  elPowerModal.classList.add("open");
});

elCancelPowerBtn.addEventListener("click", closePowerModal);
elPowerModal.addEventListener("click", (e) => {
  if (e.target === elPowerModal) closePowerModal();
});

elSuspendActionBtn.addEventListener("click", async () => {
  closePowerModal();
  showToast("Suspendiendo el Deco TV...");
  try {
    await api("/api/suspend", "POST", {});
  } catch (_) {}
});

elAutoSuspendOverlay.addEventListener("click", cancelAutoSuspendFromOverlay);

elPoweroffActionBtn.addEventListener("click", async () => {
  closePowerModal();
  if (!confirm("¿Seguro que quieres apagar el portátil del todo? Para volver a encenderlo tendrás que pulsar su botón físico.")) {
    return;
  }
  showToast("Apagando el Deco TV...");
  try {
    await api("/api/poweroff", "POST", {});
  } catch (_) {}
});

// ---------- Panel desplegable de rendimiento ----------
const elPerfBtn = document.getElementById("perfBtn");
const elPerfDrawer = document.getElementById("perfDrawer");
const elPerfCloseBtn = document.getElementById("perfCloseBtn");
let perfOpen = false;
let perfTimer = null;

function setBar(el, pct) {
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
  el.style.width = `${clamped}%`;
  el.className = "bar-fill " + (clamped >= 85 ? "crit" : clamped >= 60 ? "warn" : "ok");
}

function fmtRate(kbps) {
  const v = Number(kbps) || 0;
  if (v >= 1024) return `${(v / 1024).toFixed(1)} MB/s`;
  return `${Math.round(v)} KB/s`;
}

function fmtNetMbps(kbps) {
  const mbps = ((Number(kbps) || 0) * 8) / 1024;
  if (mbps >= 1) return `${mbps.toFixed(1)} Mbps`;
  return `${Math.round(Number(kbps) || 0)} KB/s`;
}

function tempClass(t) {
  if (t >= 80) return "hot";
  if (t >= 65) return "warm";
  return "cool";
}

function renderMetrics(m) {
  if (!m) return;

  // Badge térmico
  const badge = document.getElementById("perfThermalBadge");
  const badgeTxt = document.getElementById("perfThermalText");
  const st = m.thermal_status || "unknown";
  badge.className = "thermal-badge" + (st !== "unknown" ? ` ${st}` : "");
  if (m.max_temp_c !== null && m.max_temp_c !== undefined) {
    const label = st === "hot" ? "Caliente" : st === "warm" ? "Tibio" : "Fresco";
    badgeTxt.textContent = `${label} · ${Math.round(m.max_temp_c)} °C`;
  } else {
    badgeTxt.textContent = "Activo";
  }

  // CPU
  const cpu = m.cpu || {};
  document.getElementById("mCpuPct").textContent = `${Math.round(cpu.percent || 0)}%`;
  setBar(document.getElementById("mCpuBar"), cpu.percent);
  const cpuParts = [];
  if (cpu.temp_c !== null && cpu.temp_c !== undefined) cpuParts.push(`${Math.round(cpu.temp_c)} °C`);
  if (cpu.freq_mhz) cpuParts.push(`${(cpu.freq_mhz / 1000).toFixed(2)} GHz`);
  if (cpu.load_1m !== undefined) cpuParts.push(`carga ${cpu.load_1m}`);
  document.getElementById("mCpuSub").textContent = cpuParts.join(" · ") || `${cpu.cores || 1} núcleos`;

  // RAM
  const ram = m.ram || {};
  document.getElementById("mRamPct").textContent = `${Math.round(ram.percent || 0)}%`;
  setBar(document.getElementById("mRamBar"), ram.percent);
  let ramSub = `${ram.used_gb ?? "--"} / ${ram.total_gb ?? "--"} GB`;
  if (ram.swap_used_gb && ram.swap_used_gb > 0.05) {
    ramSub += ` · swap ${ram.swap_used_gb} GB`;
  }
  document.getElementById("mRamSub").textContent = ramSub;

  // Disco
  const disk = m.disk || {};
  document.getElementById("mDiskLabel").textContent = `Disco (${disk.device || "HDD"})`;
  document.getElementById("mDiskPct").textContent = `${Math.round(disk.busy_percent || 0)}%`;
  setBar(document.getElementById("mDiskBar"), disk.busy_percent);
  const ioActive = (disk.read_kbps || 0) + (disk.write_kbps || 0) >= 2;
  const ioText = ioActive
    ? `↓${fmtRate(disk.read_kbps)} ↑${fmtRate(disk.write_kbps)}`
    : "En reposo";
  document.getElementById("mDiskSub").textContent = `${ioText} · ${disk.percent ?? "--"}% usado`;

  // Red
  const net = m.network || {};
  document.getElementById("mNetVal").textContent = `↓ ${fmtNetMbps(net.rx_kbps)}`;
  // Barra orientativa sobre 50 Mbps (suficiente para cualquier stream 1080p/4K)
  const netPct = Math.min(100, (((net.rx_kbps || 0) * 8) / 1024 / 50) * 100);
  setBar(document.getElementById("mNetBar"), netPct);
  document.getElementById("mNetSub").textContent = `↑ ${fmtNetMbps(net.tx_kbps)} · ${net.interface || "Red"}`;

  // GPU integrada (solo si el kernel expone frecuencias i915)
  const gpuBox = document.getElementById("mGpuBox");
  if (m.gpu) {
    gpuBox.style.display = "";
    document.getElementById("mGpuLabel").textContent = m.gpu.name || "GPU integrada";
    document.getElementById("mGpuPct").textContent = `${Math.round(m.gpu.percent || 0)}%`;
    setBar(document.getElementById("mGpuBar"), m.gpu.percent);
    document.getElementById("mGpuSub").textContent = m.gpu.max_mhz
      ? `${m.gpu.freq_mhz} / ${m.gpu.max_mhz} MHz`
      : `${m.gpu.freq_mhz} MHz`;
  } else {
    gpuBox.style.display = "none";
  }

  // Ventiladores
  const fans = m.fans || [];
  document.getElementById("perfFanInfo").textContent = fans.length
    ? fans.map(f => `${f.rpm} RPM`).join(" · ")
    : "";

  // Temperaturas detalladas
  const elTemps = document.getElementById("perfTemps");
  const temps = m.temperatures || [];
  if (!temps.length) {
    elTemps.innerHTML = `<span class="metric-sub">Sin sensores de temperatura disponibles</span>`;
  } else {
    elTemps.innerHTML = temps.map(t => {
      const cls = tempClass(t.temp_c);
      return `<span class="temp-pill ${cls}"><span class="tp-name">${escapeHtml(t.label)}</span><span class="tp-val">${Math.round(t.temp_c)}°C</span></span>`;
    }).join("");
  }
}

async function pollMetrics() {
  if (!perfOpen) return;
  try {
    const data = await api("/api/metrics");
    if (perfOpen) renderMetrics(data);
  } catch (_) {}
}

function setPerfOpen(open) {
  perfOpen = open;
  elPerfDrawer.classList.toggle("open", open);
  elPerfDrawer.setAttribute("aria-hidden", open ? "false" : "true");
  elPerfBtn.classList.toggle("active", open);
  elPerfBtn.setAttribute("aria-expanded", open ? "true" : "false");
  if (perfTimer) {
    clearInterval(perfTimer);
    perfTimer = null;
  }
  if (open) {
    if (window.scrollY > 40) {
      window.scrollTo({ top: 0, behavior: "smooth" });
    }
    pollMetrics();
    perfTimer = setInterval(pollMetrics, 2000);
  }
}

elPerfBtn.addEventListener("click", () => setPerfOpen(!perfOpen));
elPerfCloseBtn.addEventListener("click", () => setPerfOpen(false));

(async () => {
  setView("agenda");
  await Promise.all([loadChannels(), loadAgenda(false), pollStatus()]);
  setInterval(pollStatus, 1500);
  setInterval(() => loadAgenda(false), 10 * 60 * 1000);
  setInterval(() => loadLiveScores(false), 45 * 1000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && currentView === "agenda") {
      loadLiveScores(false);
    }
  });
})();
