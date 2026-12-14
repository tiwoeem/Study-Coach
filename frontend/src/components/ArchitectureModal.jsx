import { useEffect, useRef, useState } from "react";
import { CpuIcon, LayersIcon, ShieldIcon, XIcon } from "lucide-react";

const TABS = [
  { id: "pipeline", label: "Pipeline & Backpressure" },
  { id: "memory", label: "Model Lifecycle & DSP" },
  { id: "security", label: "AuthN · Refresh · Coordination" },
];

export default function ArchitectureModal({ open, onClose, health }) {
  const dialogRef = useRef(null);
  const [tab, setTab] = useState("pipeline");

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open && !dialog.open) {
      dialog.showModal();
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    const handleNativeClose = () => {
      onClose?.();
    };
    dialog.addEventListener("close", handleNativeClose);

    // Fallback for browsers without native <dialog closedby="any"> support (e.g. Safari)
    let handleBackdropClick = null;
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      handleBackdropClick = (event) => {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        const isInside =
          rect.top <= event.clientY &&
          event.clientY <= rect.top + rect.height &&
          rect.left <= event.clientX &&
          event.clientX <= rect.left + rect.width;
        if (!isInside) {
          dialog.close();
        }
      };
      dialog.addEventListener("click", handleBackdropClick);
    }

    return () => {
      dialog.removeEventListener("close", handleNativeClose);
      if (handleBackdropClick) {
        dialog.removeEventListener("click", handleBackdropClick);
      }
    };
  }, [onClose]);

  return (
    <dialog
      ref={dialogRef}
      className="arch-dialog m-auto w-[min(860px,calc(100vw-2rem))] max-h-[86dvh] rounded-2xl bg-base-100 text-base-content border border-base-300 shadow-2xl p-0 overflow-hidden"
      {...{ closedby: "any" }}
      aria-labelledby="arch-dialog-title"
    >
      <div className="flex flex-col max-h-[86dvh]">
        <div className="flex items-start justify-between gap-4 p-5 border-b border-base-300 bg-base-200/70">
          <div>
            <span className="badge badge-primary badge-outline badge-sm font-mono mb-1.5">
              SYSTEM DESIGN SPEC
            </span>
            <h2 id="arch-dialog-title" className="text-xl font-bold tracking-tight">
              M:N Local Neural Voice Architecture
            </h2>
          </div>
          <button
            type="button"
            className="btn btn-ghost btn-sm btn-circle"
            onClick={() => dialogRef.current?.close()}
            aria-label="Close architecture specification"
          >
            <XIcon className="size-4" />
          </button>
        </div>

        <div className="px-5 pt-4">
          <div className="tabs tabs-boxed bg-base-200" role="tablist" aria-label="Architecture views">
            {TABS.map((t) => (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={tab === t.id}
                className={`tab flex-1 ${tab === t.id ? "tab-active" : ""}`}
                onClick={() => setTab(t.id)}
              >
                {t.label}
              </button>
            ))}
          </div>
        </div>

        <div className="p-5 overflow-y-auto space-y-4">
          {tab === "pipeline" && (
            <>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                <div className="card bg-base-200 border border-base-300">
                  <div className="card-body p-4 space-y-1">
                    <span className="text-[11px] font-mono text-primary uppercase">
                      Stage 1 · Browser DSP
                    </span>
                    <h3 className="font-semibold">15-Tap FIR + Optional μ-law</h3>
                    <p className="text-xs opacity-75 leading-relaxed">
                      Off-main-thread AudioWorklet applies a 7.4 kHz Hamming-sinc low-pass FIR filter
                      before downsampling to 16 kHz, optional G.711 μ-law 2× compression, and RFC 3550
                      EWMA playout jitter buffering.
                    </p>
                  </div>
                </div>

                <div className="card bg-base-200 border border-base-300">
                  <div className="card-body p-4 space-y-1">
                    <span className="text-[11px] font-mono text-primary uppercase">
                      Stage 2 · Bounded Gateway
                    </span>
                    <h3 className="font-semibold">Frame Caps + Shared ONNX VAD</h3>
                    <p className="text-xs opacity-75 leading-relaxed">
                      16 KB WS frame ceiling, bounded audio/turn/output queues, 10s slow-consumer
                      send timeout, and 1,280 B/conn Silero ONNX state with 448ms endpointing.
                    </p>
                  </div>
                </div>

                <div className="card bg-base-200 border border-base-300">
                  <div className="card-body p-4 space-y-1">
                    <span className="text-[11px] font-mono text-primary uppercase">
                      Stage 3 · Least-Inflight ZMQ
                    </span>
                    <h3 className="font-semibold">Deadlines + Explicit CANCEL</h3>
                    <p className="text-xs opacity-75 leading-relaxed">
                      CurveZMQ DEALER pool runs PING/PONG heartbeats, routes by weighted inflight
                      depth, and emits CANCEL + deadline timestamps to prevent zombie Whisper/Kokoro work.
                    </p>
                  </div>
                </div>

                <div className="card bg-base-200 border border-base-300">
                  <div className="card-body p-4 space-y-1">
                    <span className="text-[11px] font-mono text-primary uppercase">
                      Stage 4 · Prosodic Streaming
                    </span>
                    <h3 className="font-semibold">ClauseChunker + Rolling Summary</h3>
                    <p className="text-xs opacity-75 leading-relaxed">
                      Abbreviation-safe chunker avoids splitting on &ldquo;Dr.&rdquo; or
                      &ldquo;3.12&rdquo;; turns persist in SQLite WAL with pinned-topic rolling compaction.
                    </p>
                  </div>
                </div>
              </div>

              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                {[
                  { k: "ZMQ Pattern", v: health?.zmq_pattern || "DEALER->ROUTER" },
                  { k: "Coordination", v: health?.coordination_backend || "sqlite-wal" },
                  { k: "TTS Engine", v: health?.tts_engine || "kokoro-82m-onnx" },
                  { k: "Auth Mode", v: health?.auth_mode || "JWT+Refresh+RBAC" },
                ].map((item) => (
                  <div key={item.k} className="bg-base-200 rounded-xl p-3 border border-base-300">
                    <div className="text-[11px] opacity-60">{item.k}</div>
                    <code className="text-xs font-semibold text-primary">{item.v}</code>
                  </div>
                ))}
              </div>
            </>
          )}

          {tab === "memory" && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div className="card bg-base-200 border border-base-300">
                <div className="card-body p-4 space-y-3">
                  <div className="flex items-center gap-2 font-semibold">
                    <CpuIcon className="size-4 text-primary" />
                    <span>Gateway Memory &amp; Concurrency</span>
                  </div>
                  <div className="flex justify-between items-center text-xs py-1.5 border-b border-base-300">
                    <span className="opacity-70">Legacy (copy.deepcopy)</span>
                    <code className="badge badge-error badge-outline badge-sm">~2.10 MB / conn</code>
                  </div>
                  <div className="flex justify-between items-center text-xs py-1.5 border-b border-base-300">
                    <span className="opacity-70">Shared ONNX + NumPy State</span>
                    <code className="badge badge-success badge-outline badge-sm">1,280 B / conn</code>
                  </div>
                  <p className="text-xs opacity-75 leading-relaxed">
                    1,680× memory reduction per WebSocket; scrypt auth runs inside
                    asyncio.to_thread + semaphore so logins never stall live audio forwarding.
                  </p>
                </div>
              </div>

              <div className="card bg-base-200 border border-base-300">
                <div className="card-body p-4 space-y-3">
                  <div className="flex items-center gap-2 font-semibold">
                    <LayersIcon className="size-4 text-primary" />
                    <span>Multi-Process Kokoro &amp; Bounded LRU</span>
                  </div>
                  <div className="flex justify-between items-center text-xs py-1.5 border-b border-base-300">
                    <span className="opacity-70">STT Worker (Whisper)</span>
                    <code className="badge badge-success badge-outline badge-sm">LRU (max 2) + BUSY</code>
                  </div>
                  <div className="flex justify-between items-center text-xs py-1.5 border-b border-base-300">
                    <span className="opacity-70">TTS Worker (Kokoro-82M)</span>
                    <code className="badge badge-success badge-outline badge-sm">Spawn ProcessPool</code>
                  </div>
                  <p className="text-xs opacity-75 leading-relaxed">
                    Separate spawn processes isolate libespeak-ng&apos;s global C phonemizer lock
                    across CPU cores while splitting queue vs pure inference latencies per trace_id.
                  </p>
                </div>
              </div>
            </div>
          )}

          {tab === "security" && (
            <div className="card bg-base-200 border border-base-300">
              <div className="card-body p-4 space-y-3">
                <div className="flex items-center gap-2 font-semibold">
                  <ShieldIcon className="size-4 text-primary" />
                  <span>Zero-Trust Ingress &amp; Horizontal Coordination</span>
                </div>
                <ul className="space-y-2.5 text-xs opacity-85 list-disc pl-4 leading-relaxed">
                  <li>
                    <strong>Short-Lived JWTs + Refresh Rotation:</strong> 15-minute access JWTs
                    rotate via 7-day <code>HttpOnly SameSite=Strict</code> refresh tokens that
                    re-read live DB roles and revoke token families on replay.
                  </li>
                  <li>
                    <strong>CSRF + Anti-CSWSH + Demo Gate:</strong> Cookie mutations enforce
                    double-submit <code>X-CSRF-Token</code> + <code>Origin == Host</code>;{" "}
                    <code>ENABLE_DEMO_AUTH=false</code> locks demo logins in production.
                  </li>
                  <li>
                    <strong>Multi-Replica State:</strong> <code>RedisCoordinationBackend</code>{" "}
                    (or atomic SQLite WAL <code>DELETE ... RETURNING</code> fallback) shares 30s WS
                    tickets, JTI revocations, TTL session leases, and per-IP/user rate limits.
                  </li>
                </ul>
              </div>
            </div>
          )}
        </div>
      </div>
    </dialog>
  );
}
