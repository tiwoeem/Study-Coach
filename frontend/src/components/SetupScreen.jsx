import { useState, useEffect } from 'react';

const VOICES = [
  { id: 'en-US-JennyNeural',   label: 'Jenny',   accent: 'US', gender: 'Female' },
  { id: 'en-US-GuyNeural',     label: 'Guy',     accent: 'US', gender: 'Male' },
  { id: 'en-US-AriaNeural',    label: 'Aria',    accent: 'US', gender: 'Female' },
  { id: 'en-GB-SoniaNeural',   label: 'Sonia',   accent: 'UK', gender: 'Female' },
  { id: 'en-GB-RyanNeural',    label: 'Ryan',    accent: 'UK', gender: 'Male' },
  { id: 'en-IN-NeerjaNeural',  label: 'Neerja',  accent: 'IN', gender: 'Female' },
  { id: 'en-IN-PrabhatNeural', label: 'Prabhat', accent: 'IN', gender: 'Male' },
];

const MODELS = [
  { id: 'tiny.en',          label: 'Tiny (EN)',         size: '39M',   speed: 'Ultra Fast' },
  { id: 'base.en',          label: 'Base (EN)',         size: '74M',   speed: 'Very Fast' },
  { id: 'small.en',         label: 'Small (EN)',        size: '244M',  speed: 'Fast' },
  { id: 'medium.en',        label: 'Medium (EN)',       size: '769M',  speed: 'Moderate' },
  { id: 'distil-large-v3',  label: 'Distil Large v3',  size: '756M',  speed: 'Fast' },
  { id: 'large-v3',         label: 'Large v3',          size: '1.5B',  speed: 'Slow' },
];

export default function SetupScreen({ onStart, error, onDismissError }) {
  const [voice, setVoice] = useState('en-IN-PrabhatNeural');
  const [model, setModel] = useState('small.en');
  const [health, setHealth] = useState(null);
  const [healthError, setHealthError] = useState(false);

  useEffect(() => {
    let active = true;
    const checkHealth = async () => {
      try {
        const res = await fetch('/api/health', { cache: 'no-store' });
        if (!res.ok) throw new Error('Health request failed');
        const data = await res.json();
        if (active) {
          setHealth(data);
          setHealthError(false);
        }
      } catch {
        if (active) {
          setHealth(null);
          setHealthError(true);
        }
      }
    };

    checkHealth();
    const id = setInterval(checkHealth, 5000);
    return () => {
      active = false;
      clearInterval(id);
    };
  }, []);

  const handleStart = () => {
    if (onDismissError) onDismissError();
    onStart(voice, model);
  };

  const services = [
    {
      label: 'Gateway',
      state: healthError ? 'offline' : health?.gateway === 'ok' ? 'online' : 'checking',
    },
    {
      label: 'Silero VAD',
      state: healthError ? 'offline' : health?.vad_loaded ? 'online' : health ? 'warn' : 'checking',
    },
    {
      label: 'STT Worker',
      state: healthError ? 'offline' : health?.stt_worker ? 'online' : health ? 'offline' : 'checking',
    },
    {
      label: 'TTS Worker',
      state: healthError ? 'offline' : health?.tts_worker ? 'online' : health ? 'offline' : 'checking',
    },
    {
      label: health?.groq_mode === 'dummy' ? 'LLM (Mock)' : 'Groq LLM',
      state: healthError
        ? 'offline'
        : health?.groq_configured
          ? 'online'
          : health?.groq_mode === 'dummy'
            ? 'warn'
            : health
              ? 'offline'
              : 'checking',
    },
  ];

  const hasOfflineWorkers = health && (!health.stt_worker || !health.tts_worker);

  return (
    <div className="setup-container">
      <div className="bg-mesh" />
      <div className="setup-card">
        <div className="setup-header">
          <div className="setup-logo">🎓</div>
          <h1>Study Coach</h1>
          <p>Your AI-powered voice study companion.<br />Select your preferences and start a session.</p>
        </div>

        <div className="health-panel" aria-label="Backend service health">
          <div className="health-panel-head">
            <span>Pipeline Status</span>
            <span className={`health-summary ${healthError || hasOfflineWorkers ? 'degraded' : health ? 'ready' : ''}`}>
              {healthError
                ? 'Gateway offline'
                : !health
                  ? 'Checking...'
                  : hasOfflineWorkers
                    ? 'Workers offline'
                    : 'All systems ready'}
            </span>
          </div>
          <div className="health-pills">
            {services.map((svc) => (
              <div key={svc.label} className={`health-pill ${svc.state}`}>
                <span className="health-dot" />
                <span>{svc.label}</span>
              </div>
            ))}
          </div>
        </div>

        {error && (
          <div className="error-banner" role="alert">
            <span>{error}</span>
            {onDismissError && (
              <button type="button" className="error-dismiss" onClick={onDismissError} aria-label="Dismiss error">
                ×
              </button>
            )}
          </div>
        )}

        <div className="form-group">
          <label htmlFor="voice-select">Coach Voice</label>
          <select
            id="voice-select"
            value={voice}
            onChange={(e) => setVoice(e.target.value)}
          >
            {VOICES.map((v) => (
              <option key={v.id} value={v.id}>
                {v.label} ({v.accent} {v.gender})
              </option>
            ))}
          </select>
        </div>

        <div className="form-group">
          <label htmlFor="model-select">Speech Recognition Model</label>
          <select
            id="model-select"
            value={model}
            onChange={(e) => setModel(e.target.value)}
          >
            {MODELS.map((m) => (
              <option key={m.id} value={m.id}>
                {m.label} — {m.size} — {m.speed}
              </option>
            ))}
          </select>
        </div>

        <button className="start-btn" onClick={handleStart}>
          Start Session →
        </button>

        <div className="setup-footer">
          <a href="/dashboard" target="_blank" rel="noopener noreferrer" className="dashboard-link">
            View Prometheus Latency Dashboard ↗
          </a>
        </div>
      </div>
    </div>
  );
}
