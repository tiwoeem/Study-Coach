import { useRef, useCallback, useState, useEffect } from 'react';

const SAMPLE_RATE_IN = 16000;
const SAMPLE_RATE_OUT = 24000;
const CHUNK_BYTES = 2048;
const MIC_COOLDOWN_MS = 280;
const BARGE_IN_RMS_THRESHOLD = 0.05;
const BARGE_IN_FRAMES_REQUIRED = 3;
const FADE_IN_SAMPLES = 72; // 3ms anti-click cosine ramp at 24kHz
const MU = 255;
const LOG_MU_PLUS_1 = Math.log1p(MU);

const MULAW_DECODE_TABLE = (() => {
  const lut = new Float32Array(256);
  for (let i = 0; i < 256; i++) {
    const y = i / 127.5 - 1.0;
    const mag = (Math.pow(1 + MU, Math.abs(y)) - 1.0) / MU;
    lut[i] = y < 0 ? -mag : mag;
  }
  return lut;
})();

export function readCookie(name) {
  if (typeof document === 'undefined') return '';
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : '';
}

export function csrfHeaders(extra = {}) {
  const csrf = readCookie('voiceai_csrf');
  return csrf ? { ...extra, 'X-CSRF-Token': csrf } : extra;
}

function downsample(inputBuffer, inputRate, outputRate) {
  if (inputRate === outputRate) return inputBuffer;
  const ratio = inputRate / outputRate;
  const outLen = Math.floor(inputBuffer.length / ratio);
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const srcIdx = i * ratio;
    const lo = Math.floor(srcIdx);
    const hi = Math.min(lo + 1, inputBuffer.length - 1);
    const frac = srcIdx - lo;
    out[i] = inputBuffer[lo] * (1 - frac) + inputBuffer[hi] * frac;
  }
  return out;
}

function float32ToWirePcm(float32, codec) {
  if (codec === 'mulaw8') {
    const out = new Uint8Array(float32.length);
    for (let i = 0; i < float32.length; i++) {
      const s = Math.max(-1, Math.min(1, float32[i]));
      const mag = Math.log1p(MU * Math.abs(s)) / LOG_MU_PLUS_1;
      const y = s < 0 ? -mag : mag;
      out[i] = Math.max(0, Math.min(255, Math.round((y + 1.0) * 127.5)));
    }
    return out.buffer;
  }
  const int16 = new Int16Array(float32.length);
  for (let i = 0; i < float32.length; i++) {
    const s = Math.max(-1, Math.min(1, float32[i]));
    int16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return int16.buffer;
}

function computeFloatRms(buf) {
  let sum = 0;
  for (let i = 0; i < buf.length; i++) {
    sum += buf[i] * buf[i];
  }
  return Math.sqrt(sum / Math.max(1, buf.length));
}

function requestMicStream() {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    const err = new Error('Microphone API unavailable in this browser context.');
    err.code =
      typeof window !== 'undefined' && !window.isSecureContext
        ? 'INSECURE_CONTEXT'
        : 'UNSUPPORTED_BROWSER';
    return Promise.reject(err);
  }
  return navigator.mediaDevices
    .getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
    })
    .catch((err) => {
      if (
        err?.name === 'OverconstrainedError' ||
        err?.name === 'ConstraintNotSatisfiedError' ||
        err?.name === 'TypeError'
      ) {
        return navigator.mediaDevices.getUserMedia({ audio: true });
      }
      throw err;
    });
}

