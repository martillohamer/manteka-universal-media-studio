const STORAGE_KEY = "kiri_nvii_midi_map_v1";

export class NviiMidiBridge {
  constructor({ mixer, onLog, onStatus } = {}) {
    this.mixer = mixer;
    this.onLog = onLog || (() => {});
    this.onStatus = onStatus || (() => {});
    this.access = null;
    this.learningAction = null;
    this.map = this._loadMap();
  }

  _loadMap() {
    try {
      return JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
    } catch {
      return {};
    }
  }

  _saveMap() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(this.map));
    } catch {}
  }

  armLearn(action) {
    this.learningAction = action;
    this.onStatus(`MIDI Learn: mueve/pulsa un control para "${action}"`);
  }

  clearMap() {
    this.map = {};
    this._saveMap();
    this.onStatus("MIDI: mapa limpiado");
  }

  async init() {
    if (!navigator.requestMIDIAccess) {
      this.onStatus("MIDI: no soportado en este navegador");
      return false;
    }
    this.access = await navigator.requestMIDIAccess();
    const bindInputs = () => {
      let count = 0;
      for (const input of this.access.inputs.values()) {
        input.onmidimessage = (ev) => this._handleMessage(input.name || "MIDI", ev.data);
        count++;
      }
      this.onStatus(count ? `MIDI: ${count} puerto(s) conectado(s)` : "MIDI: sin dispositivos");
    };
    bindInputs();
    this.access.onstatechange = bindInputs;
    return true;
  }

  _handleMessage(deviceName, data) {
    if (!data || data.length < 2) return;
    const status = data[0] & 0xf0;
    const ch = data[0] & 0x0f;
    const d1 = data[1];
    const d2 = data[2] ?? 0;
    const key = `${status}:${ch}:${d1}`;

    this.onLog(`${deviceName} ch=${ch + 1} st=0x${status.toString(16)} d1=${d1} d2=${d2}`);

    if (this.learningAction) {
      this.map[key] = this.learningAction;
      this._saveMap();
      const learned = this.learningAction;
      this.learningAction = null;
      this.onStatus(`MIDI: ${key} -> ${learned}`);
      return;
    }

    const action = this.map[key];
    if (!action || !this.mixer) return;

    if (action === "deckA_play" && status === 0x90 && d2 > 0) this.mixer.toggleDeck("A");
    if (action === "deckB_play" && status === 0x90 && d2 > 0) this.mixer.toggleDeck("B");
    if (action === "xfade" && status === 0xb0) this.mixer.setCrossfader(d2 / 127);
    if (action === "rateA" && status === 0xb0) this.mixer.setRate("A", 0.76 + (d2 / 127) * 0.48);
    if (action === "rateB" && status === 0xb0) this.mixer.setRate("B", 0.76 + (d2 / 127) * 0.48);
  }
}
