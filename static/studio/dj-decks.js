export const FX_PROFILES = {
  club: { low: 4.5, mid: -1.0, high: 3.0, gain: 1.15 },
  broadcast: { low: 1.5, mid: 2.5, high: 2.0, gain: 1.0 },
  vinyl: { low: 2.5, mid: 0.5, high: -2.5, gain: 0.95 },
};
export class DjMixer {
  constructor() {
    this.ctx = null; this.masterGain = null; this.destStream = null; this.analyserL = null; this.analyserR = null; this._bufL = null; this._bufR = null;
    this.xfA = null; this.xfB = null;
    this.decks = { A: this.mkDeck(), B: this.mkDeck() };
  }
  mkDeck() {
    const audio = new Audio();
    audio.crossOrigin = "anonymous";
    audio.addEventListener("error", () => {
      console.warn("[DJ] audio error:", audio.src, audio.error?.code, audio.error?.message);
    });
    return { audio, low: null, mid: null, high: null, gain: null, src: null };
  }
  ensureGraph() {
    if (this.ctx) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    this.ctx = new AudioCtx();
    this.masterGain = this.ctx.createGain(); this.masterGain.gain.value = 1;
    this.xfA = this.ctx.createGain(); this.xfB = this.ctx.createGain();
    this.destStream = this.ctx.createMediaStreamDestination();
    this.xfA.connect(this.masterGain); this.xfB.connect(this.masterGain);
    this.masterGain.connect(this.ctx.destination); this.masterGain.connect(this.destStream);
    const splitter = this.ctx.createChannelSplitter(2);
    this.analyserL = this.ctx.createAnalyser(); this.analyserR = this.ctx.createAnalyser();
    this.analyserL.fftSize = this.analyserR.fftSize = 2048;
    this.analyserL.smoothingTimeConstant = this.analyserR.smoothingTimeConstant = 0.2;
    this.masterGain.connect(splitter);
    splitter.connect(this.analyserL, 0); splitter.connect(this.analyserR, 1);
    this._bufL = new Float32Array(2048); this._bufR = new Float32Array(2048);
    for (const k of ["A", "B"]) {
      const d = this.decks[k];
      d.src = this.ctx.createMediaElementSource(d.audio);
      d.low = this.ctx.createBiquadFilter(); d.low.type = "lowshelf"; d.low.frequency.value = 180;
      d.mid = this.ctx.createBiquadFilter(); d.mid.type = "peaking"; d.mid.frequency.value = 1000;
      d.high = this.ctx.createBiquadFilter(); d.high.type = "highshelf"; d.high.frequency.value = 4500;
      d.gain = this.ctx.createGain();
      d.src.connect(d.low); d.low.connect(d.mid); d.mid.connect(d.high); d.high.connect(d.gain);
      d.gain.connect(k === "A" ? this.xfA : this.xfB);
    }
    this.setCrossfader(0.5);
  }
  loadDeck(k, url) { this.ensureGraph(); this.decks[k].audio.src = url; this.decks[k].audio.load(); }
  async toggleDeck(k) {
    this.ensureGraph();
    if (this.ctx.state === "suspended") {
      try { await this.ctx.resume(); } catch (e) { console.warn("[DJ] resume err:", e); }
    }
    const a = this.decks[k].audio;
    if (!a.src) { console.warn(`[DJ] Deck ${k} sin src cargado`); return; }
    if (a.paused) {
      try { await a.play(); } catch (e) { console.warn(`[DJ] Deck ${k} play err:`, e); }
    } else {
      a.pause();
    }
  }
  setRate(k, r) { this.decks[k].audio.playbackRate = Number(r) || 1; }
  cueDeck(k) {
    this.ensureGraph();
    if (this.ctx.state === "suspended") this.ctx.resume().catch(() => {});
    const a = this.decks[k].audio;
    if (!a.src) return;
    a.currentTime = 0;
    a.play().catch(() => {});
  }
  setAutoDjProvider(fn) { this._autoDjProvider = typeof fn === "function" ? fn : null; }
  setAutoDj(enabled, fadeSec = 3.0) {
    this._autoDj = Boolean(enabled);
    this._autoDjFadeSec = Math.max(0.5, Number(fadeSec) || 3.0);
    this._autoDjTriggeredFor = null;
    if (this._autoDj) {
      this.ensureGraph();
      if (this.ctx && this.ctx.state === "suspended") this.ctx.resume().catch(() => {});
      const a = this.decks.A.audio;
      const b = this.decks.B.audio;
      if (a.paused && b.paused && a.src) {
        this.setCrossfader(0);
        a.play().catch(() => {});
      }
      this._startAutoDjLoop();
    } else if (this._autoDjTimer) {
      clearInterval(this._autoDjTimer);
      this._autoDjTimer = null;
    }
  }
  _startAutoDjLoop() {
    if (this._autoDjTimer) clearInterval(this._autoDjTimer);
    this._autoDjTimer = setInterval(() => {
      if (!this._autoDj) return;
      const activeKey = (this.xfade ?? 0.5) <= 0.5 ? "A" : "B";
      const nextKey = activeKey === "A" ? "B" : "A";
      const cur = this.decks[activeKey]?.audio;
      const nxt = this.decks[nextKey]?.audio;
      if (!cur || !nxt || !cur.src || cur.paused) return;
      const dur = cur.duration;
      if (!Number.isFinite(dur) || dur <= 0) return;
      const rem = dur - cur.currentTime;
      const token = `${activeKey}:${cur.src}:${Math.floor(dur)}`;
      if (rem <= this._autoDjFadeSec && this._autoDjTriggeredFor !== token) {
        this._autoDjTriggeredFor = token;
        if (this._autoDjProvider) {
          const nextTrack = this._autoDjProvider(nextKey);
          if (nextTrack && nextTrack.url) {
            nxt.pause();
            nxt.currentTime = 0;
            this.loadDeck(nextKey, nextTrack.url);
          }
        }
        nxt.currentTime = 0;
        nxt.play().catch(() => {});
        const targetXf = nextKey === "B" ? 1 : 0;
        const startXf = this.xfade ?? 0.5;
        const steps = 20;
        let step = 0;
        const fadeTimer = setInterval(() => {
          step += 1;
          const t = Math.min(1, step / steps);
          const val = startXf + (targetXf - startXf) * t;
          this.setCrossfader(val);
          const xfInput = document.getElementById("dj-xfade");
          if (xfInput) xfInput.value = String(val.toFixed(2));
          if (step >= steps) {
            clearInterval(fadeTimer);
            cur.pause();
          }
        }, Math.max(40, (this._autoDjFadeSec * 1000) / steps));
      }
    }, 250);
  }
  setDeckGain(k, v) {
    const d = this.decks[k];
    if (d && d.gain) d.gain.gain.value = Math.max(0, Math.min(1.5, Number(v) || 0));
    else if (d) d.audio.volume = Math.max(0, Math.min(1, Number(v) || 0));
  }
  applyProfile(key) {
    const p = FX_PROFILES[key] || FX_PROFILES.club;
    for (const k of ["A", "B"]) {
      const d = this.decks[k];
      if (!d.low) continue;
      d.low.gain.value = p.low; d.mid.gain.value = p.mid; d.high.gain.value = p.high; d.gain.gain.value = p.gain;
    }
  }
  setCrossfader(pos) {
    if (!this.xfA) return;
    const x = Math.min(1, Math.max(0, Number(pos)));
    this.xfA.gain.value = Math.cos(x * Math.PI * 0.5);
    this.xfB.gain.value = Math.sin(x * Math.PI * 0.5);
  }
  getLevels() {
    const empty = { rms: 0, peak: 0, dbRms: -120, dbPeak: -120, clip: false };
    if (!this.ctx || !this.analyserL || !this.analyserR || this.ctx.state !== "running") {
      return { L: empty, R: empty };
    }
    const read = (analyser, buf) => {
      analyser.getFloatTimeDomainData(buf);
      let sum = 0, peak = 0;
      for (let i = 0; i < buf.length; i++) {
        const v = buf[i], a = v < 0 ? -v : v;
        if (a > peak) peak = a;
        sum += v * v;
      }
      const rms = Math.sqrt(sum / buf.length);
      const dbRms = rms > 1e-6 ? 20 * Math.log10(rms) : -120;
      const dbPeak = peak > 1e-6 ? 20 * Math.log10(peak) : -120;
      return { rms, peak, dbRms, dbPeak, clip: peak >= 0.999 };
    };
    return { L: read(this.analyserL, this._bufL), R: read(this.analyserR, this._bufR) };
  }
}