async function describeMicError(err) {
  const localhostUrl =
    typeof window !== 'undefined' &&
    window.location.protocol === 'http:' &&
    window.location.hostname === '0.0.0.0'
      ? `http://localhost:${window.location.port || '8000'}${window.location.pathname}${window.location.search}`
      : null;

  let permState = null;
  try {
    if (typeof navigator !== 'undefined' && navigator.permissions?.query) {
      const status = await navigator.permissions.query({ name: 'microphone' });
      permState = status?.state || null;
    }
  } catch {
    // Permissions API may reject 'microphone' in some browsers
  }

  if (err?.code === 'INSECURE_CONTEXT' || (typeof window !== 'undefined' && !window.isSecureContext)) {
    if (localhostUrl) {
      return {
        code: 'INSECURE_CONTEXT',
        localhostUrl,
        message: `Microphone is disabled on http://0.0.0.0 because browsers require localhost or HTTPS. Open ${localhostUrl} instead.`,
      };
    }
    return {
      code: 'INSECURE_CONTEXT',
      localhostUrl: null,
      message: `Microphone requires HTTPS or http://localhost. This origin (${window.location.origin}) is not a secure context — you can still type prompts below.`,
    };
  }

  if (err?.code === 'UNSUPPORTED_BROWSER') {
    return {
      code: 'UNSUPPORTED_BROWSER',
      localhostUrl: null,
      message:
        'This browser does not expose navigator.mediaDevices.getUserMedia — you can still type prompts below.',
    };
  }

  if (err?.name === 'NotAllowedError' || err?.name === 'PermissionDeniedError') {
    if (/system/i.test(err?.message || '')) {
      return {
        code: 'SYSTEM_DENIED',
        localhostUrl: null,
        message:
          'Microphone blocked by OS privacy settings (macOS: System Settings → Privacy & Security → Microphone → enable your browser, then restart it). You can still type prompts below.',
      };
    }
    if (permState === 'denied') {
      return {
        code: 'PERMISSION_DENIED',
        localhostUrl: null,
        message:
          'Microphone permission is blocked for this site (the browser will not re-prompt until changed). Click the tune/lock icon in the address bar, allow Microphone, then click Enable Mic.',
      };
    }
    return {
      code: 'PERMISSION_DENIED',
      localhostUrl: null,
      message: `Microphone permission denied (${err?.message || err?.name}). Allow Microphone in your browser address bar or OS settings, then click Enable Mic.`,
    };
  }

  if (err?.name === 'NotFoundError' || err?.name === 'DevicesNotFoundError') {
    return {
      code: 'NOT_FOUND',
      localhostUrl: null,
      message:
        'No microphone input device detected. Connect/enable a microphone in system audio settings and click Enable Mic.',
    };
  }

  if (
    err?.name === 'NotReadableError' ||
    err?.name === 'TrackStartError' ||
    err?.name === 'AbortError'
  ) {
    return {
      code: 'HARDWARE_BUSY',
      localhostUrl: null,
      message: `Microphone could not be opened (${err?.message || err?.name}). Close any other app exclusively holding the mic and click Enable Mic.`,
    };
  }

  if (err?.name === 'SecurityError') {
    return {
      code: 'SECURITY_ERROR',
      localhostUrl,
      message: `Microphone blocked by browser security policy (${err?.message || 'SecurityError'}).`,
    };
  }

  return {
    code: 'MIC_ERROR',
    localhostUrl,
    message: `Microphone unavailable (${err?.name || 'Error'}${err?.message ? `: ${err.message}` : ''}) — you can still type prompts below.`,
  };
}

