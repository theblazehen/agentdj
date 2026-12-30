(() => {
  "use strict";

  const POLL_MS = 1000;
  const RECENT_PREVIEW = 4;
  const STALE_S = 90;
  const qs = new URLSearchParams(window.location.search);
  const mockState = qs.get("state");
  const statusUrl = mockState ? `/api/status?state=${encodeURIComponent(mockState)}` : "/api/status";

  const $ = (id) => document.getElementById(id);

  const el = {
    connLabel: $("status-label"),
    volLevel: $("vol-level"),
    btnVolDown: $("btn-vol-down"),
    btnVolUp: $("btn-vol-up"),
    btnTheme: $("btn-theme"),
    errorBanner: $("error-banner"),
    errorTitle: $("error-title"),
    errorDetail: $("error-detail"),
    btnRetry: $("btn-retry"),
    layout: $("layout"),
    sleeveFrame: $("sleeve-frame"),
    trackTitle: $("track-title"),
    trackArtist: $("track-artist"),
    featureLine: $("feature-line"),
    whyBox: $("why-box"),
    whyLabel: $("why-label"),
    whyText: $("why-text"),
    playNotes: $("play-notes"),
    progressTrack: $("progress-track"),
    progressFill: $("progress-fill"),
    timePos: $("time-pos"),
    timeLen: $("time-len"),
    progressNote: $("progress-note"),
    btnPause: $("btn-pause"),
    btnSkip: $("btn-skip"),
    btnLike: $("btn-like"),
    btnDislike: $("btn-dislike"),
    btnDislikeSkip: $("btn-dislike-skip"),
    actionMsg: $("action-msg"),
    sayForm: $("say-form"),
    sayInput: $("say-input"),
    btnSay: $("btn-say"),
    btnRecentToggle: $("btn-recent-toggle"),
    recentList: $("recent-list"),
    nextSlot: $("next-slot"),
    failedBox: $("failed-box"),
    failedList: $("failed-list"),
    btnClearReqs: $("btn-clear-reqs"),
    reqList: $("req-list"),
    queueForm: $("queue-form"),
    queueInput: $("queue-input"),
    btnQueueNext: $("btn-queue-next"),
    btnQueueAfter: $("btn-queue-after"),
    queueFeedback: $("queue-feedback"),
    hitList: $("hit-list"),
    bucketAge: $("bucket-age"),
    sPresence: $("s-presence"),
    sPresenceSub: $("s-presence-sub"),
    sInput: $("s-input"),
    sInputSub: $("s-input-sub"),
    sWindow: $("s-window"),
    sWindowSub: $("s-window-sub"),
    sAudio: $("s-audio"),
    sAudioSub: $("s-audio-sub"),
    sensorExtra: $("sensor-extra"),
  };

  let lastStatus = null;
  let lastGoodAt = null;
  let pollTimer = null;
  let inFlight = false;
  let msgTimer = null;
  let lastSleeveKey = "";
  let lastRecentHtml = "";
  let showAllRecent = false;

  // ---------- Theme ----------

  function applyTheme(theme) {
    const t = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t);
    el.btnTheme.textContent = t === "dark" ? "Light theme" : "Dark theme";
    lastSleeveKey = "";
    if (lastStatus) renderSleeve(lastStatus);
    try {
      localStorage.setItem("agentdj-theme", t);
    } catch {
      // ignore storage restrictions
    }
  }

  function initTheme() {
    const forced = qs.get("theme");
    if (forced === "light" || forced === "dark") {
      applyTheme(forced);
      return;
    }
    let saved = null;
    try {
      saved = localStorage.getItem("agentdj-theme");
    } catch {
      // ignore
    }
    if (saved === "light" || saved === "dark") {
      applyTheme(saved);
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) {
      applyTheme("light");
    } else {
      applyTheme("dark");
    }
  }

  el.btnTheme.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    applyTheme(cur === "dark" ? "light" : "dark");
  });

  // ---------- Formatting ----------

  function mmss(seconds) {
    if (seconds == null || !Number.isFinite(Number(seconds)) || Number(seconds) < 0) {
      return "0:00";
    }
    const total = Math.floor(Number(seconds));
    const m = Math.floor(total / 60);
    const s = total % 60;
    const secStr = s < 10 ? `0${s}` : `${s}`;
    return `${m}:${secStr}`;
  }

  function relAgo(seconds) {
    if (seconds == null || !Number.isFinite(seconds)) return "";
    const s = Math.max(0, Math.round(seconds));
    if (s < 5) return "just now";
    if (s < 60) return `${s}s ago`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ago`;
    const h = Math.floor(m / 60);
    return `${h}h ago`;
  }

  function splitKey(key) {
    if (!key) return { title: "", artist: "" };
    const sep = " \u2014 ";
    const idx = key.indexOf(sep);
    if (idx === -1) return { title: key, artist: "" };
    return { title: key.slice(0, idx), artist: key.slice(idx + sep.length) };
  }

  function hash32(str) {
    let h = 2166136261 >>> 0;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619) >>> 0;
    }
    return h >>> 0;
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------- Generated Acoustic Sleeve (key/valence/energy colour + spinning platter) ----------

  // Muted studio record-sleeve hues per pitch class (no violet/indigo, no neon)
  const KEY_HUES = {
    C: 36,    // warm ochre
    "C#": 18, // burnt rust
    Db: 18,
    D: 138,   // sage moss
    "D#": 156,// pine green
    Eb: 156,
    E: 204,   // slate cerulean
    F: 356,   // burnt crimson
    "F#": 24, // warm bronze
    Gb: 24,
    G: 48,    // antique olive-gold
    "G#": 8,  // terracotta clay
    Ab: 8,
    A: 182,   // deep sea teal
    "A#": 30, // amber copper
    Bb: 30,
    B: 214,   // dusty cobalt
  };
  const FALLBACK_HUES = [36, 182, 356, 138, 204, 24, 48, 8, 156, 214, 30, 18];

  function sleevePalette(keyStr, valence, arousal, seed, isLight) {
    const pitchMatch = String(keyStr || "").trim().match(/^([A-G][#b]?)/i);
    const pitch = pitchMatch ? pitchMatch[1][0].toUpperCase() + (pitchMatch[1][1] || "") : "";
    const isMinor = /minor|\bm\b/i.test(String(keyStr || ""));
    const baseHue = KEY_HUES[pitch] !== undefined ? KEY_HUES[pitch] : FALLBACK_HUES[seed % FALLBACK_HUES.length];

    // Valence shifts companion hue & warmth; arousal lifts pigment clarity
    const vNorm = Math.max(0, Math.min(1, (valence - 1) / 8));
    const aNorm = Math.max(0, Math.min(1, (arousal - 1) / 8));
    const secondHue = (baseHue + (isMinor ? -26 : 28) + 360) % 360;
    // Keep companion hue clear of violet/indigo (245-315)
    const safeSecond = secondHue >= 245 && secondHue <= 315 ? (baseHue + 34) % 360 : secondHue;

    if (isLight) {
      const bgL = Math.round(92 - aNorm * 4 + vNorm * 2);
      const bgS = Math.round(14 + aNorm * 10);
      const discL = Math.round(84 - aNorm * 7);
      const discS = Math.round(16 + aNorm * 12);
      const priS = Math.round(44 + aNorm * 16);
      const priL = Math.round(40 - (isMinor ? 4 : 0) + vNorm * 6);
      const secS = Math.round(32 + vNorm * 14);
      const secL = Math.round(52 - aNorm * 6);
      return {
        bg: `hsl(${baseHue}, ${bgS}%, ${bgL}%)`,
        disc: `hsl(${baseHue}, ${discS}%, ${discL}%)`,
        ring: `hsl(${baseHue}, 14%, 72%)`,
        ringStrong: `hsl(${baseHue}, 20%, 56%)`,
        primary: `hsl(${baseHue}, ${priS}%, ${priL}%)`,
        secondary: `hsl(${safeSecond}, ${secS}%, ${secL}%)`,
        labelBg: `hsl(${baseHue}, ${Math.round(18 + vNorm * 14)}%, 95%)`,
        ink: `hsl(${baseHue}, 16%, 24%)`,
      };
    }

    const bgL = Math.round(11 + vNorm * 3);
    const bgS = Math.round(18 + aNorm * 10);
    const discL = Math.round(15 + vNorm * 4);
    const discS = Math.round(20 + aNorm * 12);
    const priS = Math.round(46 + aNorm * 18);
    const priL = Math.round(52 + vNorm * 8 - (isMinor ? 3 : 0));
    const secS = Math.round(34 + vNorm * 14);
    const secL = Math.round(44 + aNorm * 8);
    return {
      bg: `hsl(${baseHue}, ${bgS}%, ${bgL}%)`,
      disc: `hsl(${baseHue}, ${discS}%, ${discL}%)`,
      ring: `hsl(${baseHue}, 16%, 26%)`,
      ringStrong: `hsl(${baseHue}, 22%, 38%)`,
      primary: `hsl(${baseHue}, ${priS}%, ${priL}%)`,
      secondary: `hsl(${safeSecond}, ${secS}%, ${secL}%)`,
      labelBg: `hsl(${baseHue}, ${Math.round(26 + aNorm * 14)}%, ${Math.round(22 + vNorm * 6)}%)`,
      ink: `hsl(${baseHue}, 20%, 84%)`,
    };
  }

  function renderSleeve(status) {
    const play = status && status.play;
    const player = status && status.player;
    const bucket = status && status.last_bucket;
    const features = (play && play.features) || null;
    const active = Boolean(player && player.key && player.status !== "stopped");
    const isPlaying = Boolean(player && player.status === "playing" && player.key);
    const isLight = document.documentElement.getAttribute("data-theme") === "light";

    el.sleeveFrame.classList.toggle("is-playing", isPlaying);

    if (!active) {
      if (lastSleeveKey === `__idle__|${isLight}`) return;
      lastSleeveKey = `__idle__|${isLight}`;
      el.sleeveFrame.innerHTML = `
        <svg viewBox="0 0 360 360" role="img" aria-label="Idle platter">
          <rect width="360" height="360" fill="var(--sleeve-bg)"/>
          <circle cx="180" cy="180" r="132" fill="none" stroke="var(--sleeve-ring)" stroke-width="1.5"/>
          <circle cx="180" cy="180" r="96" fill="none" stroke="var(--sleeve-ring)" stroke-width="1" stroke-dasharray="4 6"/>
          <circle cx="180" cy="180" r="46" fill="none" stroke="var(--sleeve-ring)" stroke-width="1"/>
          <circle cx="180" cy="180" r="10" fill="none" stroke="var(--sleeve-line)" stroke-width="1.5"/>
          <circle cx="180" cy="180" r="3" fill="var(--sleeve-line)"/>
        </svg>
      `;
      document.documentElement.style.removeProperty("--record");
      return;
    }

    const seedStr = (play && (play.video_id || play.key)) || player.key || "track";
    const h = hash32(seedStr);
    const tempo = (features && typeof features.bpm === "number" && features.bpm) || (bucket && bucket.tempo) || (76 + (h % 72));
    const dbfs = bucket && typeof bucket.dbfs === "number" ? bucket.dbfs : -19;
    const valence = features && typeof features.valence === "number" ? features.valence : ((hash32(seedStr + "v") % 72) / 10 + 1.4);
    const arousal = features && typeof features.arousal === "number" ? features.arousal : Math.max(1.5, Math.min(8.8, (dbfs + 38) / 3.3));
    const vocalFrac = features && typeof features.vocal_frac === "number" ? features.vocal_frac : 0;
    const keyName = (features && features.key) || "";

    const cacheKey = `${seedStr}|${Math.round(tempo)}|${Math.round(arousal * 2)}|${Math.round(valence * 2)}|${keyName}|${isLight}`;
    if (cacheKey === lastSleeveKey) return;
    lastSleeveKey = cacheKey;

    const pal = sleevePalette(keyName, valence, arousal, h, isLight);
    document.documentElement.style.setProperty("--record", pal.primary);
    const cx = 180;
    const cy = 180;
    const rad = (deg) => ((deg - 90) * Math.PI) / 180;

    // Groove density reflects tempo (8 to 16 concentric rings)
    const ringCount = Math.max(8, Math.min(16, Math.round((tempo - 48) / 6.5)));
    const rings = [];
    for (let i = 0; i < ringCount; i++) {
      const r = 56 + (i * 86) / Math.max(1, ringCount - 1);
      const sw = i % 3 === 0 ? 1.25 : 0.85;
      const op = i % 2 === 0 ? 0.85 : 0.45;
      rings.push(`<circle cx="${cx}" cy="${cy}" r="${r.toFixed(1)}" fill="none" stroke="${pal.ring}" stroke-width="${sw}" opacity="${op}"/>`);
    }

    // Primary energy arc: sweep & stroke thickness driven by arousal
    const startDeg = h % 360;
    const sweepDeg = Math.max(68, Math.min(280, Math.round(52 + arousal * 25)));
    const rArc = 116;
    const ax1 = cx + rArc * Math.cos(rad(startDeg));
    const ay1 = cy + rArc * Math.sin(rad(startDeg));
    const ax2 = cx + rArc * Math.cos(rad(startDeg + sweepDeg));
    const ay2 = cy + rArc * Math.sin(rad(startDeg + sweepDeg));
    const largeArc = sweepDeg > 180 ? 1 : 0;
    const arcWidth = (6 + (arousal / 9) * 8).toFixed(1);

    // Secondary valence arc on inner track
    const vStart = (startDeg + 150 + Math.round(valence * 18)) % 360;
    const vSweep = Math.max(42, Math.min(165, Math.round(32 + valence * 15)));
    const rVal = 82;
    const vx1 = cx + rVal * Math.cos(rad(vStart));
    const vy1 = cy + rVal * Math.sin(rad(vStart));
    const vx2 = cx + rVal * Math.cos(rad(vStart + vSweep));
    const vy2 = cy + rVal * Math.sin(rad(vStart + vSweep));
    const vLarge = vSweep > 180 ? 1 : 0;

    // Rhythmic spokes scaled by arousal (2 quiet spokes up to 6 energetic spokes)
    const spokeCount = Math.max(2, Math.min(6, Math.round(1 + arousal * 0.6)));
    const spokes = [];
    for (let i = 0; i < spokeCount; i++) {
      const deg = (startDeg + (i * 360) / spokeCount) % 360;
      const a = rad(deg);
      const sx1 = cx + 48 * Math.cos(a);
      const sy1 = cy + 48 * Math.sin(a);
      const sx2 = cx + 140 * Math.cos(a);
      const sy2 = cy + 140 * Math.sin(a);
      spokes.push(`<line x1="${sx1.toFixed(1)}" y1="${sy1.toFixed(1)}" x2="${sx2.toFixed(1)}" y2="${sy2.toFixed(1)}" stroke="${pal.ringStrong}" stroke-width="1" opacity="0.7"/>`);
    }

    // Perimeter beat ticks (12 to 32 ticks based on tempo)
    const tickCount = Math.max(12, Math.min(32, Math.round(tempo / 4.5)));
    const ticks = [];
    for (let i = 0; i < tickCount; i++) {
      const deg = (i * 360) / tickCount;
      const a = rad(deg);
      const major = i % 4 === 0;
      const tx1 = cx + (major ? 145 : 148) * Math.cos(a);
      const ty1 = cy + (major ? 145 : 148) * Math.sin(a);
      const tx2 = cx + 154 * Math.cos(a);
      const ty2 = cy + 154 * Math.sin(a);
      ticks.push(`<line x1="${tx1.toFixed(1)}" y1="${ty1.toFixed(1)}" x2="${tx2.toFixed(1)}" y2="${ty2.toFixed(1)}" stroke="${major ? pal.ringStrong : pal.ring}" stroke-width="${major ? 1.5 : 1}"/>`);
    }

    // Center label geometric mark: inner vocal ring + orientation notch so rotation is clearly visible
    const vocalRing = vocalFrac > 0.05
      ? `<circle cx="${cx}" cy="${cy}" r="${(20 + vocalFrac * 18).toFixed(1)}" fill="none" stroke="${pal.primary}" stroke-width="2" stroke-dasharray="4 4" opacity="0.85"/>`
      : `<circle cx="${cx}" cy="${cy}" r="26" fill="none" stroke="${pal.ringStrong}" stroke-width="1.2"/>`;

    const notchX = cx + 38 * Math.cos(rad(startDeg));
    const notchY = cy + 38 * Math.sin(rad(startDeg));

    el.sleeveFrame.innerHTML = `
      <svg viewBox="0 0 360 360" role="img" aria-label="Generated acoustic sleeve">
        <rect width="360" height="360" fill="${pal.bg}"/>
        <circle cx="${cx}" cy="${cy}" r="144" fill="${pal.disc}"/>
        <g class="sleeve-rotor">
          ${ticks.join("")}
          ${rings.join("")}
          ${spokes.join("")}
          <path d="M ${vx1.toFixed(1)} ${vy1.toFixed(1)} A ${rVal} ${rVal} 0 ${vLarge} 1 ${vx2.toFixed(1)} ${vy2.toFixed(1)}"
                fill="none" stroke="${pal.secondary}" stroke-width="4.5" stroke-linecap="round"/>
          <path d="M ${ax1.toFixed(1)} ${ay1.toFixed(1)} A ${rArc} ${rArc} 0 ${largeArc} 1 ${ax2.toFixed(1)} ${ay2.toFixed(1)}"
                fill="none" stroke="${pal.primary}" stroke-width="${arcWidth}" stroke-linecap="round"/>
          <circle cx="${ax2.toFixed(1)}" cy="${ay2.toFixed(1)}" r="6" fill="${pal.ink}"/>
          <circle cx="${cx}" cy="${cy}" r="46" fill="${pal.labelBg}" stroke="${pal.primary}" stroke-width="2"/>
          ${vocalRing}
          <circle cx="${notchX.toFixed(1)}" cy="${notchY.toFixed(1)}" r="3.5" fill="${pal.primary}"/>
          <circle cx="${cx}" cy="${cy}" r="7" fill="${pal.bg}" stroke="${pal.ink}" stroke-width="1.8"/>
        </g>
      </svg>
    `;
  }

  // ---------- Words for songs and plays ----------

  const REQUESTED = "Listener request"; // the reason the daemon gives songs asked for on this page

  function byline(song) {
    return song.artist ? `${song.title} by ${song.artist}` : song.title;
  }

  function songHtml(song) {
    return `
      <span class="song-title">${esc(song.title)}</span>
      <span class="song-length num">${song.length ? mmss(song.length) : ""}</span>
      <span class="song-artist">${esc(song.artist)}</span>`;
  }

  function saidIn(feedback) {
    return (Array.isArray(feedback) ? feedback : [])
      .filter((x) => String(x).startsWith("said:"))
      .map((x) => String(x).slice(5).trim())
      .filter(Boolean);
  }

  // Only what is out of the ordinary gets a word; a song that simply played gets none.
  function outcome(item) {
    const fb = Array.isArray(item.feedback) ? item.feedback.map((x) => String(x).toLowerCase()) : [];
    const ended = String(item.ended || "").toLowerCase();
    if (fb.includes("like")) return { label: "Liked", cls: "is-good" };
    if (fb.includes("dislike") || ended === "dislike_skip") return { label: "Disliked", cls: "is-bad" };
    if (ended.includes("skip")) return { label: "Skipped", cls: "" };
    if (ended === "error") return { label: "Failed to play", cls: "is-bad" };
    return { label: "", cls: "" };
  }

  // ---------- Render ----------

  function setControlsDisabled(disabled, hasTrack) {
    const trackLocked = disabled || !hasTrack;
    el.btnPause.disabled = trackLocked;
    el.btnSkip.disabled = trackLocked;
    el.btnLike.disabled = trackLocked;
    el.btnDislike.disabled = trackLocked;
    el.btnDislikeSkip.disabled = trackLocked;
    el.btnVolDown.disabled = disabled;
    el.btnVolUp.disabled = disabled;
    el.sayInput.disabled = disabled;
    el.btnSay.disabled = disabled;
    el.queueInput.disabled = disabled;
    el.btnQueueNext.disabled = disabled;
    el.btnQueueAfter.disabled = disabled;
    el.btnClearReqs.disabled = disabled;
  }

  // Always announced to screen readers, but on screen only when something is wrong.
  function setConnection(text, wrong) {
    if (el.connLabel.textContent !== text) el.connLabel.textContent = text;
    el.connLabel.classList.toggle("sr-only", !wrong);
  }

  function setWhy(text, label = "") {
    el.whyText.textContent = text;
    el.whyLabel.textContent = label;
    el.whyLabel.hidden = !label;
  }

  function renderStatus(s) {
    lastStatus = s;
    el.layout.hidden = false;
    el.errorBanner.hidden = true;

    const player = s.player || null;
    const isPlaying = Boolean(player && player.status === "playing" && player.key);
    const isPaused = Boolean(player && player.status === "paused" && player.key);
    const hasTrack = isPlaying || isPaused;

    el.volLevel.textContent = typeof s.volume === "number" ? `${Math.round(s.volume)}%` : "--";
    if (s.player_ok) setConnection(isPlaying ? "Playing" : isPaused ? "Paused" : "Stopped", false);
    else setConnection("Player unavailable", true);

    setControlsDisabled(false, hasTrack);
    renderSleeve(s);
    if (hasTrack) renderTrack(player, s.play || {}, isPaused);
    else renderNoTrack(s);
    renderQueue(s);
    renderSensors(s);
    renderRecent(s);
  }

  function renderTrack(player, play, isPaused) {
    const split = splitKey(player.key);
    const title = play.title || split.title || player.key;
    const artist = play.artist || split.artist || "";
    el.trackTitle.textContent = title;
    el.trackTitle.title = title;
    el.trackArtist.textContent = artist;
    el.trackArtist.title = artist;

    if (play.why === REQUESTED) setWhy("You asked for this one.");
    else if (play.why) setWhy(play.why, play.queued ? "Why the DJ picked it" : "");
    else if (play.queued) setWhy("The DJ picked this without giving a reason.");
    else setWhy("From your fallback songs, until the DJ picks one.");

    const f = play.features && !play.features.error ? play.features : {};
    const facts = [];
    if (typeof f.bpm === "number") facts.push(`${Math.round(f.bpm)} bpm`);
    if (f.key) facts.push(f.key);
    if (typeof f.vocal_frac === "number") {
      facts.push(f.vocal_frac < 0.05 ? "instrumental" : `${Math.round(f.vocal_frac * 100)}% vocals`);
    }
    el.featureLine.textContent = facts.join(", ");
    el.featureLine.hidden = facts.length === 0;

    const feedback = Array.isArray(play.feedback) ? play.feedback : [];
    el.btnLike.setAttribute("aria-pressed", String(feedback.includes("like")));
    el.btnDislike.setAttribute("aria-pressed", String(feedback.includes("dislike")));
    const said = saidIn(feedback);
    el.playNotes.hidden = said.length === 0;
    el.playNotes.innerHTML = `You said ${said.map((x) => `<q>${esc(x)}</q>`).join(", ")}`;

    const pos = Number(player.pos || 0);
    const len = Number(player.length || play.length || 0);
    const heard = Number(play.heard || 0);
    const pct = len > 0 ? Math.max(0, Math.min(100, (pos / len) * 100)) : 0;
    el.progressFill.style.width = `${pct.toFixed(2)}%`;
    el.progressTrack.setAttribute("aria-valuenow", String(Math.round(pct)));
    el.timePos.textContent = mmss(pos);
    el.timeLen.textContent = len > 0 ? mmss(len) : "";
    // The time heard matters to the DJ, and differs from the position after seeking.
    el.progressNote.textContent = heard > 0 && Math.abs(heard - pos) > 5 ? `${mmss(heard)} heard` : "";
    el.btnPause.textContent = isPaused ? "Play" : "Pause";
  }

  function renderNoTrack(s) {
    el.trackTitle.textContent = "Nothing playing";
    el.trackTitle.title = "";
    el.trackArtist.textContent = s.last_key ? `Last played: ${byline(splitKey(s.last_key))}` : "";
    setWhy(s.player_ok ? "Request a song under Up next to start." : "agentdj can't reach mpv, the program that plays the music.");
    el.featureLine.hidden = true;
    el.playNotes.hidden = true;
    el.progressFill.style.width = "0%";
    el.progressTrack.setAttribute("aria-valuenow", "0");
    el.timePos.textContent = "";
    el.timeLen.textContent = "";
    el.progressNote.textContent = "";
    el.btnPause.textContent = "Play";
    el.btnLike.setAttribute("aria-pressed", "false");
    el.btnDislike.setAttribute("aria-pressed", "false");
  }

  function renderQueue(s) {
    const pick = s.pick;
    const fallback = Array.isArray(s.upcoming) && s.upcoming[0];
    const next = pick || (fallback && splitKey(fallback));
    const why = !pick
      ? "From your fallback songs, until the DJ picks one."
      : pick.why === REQUESTED
        ? "You asked for this one."
        : pick.why;
    el.nextSlot.innerHTML = next
      ? `<div class="song-row">${songHtml(next)}</div>${why ? `<p class="next-why">${esc(why)}</p>` : ""}`
      : `<p class="empty">The DJ hasn't picked the next song yet.</p>`;

    const failed = Array.isArray(s.failed) ? s.failed : [];
    el.failedBox.hidden = failed.length === 0;
    el.failedList.textContent = failed.join(", ");

    const reqs = Array.isArray(s.requests) ? s.requests : [];
    el.btnClearReqs.hidden = reqs.length === 0;
    el.reqList.hidden = reqs.length === 0;
    el.reqList.innerHTML = reqs.map((r) => `<li class="song-row">${songHtml(r)}</li>`).join("");
  }

  function renderRecent(s) {
    const recent = Array.isArray(s.recent) ? s.recent : [];
    el.btnRecentToggle.hidden = recent.length <= RECENT_PREVIEW;
    el.btnRecentToggle.textContent = showAllRecent ? "Show fewer" : `Show all ${recent.length}`;
    if (recent.length === 0) {
      el.recentList.innerHTML = `<p class="empty">Songs show up here once they've played.</p>`;
      lastRecentHtml = "";
      return;
    }

    const html = (showAllRecent ? recent : recent.slice(0, RECENT_PREVIEW))
      .map((item) => {
        const { label, cls } = outcome(item);
        const said = saidIn(item.feedback);
        const timed = typeof item.heard === "number" && typeof item.length === "number" && item.length > 0;
        const whole = timed && item.heard >= item.length * 0.97;
        const time = !timed ? "" : whole ? mmss(item.length) : `${mmss(item.heard)} of ${mmss(item.length)}`;
        return `
          <details class="recent-item" data-id="${esc(item.id)}">
            <summary>
              <span class="recent-song"><span class="recent-title">${esc(item.title || item.line || "Unknown song")}</span>
                <span class="recent-artist">${esc(item.artist)}</span></span>
              <span class="recent-outcome ${cls}">${label}</span>
              <span class="recent-time num">${time}</span>
              ${said.length ? `<span class="recent-said">${said.map((x) => `<q>${esc(x)}</q>`).join(", ")}</span>` : ""}
            </summary>
            <div class="recent-detail">
              ${item.why ? `<p>${esc(item.why)}</p>` : ""}
              ${item.line ? `<p>What the DJ reads: ${esc(item.line)}</p>` : ""}
            </div>
          </details>`;
      })
      .join("");
    // Rewriting unchanged rows every second would take keyboard focus away from them.
    if (html === lastRecentHtml) return;
    const open = new Set(Array.from(el.recentList.querySelectorAll("details[open]"), (d) => d.dataset.id));
    el.recentList.innerHTML = lastRecentHtml = html;
    for (const d of el.recentList.querySelectorAll("details")) d.open = open.has(d.dataset.id);
  }

  function setSense(value, sub, text, note = "") {
    value.textContent = text;
    sub.textContent = note;
    value.classList.toggle("is-absent", !note && /^(Not|No) /.test(text));
  }

  function renderSensors(s) {
    const b = s.last_bucket || null;
    const age = b && b.t && s.t ? s.t - b.t : null;
    el.bucketAge.textContent = age == null ? "No readings yet" : age > STALE_S ? `Last reading ${relAgo(age)}` : "";

    const idle = s.last_input_s_ago;
    const usingIt = idle != null && idle <= 120;
    if (s.camera_ok === true) {
      setSense(el.sPresence, el.sPresenceSub, s.present ? "At your desk" : "Away", s.present ? "" : "no face on camera");
    } else if (usingIt) {
      setSense(el.sPresence, el.sPresenceSub, "At your desk", "from your typing and mouse");
    } else {
      setSense(el.sPresence, el.sPresenceSub, s.camera_ok === false ? "No camera picture" : "Not sensed");
    }

    const idleNote = idle != null && idle > 10 ? `idle for ${relAgo(idle).replace(" ago", "")}` : "";
    if (b && typeof b.keys === "number" && b.dur > 0) {
      setSense(el.sInput, el.sInputSub, `${Math.round((b.keys / b.dur) * 60)} keys/min`, idleNote);
    } else if (idle != null) {
      setSense(el.sInput, el.sInputSub, idleNote ? `Idle for ${relAgo(idle).replace(" ago", "")}` : "Active");
    } else {
      setSense(el.sInput, el.sInputSub, "Not sensed");
    }

    const windows = Object.entries((b && b.win) || {}).sort((x, y) => Number(y[1]) - Number(x[1]));
    const total = windows.reduce((sum, [, v]) => sum + Number(v), 0);
    if (total > 0) {
      const share = Math.round((Number(windows[0][1]) / total) * 100);
      setSense(el.sWindow, el.sWindowSub, windows[0][0], share < 100 ? `${share}% of the time` : "");
    } else {
      setSense(el.sWindow, el.sWindowSub, "Not sensed");
    }

    const voice = b && typeof b.room_speech === "number" && b.room_speech >= 0.15 ? "voices in the room" : "";
    if (b && typeof b.tempo === "number") {
      setSense(el.sAudio, el.sAudioSub, `${Math.round(b.tempo)} bpm`, voice);
    } else if (b && typeof b.dbfs === "number") {
      setSense(el.sAudio, el.sAudioSub, `${b.dbfs.toFixed(1)} dBFS`, voice);
    } else if (voice) {
      setSense(el.sAudio, el.sAudioSub, "Voices in the room");
    } else {
      setSense(el.sAudio, el.sAudioSub, b && typeof b.mic_db === "number" ? "Quiet room" : "Not sensed");
    }

    const live = s.live && typeof s.live === "object" ? Object.entries(s.live) : [];
    el.sensorExtra.hidden = live.length === 0;
    el.sensorExtra.innerHTML = live
      .map(([k, v]) => `<div><dt>${esc(k)}</dt><dd class="num">${esc(typeof v === "object" ? JSON.stringify(v) : v)}</dd></div>`)
      .join("");
  }

  function renderUnreachable(title, fix) {
    setConnection("Offline", true);
    el.volLevel.textContent = "--";
    el.errorBanner.hidden = false;
    el.errorTitle.textContent = title;
    el.errorDetail.textContent = lastGoodAt
      ? `${fix} Last connected at ${lastGoodAt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}.`
      : fix;
    setControlsDisabled(true, false);
  }

  // ---------- Networking ----------

  async function fetchStatus() {
    if (inFlight) return;
    inFlight = true;
    let res;
    let data;
    try {
      res = await fetch(statusUrl, { cache: "no-store" });
      data = await res.json().catch(() => ({}));
    } catch {
      renderUnreachable("This page can't reach its server.", "Start it again with agentdj web.");
      return;
    } finally {
      inFlight = false;
    }
    if (res.status === 503) {
      renderUnreachable("Can't reach the daemon.", "Start it with agentdj daemon.");
    } else if (!res.ok) {
      renderUnreachable("The daemon returned an error.", `${data.error || `HTTP ${res.status}`}.`);
    } else {
      lastGoodAt = new Date();
      renderStatus(data);
    }
  }

  function showActionMessage(text, isError = false) {
    clearTimeout(msgTimer);
    el.actionMsg.textContent = text;
    el.actionMsg.classList.toggle("is-error", isError);
    el.actionMsg.hidden = false;
    msgTimer = setTimeout(() => {
      el.actionMsg.hidden = true;
    }, 4000);
  }

  async function postApi(method, payload = {}) {
    const res = await fetch(`/api/${encodeURIComponent(method)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Request failed (HTTP ${res.status})`);
    }
    return data;
  }

  // ---------- Actions ----------

  el.btnRetry.addEventListener("click", () => fetchStatus());

  el.btnRecentToggle.addEventListener("click", () => {
    showAllRecent = !showAllRecent;
    if (lastStatus) renderRecent(lastStatus);
  });

  el.btnPause.addEventListener("click", async () => {
    try {
      await postApi("pause", {});
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnSkip.addEventListener("click", async () => {
    try {
      await postApi("skip", { by: "listener" });
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnLike.addEventListener("click", async () => {
    try {
      await postApi("feedback", { kind: "like" });
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnDislike.addEventListener("click", async () => {
    try {
      await postApi("feedback", { kind: "dislike", skip: false });
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnDislikeSkip.addEventListener("click", async () => {
    try {
      await postApi("feedback", { kind: "dislike", skip: true });
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnVolDown.addEventListener("click", async () => {
    try {
      await postApi("volume", { delta: -5 });
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnVolUp.addEventListener("click", async () => {
    try {
      await postApi("volume", { delta: 5 });
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.sayForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = el.sayInput.value.trim();
    if (!text) return;
    el.btnSay.disabled = true;
    try {
      await postApi("feedback", { kind: "say", text });
      el.sayInput.value = "";
      showActionMessage("Sent to the DJ.");
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    } finally {
      el.btnSay.disabled = false;
    }
  });

  async function submitQueue(query, after) {
    el.btnQueueNext.disabled = true;
    el.btnQueueAfter.disabled = true;
    el.hitList.hidden = true;
    el.hitList.innerHTML = "";
    try {
      const res = await postApi("queue", { query, after });
      if (res.refused) {
        el.queueFeedback.textContent = res.refused;
        el.queueFeedback.classList.add("is-error");
        el.queueFeedback.hidden = false;
        if (Array.isArray(res.hits) && res.hits.length > 0) {
          el.hitList.hidden = false;
          el.hitList.innerHTML = res.hits
            .map(
              (h) => `
              <button type="button" class="hit-btn" data-vid="${esc(h.videoId)}">
                <span>${esc(byline(h))}</span>
                <span class="num">${h.length ? mmss(h.length) : ""}</span>
              </button>`
            )
            .join("");
          el.hitList.querySelectorAll(".hit-btn").forEach((btn) => {
            btn.addEventListener("click", () => submitQueue(btn.getAttribute("data-vid"), after));
          });
        }
        return;
      }
      el.queueInput.value = "";
      const q = res.queued;
      el.queueFeedback.classList.remove("is-error");
      el.queueFeedback.textContent = q
        ? `${res.after ? "Added to the queue" : "Playing next"}: ${byline(q)}`
        : "Queued.";
      el.queueFeedback.hidden = false;
      await fetchStatus();
    } catch (err) {
      el.queueFeedback.textContent = err.message;
      el.queueFeedback.classList.add("is-error");
      el.queueFeedback.hidden = false;
    } finally {
      el.btnQueueNext.disabled = false;
      el.btnQueueAfter.disabled = false;
    }
  }

  el.queueForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const query = el.queueInput.value.trim();
    if (!query) return;
    const submitter = e.submitter;
    const after = submitter ? submitter.getAttribute("data-after") === "1" : false;
    submitQueue(query, after);
  });

  el.btnClearReqs.addEventListener("click", async () => {
    try {
      await postApi("requests", { clear: true });
      el.queueFeedback.classList.remove("is-error");
      el.queueFeedback.textContent = "Queue cleared.";
      el.queueFeedback.hidden = false;
      await fetchStatus();
    } catch (err) {
      el.queueFeedback.textContent = err.message;
      el.queueFeedback.classList.add("is-error");
      el.queueFeedback.hidden = false;
    }
  });

  // ---------- Start ----------

  initTheme();
  fetchStatus();
  pollTimer = setInterval(fetchStatus, POLL_MS);
  window.addEventListener("beforeunload", () => clearInterval(pollTimer));
})();
