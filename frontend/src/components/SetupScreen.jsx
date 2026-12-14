import { useState, useEffect, useMemo } from "react";
import {
  ActivityIcon,
  BotIcon,
  HistoryIcon,
  LayersIcon,
  MessageSquareIcon,
  MicIcon,
  PlayIcon,
  SettingsIcon,
  ShieldIcon,
  Trash2Icon,
  Volume2Icon,
  ZapIcon,
} from "lucide-react";
import toast from "react-hot-toast";
import { COACH_MODES, CODECS, KOKORO_VOICES, STT_MODELS } from "../constants";
import { csrfHeaders } from "../hooks/useAudioSession";
import { getUserAvatar } from "../lib/avatars";

export default function SetupScreen({
  user,
  navTab = "studio",
  onSelectTab,
  conversations = [],
  onConversationsChange,
  health,
  healthError,
  onStart,
  onOpenArch,
  headingRef,
  error,
  onDismissError,
}) {
  const allowedSet = useMemo(
    () => new Set(user?.policy?.allowed_models || ["tiny.en", "base.en", "small.en"]),
    [user]
  );
  const isAdmin = user?.role === "admin";

  const [coachMode, setCoachMode] = useState("interview");
  const [voice, setVoice] = useState("af_heart");
  const [speechSpeed, setSpeechSpeed] = useState(1.0);
  const [model, setModel] = useState("small.en");
  const [audioCodec, setAudioCodec] = useState("pcm16");

  useEffect(() => {
    if (!allowedSet.has(model)) {
      setModel("small.en");
    }
  }, [allowedSet, model]);

  const handleStart = (conversationId = null, overrideMode = null) => {
    onDismissError?.();
    onStart({
      voice,
      model,
      coachMode: overrideMode || coachMode,
      speechSpeed,
      audioCodec,
      conversationId,
    });
  };

  const handleDeleteConv = async (convId, title) => {
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(convId)}`, {
        method: "DELETE",
        credentials: "include",
        headers: csrfHeaders(),
      });
      if (res.ok) {
        onConversationsChange?.((prev) => prev.filter((c) => c.id !== convId));
        toast.success(`Removed "${title}"`);
      } else {
        toast.error("Could not delete conversation.");
      }
    } catch {
      toast.error("Failed to delete conversation.");
    }
  };

  const services = [
    {
      label: "Gateway Ingress",
      detail: `${health?.auth_mode || "JWT+Refresh"} · ${health?.coordination_backend || "sqlite"}`,
      state: healthError ? "offline" : health?.gateway === "ok" ? "online" : "checking",
    },
    {
      label: "Silero ONNX VAD",
      detail: `${health?.vad_state_bytes_per_conn ?? 1280} B/conn · 448ms endpoint`,
      state: healthError ? "offline" : health?.vad_loaded ? "online" : health ? "warn" : "checking",
    },
    {
      label: "STT Worker (Whisper)",
      detail: `${health?.stt_endpoints ?? 1} endpoint · PING/PONG`,
      state: healthError ? "offline" : health?.stt_worker ? "online" : health ? "offline" : "checking",
    },
    {
      label: "TTS Worker (Kokoro-82M)",
      detail: `${health?.tts_endpoints ?? 1} endpoint · Local 24 kHz ONNX`,
      state: healthError ? "offline" : health?.tts_worker ? "online" : health ? "offline" : "checking",
    },
    {
      label: health?.groq_mode === "dummy" ? "LLM (Mock Mode)" : "Groq Streaming LLM",
      detail: health?.groq_model || "openai/gpt-oss-20b",
      state: healthError
        ? "offline"
        : health?.groq_configured
          ? "online"
          : health?.groq_mode === "dummy"
            ? "warn"
            : health
              ? "offline"
              : "checking",
    },
  ];

  const hasOfflineWorkers = health && (!health.stt_worker || !health.tts_worker);
  const isInsecureContext = typeof window !== "undefined" && !window.isSecureContext;
  const localhostUrl =
    isInsecureContext &&
    window.location.protocol === "http:" &&
    window.location.hostname === "0.0.0.0"
      ? `http://localhost:${window.location.port || "8000"}${window.location.pathname}${window.location.search}`
      : null;

  return (
    <div className="p-4 sm:p-6 lg:p-8">
      <div className="container mx-auto max-w-6xl space-y-10">
        {isInsecureContext && (
          <div className="alert alert-warning shadow-sm" role="alert">
            <span>
              {localhostUrl
                ? "Microphone access is blocked by browsers on http://0.0.0.0 because it is not a secure context. Switch to localhost to enable voice capture."
                : `Microphone access requires HTTPS or http://localhost (current origin: ${window.location.origin}).`}
            </span>
            {localhostUrl && (
              <a href={localhostUrl} className="btn btn-primary btn-xs">
                Open {localhostUrl}
              </a>
            )}
          </div>
        )}
        {error && (
          <div className="alert alert-error shadow-sm" role="alert">
            <span>{error}</span>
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
        )}

        {/* TAB 1: COACH STUDIO */}
        {navTab === "studio" && (
          <>
            {/* Header Row */}
            <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
              <div>
                <h1
                  ref={headingRef}
                  tabIndex={-1}
                  className="text-2xl sm:text-3xl font-bold tracking-tight focus:outline-none"
                >
                  Choose Your Interview Coach
                </h1>
                <p className="opacity-70 mt-1">
                  Pick a coaching mode and start practicing.
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  className="btn btn-outline"
                  onClick={() => onSelectTab?.("settings")}
                >
                  <SettingsIcon className="size-4" />
                  <span>Settings</span>
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => handleStart(null)}
                >
                  <ZapIcon className="size-4 mr-1" />
                  Start Voice Session
                </button>
              </div>
            </div>

            {/* Coaching Mode List */}
            <section
              className="rounded-2xl bg-base-200 border border-base-300 divide-y divide-base-300 overflow-hidden"
              aria-label="Coaching modes"
            >
              {COACH_MODES.map((item) => {
                const isSelected = coachMode === item.id;
                return (
                  <div
                    key={item.id}
                    role="button"
                    tabIndex={0}
                    onClick={() => setCoachMode(item.id)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setCoachMode(item.id);
                      }
                    }}
                    className={`px-4 py-3.5 flex items-center justify-between gap-3 cursor-pointer transition-colors ${
                      isSelected ? "bg-primary/10" : "hover:bg-base-300/40"
                    }`}
                  >
                    <div className="flex items-center gap-3 min-w-0">
                      <div className="avatar shrink-0">
                        <div className="size-10 rounded-full">
                          <img src={getUserAvatar(item.label)} alt={item.label} />
                        </div>
                      </div>
                      <h2 className="font-semibold text-base truncate">{item.label}</h2>
                    </div>

                    <div className="flex items-center gap-2 shrink-0">
                      {isSelected && (
                        <span className="badge badge-primary badge-sm">Selected</span>
                      )}
                      <button
                        type="button"
                        className="btn btn-sm btn-outline gap-1.5"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleStart(null, item.id);
                        }}
                      >
                        <PlayIcon className="size-3.5" />
                        <span>Start</span>
                      </button>
                    </div>
                  </div>
                );
              })}
            </section>

            {/* Recent Saved Conversations */}
            {conversations.length > 0 && (
              <section className="space-y-4">
                <div className="flex items-center justify-between">
                  <div>
                    <h2 className="text-2xl font-bold tracking-tight">Recent Sessions</h2>
                    <p className="text-sm opacity-70">
                      Pick up right where you left off.
                    </p>
                  </div>
                  <button
                    type="button"
                    className="btn btn-outline btn-sm"
                    onClick={() => onSelectTab?.("history")}
                  >
                    <HistoryIcon className="size-4 mr-1" />
                    View All ({conversations.length})
                  </button>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
                  {conversations.slice(0, 3).map((conv) => (
                    <div
                      key={conv.id}
                      className="card bg-base-200 border border-base-300 hover:shadow-md transition-shadow"
                    >
                      <div className="card-body p-4 space-y-3">
                        <div className="flex items-start justify-between gap-2">
                          <h3 className="font-semibold line-clamp-1">{conv.title}</h3>
                          <span className="badge badge-secondary badge-sm shrink-0">
                            {conv.coach_mode}
                          </span>
                        </div>
                        <p className="text-xs opacity-70">
                          {conv.message_count} stored messages
                        </p>
                        <div className="flex gap-2">
                          <button
                            type="button"
                            className="btn btn-outline btn-sm flex-1"
                            onClick={() => handleStart(conv.id, conv.coach_mode)}
                          >
                            <MessageSquareIcon className="size-3.5" />
                            Resume
                          </button>
                          <button
                            type="button"
                            className="btn btn-ghost btn-sm text-error"
                            onClick={() => handleDeleteConv(conv.id, conv.title)}
                            aria-label={`Delete ${conv.title}`}
                          >
                            <Trash2Icon className="size-4" />
                          </button>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </section>
            )}
          </>
        )}

        {/* TAB 2: SAVED SESSIONS */}
        {navTab === "history" && (
          <section className="space-y-6">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
              <div>
                <h1
                  ref={headingRef}
                  tabIndex={-1}
                  className="text-2xl sm:text-3xl font-bold tracking-tight focus:outline-none"
                >
                  Saved Sessions
                </h1>
                <p className="opacity-70 mt-1">
                  Resume any of your previous coaching sessions.
                </p>
              </div>
              <button type="button" className="btn btn-primary" onClick={() => handleStart(null)}>
                <MicIcon className="size-4 mr-1" />
                New Session
              </button>
            </div>

            {conversations.length === 0 ? (
              <div className="card bg-base-200 border border-base-300 p-8 text-center space-y-2">
                <BotIcon className="size-10 mx-auto text-primary opacity-75" />
                <h2 className="font-semibold text-lg">No saved sessions yet</h2>
                <p className="text-sm opacity-70 max-w-md mx-auto">
                  Start your first coaching session in Coach Studio to save your conversation
                  history.
                </p>
                <div className="pt-2">
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => onSelectTab?.("studio")}
                  >
                    Go to Coach Studio
                  </button>
                </div>
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                {conversations.map((conv) => (
                  <div
                    key={conv.id}
                    className="card bg-base-200 border border-base-300 hover:shadow-md transition-shadow"
                  >
                    <div className="card-body p-4 space-y-3">
                      <div className="flex items-start justify-between gap-2">
                        <h2 className="font-semibold truncate">{conv.title}</h2>
                        <span className="badge badge-secondary badge-sm shrink-0">
                          {conv.coach_mode}
                        </span>
                      </div>
                      <p className="text-xs opacity-70">{conv.message_count} messages stored</p>
                      <div className="flex gap-2">
                        <button
                          type="button"
                          className="btn btn-primary btn-sm flex-1"
                          onClick={() => handleStart(conv.id, conv.coach_mode)}
                        >
                          Resume Session
                        </button>
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm text-error"
                          onClick={() => handleDeleteConv(conv.id, conv.title)}
                          aria-label={`Delete ${conv.title}`}
                        >
                          <Trash2Icon className="size-4" />
                        </button>
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        )}

        {/* TAB 3: VOICE & AUDIO SETTINGS */}
        {navTab === "settings" && (
          <section className="space-y-6">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
              <div>
                <h1
                  ref={headingRef}
                  tabIndex={-1}
                  className="text-2xl sm:text-3xl font-bold tracking-tight focus:outline-none"
                >
                  Voice &amp; Audio Settings
                </h1>
                <p className="opacity-70 mt-1">
                  Customize your coach voice, speed, and audio preferences.
                </p>
              </div>
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => handleStart(null)}
              >
                <ZapIcon className="size-4 mr-1" />
                Start Voice Session
              </button>
            </div>

            <div className="card bg-base-200 border border-base-300 shadow-sm">
              <div className="card-body p-6 space-y-6">
                <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                  <div>
                    <h2 className="text-xl font-bold tracking-tight flex items-center gap-2">
                      <Volume2Icon className="size-5 text-primary" />
                      Voice &amp; Audio
                    </h2>
                    <p className="text-sm opacity-70">
                      Choose how your coach sounds and listens.
                    </p>
                  </div>
                </div>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
                  <div className="form-control">
                    <label htmlFor="kokoro-voice-select" className="label">
                      <span className="label-text font-medium">Coach Voice</span>
                    </label>
                    <select
                      id="kokoro-voice-select"
                      className="select select-bordered w-full"
                      value={voice}
                      onChange={(e) => setVoice(e.target.value)}
                    >
                      {KOKORO_VOICES.map((v) => (
                        <option key={v.id} value={v.id}>
                          {v.label} ({v.region} {v.gender}) — {v.style}
                        </option>
                      ))}
                    </select>
                  </div>

                  <div className="form-control">
                    <label htmlFor="stt-model-select" className="label">
                      <span className="label-text font-medium">Speech Recognition</span>
                    </label>
                    <select
                      id="stt-model-select"
                      className="select select-bordered w-full"
                      value={model}
                      onChange={(e) => setModel(e.target.value)}
                    >
                      {STT_MODELS.map((m) => {
                        const allowed = allowedSet.has(m.id);
                        return (
                          <option key={m.id} value={m.id} disabled={!allowed}>
                            {m.label} · {m.speed}
                            {!allowed ? " (Pro/Admin only)" : ""}
                          </option>
                        );
                      })}
                    </select>
                  </div>
                </div>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-5 items-center">
                  <div className="form-control">
                    <div className="label">
                      <label htmlFor="speech-speed" className="label-text font-medium">
                        Speaking Speed
                      </label>
                      <span className="badge badge-ghost font-mono text-xs">
                        {speechSpeed.toFixed(2)}×
                      </span>
                    </div>
                    <input
                      id="speech-speed"
                      type="range"
                      min="0.85"
                      max="1.25"
                      step="0.05"
                      value={speechSpeed}
                      onChange={(e) => setSpeechSpeed(parseFloat(e.target.value))}
                      className="range range-primary range-sm"
                    />
                    <div className="flex justify-between text-[11px] opacity-60 px-1 mt-1 font-mono">
                      <span>0.85×</span>
                      <span>1.00×</span>
                      <span>1.25×</span>
                    </div>
                  </div>

                  <fieldset className="form-control">
                    <legend className="label">
                      <span className="label-text font-medium">Audio Quality</span>
                    </legend>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                      {CODECS.map((c) => (
                        <label
                          key={c.id}
                          className={`flex items-center gap-2.5 p-3 rounded-xl border cursor-pointer transition-colors ${
                            audioCodec === c.id
                              ? "border-primary bg-primary/10"
                              : "border-base-300 bg-base-100 hover:bg-base-300/40"
                          }`}
                        >
                          <input
                            type="radio"
                            name="audioCodec"
                            className="radio radio-primary radio-sm"
                            checked={audioCodec === c.id}
                            onChange={() => setAudioCodec(c.id)}
                          />
                          <div className="min-w-0">
                            <div className="text-xs font-semibold">{c.label}</div>
                            <div className="text-[11px] opacity-65 font-mono">{c.rate}</div>
                          </div>
                        </label>
                      ))}
                    </div>
                  </fieldset>
                </div>
              </div>
            </div>
          </section>
        )}

        {/* TAB 4: SYSTEM STATUS */}
        {isAdmin && navTab === "status" && (
          <section className="space-y-6">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
              <div>
                <h1
                  ref={headingRef}
                  tabIndex={-1}
                  className="text-2xl sm:text-3xl font-bold tracking-tight focus:outline-none"
                >
                  Pipeline Readiness &amp; RBAC
                </h1>
                <p className="opacity-70 mt-1">
                  Real-time CurveZMQ worker health, VAD state footprint, and active role limits.
                </p>
              </div>
              <div className="flex gap-2">
                <button type="button" className="btn btn-outline btn-sm" onClick={onOpenArch}>
                  <LayersIcon className="size-4 mr-1" />
                  Architecture Spec
                </button>
                {user?.policy?.can_view_telemetry && (
                  <a
                    href="/dashboard"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn btn-primary btn-sm"
                  >
                    <ActivityIcon className="size-4 mr-1" />
                    Prometheus Dashboard ↗
                  </a>
                )}
              </div>
            </div>

            {hasOfflineWorkers && (
              <div className="alert alert-warning">
                <span>
                  One or more background ZeroMQ workers are offline. Run <code>./start.sh</code> to
                  boot STT &amp; TTS workers.
                </span>
              </div>
            )}

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
              <div className="card bg-base-200 border border-base-300">
                <div className="card-body p-5 space-y-3">
                  <h2 className="card-title text-lg">Microservice Health</h2>
                  <div className="divide-y divide-base-300">
                    {services.map((svc) => (
                      <div key={svc.label} className="py-3 flex items-center justify-between gap-3">
                        <div>
                          <div className="font-medium text-sm">{svc.label}</div>
                          <div className="text-xs opacity-65 font-mono">{svc.detail}</div>
                        </div>
                        <span
                          className={`badge badge-sm font-mono ${
                            svc.state === "online"
                              ? "badge-success"
                              : svc.state === "warn"
                                ? "badge-warning"
                                : svc.state === "offline"
                                  ? "badge-error"
                                  : "badge-ghost"
                          }`}
                        >
                          {svc.state === "online"
                            ? "READY"
                            : svc.state === "warn"
                              ? "FALLBACK"
                              : svc.state === "offline"
                                ? "OFFLINE"
                                : "CHECKING"}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              </div>

              <div className="card bg-base-200 border border-base-300">
                <div className="card-body p-5 space-y-3">
                  <h2 className="card-title text-lg flex items-center gap-2">
                    <ShieldIcon className="size-5 text-primary" />
                    Active RBAC Policy
                  </h2>
                  <div className="divide-y divide-base-300 text-sm">
                    <div className="py-3 flex justify-between items-center">
                      <span className="opacity-75">Role Tier</span>
                      <span className="badge badge-primary uppercase font-mono">
                        {user?.role || "student"}
                      </span>
                    </div>
                    <div className="py-3 flex justify-between items-center">
                      <span className="opacity-75">Concurrent WebSocket Leases</span>
                      <code className="font-mono font-semibold">
                        {user?.policy?.max_sessions ?? 2} streams
                      </code>
                    </div>
                    <div className="py-3 flex justify-between items-center">
                      <span className="opacity-75">Turn Rate Limit</span>
                      <code className="font-mono font-semibold">
                        {user?.policy?.turns_per_minute ?? 15} turns / min
                      </code>
                    </div>
                    <div className="py-3 flex justify-between items-center">
                      <span className="opacity-75">Coordination Store</span>
                      <code className="font-mono font-semibold">
                        {health?.coordination_backend || "sqlite-wal"}
                      </code>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