export default function useAudioSession({ onAuthExpired } = {}) {
  const [status, setStatus] = useState('idle');
  const [pipeline, setPipeline] = useState('listening');
  const [messages, setMessages] = useState([]);
  const [currentAiText, setCurrentAiText] = useState('');
  const [isMuted, setIsMuted] = useState(false);
  const [micAvailable, setMicAvailable] = useState(true);
  const [micIssue, setMicIssue] = useState(null);
  const [error, setError] = useState(null);
  const [captureEngine, setCaptureEngine] = useState('AudioWorklet');
  const [vadStateBytes, setVadStateBytes] = useState(1280);
  const [autoBargeIn, setAutoBargeInState] = useState(false);
  const [turnHistory, setTurnHistory] = useState([]);
  const [adaptiveJitterMs, setAdaptiveJitterMs] = useState(18);
  const [activeConversationId, setActiveConversationId] = useState(null);
  const [sessionConfig, setSessionConfig] = useState({
    voice: 'af_heart',
    model: 'small.en',
    coachId: null,
    coachName: '',
    coachMode: 'interview',
    systemPrompt: '',
    starterPrompts: [],
    speechSpeed: 1.0,
    audioCodec: 'pcm16',
  });

  const wsRef = useRef(null);
  const audioCtxRef = useRef(null);
  const analyserRef = useRef(null);
  const micStreamRef = useRef(null);
  const micSourceRef = useRef(null);
  const workletNodeRef = useRef(null);
  const scriptProcRef = useRef(null);
  const sessionSeqRef = useRef(0);
  const workletLoadedCtxRef = useRef(new WeakSet());
  const sendBufferRef = useRef(new Float32Array(0));
  const isPlayingRef = useRef(false);
  const isTurnActiveRef = useRef(false);
  const ttsDoneRef = useRef(true);
  const isMutedRef = useRef(false);
  const autoBargeInRef = useRef(false);
  const bargeInFramesRef = useRef(0);
  const intentionalCloseRef = useRef(false);
  const lastPlayTimeRef = useRef(0);
  const nextPlayTimeRef = useRef(0);
  const activeSourcesRef = useRef([]);
  const pendingSamplesRef = useRef([]);
  const flushTimerRef = useRef(null);
  const currentAiTextRef = useRef('');
  const masterGainRef = useRef(null);
  const activeCodecRef = useRef('pcm16');

  // RFC 3550 EWMA jitter estimation state
  const lastAudioRecvMsRef = useRef(0);
  const jitterEwmaMsRef = useRef(2.0);
  const targetCoalesceMsRef = useRef(18);

  const setAutoBargeIn = useCallback((enabled) => {
    autoBargeInRef.current = Boolean(enabled);
    bargeInFramesRef.current = 0;
    setAutoBargeInState(Boolean(enabled));
  }, []);

  const stopPlayback = useCallback(() => {
    if (flushTimerRef.current) {
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    }
    pendingSamplesRef.current = [];
    activeSourcesRef.current.forEach((node) => {
      try {
        node.onended = null;
        node.stop();
      } catch {
        // Ignore already stopped source
      }
    });
    activeSourcesRef.current = [];
    isPlayingRef.current = false;
    nextPlayTimeRef.current = 0;
    lastAudioRecvMsRef.current = 0;
    if (masterGainRef.current) {
      masterGainRef.current.gain.value = 0;
    }
  }, []);

  const stopMic = useCallback(() => {
    if (workletNodeRef.current) {
      try {
        workletNodeRef.current.port.onmessage = null;
        workletNodeRef.current.disconnect();
      } catch {
        // Ignore disconnect error
      }
      workletNodeRef.current = null;
    }
    if (scriptProcRef.current) {
      scriptProcRef.current.onaudioprocess = null;
      scriptProcRef.current.disconnect();
      scriptProcRef.current = null;
    }
    if (micSourceRef.current) {
      try {
        micSourceRef.current.disconnect();
      } catch {
        // Ignore disconnect error
      }
      micSourceRef.current = null;
    }
    if (micStreamRef.current) {
      micStreamRef.current.getTracks().forEach((t) => t.stop());
      micStreamRef.current = null;
    }
    sendBufferRef.current = new Float32Array(0);
  }, []);

  const finishTurnIfIdle = useCallback(() => {
    if (
      activeSourcesRef.current.length === 0 &&
      pendingSamplesRef.current.length === 0
    ) {
      isPlayingRef.current = false;
      if (masterGainRef.current) {
        masterGainRef.current.gain.value = 0;
      }
      lastPlayTimeRef.current = performance.now();
      if (ttsDoneRef.current) {
        isTurnActiveRef.current = false;
        setPipeline(isMutedRef.current ? 'muted' : 'listening');
      }
    }
  }, []);

  const interruptTurn = useCallback(() => {
    if (!isTurnActiveRef.current && !isPlayingRef.current) return;
    stopPlayback();
    ttsDoneRef.current = true;
    isTurnActiveRef.current = false;
    bargeInFramesRef.current = 0;
    lastPlayTimeRef.current = 0;

    const partial = currentAiTextRef.current;
    if (partial) {
      setMessages((prev) => [
        ...prev,
        { id: `ai-int-${Date.now()}`, role: 'ai', text: partial, interrupted: true },
      ]);
      currentAiTextRef.current = '';
      setCurrentAiText('');
    }

    if (workletNodeRef.current) {
      workletNodeRef.current.port.postMessage({ type: 'reset' });
    }
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: 'interrupt' }));
    }
    setPipeline(isMutedRef.current ? 'muted' : 'listening');
  }, [stopPlayback]);

  const flushAudioChunks = useCallback(() => {
    if (flushTimerRef.current) {
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    }

    const chunks = pendingSamplesRef.current;
    if (chunks.length === 0) return;
    pendingSamplesRef.current = [];

    const ctx = audioCtxRef.current;
    const analyser = analyserRef.current;
    if (!ctx || !analyser || ctx.state === 'closed') return;

    const totalSamples = chunks.reduce((sum, c) => sum + c.length, 0);
    if (totalSamples === 0) return;

    const merged = new Float32Array(totalSamples);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.length;
    }

    const now = ctx.currentTime;
    const isFreshBurst = nextPlayTimeRef.current < now;
    if (isFreshBurst) {
      const leadInSec = Math.min(0.08, Math.max(0.015, targetCoalesceMsRef.current / 1000));
      nextPlayTimeRef.current = now + leadInSec;
      // 3ms cosine fade-in prevents click artifacts on burst onset
      const fadeLen = Math.min(FADE_IN_SAMPLES, merged.length);
      for (let i = 0; i < fadeLen; i++) {
        const ramp = 0.5 * (1 - Math.cos((Math.PI * i) / fadeLen));
        merged[i] *= ramp;
      }
    }

    const buffer = ctx.createBuffer(1, merged.length, SAMPLE_RATE_OUT);
    buffer.getChannelData(0).set(merged);

    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(analyser);
    if (masterGainRef.current) {
      source.connect(masterGainRef.current);
    } else {
      source.connect(ctx.destination);
    }

    source.start(nextPlayTimeRef.current);
    isPlayingRef.current = true;
    if (masterGainRef.current) {
      masterGainRef.current.gain.value = 1;
    }
    setPipeline('speaking');
    activeSourcesRef.current.push(source);

    source.onended = () => {
      activeSourcesRef.current = activeSourcesRef.current.filter((n) => n !== source);
      finishTurnIfIdle();
    };

    nextPlayTimeRef.current += buffer.duration;
  }, [finishTurnIfIdle]);

  const playAudioChunk = useCallback(
    (arrayBuffer) => {
      let floatSamples = null;
      if (activeCodecRef.current === 'mulaw8') {
        if (arrayBuffer.byteLength <= 0) return;
        const u8 = new Uint8Array(arrayBuffer);
        floatSamples = new Float32Array(u8.length);
        for (let i = 0; i < u8.length; i++) {
          floatSamples[i] = MULAW_DECODE_TABLE[u8[i]];
        }
      } else {
        const evenByteLen = arrayBuffer.byteLength - (arrayBuffer.byteLength % 2);
        if (evenByteLen <= 0) return;
        const int16 = new Int16Array(arrayBuffer, 0, evenByteLen / 2);
        floatSamples = new Float32Array(int16.length);
        for (let i = 0; i < int16.length; i++) {
          floatSamples[i] = int16[i] / 32768.0;
        }
      }

      const nowMs = performance.now();
      const frameDurationMs = (floatSamples.length / SAMPLE_RATE_OUT) * 1000;
      if (lastAudioRecvMsRef.current > 0) {
        const delta = nowMs - lastAudioRecvMsRef.current;
        if (delta < 450) {
          const d = Math.abs(delta - frameDurationMs);
          jitterEwmaMsRef.current = jitterEwmaMsRef.current + (d - jitterEwmaMsRef.current) / 16;
          const nextWindow = Math.round(
            Math.min(80, Math.max(15, 16 + jitterEwmaMsRef.current * 2.2))
          );
          targetCoalesceMsRef.current = nextWindow;
          setAdaptiveJitterMs(nextWindow);
        }
      }
      lastAudioRecvMsRef.current = nowMs;

      pendingSamplesRef.current.push(floatSamples);

      if (!flushTimerRef.current) {
        flushTimerRef.current = setTimeout(() => {
          flushAudioChunks();
        }, targetCoalesceMsRef.current);
      }
    },
    [flushAudioChunks]
  );

  const handleTextMessage = useCallback(
    (data) => {
      try {
        const msg = JSON.parse(data);
        switch (msg.type) {
          case 'session_ready':
            if (typeof msg.vad_state_bytes === 'number') {
              setVadStateBytes(msg.vad_state_bytes);
            }
            if (msg.conversation_id) {
              setActiveConversationId(msg.conversation_id);
            }
            if (msg.coach_name) {
              setSessionConfig((prev) => ({ ...prev, coachName: prev.coachName || msg.coach_name }));
            }
            if (Array.isArray(msg.history) && msg.history.length > 0) {
              setMessages(
                msg.history.map((m, idx) => ({
                  id: `hist-${idx}-${m.role}`,
                  role: m.role === 'assistant' ? 'ai' : 'user',
                  text: m.content,
                  metrics: m.metrics || null,
                }))
              );
            }
            setStatus('connected');
            setPipeline(isMutedRef.current ? 'muted' : 'listening');
            break;
          case 'vad_triggered':
            isTurnActiveRef.current = true;
            ttsDoneRef.current = false;
            sendBufferRef.current = new Float32Array(0);
            setError(null);
            setPipeline('processing');
            break;
          case 'user':
            isTurnActiveRef.current = true;
            ttsDoneRef.current = false;
            setError(null);
            setMessages((prev) => [
              ...prev,
              {
                id: `u-${msg.turn_id || Date.now()}`,
                role: 'user',
                text: msg.text,
                turnId: msg.turn_id,
              },
            ]);
            setPipeline('thinking');
            break;
          case 'ai_delta':
            currentAiTextRef.current += msg.text;
            setCurrentAiText(currentAiTextRef.current);
            setPipeline('speaking');
            break;
          case 'ai_done': {
            const finalText = currentAiTextRef.current;
            if (finalText) {
              setMessages((prev) => [
                ...prev,
                {
                  id: `ai-${msg.turn_id || Date.now()}`,
                  role: 'ai',
                  text: finalText,
                  turnId: msg.turn_id,
                },
              ]);
            }
            currentAiTextRef.current = '';
            setCurrentAiText('');
            if (
              !finalText &&
              !isPlayingRef.current &&
              pendingSamplesRef.current.length === 0 &&
              activeSourcesRef.current.length === 0
            ) {
              isTurnActiveRef.current = false;
              ttsDoneRef.current = true;
              setPipeline(isMutedRef.current ? 'muted' : 'listening');
            }
            break;
          }
          case 'tts_done':
            flushAudioChunks();
            ttsDoneRef.current = true;
            finishTurnIfIdle();
            break;
          case 'interrupted':
            stopPlayback();
            isTurnActiveRef.current = false;
            ttsDoneRef.current = true;
            setPipeline(isMutedRef.current ? 'muted' : 'listening');
            break;
          case 'turn_metrics':
            setTurnHistory((prev) => [...prev.slice(-19), msg]);
            setMessages((prev) => {
              const copy = [...prev];
              for (let i = copy.length - 1; i >= 0; i--) {
                if (copy[i].role === 'ai' && (!msg.turn_id || copy[i].turnId === msg.turn_id)) {
                  copy[i] = { ...copy[i], metrics: msg };
                  break;
                }
              }
              return copy;
            });
            break;
          case 'error':
            setError(msg.message || 'An error occurred in the voice pipeline.');
            if (msg.code === 'RATE_LIMITED') {
              isTurnActiveRef.current = false;
              ttsDoneRef.current = true;
              setPipeline(isMutedRef.current ? 'muted' : 'listening');
            }
            break;
          default:
            break;
        }
      } catch {
        // Ignore malformed non-JSON messages
      }
    },
    [finishTurnIfIdle, flushAudioChunks, stopPlayback]
  );

  const cleanupSessionResources = useCallback(() => {
    stopPlayback();
    isTurnActiveRef.current = false;
    ttsDoneRef.current = true;
    bargeInFramesRef.current = 0;

    stopMic();

    if (audioCtxRef.current) {
      try {
        audioCtxRef.current.close();
      } catch {
        // Ignore close errors
      }
      audioCtxRef.current = null;
    }
    analyserRef.current = null;
    masterGainRef.current = null;
  }, [stopMic, stopPlayback]);

  const endSession = useCallback(() => {
    intentionalCloseRef.current = true;
    sessionSeqRef.current += 1;
    cleanupSessionResources();

    if (wsRef.current) {
      try {
        wsRef.current.close();
      } catch {
        // Ignore close errors
      }
      wsRef.current = null;
    }

    isMutedRef.current = false;
    setIsMuted(false);
    setMicAvailable(true);
    setMicIssue(null);
    setStatus('idle');
    setPipeline('listening');
  }, [cleanupSessionResources]);

  const handlePcmFrame = useCallback(
    (wireBuffer, rms) => {
      const ws = wsRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      if (isMutedRef.current) return;

      if (isTurnActiveRef.current || isPlayingRef.current) {
        if (autoBargeInRef.current && rms > BARGE_IN_RMS_THRESHOLD) {
          bargeInFramesRef.current += 1;
          if (bargeInFramesRef.current >= BARGE_IN_FRAMES_REQUIRED) {
            interruptTurn();
            ws.send(wireBuffer);
          }
        } else {
          bargeInFramesRef.current = 0;
        }
        return;
      }

      bargeInFramesRef.current = 0;
      if (performance.now() - lastPlayTimeRef.current < MIC_COOLDOWN_MS) return;
      ws.send(wireBuffer);
    },
    [interruptTurn]
  );

  const fetchTicketWithRefresh = useCallback(async () => {
    let res = await fetch('/api/auth/ws-ticket', {
      method: 'POST',
      credentials: 'include',
      headers: csrfHeaders(),
    });
    if (res.status === 401) {
      const refRes = await fetch('/api/auth/refresh', {
        method: 'POST',
        credentials: 'include',
        headers: csrfHeaders(),
      });
      if (refRes.ok) {
        res = await fetch('/api/auth/ws-ticket', {
          method: 'POST',
          credentials: 'include',
          headers: csrfHeaders(),
        });
      }
    }
    return res;
  }, []);

  const attachMicStream = useCallback(
    async (stream, ctx, ws, audioCodec, sessionSeq) => {
      if (
        intentionalCloseRef.current ||
        sessionSeqRef.current !== sessionSeq ||
        wsRef.current !== ws ||
        audioCtxRef.current !== ctx ||
        ctx.state === 'closed'
      ) {
        stream.getTracks().forEach((t) => t.stop());
        return false;
      }

      stopMic();
      micStreamRef.current = stream;

      const micSource = ctx.createMediaStreamSource(stream);
      micSourceRef.current = micSource;
      if (analyserRef.current) {
        micSource.connect(analyserRef.current);
      }

      const silentSink = ctx.createGain();
      silentSink.gain.value = 0;
      silentSink.connect(ctx.destination);

      let usedWorklet = false;
      if (ctx.audioWorklet && typeof AudioWorkletNode !== 'undefined') {
        try {
          if (!workletLoadedCtxRef.current.has(ctx)) {
            await ctx.audioWorklet.addModule('/pcm-capture-worklet.js');
            workletLoadedCtxRef.current.add(ctx);
          }
          if (
            intentionalCloseRef.current ||
            sessionSeqRef.current !== sessionSeq ||
            wsRef.current !== ws ||
            audioCtxRef.current !== ctx ||
            ctx.state === 'closed'
          ) {
            stopMic();
            return false;
          }
          const workletNode = new AudioWorkletNode(ctx, 'pcm-capture-processor');
          workletNodeRef.current = workletNode;
          workletNode.port.postMessage({ type: 'config', codec: audioCodec });
          workletNode.port.onmessage = (evt) => {
            if (evt.data?.pcm) {
              handlePcmFrame(evt.data.pcm, evt.data.rms || 0);
            }
          };
          micSource.connect(workletNode);
          workletNode.connect(silentSink);
          setCaptureEngine('AudioWorklet + FIR');
          usedWorklet = true;
        } catch (workletErr) {
          console.warn('AudioWorklet unavailable, falling back to ScriptProcessor:', workletErr);
        }
      }

      if (!usedWorklet) {
        const scriptProc = ctx.createScriptProcessor(4096, 1, 1);
        scriptProcRef.current = scriptProc;
        micSource.connect(scriptProc);
        scriptProc.connect(silentSink);

        const nativeSr = ctx.sampleRate;
        const targetSamples = CHUNK_BYTES / 2;

        scriptProc.onaudioprocess = (e) => {
          if (e.outputBuffer) {
            for (let i = 0; i < e.outputBuffer.numberOfChannels; i++) {
              e.outputBuffer.getChannelData(i).fill(0);
            }
          }
          const input = e.inputBuffer.getChannelData(0);
          const rms = computeFloatRms(input);
          const downsampled = downsample(input, nativeSr, SAMPLE_RATE_IN);

          const prev = sendBufferRef.current;
          const merged = new Float32Array(prev.length + downsampled.length);
          merged.set(prev);
          merged.set(downsampled, prev.length);
          sendBufferRef.current = merged;

          while (sendBufferRef.current.length >= targetSamples) {
            const chunk = sendBufferRef.current.slice(0, targetSamples);
            sendBufferRef.current = sendBufferRef.current.slice(targetSamples);
            handlePcmFrame(float32ToWirePcm(chunk, audioCodec), rms);
          }
        };
        setCaptureEngine('ScriptProcessor');
      }

      return true;
    },
    [handlePcmFrame, stopMic]
  );

  const startSession = useCallback(
    async ({
      voice,
      model,
      coachId = null,
      coachName = '',
      coachMode = 'interview',
      systemPrompt = '',
      starterPrompts = [],
      speechSpeed = 1.0,
      audioCodec = 'pcm16',
      conversationId = null,
    }) => {
      if (wsRef.current) {
        endSession();
      }

      const sessionSeq = ++sessionSeqRef.current;
      intentionalCloseRef.current = false;
      isMutedRef.current = false;
      activeCodecRef.current = audioCodec;
      jitterEwmaMsRef.current = 2.0;
      targetCoalesceMsRef.current = 18;
      setAdaptiveJitterMs(18);
      setIsMuted(false);
      setMicAvailable(true);
      setMicIssue(null);
      setError(null);
      setStatus('connecting');
      setMessages([]);
      setCurrentAiText('');
      setTurnHistory([]);
      setActiveConversationId(conversationId);
      setSessionConfig({
        voice,
        model,
        coachId,
        coachName,
        coachMode,
        systemPrompt,
        starterPrompts,
        speechSpeed,
        audioCodec,
      });
      currentAiTextRef.current = '';

      // Initiate AudioContext and microphone permission synchronously within the click gesture
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      audioCtxRef.current = ctx;
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 2048;
      analyserRef.current = analyser;

      const masterGain = ctx.createGain();
      masterGain.gain.value = 0;
      masterGain.connect(ctx.destination);
      masterGainRef.current = masterGain;

      if (ctx.state === 'suspended') {
        ctx.resume().catch(() => {});
      }

      const micPromise = requestMicStream().then(
        (stream) => ({ stream, error: null }),
        (err) => ({ stream: null, error: err })
      );

      let ticket = '';
      try {
        const res = await fetchTicketWithRefresh();
        if (sessionSeqRef.current !== sessionSeq || intentionalCloseRef.current) {
          micPromise.then(({ stream }) => stream?.getTracks().forEach((t) => t.stop()));
          return;
        }
        if (res.status === 401) {
          cleanupSessionResources();
          micPromise.then(({ stream }) => stream?.getTracks().forEach((t) => t.stop()));
          setStatus('idle');
          setError('Session expired. Please sign in again.');
          onAuthExpired?.();
          return;
        }
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          throw new Error(data.detail || 'Could not acquire WebSocket ticket.');
        }
        const data = await res.json();
        ticket = data.ticket;
      } catch (err) {
        cleanupSessionResources();
        micPromise.then(({ stream }) => stream?.getTracks().forEach((t) => t.stop()));
        if (sessionSeqRef.current !== sessionSeq || intentionalCloseRef.current) return;
        setStatus('error');
        setError(err.message || 'Authentication handshake failed.');
        return;
      }

      if (sessionSeqRef.current !== sessionSeq || intentionalCloseRef.current) {
        micPromise.then(({ stream }) => stream?.getTracks().forEach((t) => t.stop()));
        return;
      }

      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const wsUrl = `${proto}://${location.host}/ws/audio?ticket=${encodeURIComponent(ticket)}`;
      const ws = new WebSocket(wsUrl);
      ws.binaryType = 'arraybuffer';
      wsRef.current = ws;

      ws.onopen = () => {
        ws.send(
          JSON.stringify({
            tts_voice: voice,
            stt_model: model,
            coach_id: coachId,
            coach_name: coachName,
            coach_mode: coachMode,
            system_prompt: systemPrompt,
            speech_speed: speechSpeed,
            audio_codec: audioCodec,
            conversation_id: conversationId,
          })
        );
      };

      ws.onmessage = (evt) => {
        if (typeof evt.data === 'string') {
          handleTextMessage(evt.data);
        } else {
          playAudioChunk(evt.data);
        }
      };

      ws.onclose = (evt) => {
        wsRef.current = null;
        cleanupSessionResources();
        if (!intentionalCloseRef.current) {
          const fallbackMsg =
            evt.code === 1008 || evt.code === 1009
              ? evt.reason || 'Connection closed by gateway policy.'
              : 'WebSocket connection closed. Verify Gateway and Workers are running.';
          setError((prev) => prev || fallbackMsg);
          setStatus('error');
        } else {
          setStatus('idle');
        }
      };

      ws.onerror = () => {
        if (!intentionalCloseRef.current) {
          setError('Unable to reach the Voice AI Gateway over WebSocket.');
        }
      };

      const micResult = await micPromise;
      if (
        intentionalCloseRef.current ||
        sessionSeqRef.current !== sessionSeq ||
        wsRef.current !== ws
      ) {
        micResult.stream?.getTracks().forEach((t) => t.stop());
        return;
      }

      const applyMicFailure = async (err) => {
        console.warn('Mic setup warning:', err);
        const issue = await describeMicError(err);
        if (intentionalCloseRef.current || sessionSeqRef.current !== sessionSeq) return;
        setMicAvailable(false);
        setMicIssue(issue);
        setCaptureEngine('Text Only');
        isMutedRef.current = true;
        setIsMuted(true);
        if (!isTurnActiveRef.current && !isPlayingRef.current) {
          setPipeline('muted');
        }
        setError(issue.message);
      };

      if (micResult.error) {
        await applyMicFailure(micResult.error);
        return;
      }

      try {
        await attachMicStream(micResult.stream, ctx, ws, audioCodec, sessionSeq);
      } catch (err) {
        micResult.stream?.getTracks().forEach((t) => t.stop());
        await applyMicFailure(err);
      }
    },
    [
      attachMicStream,
      cleanupSessionResources,
      endSession,
      fetchTicketWithRefresh,
      handleTextMessage,
      onAuthExpired,
      playAudioChunk,
    ]
  );

  const retryMicrophone = useCallback(async () => {
    const ws = wsRef.current;
    if (!ws) return;

    let ctx = audioCtxRef.current;
    if (!ctx || ctx.state === 'closed') {
      ctx = new (window.AudioContext || window.webkitAudioContext)();
      audioCtxRef.current = ctx;
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 2048;
      analyserRef.current = analyser;
      const masterGain = ctx.createGain();
      masterGain.gain.value = 0;
      masterGain.connect(ctx.destination);
      masterGainRef.current = masterGain;
    }

    if (ctx.state === 'suspended') {
      ctx.resume().catch(() => {});
    }

    const sessionSeq = sessionSeqRef.current;
    const micPromise = requestMicStream();

    try {
      const stream = await micPromise;
      const attached = await attachMicStream(stream, ctx, ws, activeCodecRef.current, sessionSeq);
      if (!attached) return;
      setMicAvailable(true);
      setMicIssue(null);
      setError(null);
      isMutedRef.current = false;
      setIsMuted(false);
      if (!isTurnActiveRef.current && !isPlayingRef.current) {
        setPipeline('listening');
      }
    } catch (err) {
      console.warn('Mic retry warning:', err);
      const issue = await describeMicError(err);
      if (intentionalCloseRef.current || sessionSeqRef.current !== sessionSeq) return;
      setMicAvailable(false);
      setMicIssue(issue);
      setError(issue.message);
    }
  }, [attachMicStream]);

  const toggleMute = useCallback(() => {
    if (!micAvailable) return;
    const nextMuted = !isMutedRef.current;
    isMutedRef.current = nextMuted;
    setIsMuted(nextMuted);
    sendBufferRef.current = new Float32Array(0);
    if (workletNodeRef.current) {
      workletNodeRef.current.port.postMessage({ type: 'reset' });
    }
    if (!isTurnActiveRef.current && !isPlayingRef.current) {
      setPipeline(nextMuted ? 'muted' : 'listening');
    }
  }, [micAvailable]);

  const sendTextMessage = useCallback((text) => {
    const trimmed = text.trim();
    if (!trimmed) return false;
    if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) {
      setError('Session is not connected.');
      return false;
    }
    if (isTurnActiveRef.current || isPlayingRef.current) {
      return false;
    }
    isTurnActiveRef.current = true;
    ttsDoneRef.current = false;
    setError(null);
    setPipeline('thinking');
    wsRef.current.send(JSON.stringify({ type: 'user_text', text: trimmed }));
    return true;
  }, []);

  const clearError = useCallback(() => setError(null), []);

  useEffect(() => {
    return () => {
      endSession();
    };
  }, [endSession]);

  return {
    status,
    pipeline,
    messages,
    currentAiText,
    analyserRef,
    isMuted,
    micAvailable,
    micIssue,
    error,
    captureEngine,
    vadStateBytes,
    autoBargeIn,
    turnHistory,
    adaptiveJitterMs,
    activeConversationId,
    sessionConfig,
    startSession,
    endSession,
    toggleMute,
    retryMicrophone,
    interruptTurn,
    setAutoBargeIn,
    sendTextMessage,
    clearError,
  };
}
