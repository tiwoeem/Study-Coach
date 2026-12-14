import { useRef, useEffect, useCallback, useState } from "react";
import {
  ActivityIcon,
  MicIcon,
  MicOffIcon,
  PanelRightIcon,
  PhoneOffIcon,
  SendIcon,
  StopCircleIcon,
} from "lucide-react";
import { STARTER_PROMPTS_BY_MODE } from "../constants";
import { getUserAvatar } from "../lib/avatars";

const PIPELINE_LABELS = {
  listening: "Listening via AudioWorklet + FIR + Silero ONNX",
  processing: "Transcribing locally via Faster-Whisper",
  thinking: "Streaming reasoning tokens via Groq",
  speaking: "Synthesizing locally via Kokoro-82M (24 kHz)",
  muted: "Microphone muted",
};

const PIPELINE_BADGES = {
  listening: "badge-success",
  processing: "badge-warning",
  thinking: "badge-secondary",
  speaking: "badge-info",
  muted: "badge-ghost",
};

function formatDurationMs(val) {
  if (val === null || val === undefined || Number.isNaN(val)) return "--";
  if (val >= 1000) return `${(val / 1000).toFixed(2)}s`;
  return `${Math.round(val)}ms`;
}

export default function SessionScreen({
  user,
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
  onToggleMute,
  onRetryMic,
  onInterrupt,
  onToggleAutoBargeIn,
  onSendText,
  onDismissError,
  onEnd,
  headingRef,
}) {
  const chatRef = useRef(null);
  const canvasRef = useRef(null);
  const animRef = useRef(null);
  const [draftText, setDraftText] = useState("");
  const [vizMode, setVizMode] = useState("bars");
  const [showInspector, setShowInspector] = useState(true);

  useEffect(() => {
    if (chatRef.current) {
      chatRef.current.scrollTop = chatRef.current.scrollHeight;
    }
  }, [messages, currentAiText]);

  const isBusy =
    pipeline === "processing" || pipeline === "thinking" || pipeline === "speaking";
  const canSendText = status === "connected" && !isBusy;

  useEffect(() => {
    const onKeyDown = (e) => {
      if (document.querySelector("dialog[open]")) return;
      const tag = document.activeElement?.tagName;
      const isTyping = tag === "INPUT" || tag === "TEXTAREA";

      if (e.key === "Escape" && isBusy) {
        e.preventDefault();
        onInterrupt?.();
        return;
      }
      if (
        !isTyping &&
        (e.key === "m" || e.key === "M") &&
        micAvailable &&
        status === "connected"
      ) {
        e.preventDefault();
        onToggleMute?.();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isBusy, micAvailable, onInterrupt, onToggleMute, status]);

  const drawVisualizer = useCallback(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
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

      const palette = {
        listening: "#10b981",
        processing: "#f59e0b",
        thinking: "#a855f7",
        speaking: "#0ea5e9",
        muted: "#94a3b8",
      };
      const stroke = palette[pipeline] || "#0ea5e9";
      const analyser = analyserRef.current;

      if (!analyser) {
        const t = performance.now() / 1000;
        ctx.strokeStyle = stroke;
        ctx.globalAlpha = 0.35;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        for (let x = 0; x < w; x += 2) {
          const y = h / 2 + Math.sin(x * 0.03 + t * 2) * 4;
          if (x === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.stroke();
        ctx.globalAlpha = 1;
      } else if (vizMode === "bars") {
        const bins = 48;
        const freqData = new Uint8Array(analyser.frequencyBinCount);
        analyser.getByteFrequencyData(freqData);
        const gap = 4;
        const barW = Math.max(2, (w - gap * (bins - 1)) / bins);
        ctx.fillStyle = stroke;
        for (let i = 0; i < bins; i++) {
          const sampleIdx = Math.floor((i / bins) * (freqData.length * 0.45));
          const amp = freqData[sampleIdx] / 255;
          const barH = Math.max(4, amp * (h - 14));
          const x = i * (barW + gap);
          const y = (h - barH) / 2;
          ctx.globalAlpha = 0.28 + amp * 0.72;
          ctx.beginPath();
          ctx.roundRect(x, y, barW, barH, 3);
          ctx.fill();
        }
        ctx.globalAlpha = 1;
      } else {
        const bufLen = analyser.frequencyBinCount;
        const data = new Uint8Array(bufLen);
        analyser.getByteTimeDomainData(data);
        ctx.strokeStyle = stroke;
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
        ctx.stroke();
      }
    }

    animRef.current = requestAnimationFrame(drawVisualizer);
  }, [analyserRef, pipeline, vizMode]);

  useEffect(() => {
    animRef.current = requestAnimationFrame(drawVisualizer);
    return () => {
      if (animRef.current) cancelAnimationFrame(animRef.current);
    };
  }, [drawVisualizer]);

  const handleSubmit = (e) => {
    e.preventDefault();
    if (!canSendText || !draftText.trim()) return;
    if (onSendText?.(draftText)) {
      setDraftText("");
    }
  };

  const latestMetrics = turnHistory[turnHistory.length - 1] || null;
  const starterPrompts =
    STARTER_PROMPTS_BY_MODE[sessionConfig?.coachMode] || STARTER_PROMPTS_BY_MODE.socratic;
  const hasMessages = messages.length > 0 || currentAiText;

  const pipelineStages = [
    {
      id: "vad",
      label: "FIR AudioWorklet + Silero ONNX",
      meta: `${vadStateBytes} B · ${sessionConfig?.audioCodec || "pcm16"}`,
      active: pipeline === "listening",
    },
    {
      id: "stt",
      label: "CurveZMQ Faster-Whisper",
      meta: sessionConfig?.model,
      active: pipeline === "processing",
    },
    {
      id: "llm",
      label: "Groq + ClauseChunker",
      meta: sessionConfig?.coachMode,
      active: pipeline === "thinking",
    },
    {
      id: "tts",
      label: "CurveZMQ Kokoro-82M ONNX",
      meta: `${sessionConfig?.voice} @ ${sessionConfig?.speechSpeed?.toFixed(2) || "1.00"}×`,
      active: pipeline === "speaking",
    },
  ];

  const totalMetricSum = latestMetrics
    ? (latestMetrics.stt_ms || 0) +
      (latestMetrics.llm_ttft_ms || 0) +
      (latestMetrics.tts_first_ms || 0)
    : 0;

  return (
    <div className="h-[calc(100dvh-4rem)] flex flex-col bg-base-100">
      {/* Sub-header session controls */}
      <div className="border-b border-base-300 bg-base-200/60 px-4 sm:px-6 py-2.5 flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <h1 ref={headingRef} tabIndex={-1} className="font-semibold text-sm sm:text-base focus:outline-none">
            Live Coaching Session
          </h1>
          <span className="badge badge-primary badge-sm">{sessionConfig?.coachMode}</span>
          <span className="badge badge-ghost badge-sm font-mono hidden sm:inline-flex">
            {sessionConfig?.voice}
          </span>
          <span className="badge badge-ghost badge-sm font-mono hidden md:inline-flex">
            {sessionConfig?.model}
          </span>
          <span className="badge badge-ghost badge-sm font-mono hidden md:inline-flex">
            {sessionConfig?.audioCodec || "pcm16"}
          </span>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            className={`btn btn-xs sm:btn-sm gap-1.5 ${showInspector ? "btn-neutral" : "btn-ghost"}`}
            onClick={() => setShowInspector((prev) => !prev)}
          >
            <PanelRightIcon className="size-4" />
            <span className="hidden sm:inline">Inspector</span>
            {latestMetrics?.ttfa_ms != null && (
              <span className="badge badge-primary badge-xs font-mono">
                {formatDurationMs(latestMetrics.ttfa_ms)}
              </span>
            )}
          </button>

          <span
            className={`badge badge-sm gap-1.5 ${
              status === "connected" ? "badge-success badge-outline" : "badge-ghost"
            }`}
          >
            <span
              className={`size-1.5 rounded-full ${
                status === "connected" ? "bg-success" : "bg-base-content/40"
              }`}
            />
            {status === "connected" ? "Connected" : "Connecting..."}
          </span>

          <button type="button" className="btn btn-error btn-xs sm:btn-sm gap-1" onClick={onEnd}>
            <PhoneOffIcon className="size-3.5" />
            <span>End Session</span>
          </button>
        </div>
      </div>

      {error && (
        <div className="px-4 sm:px-6 pt-3 shrink-0">
          <div className="alert alert-error py-2.5 text-sm" role="alert">
            <span>{error}</span>
            <div className="flex items-center gap-2">
              {!micAvailable && micIssue?.localhostUrl && (
                <a href={micIssue.localhostUrl} className="btn btn-primary btn-xs">
                  Open localhost
                </a>
              )}
              {!micAvailable && !micIssue?.localhostUrl && onRetryMic && (
                <button
                  type="button"
                  className="btn btn-primary btn-xs"
                  onClick={onRetryMic}
                >
                  Enable Mic
                </button>
              )}
              {onDismissError && (
                <button
                  type="button"
                  className="btn btn-ghost btn-xs"
                  onClick={onDismissError}
                  aria-label="Dismiss error"
                >
                  Dismiss
                </button>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Main Split Area: Conversation Stage + Optional Telemetry Inspector */}
      <div className="flex-1 min-h-0 flex">
        <section
          className="flex-1 min-w-0 flex flex-col max-w-4xl mx-auto w-full px-4 sm:px-6 py-4 gap-3"
          aria-label="Voice conversation"
        >
          {/* Audio Visualizer Strip */}
          <div className="card bg-base-200 border border-base-300 shrink-0">
            <div className="p-3 sm:p-4 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className={`badge ${PIPELINE_BADGES[pipeline] || "badge-ghost"} gap-2 py-2.5 px-3`}>
                  <span className="size-2 rounded-full bg-current animate-pulse" />
                  <span className="text-xs font-medium">{PIPELINE_LABELS[pipeline] || "Ready"}</span>
                </div>

                <div className="join" role="group" aria-label="Visualizer style">
                  <button
                    type="button"
                    className={`join-item btn btn-xs ${
                      vizMode === "bars" ? "btn-primary" : "btn-ghost"
                    }`}
                    onClick={() => setVizMode("bars")}
                  >
                    Spectrum
                  </button>
                  <button
                    type="button"
                    className={`join-item btn btn-xs ${
                      vizMode === "wave" ? "btn-primary" : "btn-ghost"
                    }`}
                    onClick={() => setVizMode("wave")}
                  >
                    Wave
                  </button>
                </div>
              </div>

              <div className="h-14 w-full rounded-xl bg-base-100 border border-base-300 overflow-hidden">
                <canvas ref={canvasRef} className="w-full h-full block" />
              </div>
            </div>
          </div>

          {/* Chat Feed (DaisyUI chat bubbles like StreamChat in SyncNow) */}
          <div
            ref={chatRef}
            className="flex-1 min-h-0 overflow-y-auto rounded-2xl bg-base-200/50 border border-base-300 p-4 space-y-3"
          >
            {!hasMessages && (
              <div className="h-full flex flex-col items-center justify-center text-center p-6 space-y-4">
                <div className="size-14 rounded-full bg-primary/15 text-primary grid place-items-center">
                  <MicIcon className="size-7" />
                </div>
                <div className="space-y-1 max-w-md">
                  <h2 className="text-lg font-semibold">
                    {micAvailable
                      ? "Speak naturally or pick a starter prompt"
                      : "Microphone unavailable — type a prompt below"}
                  </h2>
                  <p className="text-xs opacity-70">
                    15-tap anti-aliasing FIR + Shared Silero ONNX VAD triggers Faster-Whisper and
                    Kokoro-82M automatically on pauses.
                  </p>
                </div>
                <div className="flex flex-wrap justify-center gap-2 max-w-xl">
                  {starterPrompts.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      className="btn btn-outline btn-xs sm:btn-sm normal-case"
                      disabled={!canSendText}
                      onClick={() => onSendText?.(prompt)}
                    >
                      {prompt}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((msg) => {
              const isUser = msg.role === "user";
              return (
                <div key={msg.id} className={`chat ${isUser ? "chat-end" : "chat-start"}`}>
                  <div className="chat-image avatar">
                    <div className="w-9 rounded-full">
                      <img
                        src={getUserAvatar(isUser ? user?.name : "Study Coach")}
                        alt={isUser ? user?.name || "You" : "Study Coach"}
                      />
                    </div>
                  </div>
                  <div className="chat-header text-xs opacity-70 mb-1 flex items-center gap-1.5">
                    <span>{isUser ? user?.name || "You" : "Study Coach"}</span>
                    {msg.interrupted && (
                      <span className="badge badge-warning badge-xs">BARGE-IN</span>
                    )}
                  </div>
                  <div
                    className={`chat-bubble text-sm leading-relaxed ${
                      isUser ? "chat-bubble-primary" : "bg-base-100 text-base-content border border-base-300"
                    }`}
                  >
                    {msg.text}
                  </div>
                  {msg.metrics && (
                    <div className="chat-footer opacity-60 text-[11px] font-mono mt-1 flex flex-wrap gap-2">
                      {msg.metrics.stt_ms !== null && (
                        <span>STT {formatDurationMs(msg.metrics.stt_ms)}</span>
                      )}
                      {msg.metrics.llm_ttft_ms !== null && (
                        <span>TTFT {formatDurationMs(msg.metrics.llm_ttft_ms)}</span>
                      )}
                      {msg.metrics.tts_first_ms !== null && (
                        <span>Kokoro {formatDurationMs(msg.metrics.tts_first_ms)}</span>
                      )}
                      {msg.metrics.ttfa_ms !== null && (
                        <span className="font-semibold text-primary">
                          TTFA {formatDurationMs(msg.metrics.ttfa_ms)}
                        </span>
                      )}
                    </div>
                  )}
                </div>
              );
            })}

            {currentAiText && (
              <div className="chat chat-start">
                <div className="chat-image avatar">
                  <div className="w-9 rounded-full">
                    <img src={getUserAvatar("Study Coach")} alt="Study Coach" />
                  </div>
                </div>
                <div className="chat-header text-xs opacity-70 mb-1 flex items-center gap-1.5">
                  <span>Study Coach</span>
                  <span className="loading loading-dots loading-xs text-primary" />
                </div>
                <div className="chat-bubble bg-base-100 text-base-content border border-base-300 text-sm leading-relaxed">
                  {currentAiText}
                </div>
              </div>
            )}
          </div>

          {/* Bottom Controls + Composer */}
          <div className="card bg-base-200 border border-base-300 shrink-0">
            <div className="p-3 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  {!micAvailable && status === "connected" ? (
                    micIssue?.localhostUrl ? (
                      <a href={micIssue.localhostUrl} className="btn btn-warning btn-sm gap-1.5">
                        <MicIcon className="size-4" />
                        <span>Open localhost for Mic</span>
                      </a>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-warning btn-sm gap-1.5"
                        onClick={onRetryMic}
                      >
                        <MicIcon className="size-4" />
                        <span>Enable Mic</span>
                      </button>
                    )
                  ) : (
                    <button
                      type="button"
                      className={`btn btn-sm gap-1.5 ${isMuted ? "btn-warning" : "btn-outline"}`}
                      onClick={onToggleMute}
                      disabled={!micAvailable || status !== "connected"}
                      title="Shortcut: M"
                    >
                      {isMuted ? <MicOffIcon className="size-4" /> : <MicIcon className="size-4" />}
                      <span>{isMuted ? "Unmute (M)" : "Mute (M)"}</span>
                    </button>
                  )}

                  <button
                    type="button"
                    className={`btn btn-sm gap-1.5 ${isBusy ? "btn-error" : "btn-ghost"}`}
                    onClick={onInterrupt}
                    disabled={!isBusy}
                    title="Cancel in-flight LLM + TTS + worker queue (Esc)"
                  >
                    <StopCircleIcon className="size-4" />
                    <span>Interrupt (Esc)</span>
                  </button>
                </div>

                <label className="label cursor-pointer gap-2 py-0">
                  <span className="label-text text-xs font-medium">Hands-Free Barge-In</span>
                  <input
                    type="checkbox"
                    className="toggle toggle-primary toggle-sm"
                    checked={autoBargeIn}
                    onChange={(e) => onToggleAutoBargeIn?.(e.target.checked)}
                    disabled={!micAvailable}
                  />
                </label>
              </div>

              <form className="flex gap-2" onSubmit={handleSubmit}>
                <input
                  type="text"
                  className="input input-bordered input-sm sm:input-md flex-1"
                  value={draftText}
                  onChange={(e) => setDraftText(e.target.value)}
                  placeholder={
                    isBusy
                      ? "Press Esc or click Interrupt to speak mid-turn..."
                      : "Ask a technical question or test Kokoro-82M synthesis..."
                  }
                  disabled={!canSendText}
                />
                <button
                  type="submit"
                  className="btn btn-primary btn-sm sm:btn-md gap-1.5"
                  disabled={!canSendText || !draftText.trim()}
                >
                  <SendIcon className="size-4" />
                  <span>Send</span>
                </button>
              </form>
            </div>
          </div>
        </section>

        {/* Collapsible Right Telemetry Inspector */}
        {showInspector && (
          <aside
            className="hidden lg:flex w-80 border-l border-base-300 bg-base-200/40 p-4 flex-col gap-4 overflow-y-auto shrink-0"
            aria-label="Live pipeline telemetry"
          >
            <div className="card bg-base-200 border border-base-300">
              <div className="card-body p-4 space-y-2.5">
                <h2 className="font-semibold text-sm flex items-center justify-between">
                  <span>Execution Pipeline</span>
                  <ActivityIcon className="size-4 text-primary" />
                </h2>
                <div className="space-y-2">
                  {pipelineStages.map((s, idx) => (
                    <div
                      key={s.id}
                      className={`p-2.5 rounded-xl border text-xs flex items-start gap-2.5 transition-colors ${
                        s.active
                          ? "border-primary bg-primary/10"
                          : "border-base-300 bg-base-100/70"
                      }`}
                    >
                      <span
                        className={`badge badge-xs mt-0.5 ${
                          s.active ? "badge-primary" : "badge-ghost"
                        }`}
                      >
                        {idx + 1}
                      </span>
                      <div className="min-w-0">
                        <div className="font-medium truncate">{s.label}</div>
                        <div className="opacity-65 font-mono text-[11px] truncate">{s.meta}</div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            </div>

            <div className="card bg-base-200 border border-base-300">
              <div className="card-body p-4 space-y-3">
                <h2 className="font-semibold text-sm">Last Turn Latency</h2>
                {latestMetrics ? (
                  <>
                    <div className="bg-base-100 rounded-xl p-3 border border-base-300 flex items-center justify-between">
                      <span className="text-xs opacity-70">TTFA</span>
                      <strong className="font-mono text-base text-primary">
                        {formatDurationMs(latestMetrics.ttfa_ms)}
                      </strong>
                    </div>

                    {totalMetricSum > 0 && (
                      <div className="w-full h-2.5 rounded-full overflow-hidden flex bg-base-300">
                        {latestMetrics.stt_ms && (
                          <div
                            className="bg-warning h-full"
                            style={{ width: `${(latestMetrics.stt_ms / totalMetricSum) * 100}%` }}
                          />
                        )}
                        {latestMetrics.llm_ttft_ms && (
                          <div
                            className="bg-secondary h-full"
                            style={{
                              width: `${(latestMetrics.llm_ttft_ms / totalMetricSum) * 100}%`,
                            }}
                          />
                        )}
                        {latestMetrics.tts_first_ms && (
                          <div
                            className="bg-info h-full"
                            style={{
                              width: `${(latestMetrics.tts_first_ms / totalMetricSum) * 100}%`,
                            }}
                          />
                        )}
                      </div>
                    )}

                    <div className="space-y-1.5 text-xs font-mono">
                      <div className="flex justify-between">
                        <span className="opacity-65">VAD Frame</span>
                        <span>
                          {latestMetrics.vad_ms !== null
                            ? `${latestMetrics.vad_ms.toFixed(2)}ms`
                            : "text"}
                        </span>
                      </div>
                      <div className="flex justify-between">
                        <span className="opacity-65">STT (Q / Inf)</span>
                        <span>
                          {latestMetrics.stt_ms !== null
                            ? `${formatDurationMs(latestMetrics.stt_queue_ms)} / ${formatDurationMs(latestMetrics.stt_infer_ms)}`
                            : "--"}
                        </span>
                      </div>
                      <div className="flex justify-between">
                        <span className="opacity-65">Groq TTFT</span>
                        <span>{formatDurationMs(latestMetrics.llm_ttft_ms)}</span>
                      </div>
                      <div className="flex justify-between">
                        <span className="opacity-65">TTS (Q / Inf)</span>
                        <span>
                          {`${formatDurationMs(latestMetrics.tts_queue_ms)} / ${formatDurationMs(latestMetrics.tts_infer_ms)}`}
                        </span>
                      </div>
                    </div>
                  </>
                ) : (
                  <p className="text-xs opacity-65">
                    Complete one turn to inspect stage timings and queue vs inference splits.
                  </p>
                )}
              </div>
            </div>

            <div className="card bg-base-200 border border-base-300">
              <div className="card-body p-4 space-y-2 text-xs font-mono">
                <h2 className="font-semibold text-sm font-sans mb-1">Runtime Invariants</h2>
                <div className="flex justify-between">
                  <span className="opacity-65">Capture DSP</span>
                  <span>{captureEngine}</span>
                </div>
                <div className="flex justify-between">
                  <span className="opacity-65">Jitter Buffer</span>
                  <span>{adaptiveJitterMs} ms</span>
                </div>
                <div className="flex justify-between">
                  <span className="opacity-65">VAD Footprint</span>
                  <span>{vadStateBytes} B/conn</span>
                </div>
                <div className="flex justify-between">
                  <span className="opacity-65">Session ID</span>
                  <span className="truncate max-w-[130px]">
                    {activeConversationId || "persisting"}
                  </span>
                </div>
              </div>
            </div>
          </aside>
        )}
      </div>
    </div>
  );
}
