(() => {
  "use strict";

  const POLL_MS = 1000;
  const RECENT_PREVIEW = 4;
  const qs = new URLSearchParams(window.location.search);
  const mockState = qs.get("state");
  const statusUrl = mockState ? `/api/status?state=${encodeURIComponent(mockState)}` : "/api/status";

  const $ = (id) => document.getElementById(id);

  const el = {
    connDot: $("status-dot"),
    connLabel: $("status-label"),
    volLevel: $("vol-level"),
    btnVolDown: $("btn-vol-down"),
    btnVolUp: $("btn-vol-up"),
    btnTheme: $("btn-theme"),
    errorBanner: $("error-banner"),
    errorTitle: $("error-title"),
    errorDetail: $("error-detail"),
    btnRetry: $("btn-retry"),
    sleeveFrame: $("sleeve-frame"),
    sourceLabel: $("source-label"),
    trackTag: $("track-tag"),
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
    recentCount: $("recent-count"),
    btnRecentToggle: $("btn-recent-toggle"),
    recentList: $("recent-list"),
    nextSourceMeta: $("next-source-meta"),
    nextSlot: $("next-slot"),
    failedBox: $("failed-box"),
    failedList: $("failed-list"),
    reqCount: $("req-count"),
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
  let showAllRecent = false;

  // ---------- Theme ----------

  function applyTheme(theme) {
    const t = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t);
    el.btnTheme.textContent = t === "dark" ? "Light" : "Dark";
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
        stamp: `hsl(${baseHue}, 12%, 40%)`,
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
      stamp: `hsl(${baseHue}, 14%, 64%)`,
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
    const isPaused = player.status === "paused";

    const cacheKey = `${seedStr}|${Math.round(tempo)}|${Math.round(arousal * 2)}|${Math.round(valence * 2)}|${keyName}|${isLight}`;
    if (cacheKey === lastSleeveKey) return;
    lastSleeveKey = cacheKey;

    const pal = sleevePalette(keyName, valence, arousal, h, isLight);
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
    const stampLeft = `${Math.round(tempo)} bpm`;
    const stampRight = keyName || (isPaused ? "Paused" : "");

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
        <text x="16" y="346" fill="${pal.stamp}" font-size="12" font-weight="500" font-family="Inter, sans-serif">${esc(stampLeft)}</text>
        ${stampRight ? `<text x="344" y="346" text-anchor="end" fill="${pal.stamp}" font-size="12" font-weight="500" font-family="Inter, sans-serif">${esc(stampRight)}</text>` : ""}
      </svg>
    `;
  }

  // ---------- Structured recent play helpers ----------

  function outcomeBadge(item) {
    const fb = Array.isArray(item.feedback) ? item.feedback.map((x) => String(x).toLowerCase()) : [];
    const ended = String(item.ended || "").toLowerCase();
    if (fb.includes("like")) {
      return { label: "Liked", cls: "pill-pos" };
    }
    if (fb.includes("dislike") || ended === "dislike_skip") {
      return { label: "Disliked", cls: "pill-neg" };
    }
    if (ended.includes("skip")) {
      return { label: "Skipped", cls: "pill-neg" };
    }
    if (ended === "error") {
      return { label: "Error", cls: "pill-warn" };
    }
    return { label: "Played", cls: "pill-neutral" };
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

  function renderStatus(s) {
    lastStatus = s;
    el.errorBanner.hidden = true;

    const player = s.player || null;
    const play = s.play || null;
    const isPlaying = Boolean(player && player.status === "playing" && player.key);
    const isPaused = Boolean(player && player.status === "paused" && player.key);
    const hasTrack = isPlaying || isPaused;

    el.volLevel.textContent = typeof s.volume === "number" ? `${Math.round(s.volume)}%` : "--";

    el.connDot.className = "status-dot";
    if (!s.player_ok) {
      el.connDot.classList.add("is-error");
      el.connLabel.textContent = "Player unavailable";
    } else if (isPlaying) {
      el.connDot.classList.add("is-playing");
      el.connLabel.textContent = "Playing";
    } else if (isPaused) {
      el.connDot.classList.add("is-paused");
      el.connLabel.textContent = "Paused";
    } else {
      el.connLabel.textContent = "Idle";
    }

    setControlsDisabled(false, hasTrack);
    renderSleeve(s);

    if (hasTrack) {
      const fallbackSplit = splitKey(player.key);
      const title = (play && play.title) || fallbackSplit.title || player.key;
      const artist = (play && play.artist) || fallbackSplit.artist || "";
      el.trackTitle.textContent = title;
      el.trackTitle.title = title;
      el.trackArtist.textContent = artist || "Unknown artist";
      el.trackArtist.title = artist;

      const isAgent = Boolean(play && play.queued);
      el.sourceLabel.textContent = isAgent ? "Agent pick" : "Fallback";
      if (play && play.tag) {
        el.trackTag.textContent = play.tag;
        el.trackTag.hidden = false;
      } else {
        el.trackTag.hidden = true;
      }

      const f = play && play.features;
      if (f && !f.error) {
        const fParts = [];
        if (typeof f.bpm === "number") fParts.push(`${Math.round(f.bpm)} bpm`);
        if (f.key) fParts.push(f.key);
        if (typeof f.vocal_frac === "number") {
          fParts.push(f.vocal_frac < 0.05 ? "instrumental" : `vocals ${Math.round(f.vocal_frac * 100)}%`);
        }
        if (fParts.length > 0) {
          el.featureLine.textContent = fParts.join(" · ");
          el.featureLine.hidden = false;
        } else {
          el.featureLine.hidden = true;
        }
      } else {
        el.featureLine.hidden = true;
      }

      if (play && play.why) {
        el.whyBox.classList.remove("is-muted");
        el.whyBox.classList.toggle("is-agent", isAgent);
        el.whyLabel.textContent = isAgent ? "Why the agent picked this" : "Track note";
        el.whyText.textContent = play.why;
      } else {
        el.whyBox.classList.add("is-muted");
        el.whyBox.classList.remove("is-agent");
        el.whyLabel.textContent = isAgent ? "Why the agent picked this" : "Fallback playback";
        el.whyText.textContent = isAgent
          ? "The agent queued this track without adding a reason."
          : "Playing from the fallback pool until the agent sends a pick.";
      }

      const fbList = Array.isArray(play && play.feedback) ? play.feedback : [];
      el.btnLike.classList.toggle("is-active-pos", fbList.includes("like"));
      el.btnDislike.classList.toggle("is-active-neg", fbList.includes("dislike"));

      const saidNotes = fbList
        .filter((x) => String(x).startsWith("said:"))
        .map((x) => String(x).slice(5).trim())
        .filter(Boolean);
      if (saidNotes.length > 0) {
        el.playNotes.hidden = false;
        el.playNotes.innerHTML = `<span>You told the DJ:</span> ${saidNotes.map((n) => `<span class="note-quote">"${esc(n)}"</span>`).join(" ")}`;
      } else {
        el.playNotes.hidden = true;
      }

      const pos = Number(player.pos || 0);
      const len = Number(player.length || (play && play.length) || 0);
      const heard = Number((play && play.heard) || 0);
      const pct = len > 0 ? Math.max(0, Math.min(100, (pos / len) * 100)) : 0;
      el.progressFill.style.width = `${pct.toFixed(2)}%`;
      el.progressTrack.setAttribute("aria-valuenow", String(Math.round(pct)));
      el.timePos.textContent = mmss(pos);
      el.timeLen.textContent = mmss(len);

      // Drop "Heard X:XX" unless it differs from position by more than 5s
      const showHeard = heard > 0 && Math.abs(heard - pos) > 5;
      if (isPaused && showHeard) {
        el.progressNote.textContent = `Paused · heard ${mmss(heard)}`;
      } else if (isPaused) {
        el.progressNote.textContent = "Paused";
      } else if (showHeard) {
        el.progressNote.textContent = `Heard ${mmss(heard)}`;
      } else {
        el.progressNote.textContent = "";
      }
      el.btnPause.textContent = isPaused ? "Play" : "Pause";
    } else {
      el.sourceLabel.textContent = s.player_ok ? "Stopped" : "Player unavailable";
      el.trackTag.hidden = true;
      el.featureLine.hidden = true;
      el.playNotes.hidden = true;
      el.trackTitle.textContent = "Nothing playing";
      el.trackTitle.title = "";
      el.trackArtist.textContent = s.last_key ? `Last played: ${s.last_key}` : "Queue a song in Up next to start playback.";
      el.whyBox.classList.add("is-muted");
      el.whyBox.classList.remove("is-agent");
      el.whyLabel.textContent = "Agent status";
      el.whyText.textContent = s.player_ok
        ? "Playback is idle. Queue a song in Up next to start playback."
        : "The daemon cannot reach mpv right now.";
      el.progressFill.style.width = "0%";
      el.progressTrack.setAttribute("aria-valuenow", "0");
      el.timePos.textContent = "0:00";
      el.timeLen.textContent = "0:00";
      el.progressNote.textContent = "";
      el.btnPause.textContent = "Play";
      el.btnLike.classList.remove("is-active-pos");
      el.btnDislike.classList.remove("is-active-neg");
    }

    // Up next
    const pick = s.pick;
    const upcoming = Array.isArray(s.upcoming) ? s.upcoming : [];
    if (pick) {
      el.nextSourceMeta.textContent = pick.why === "Listener request" ? "Listener request" : "Agent pick";
      const tagHtml = pick.tag ? `<span class="tag-chip">${esc(pick.tag)}</span>` : "";
      const whyHtml = pick.why ? `<p class="next-why">${esc(pick.why)}</p>` : "";
      const lenHtml = pick.length ? `<span class="req-len num">${mmss(pick.length)}</span>` : "";
      el.nextSlot.innerHTML = `
        <div class="next-card">
          <div class="next-header">
            <div class="next-title">${esc(pick.title)}</div>
            ${lenHtml}
          </div>
          <div class="next-artist">${esc(pick.artist)}</div>
          ${whyHtml}
          ${tagHtml ? `<div class="next-tag-row">${tagHtml}</div>` : ""}
        </div>
      `;
    } else if (upcoming.length > 0) {
      const up = splitKey(upcoming[0]);
      el.nextSourceMeta.textContent = "Fallback";
      el.nextSlot.innerHTML = `
        <div class="next-card">
          <div class="next-header">
            <div class="next-title">${esc(up.title)}</div>
          </div>
          ${up.artist ? `<div class="next-artist">${esc(up.artist)}</div>` : ""}
          <p class="next-why">No agent pick queued yet. Loaded from fallback pool.</p>
        </div>
      `;
    } else {
      el.nextSourceMeta.textContent = "Empty";
      el.nextSlot.innerHTML = `<div class="empty-slot">No agent pick queued yet.</div>`;
    }

    const failed = Array.isArray(s.failed) ? s.failed : [];
    if (failed.length > 0) {
      el.failedBox.hidden = false;
      el.failedList.textContent = failed.join(", ");
    } else {
      el.failedBox.hidden = true;
    }

    const reqs = Array.isArray(s.requests) ? s.requests : [];
    el.reqCount.textContent = String(reqs.length);
    el.btnClearReqs.hidden = reqs.length === 0;
    if (reqs.length === 0) {
      el.reqList.innerHTML = `<div class="empty-slot">No songs queued behind the next pick.</div>`;
    } else {
      el.reqList.innerHTML = reqs
        .map(
          (r, i) => `
          <div class="req-row">
            <span class="req-idx num">${i + 1}.</span>
            <div class="req-info">
              <div class="req-title">${esc(r.title)}</div>
              <div class="req-artist">${esc(r.artist)}</div>
            </div>
            <span class="req-len num">${r.length ? mmss(r.length) : ""}</span>
          </div>`
        )
        .join("");
    }

    renderSensors(s);
    renderRecent(s);
  }

  function renderRecent(s) {
    const recent = Array.isArray(s.recent) ? s.recent : [];
    el.recentCount.textContent = `${recent.length}`;
    if (recent.length > RECENT_PREVIEW) {
      el.btnRecentToggle.hidden = false;
      el.btnRecentToggle.textContent = showAllRecent ? "Show fewer" : `Show all ${recent.length}`;
    } else {
      el.btnRecentToggle.hidden = true;
    }

    if (recent.length === 0) {
      el.recentList.innerHTML = `<div class="empty-slot">No completed plays recorded yet.</div>`;
      return;
    }

    const visible = showAllRecent ? recent : recent.slice(0, RECENT_PREVIEW);
    const openIds = new Set(
      Array.from(el.recentList.querySelectorAll("details[open]")).map((d) => d.getAttribute("data-id"))
    );

    el.recentList.innerHTML = visible
      .map((item) => {
        const title = item.title || item.line || "Unknown track";
        const artist = item.artist || "";
        const badge = outcomeBadge(item);
        const metaParts = [];
        if (item.tag) metaParts.push(item.tag);
        if (typeof item.kpm === "number" && Number.isFinite(item.kpm)) {
          metaParts.push(`${Math.round(item.kpm)} keys/min`);
        }
        const fbList = Array.isArray(item.feedback) ? item.feedback : [];
        for (const f of fbList) {
          if (String(f).startsWith("said:")) {
            const said = String(f).slice(5).trim();
            if (said) metaParts.push(`"${said}"`);
          }
        }
        const hasDur = typeof item.heard === "number" && typeof item.length === "number" && item.length > 0;
        const durText = hasDur ? `${mmss(item.heard)} / ${mmss(item.length)}` : "";
        const isOpen = openIds.has(String(item.id)) ? " open" : "";
        const whyBlock = item.why ? `<p class="recent-why">${esc(item.why)}</p>` : "";
        const rawBlock = item.line ? `<div>${esc(item.line)}</div>` : "";
        return `
          <details class="recent-item" data-id="${esc(item.id)}"${isOpen}>
            <summary class="recent-summary">
              <div class="recent-track">
                <div class="recent-title-line">
                  <span class="recent-title" title="${esc(title)}">${esc(title)}</span>
                  ${artist ? `<span class="recent-artist" title="${esc(artist)}">${esc(artist)}</span>` : ""}
                </div>
                ${metaParts.length ? `<div class="recent-meta">${metaParts.map((m) => `<span>${esc(m)}</span>`).join("")}</div>` : ""}
              </div>
              <div class="recent-right">
                ${durText ? `<span class="recent-dur num">${esc(durText)}</span>` : ""}
                <span class="pill ${badge.cls}">${badge.label}</span>
              </div>
            </summary>
            <div class="recent-detail">${whyBlock}${rawBlock}</div>
          </details>
        `;
      })
      .join("");
  }

  function renderSensors(s) {
    const b = s.last_bucket || null;
    if (b && b.t && s.t) {
      el.bucketAge.textContent = `Updated ${relAgo(s.t - b.t)}`;
    } else {
      el.bucketAge.textContent = "No recent sample";
    }

    // Presence / Camera (plain-language what the agent is told)
    el.sPresence.classList.remove("is-absent");
    if (s.camera_ok === true) {
      if (s.present) {
        el.sPresence.textContent = "At desk";
        el.sPresenceSub.textContent = "Camera sees you";
      } else {
        el.sPresence.textContent = "Away";
        el.sPresenceSub.textContent = "No face in camera view";
      }
    } else if (s.camera_ok === false) {
      el.sPresence.textContent = "Camera off";
      el.sPresence.classList.add("is-absent");
      el.sPresenceSub.textContent =
        s.last_input_s_ago != null && s.last_input_s_ago <= 120 ? "Desk presence from keyboard" : "No webcam feed";
    } else {
      const recentInput = s.last_input_s_ago != null && s.last_input_s_ago <= 120;
      el.sPresence.textContent = recentInput ? "At desk" : "\u2014";
      if (!recentInput) el.sPresence.classList.add("is-absent");
      el.sPresenceSub.textContent = recentInput ? "From keyboard activity" : "Camera sensor off";
    }

    // Input activity
    el.sInput.classList.remove("is-absent");
    if (b && typeof b.keys === "number" && b.dur > 0) {
      const kpm = Math.round((b.keys / b.dur) * 60);
      el.sInput.textContent = `${kpm} keys/min`;
      el.sInputSub.textContent =
        s.last_input_s_ago != null
          ? (s.last_input_s_ago <= 5 ? "Active now" : `Idle ${relAgo(s.last_input_s_ago).replace(" ago", "")}`)
          : "";
    } else if (s.last_input_s_ago != null) {
      el.sInput.textContent = s.last_input_s_ago <= 10 ? "Active" : `Idle ${relAgo(s.last_input_s_ago).replace(" ago", "")}`;
      el.sInputSub.textContent = "";
    } else {
      el.sInput.textContent = "\u2014";
      el.sInput.classList.add("is-absent");
      el.sInputSub.textContent = "Input sensor off";
    }

    // Focused window (class only; window titles off by default)
    el.sWindow.classList.remove("is-absent");
    if (b && b.win && typeof b.win === "object") {
      const entries = Object.entries(b.win).sort((a, c) => Number(c[1]) - Number(a[1]));
      const total = entries.reduce((acc, [, v]) => acc + Number(v), 0);
      if (entries.length > 0 && total > 0) {
        const [topCls, topVal] = entries[0];
        const share = Math.round((Number(topVal) / total) * 100);
        el.sWindow.textContent = topCls;
        el.sWindowSub.textContent =
          typeof b.switches === "number" && b.switches > 0
            ? `${share}% focus · ${b.switches} ${b.switches === 1 ? "switch" : "switches"}`
            : `${share}% focus`;
      } else {
        el.sWindow.textContent = "\u2014";
        el.sWindow.classList.add("is-absent");
        el.sWindowSub.textContent = "No active window";
      }
    } else {
      el.sWindow.textContent = "\u2014";
      el.sWindow.classList.add("is-absent");
      el.sWindowSub.textContent = "Window sensor off";
    }

    // Speaker audio & room
    el.sAudio.classList.remove("is-absent");
    const hasTempo = b && typeof b.tempo === "number";
    const hasDbfs = b && typeof b.dbfs === "number";
    const hasSpeech = b && typeof b.room_speech === "number" && b.room_speech >= 0.15;
    if (hasTempo || hasDbfs) {
      el.sAudio.textContent = hasTempo ? `${Math.round(b.tempo)} bpm` : `${b.dbfs.toFixed(1)} dBFS`;
      const parts = [];
      if (hasTempo && hasDbfs) parts.push(`${b.dbfs.toFixed(1)} dBFS`);
      if (hasSpeech) parts.push("voice in room");
      el.sAudioSub.textContent = parts.join(" · ");
    } else if (hasSpeech) {
      el.sAudio.textContent = "Voice in room";
      el.sAudioSub.textContent = "Room mic active";
    } else if (b && typeof b.mic_db === "number") {
      el.sAudio.textContent = "Quiet room";
      el.sAudioSub.textContent = b.playing === false ? "Playback stopped" : "Room mic active";
    } else {
      el.sAudio.textContent = "\u2014";
      el.sAudio.classList.add("is-absent");
      el.sAudioSub.textContent = b && b.playing === false ? "Playback stopped" : "Audio sensor off";
    }

    // Extra live / exec sensor readings
    const live = s.live && typeof s.live === "object" ? Object.entries(s.live) : [];
    if (live.length > 0) {
      el.sensorExtra.hidden = false;
      el.sensorExtra.innerHTML = live
        .map(([k, v]) => `<span class="extra-pair"><span>${esc(k)}</span> <strong class="num">${esc(typeof v === "object" ? JSON.stringify(v) : v)}</strong></span>`)
        .join("");
    } else {
      el.sensorExtra.hidden = true;
    }
  }

  function renderUnreachable(reason) {
    el.connDot.className = "status-dot is-error";
    el.connLabel.textContent = "Offline";
    el.volLevel.textContent = "--";
    el.errorBanner.hidden = false;
    el.errorTitle.textContent = "Daemon unreachable";
    const stamp = lastGoodAt
      ? `Last connected at ${lastGoodAt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}.`
      : "Start the daemon with `agentdj daemon`.";
    el.errorDetail.textContent = reason ? `${reason}. ${stamp}` : stamp;
    setControlsDisabled(true, false);
    if (!lastStatus) {
      el.sourceLabel.textContent = "Offline";
      el.trackTitle.textContent = "Nothing playing";
      el.trackArtist.textContent = "Local daemon is not responding.";
      el.whyBox.classList.add("is-muted");
      el.whyBox.classList.remove("is-agent");
      el.whyLabel.textContent = "Connection status";
      el.whyText.textContent = "Retrying automatically every second.";
      renderSleeve(null);
    }
  }

  // ---------- Networking ----------

  async function fetchStatus() {
    if (inFlight) return;
    inFlight = true;
    try {
      const res = await fetch(statusUrl, { cache: "no-store" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        renderUnreachable(data.error || `HTTP ${res.status}`);
        return;
      }
      lastGoodAt = new Date();
      renderStatus(data);
    } catch {
      renderUnreachable("Connection refused");
    } finally {
      inFlight = false;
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
      showActionMessage("Skipped to next track.");
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnLike.addEventListener("click", async () => {
    try {
      await postApi("feedback", { kind: "like" });
      showActionMessage("Liked. Recorded for the DJ.");
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnDislike.addEventListener("click", async () => {
    try {
      await postApi("feedback", { kind: "dislike", skip: false });
      showActionMessage("Disliked. Recorded for the DJ.");
      await fetchStatus();
    } catch (err) {
      showActionMessage(err.message, true);
    }
  });

  el.btnDislikeSkip.addEventListener("click", async () => {
    try {
      await postApi("feedback", { kind: "dislike", skip: true });
      showActionMessage("Disliked and skipped.");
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
      showActionMessage(`Sent to DJ: "${text}"`);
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
                <span>${esc(h.title)} - ${esc(h.artist)}</span>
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
        ? `${res.after ? "Added to queue" : "Playing next"}: ${q.title} - ${q.artist}`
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
      el.queueFeedback.textContent = "Cleared queued requests.";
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
