const TARGET_SAMPLE_RATE = 16000;
const CHUNK_SAMPLES = 1024; // 64ms frame at 16kHz
const FIR_TAPS = 15;
const FIR_HALF = (FIR_TAPS - 1) >> 1;
const CUTOFF_HZ = 7400; // < 8kHz Nyquist for 16kHz target
const MU = 255;
const LOG_MU_PLUS_1 = Math.log1p(MU);

function buildLowPassFir(inRate) {
  const coeffs = new Float32Array(FIR_TAPS);
  if (inRate <= TARGET_SAMPLE_RATE) {
    coeffs[FIR_HALF] = 1.0;
    return coeffs;
  }
  const omegaC = (2 * Math.PI * CUTOFF_HZ) / inRate;
  let sum = 0;
  for (let n = 0; n < FIR_TAPS; n++) {
    const k = n - FIR_HALF;
    const sinc = k === 0 ? omegaC / Math.PI : Math.sin(omegaC * k) / (Math.PI * k);
    const hamming = 0.54 - 0.46 * Math.cos((2 * Math.PI * n) / (FIR_TAPS - 1));
    coeffs[n] = sinc * hamming;
    sum += coeffs[n];
  }
  for (let n = 0; n < FIR_TAPS; n++) {
    coeffs[n] /= sum;
  }
  return coeffs;
}

function encodeMulawSample(s) {
  const clamped = Math.max(-1, Math.min(1, s));
  const mag = Math.log1p(MU * Math.abs(clamped)) / LOG_MU_PLUS_1;
  const y = clamped < 0 ? -mag : mag;
  return Math.max(0, Math.min(255, Math.round((y + 1.0) * 127.5)));
}

class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._codec = 'pcm16';
    this._phase = 0;
    this._lastFiltered = 0;
    this._hasLast = false;
    this._fir = buildLowPassFir(sampleRate);
    this._firHist = new Float32Array(FIR_TAPS - 1);
    this._filteredBlock = new Float32Array(256);

    this._pcmOut = new Int16Array(CHUNK_SAMPLES);
    this._mulawOut = new Uint8Array(CHUNK_SAMPLES);
    this._outIndex = 0;
    this._energySqSum = 0;
    this._energyCount = 0;

    this.port.onmessage = (event) => {
      const data = event.data;
      if (!data) return;
      if (data.type === 'config' && (data.codec === 'pcm16' || data.codec === 'mulaw8')) {
        this._codec = data.codec;
      } else if (data.type === 'reset') {
        this._outIndex = 0;
        this._phase = 0;
        this._hasLast = false;
        this._firHist.fill(0);
        this._energySqSum = 0;
        this._energyCount = 0;
      }
    };
  }

  _pushSample(sampleFloat) {
    const clamped = Math.max(-1, Math.min(1, sampleFloat));
    if (this._codec === 'mulaw8') {
      this._mulawOut[this._outIndex] = encodeMulawSample(clamped);
    } else {
      this._pcmOut[this._outIndex] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    }
    this._outIndex += 1;
    this._energySqSum += clamped * clamped;
    this._energyCount += 1;

    if (this._outIndex >= CHUNK_SAMPLES) {
      const rms = Math.sqrt(this._energySqSum / Math.max(1, this._energyCount));
      if (this._codec === 'mulaw8') {
        const payload = new Uint8Array(this._mulawOut);
        this.port.postMessage({ pcm: payload.buffer, rms }, [payload.buffer]);
      } else {
        const payload = new Int16Array(this._pcmOut);
        this.port.postMessage({ pcm: payload.buffer, rms }, [payload.buffer]);
      }
      this._outIndex = 0;
      this._energySqSum = 0;
      this._energyCount = 0;
    }
  }

  _applyAntiAliasingFir(channel) {
    const len = channel.length;
    if (sampleRate <= TARGET_SAMPLE_RATE) {
      return channel;
    }
    if (this._filteredBlock.length < len) {
      this._filteredBlock = new Float32Array(len);
    }
    const histLen = FIR_TAPS - 1;
    const fir = this._fir;
    const hist = this._firHist;

    for (let i = 0; i < len; i++) {
      let acc = 0;
      for (let t = 0; t < FIR_TAPS; t++) {
        const idx = i - t;
        const sample = idx >= 0 ? channel[idx] : hist[histLen + idx];
        acc += fir[t] * sample;
      }
      this._filteredBlock[i] = acc;
    }

    // Shift tail into FIR history for next 128-sample quantum
    if (len >= histLen) {
      for (let h = 0; h < histLen; h++) {
        hist[h] = channel[len - histLen + h];
      }
    } else {
      hist.copyWithin(0, len);
      for (let h = 0; h < len; h++) {
        hist[histLen - len + h] = channel[h];
      }
    }

    return this._filteredBlock;
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0) return true;
    const channel = input[0];
    if (!channel || channel.length === 0) return true;

    const len = channel.length;
    const filtered = this._applyAntiAliasingFir(channel);

    if (sampleRate === TARGET_SAMPLE_RATE) {
      for (let i = 0; i < len; i++) {
        this._pushSample(filtered[i]);
      }
      return true;
    }

    const ratio = sampleRate / TARGET_SAMPLE_RATE;
    if (!this._hasLast) {
      this._lastFiltered = filtered[0];
      this._hasLast = true;
    }

    let pos = this._phase;
    while (pos < len) {
      const idx = Math.floor(pos);
      const frac = pos - idx;
      const s0 = idx === 0 && pos < 1 ? this._lastFiltered : filtered[Math.max(0, idx)];
      const s1 = filtered[Math.min(idx + 1, len - 1)];
      this._pushSample(s0 * (1 - frac) + s1 * frac);
      pos += ratio;
    }

    this._phase = pos - len;
    this._lastFiltered = filtered[len - 1];
    return true;
  }
}

registerProcessor('pcm-capture-processor', PcmCaptureProcessor);
