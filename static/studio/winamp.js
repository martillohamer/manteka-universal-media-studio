export class WinampPlayer {
  constructor({ audioEl, canvasEl, listEl, statusEl }) {
    this.audio = audioEl; this.canvas = canvasEl; this.listEl = listEl; this.statusEl = statusEl;
    this.tracks = []; this.index = -1; this.ctx = null; this.analyser = null;
  }
  initAnalyser() {
    if (this.ctx) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    this.ctx = new AudioCtx();
    const src = this.ctx.createMediaElementSource(this.audio);
    this.analyser = this.ctx.createAnalyser(); this.analyser.fftSize = 128;
    src.connect(this.analyser); this.analyser.connect(this.ctx.destination);
    this.draw();
  }
  draw() {
    const g = this.canvas.getContext("2d");
    const loop = () => {
      requestAnimationFrame(loop);
      const w = this.canvas.width = this.canvas.clientWidth || 300;
      const h = this.canvas.height = this.canvas.clientHeight || 72;
      g.fillStyle = "#090c10"; g.fillRect(0, 0, w, h);
      if (!this.analyser) return;
      const data = new Uint8Array(this.analyser.frequencyBinCount);
      this.analyser.getByteFrequencyData(data);
      const bw = w / data.length;
      for (let i = 0; i < data.length; i++) {
        const v = data[i] / 255, bh = v * (h - 6);
        g.fillStyle = v > 0.8 ? "#ef4444" : v > 0.5 ? "#38bdf8" : "#22c55e";
        g.fillRect(i * bw, h - bh, Math.max(1, bw - 1), bh);
      }
    };
    loop();
  }
  setTracks(tracks) { this.tracks = tracks; this.render(); }
  playIndex(i) {
    if (i < 0 || i >= this.tracks.length) return;
    this.index = i; const t = this.tracks[i];
    this.initAnalyser(); if (this.ctx?.state === "suspended") this.ctx.resume();
    this.audio.src = t.url; this.audio.play().catch(() => {});
    this.statusEl.textContent = `Reproduciendo: ${t.name}`; this.render();
  }
  toggle() {
    if (!this.audio.src && this.tracks.length) return this.playIndex(0);
    if (this.audio.paused) { this.initAnalyser(); this.audio.play().catch(() => {}); } else this.audio.pause();
  }
  next() { if (this.tracks.length) this.playIndex((this.index + 1) % this.tracks.length); }
  prev() { if (this.tracks.length) this.playIndex((this.index - 1 + this.tracks.length) % this.tracks.length); }
  render() {
    this.listEl.innerHTML = "";
    this.tracks.forEach((t, i) => {
      const row = document.createElement("div"); row.className = "track";
      row.innerHTML = `<span>${i === this.index ? "▶ " : ""}${t.name}</span><button>Play</button>`;
      row.querySelector("button").onclick = () => this.playIndex(i);
      this.listEl.appendChild(row);
    });
  }
}
