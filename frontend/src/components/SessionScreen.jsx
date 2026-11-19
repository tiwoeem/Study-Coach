import { useRef, useEffect, useCallback, useState } from 'react';

const PIPELINE_LABELS = {
  listening:  'Listening...',
  processing: 'Processing speech...',
  thinking:   'Coach is thinking...',
  speaking:   'Coach is speaking...',
  muted:      'Mic muted',
};

const STARTER_PROMPTS = [
  'Quiz me on operating systems',
  'Explain CAP theorem simply',
  'Help me review binary search',
];

function formatVoiceName(voiceId) {
  if (!voiceId) return '';
  return voiceId.replace(/^en-[A-Z]{2}-/, '').replace(/Neural$/, '');
}

export default function SessionScreen({
  status,
  pipeline,
  messages,
  currentAiText,
  analyserRef,
  isMuted,
  micAvailable,
  error,
  sessionConfig,
  onToggleMute,
  onSendText,
  onDismissError,
  onEnd,
}) {
  const chatRef = useRef(null);
  const canvasRef = useRef(null);
  const animRef = useRef(null);
  const [draftText, setDraftText] = useState('');

  // Auto-scroll chat
  useEffect(() => {
    if (chatRef.current) {
      chatRef.current.scrollTop = chatRef.current.scrollHeight;
    }
  }, [messages, currentAiText]);

  // ─── Waveform visualiser ───
  const drawWaveform = useCallback(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    const ctx = canvas.getContext('2d');
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();

    if (rect.width > 0 && rect.height > 0) {
      const targetW = Math.round(rect.width * dpr);
      const targetH = Math.round(rect.height * dpr);
      if (canvas.width !== targetW || canvas.height !== targetH) {
        canvas.width = targetW;
        canvas.height = targetH;
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      const w = rect.width;
      const h = rect.height;
      ctx.clearRect(0, 0, w, h);

      const analyser = analyserRef.current;
      if (!analyser) {
        const time = performance.now() / 1000;
        ctx.strokeStyle = 'rgba(59, 130, 246, 0.15)';
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        for (let x = 0; x < w; x++) {
          const y = h / 2 + Math.sin(x * 0.04 + time * 1.5) * 3;
          if (x === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.stroke();
      } else {
        const bufLen = analyser.frequencyBinCount;
        const data = new Uint8Array(bufLen);
        analyser.getByteTimeDomainData(data);

        const colors = {
          listening:  'rgba(34, 197, 94, 0.65)',
          processing: 'rgba(245, 158, 11, 0.65)',
          thinking:   'rgba(139, 92, 246, 0.6)',
          speaking:   'rgba(59, 130, 246, 0.75)',
          muted:      'rgba(107, 114, 128, 0.35)',
        };
        ctx.strokeStyle = colors[pipeline] || 'rgba(59, 130, 246, 0.35)';
        ctx.lineWidth = 2;
        ctx.beginPath();
        const sliceW = w / bufLen;
        let x = 0;
        for (let i = 0; i < bufLen; i++) {
          const v = data[i] / 128.0;
          const y = (v * h) / 2;
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
          x += sliceW;
        }
        ctx.lineTo(w, h / 2);
        ctx.stroke();
      }
    }

    animRef.current = requestAnimationFrame(drawWaveform);
  }, [analyserRef, pipeline]);

  useEffect(() => {
    animRef.current = requestAnimationFrame(drawWaveform);
    return () => {
      if (animRef.current) cancelAnimationFrame(animRef.current);
    };
  }, [drawWaveform]);

  const isBusy = pipeline === 'processing' || pipeline === 'thinking' || pipeline === 'speaking';
  const canSendText = status === 'connected' && !isBusy;

  const handleSubmit = (e) => {
    e.preventDefault();
    if (!canSendText || !draftText.trim()) return;
    if (onSendText && onSendText(draftText)) {
      setDraftText('');
    }
  };

  const handlePromptClick = (prompt) => {
    if (!canSendText || !onSendText) return;
    onSendText(prompt);
  };

  const hasMessages = messages.length > 0 || currentAiText;

  return (
    <div className="session-container">
      <div className="bg-mesh" />

      {/* Header */}
      <div className="session-header">
        <div className="header-left">
          <div className="session-logo">
            <div className="session-logo-icon">🎓</div>
            <span>Study Coach</span>
          </div>
          {(sessionConfig?.voice || sessionConfig?.model) && (
            <div className="config-pills">
              {sessionConfig.voice && (
                <span className="config-pill">{formatVoiceName(sessionConfig.voice)}</span>
              )}
              {sessionConfig.model && (
                <span className="config-pill">{sessionConfig.model}</span>
              )}
            </div>
          )}
        </div>
        <div className="header-right">
          <a
            href="/dashboard"
            target="_blank"
            rel="noopener noreferrer"
            className="metrics-link"
          >
            Metrics ↗
          </a>
          <div className={`connection-badge ${status}`}>
            <div className="connection-dot" />
            <span>{status === 'connected' ? 'Connected' : 'Connecting...'}</span>
          </div>
          <button type="button" className="end-btn" onClick={onEnd}>End Session</button>
        </div>
      </div>

      {error && (
        <div className="error-banner session-error" role="alert">
          <span>{error}</span>
          {onDismissError && (
            <button type="button" className="error-dismiss" onClick={onDismissError} aria-label="Dismiss error">
              ×
            </button>
          )}
        </div>
      )}

      {/* Chat */}
      <div className="chat-area" ref={chatRef}>
        {!hasMessages && (
          <div className="empty-state">
            <div className="icon">🎙️</div>
            <p>
              {micAvailable
                ? 'Just start speaking, or pick a topic below. The AI coach detects pauses automatically.'
                : 'Microphone unavailable. Pick a starter prompt or type below to talk to your AI coach.'}
            </p>
            <div className="prompt-chips">
              {STARTER_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  className="prompt-chip"
                  disabled={!canSendText}
                  onClick={() => handlePromptClick(prompt)}
                >
                  {prompt}
                </button>
              ))}
            </div>
          </div>
        )}

        {messages.map((msg, i) => (
          <div key={i} className={`message ${msg.role}`}>
            <div className="msg-label">{msg.role === 'user' ? 'You' : 'Coach'}</div>
            {msg.text}
          </div>
        ))}

        {/* Streaming AI message */}
        {currentAiText && (
          <div className="message ai">
            <div className="msg-label">Coach</div>
            {currentAiText}
            <div className="typing-dots">
              <span /><span /><span />
            </div>
          </div>
        )}
      </div>

      {/* Controls */}
      <div className="controls-area">
        <div className="waveform-wrap">
          <canvas ref={canvasRef} />
        </div>

        <div className="status-controls-row">
          <div className={`pipeline-status ${pipeline}`}>
            <div className="pulse-ring" />
            <span>{PIPELINE_LABELS[pipeline] || 'Ready'}</span>
          </div>
          <button
            type="button"
            className={`mute-btn ${isMuted ? 'is-muted' : ''}`}
            onClick={onToggleMute}
            disabled={!micAvailable || status !== 'connected'}
            title={micAvailable ? (isMuted ? 'Unmute microphone' : 'Mute microphone') : 'Microphone unavailable'}
          >
            {isMuted ? '🔇 Unmute Mic' : '🎙️ Mute Mic'}
          </button>
        </div>

        <form className="text-input-row" onSubmit={handleSubmit}>
          <input
            type="text"
            className="text-input"
            value={draftText}
            onChange={(e) => setDraftText(e.target.value)}
            placeholder={
              isBusy
                ? 'Waiting for coach response...'
                : 'Type a question to test LLM + TTS, or just speak...'
            }
            disabled={!canSendText}
          />
          <button
            type="submit"
            className="send-btn"
            disabled={!canSendText || !draftText.trim()}
          >
            Send
          </button>
        </form>
      </div>
    </div>
  );
}
