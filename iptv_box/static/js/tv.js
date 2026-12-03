const TAGLINES = [
  "El fútbol te espera en directo",
  "Noche de estadio en tu salón",
  "Vive cada jugada en pantalla grande"
];

let wallpapers = [];
let wpIdx = 0;
let activeLayer = 0;
let quickChannels = [];
let selectedIdx = -1;

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

function updateClock() {
  const now = new Date();
  document.getElementById("clock").textContent = now.toLocaleTimeString("es-ES", {
    hour: "2-digit", minute: "2-digit"
  });
  document.getElementById("date").textContent = now.toLocaleDateString("es-ES", {
    weekday: "long", day: "numeric", month: "long"
  });
}

function showWallpaper(index) {
  if (!wallpapers.length) return;
  const url = wallpapers[index % wallpapers.length];
  const layerA = document.getElementById("bgLayerA");
  const layerB = document.getElementById("bgLayerB");
  const nextEl = activeLayer === 0 ? layerA : layerB;
  const prevEl = activeLayer === 0 ? layerB : layerA;

  const preloader = new Image();
  preloader.onload = () => {
    nextEl.classList.remove("active");
    nextEl.style.backgroundImage = `url("${url}")`;
    void nextEl.offsetWidth;
    nextEl.classList.add("active");
    prevEl.classList.remove("active");
    activeLayer = activeLayer === 0 ? 1 : 0;

    const titleEl = document.getElementById("taglineTitle");
    if (titleEl) {
      titleEl.textContent = TAGLINES[index % TAGLINES.length];
    }
  };
  preloader.src = url;
}

async function initWallpapers() {
  try {
    const res = await fetch("/api/wallpapers");
    const data = await res.json();
    if (Array.isArray(data.wallpapers) && data.wallpapers.length) {
      wallpapers = data.wallpapers;
    }
  } catch (_) {}

  if (wallpapers.length) {
    showWallpaper(0);
    if (wallpapers.length > 1) {
      setInterval(() => {
        if (!document.body.classList.contains("mode-focus")) {
          wpIdx = (wpIdx + 1) % wallpapers.length;
          showWallpaper(wpIdx);
        }
      }, 16000);
    }
  }
}

function renderQuick() {
  const strip = document.getElementById("quickStrip");
  strip.innerHTML = quickChannels.map((ch, i) => `
    <div class="quick-card ${i === selectedIdx ? "selected" : ""}" onclick="playById('${escapeHtml(ch.id)}')">
      <div class="quick-logo">${ch.logo ? `<img src="${escapeHtml(ch.logo)}" alt="" onerror="this.remove()">` : "TV"}</div>
      <div class="quick-name">${escapeHtml(ch.name)}</div>
    </div>
  `).join("");
}

async function playById(id) {
  await fetch("/api/play", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id })
  });
  poll();
}

async function loadQuick() {
  try {
    const data = await (await fetch("/api/channels")).json();
    const favs = new Set(data.favorites || []);
    const channels = data.channels || [];
    const favList = channels.filter(c => favs.has(c.id));
    if (favList.length) {
      quickChannels = favList.slice(0, 5);
    } else {
      const seen = new Set();
      quickChannels = [];
      for (const ch of channels) {
        if (!seen.has(ch.group)) {
          seen.add(ch.group);
          quickChannels.push(ch);
          if (quickChannels.length >= 5) break;
        }
      }
    }
    renderQuick();
  } catch (_) {}
}

