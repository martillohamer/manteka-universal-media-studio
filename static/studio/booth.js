export class RecordingBooth {
  constructor({ statusEl, onSaved }) { this.statusEl = statusEl; this.onSaved = onSaved; this.rec = null; this.chunks = []; this.stream = null; }
  async start(extraStream = null) {
    const mic = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    const tracks = [...mic.getAudioTracks(), ...(extraStream ? extraStream.getAudioTracks() : [])];
    this.stream = new MediaStream(tracks); this.chunks = [];
    this.rec = new MediaRecorder(this.stream);
    this.rec.ondataavailable = (e) => { if (e.data.size > 0) this.chunks.push(e.data); };
    this.rec.onstop = () => this.upload();
    this.rec.start(); this.statusEl.textContent = "Grabando toma en cabina...";
  }
  stop() {
    if (this.rec && this.rec.state !== "inactive") this.rec.stop();
    if (this.stream) this.stream.getTracks().forEach((t) => t.stop());
    this.statusEl.textContent = "Subiendo toma a Estudio/Cabina...";
  }
  async upload() {
    const blob = new Blob(this.chunks, { type: "audio/webm" });
    const form = new FormData();
    const name = `toma_${new Date().toISOString().replace(/[:.]/g, "-")}.webm`;
    const normEl = document.getElementById("booth-norm");
    if (normEl) form.append("normalize", normEl.checked ? "true" : "false");
    form.append("file", blob, name); form.append("subdir", "Estudio/Cabina");
    const res = await fetch("/api/studio/upload-take", { method: "POST", body: form });
    this.statusEl.textContent = res.ok ? `Guardada: ${name}` : `Error (${res.status})`;
    if (res.ok && this.onSaved) this.onSaved();
  }
}
