import { useRef, useCallback, useState, useEffect } from 'react';

const SAMPLE_RATE_IN = 16000;
const SAMPLE_RATE_OUT = 24000;
const CHUNK_BYTES = 2048;
const MIC_COOLDOWN_MS = 300;
const AUDIO_COALESCE_MS = 20;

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

function float32ToInt16(float32) {
  const int16 = new Int16Array(float32.length);
  for (let i = 0; i < float32.length; i++) {
    const s = Math.max(-1, Math.min(1, float32[i]));
    int16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return int16;
}

function int16ToFloat32(int16) {
  const float32 = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i++) {
    float32[i] = int16[i] / 32768.0;
  }
  return float32;
}

/**
 * useAudioSession — manages WebSocket + Web Audio for continuous voice streaming.
 * Uses native AudioContext sample rate for hardware compatibility and coalesces
 * small incoming PCM frames to eliminate playback boundary clicks.
 */
export default function useAudioSession() {
  const [status, setStatus] = useState('idle');         // idle | connecting | connected | error
  const [pipeline, setPipeline] = useState('listening'); // listening | processing | thinking | speaking | muted
  const [messages, setMessages] = useState([]);
  const [currentAiText, setCurrentAiText] = useState('');
  const [isMuted, setIsMuted] = useState(false);
  const [micAvailable, setMicAvailable] = useState(true);
  const [error, setError] = useState(null);
  const [sessionConfig, setSessionConfig] = useState({ voice: '', model: '' });

  const wsRef = useRef(null);
  const audioCtxRef = useRef(null);
  const analyserRef = useRef(null);
  const micStreamRef = useRef(null);
  const scriptProcRef = useRef(null);
  const sendBufferRef = useRef(new Float32Array(0));
  const isPlayingRef = useRef(false);
  const isTurnActiveRef = useRef(false);
  const ttsDoneRef = useRef(true);
  const isMutedRef = useRef(false);
  const intentionalCloseRef = useRef(false);
  const lastPlayTimeRef = useRef(0);
  const nextPlayTimeRef = useRef(0);
  const activeSourcesRef = useRef([]);
  const pendingChunksRef = useRef([]);
  const flushTimerRef = useRef(null);
  const currentAiTextRef = useRef('');
  const masterGainRef = useRef(null);

  const stopMic = useCallback(() => {
    if (scriptProcRef.current) {
      scriptProcRef.current.onaudioprocess = null;
      scriptProcRef.current.disconnect();
      scriptProcRef.current = null;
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
      pendingChunksRef.current.length === 0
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

  const flushAudioChunks = useCallback(() => {
    if (flushTimerRef.current) {
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    }

    const chunks = pendingChunksRef.current;
    if (chunks.length === 0) return;
    pendingChunksRef.current = [];

    const ctx = audioCtxRef.current;
    const analyser = analyserRef.current;
    if (!ctx || !analyser || ctx.state === 'closed') return;

    const totalSamples = chunks.reduce((sum, c) => sum + c.length, 0);
    if (totalSamples === 0) return;

    const mergedInt16 = new Int16Array(totalSamples);
    let offset = 0;
    for (const chunk of chunks) {
      mergedInt16.set(chunk, offset);
      offset += chunk.length;
    }

    const float32 = int16ToFloat32(mergedInt16);
    const buffer = ctx.createBuffer(1, float32.length, SAMPLE_RATE_OUT);
    buffer.getChannelData(0).set(float32);

    const source = ctx.createBufferSource();
    source.buffer = buffer;

    // Connect to analyser for the visualizer (dead end)
    source.connect(analyser);
    // Connect to master gain for playback
    if (masterGainRef.current) {
      source.connect(masterGainRef.current);
    } else {
      source.connect(ctx.destination);
    }

    const now = ctx.currentTime;
    if (nextPlayTimeRef.current < now) {
      nextPlayTimeRef.current = now + 0.03;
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

  const playPcmChunk = useCallback((arrayBuffer) => {
    const evenByteLen = arrayBuffer.byteLength - (arrayBuffer.byteLength % 2);
    if (evenByteLen <= 0) return;

    const int16 = new Int16Array(arrayBuffer, 0, evenByteLen / 2);
    pendingChunksRef.current.push(int16);

    if (!flushTimerRef.current) {
      flushTimerRef.current = setTimeout(() => {
        flushAudioChunks();
      }, AUDIO_COALESCE_MS);
    }
  }, [flushAudioChunks]);

  const handleTextMessage = useCallback((data) => {
    try {
      const msg = JSON.parse(data);
      switch (msg.type) {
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
          setMessages((prev) => [...prev, { role: 'user', text: msg.text }]);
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
            setMessages((prev) => [...prev, { role: 'ai', text: finalText }]);
          }
          currentAiTextRef.current = '';
          setCurrentAiText('');
          if (
            !finalText &&
            !isPlayingRef.current &&
            pendingChunksRef.current.length === 0 &&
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
        case 'error':
          setError(msg.message || 'An error occurred in the voice pipeline.');
          break;
        default:
          break;
      }
    } catch {
      // Ignore malformed non-JSON messages
    }
  }, [finishTurnIfIdle, flushAudioChunks]);

  const cleanupSessionResources = useCallback(() => {
    if (flushTimerRef.current) {
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    }
    pendingChunksRef.current = [];
    activeSourcesRef.current.forEach((n) => {
      try {
        n.onended = null;
        n.stop();
      } catch {
        // Ignore already stopped nodes
      }
    });
    activeSourcesRef.current = [];
    isPlayingRef.current = false;
    isTurnActiveRef.current = false;
    ttsDoneRef.current = true;
    nextPlayTimeRef.current = 0;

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
  }, [stopMic]);

  const endSession = useCallback(() => {
    intentionalCloseRef.current = true;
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
    setStatus('idle');
    setPipeline('listening');
  }, [cleanupSessionResources]);

  const startSession = useCallback(async (voice, model) => {
    if (wsRef.current) {
      endSession();
    }

    intentionalCloseRef.current = false;
    isMutedRef.current = false;
    setIsMuted(false);
    setMicAvailable(true);
    setError(null);
    setStatus('connecting');
    setMessages([]);
    setCurrentAiText('');
    setSessionConfig({ voice, model });
    currentAiTextRef.current = '';

    // Create AudioContext at hardware's native sample rate so capture + playback both work cleanly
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
      await ctx.resume();
    }

    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const ws = new WebSocket(`${proto}://${location.host}/ws/audio`);
    ws.binaryType = 'arraybuffer';
    wsRef.current = ws;

    ws.onopen = () => {
      ws.send(JSON.stringify({ tts_voice: voice, stt_model: model }));
      setStatus('connected');
      setPipeline(isMutedRef.current ? 'muted' : 'listening');
    };

    ws.onmessage = (evt) => {
      if (typeof evt.data === 'string') {
        handleTextMessage(evt.data);
      } else {
        playPcmChunk(evt.data);
      }
    };

    ws.onclose = () => {
      wsRef.current = null;
      cleanupSessionResources();
      if (!intentionalCloseRef.current) {
        setError((prev) => prev || 'WebSocket connection closed. Ensure the Gateway server is running.');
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

    try {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error('Microphone API unavailable in this browser context.');
      }
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
      });

      if (intentionalCloseRef.current || wsRef.current !== ws) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }

      micStreamRef.current = stream;

      const micSource = ctx.createMediaStreamSource(stream);
      const scriptProc = ctx.createScriptProcessor(4096, 1, 1);
      scriptProcRef.current = scriptProc;

      micSource.connect(analyser);
      micSource.connect(scriptProc);

      // Connect scriptProc to destination through a muted gain node
      // to keep the audio graph running without echoing the mic to speakers.
      const dummyGain = ctx.createGain();
      dummyGain.gain.value = 0;
      scriptProc.connect(dummyGain);
      dummyGain.connect(ctx.destination);

      const nativeSr = ctx.sampleRate;
      const targetSamples = CHUNK_BYTES / 2;

      scriptProc.onaudioprocess = (e) => {
        // Explicitly zero output buffer to prevent Safari/iOS loopback
        if (e.outputBuffer) {
          for (let i = 0; i < e.outputBuffer.numberOfChannels; i++) {
            e.outputBuffer.getChannelData(i).fill(0);
          }
        }

        if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return;

        // Drop mic frames while muted, during an active AI turn, during TTS playback, or cooldown
        if (isMutedRef.current) return;
        if (isTurnActiveRef.current) return;
        if (isPlayingRef.current) return;
        if (performance.now() - lastPlayTimeRef.current < MIC_COOLDOWN_MS) return;

        const input = e.inputBuffer.getChannelData(0);
        const downsampled = downsample(input, nativeSr, SAMPLE_RATE_IN);

        const prev = sendBufferRef.current;
        const merged = new Float32Array(prev.length + downsampled.length);
        merged.set(prev);
        merged.set(downsampled, prev.length);
        sendBufferRef.current = merged;

        while (sendBufferRef.current.length >= targetSamples) {
          const chunk = sendBufferRef.current.slice(0, targetSamples);
          sendBufferRef.current = sendBufferRef.current.slice(targetSamples);
          const int16 = float32ToInt16(chunk);
          wsRef.current.send(int16.buffer);
        }
      };
    } catch (err) {
      console.warn('Mic setup warning:', err);
      setMicAvailable(false);
      isMutedRef.current = true;
      setIsMuted(true);
      setPipeline('muted');
      setError('Microphone unavailable or permission denied — you can still type prompts below.');
    }
  }, [cleanupSessionResources, endSession, handleTextMessage, playPcmChunk]);

  const toggleMute = useCallback(() => {
    if (!micAvailable) return;
    const nextMuted = !isMutedRef.current;
    isMutedRef.current = nextMuted;
    setIsMuted(nextMuted);
    sendBufferRef.current = new Float32Array(0);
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
    error,
    sessionConfig,
    startSession,
    endSession,
    toggleMute,
    sendTextMessage,
    clearError,
  };
}