async function poll() {
  try {
    const st = await (await fetch("/api/status")).json();
    const dot = document.getElementById("aceDot");
    const aceText = document.getElementById("aceText");
    dot.className = "dot " + (st.acestream_ok ? "ok" : "bad");
    aceText.textContent = st.acestream_ok
      ? `Ace Stream listo · ${st.channel_count} canales`
      : "Ace Stream desconectado";

    if (st.local_ip) {
      document.getElementById("remoteUrl").textContent = `http://${st.local_ip}:${st.port}`;
    }

    const loader = document.getElementById("loaderTrack");
    const msg = document.getElementById("focusMsg");

    if (st.state === "idle" || !st.channel) {
      document.body.classList.remove("mode-focus");
    } else {
      document.body.classList.add("mode-focus");

      const logoEl = document.getElementById("focusLogo");
      const matchupEl = document.getElementById("focusMatchup");
      const nameEl = document.getElementById("focusName");
      const ev = st.event && st.event.title ? st.event : null;
      const hasMatchup = Boolean(ev && ev.home && ev.away && (ev.home_logo || ev.away_logo));

      if (hasMatchup) {
        const metaParts = [ev.competition, st.channel.name].filter(Boolean);
        document.getElementById("focusGroup").textContent = metaParts.join(" · ") || "IPTV";
        logoEl.style.display = "none";
        nameEl.style.display = "none";
        const initialsOf = (s) => (s || "?").trim().slice(0, 3).toUpperCase();
        const hCrest = ev.home_logo
          ? `<img src="${escapeHtml(ev.home_logo)}" alt="" onerror="this.remove()">`
          : escapeHtml(initialsOf(ev.home));
        const aCrest = ev.away_logo
          ? `<img src="${escapeHtml(ev.away_logo)}" alt="" onerror="this.remove()">`
          : escapeHtml(initialsOf(ev.away));
        matchupEl.innerHTML = `
          <div class="focus-team">
            <div class="focus-crest">${hCrest}</div>
            <div class="focus-team-name">${escapeHtml(ev.home)}</div>
          </div>
          <div class="focus-vs">VS</div>
          <div class="focus-team">
            <div class="focus-crest">${aCrest}</div>
            <div class="focus-team-name">${escapeHtml(ev.away)}</div>
          </div>
        `;
        matchupEl.classList.add("visible");
      } else {
        matchupEl.classList.remove("visible");
        matchupEl.innerHTML = "";
        logoEl.style.display = "flex";
        nameEl.style.display = "block";
        logoEl.innerHTML = st.channel.logo
          ? `<img src="${escapeHtml(st.channel.logo)}" alt="" onerror="this.remove()">`
          : "TV";
        if (ev) {
          const metaParts = [ev.competition, st.channel.name].filter(Boolean);
          document.getElementById("focusGroup").textContent = metaParts.join(" · ") || "IPTV";
          nameEl.textContent = ev.title;
        } else {
          document.getElementById("focusGroup").textContent = st.channel.group || "IPTV";
          nameEl.textContent = st.channel.name || "Canal";
        }
      }

      loader.style.display = st.state === "connecting" ? "block" : "none";
      msg.textContent = st.message || (st.state === "playing" ? "En directo" : "Conectando...");
      msg.className = "focus-msg " + (st.state === "error" ? "error" : "");
    }

    const tvSuspendEl = document.getElementById("tvSuspendOverlay");
    const asInfo = st.auto_suspend || {};
    if (asInfo.phase === "warning") {
      const rem = Math.max(0, Number(asInfo.remaining_seconds) || 0);
      const totalWarn = Math.max(1, Number(asInfo.warning_seconds) || 180);
      const pct = Math.max(0, Math.min(100, (rem / totalWarn) * 100));
      const mins = Math.floor(rem / 60);
      const secs = rem % 60;
      const timeText = mins > 0 ? `${mins}:${String(secs).padStart(2, "0")}` : `${secs}s`;
      document.getElementById("tvSuspendCount").textContent = timeText;
      const barEl = document.getElementById("tvSuspendBar");
      if (barEl) barEl.style.width = `${pct}%`;
      const reasonEl = document.getElementById("tvSuspendReason");
      if (reasonEl) {
        reasonEl.textContent = asInfo.reason
          ? `${asInfo.reason} · El deco entrará en reposo pronto`
          : "El partido ha terminado · El deco entrará en reposo pronto";
      }
      tvSuspendEl.classList.add("open");
      tvSuspendEl.classList.toggle("critical", rem <= 30);
    } else {
      tvSuspendEl.classList.remove("open", "critical");
    }
  } catch (_) {}
}

document.addEventListener("keydown", e => {
  if (!quickChannels.length) return;
  if (e.key === "ArrowRight") {
    selectedIdx = (selectedIdx + 1) % quickChannels.length;
    renderQuick();
  } else if (e.key === "ArrowLeft") {
    selectedIdx = (selectedIdx - 1 + quickChannels.length) % quickChannels.length;
    renderQuick();
  } else if (e.key === "Enter" && selectedIdx >= 0) {
    playById(quickChannels[selectedIdx].id);
  }
});

updateClock();
setInterval(updateClock, 10000);
initWallpapers();
loadQuick();
setInterval(loadQuick, 30000);
poll();
setInterval(poll, 1000);