/* STEP3_SYNC_TRAY_NO_SEED_V1 */
(() => {
  let userLoaded = false;

  const syncSelectsFromTray = (tracks) => {
    const list = Array.isArray(tracks) ? tracks : [];
    for (const id of ["deck-a-track", "deck-b-track"]) {
      const sel = document.getElementById(id);
      if (!sel) continue;
      const prev = sel.value;
      sel.innerHTML = "";
      if (!list.length) {
        const ph = document.createElement("option");
        ph.value = "";
        ph.textContent = "— Vacío —";
        sel.appendChild(ph);
        sel.value = "";
        continue;
      }
      for (const tr of list) {
        const opt = document.createElement("option");
        opt.value = tr.url;
        opt.textContent = tr.name;
        sel.appendChild(opt);
      }
      if (prev && list.some(t => t.url === prev)) sel.value = prev;
    }
  };

  window.addEventListener("kiri:tray-updated", (e) => {
    userLoaded = true;
    syncSelectsFromTray(e.detail && e.detail.tracks);
  });

  const clearSeededDecks = () => {
    if (userLoaded) return;
    if (window.winamp) {
      if (Array.isArray(window.winamp.tracks)) window.winamp.tracks = [];
      if (Array.isArray(window.winamp.playlist)) window.winamp.playlist = [];
    }
    syncSelectsFromTray(window.__kiriTrayTracks || []);
  };

  clearSeededDecks();
  setTimeout(clearSeededDecks, 150);
  setTimeout(clearSeededDecks, 600);
})();
