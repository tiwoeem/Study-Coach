import { useEffect, useRef, useState } from "react";
import { XIcon } from "lucide-react";
import toast from "react-hot-toast";
import { KOKORO_VOICES } from "../constants";
import { csrfHeaders } from "../hooks/useAudioSession";

export default function CoachModal({
  open,
  coach = null,
  defaultVoice = "af_heart",
  defaultSpeed = 1.0,
  onClose,
  onSaved,
}) {
  const dialogRef = useRef(null);
  const [name, setName] = useState("");
  const [systemPrompt, setSystemPrompt] = useState("");
  const [voice, setVoice] = useState(defaultVoice);
  const [speechSpeed, setSpeechSpeed] = useState(defaultSpeed);
  const [starterPromptsText, setStarterPromptsText] = useState("");
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState("");

  useEffect(() => {
    if (!open) return;
    setFormError("");
    if (coach) {
      setName(coach.name || "");
      setSystemPrompt(coach.system_prompt || "");
      setVoice(coach.voice || defaultVoice);
      setSpeechSpeed(
        typeof coach.speech_speed === "number" ? coach.speech_speed : defaultSpeed
      );
      setStarterPromptsText(
        Array.isArray(coach.starter_prompts) ? coach.starter_prompts.join("\n") : ""
      );
    } else {
      setName("");
      setSystemPrompt("");
      setVoice(defaultVoice);
      setSpeechSpeed(defaultSpeed);
      setStarterPromptsText("");
    }
  }, [open, coach, defaultVoice, defaultSpeed]);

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

  const handleSubmit = async (e) => {
    e.preventDefault();
    const cleanName = name.trim();
    const cleanPrompt = systemPrompt.trim();
    if (!cleanName) {
      setFormError("Please enter a coach name.");
      return;
    }
    if (!cleanPrompt) {
      setFormError("Please enter a system prompt.");
      return;
    }

    const starterPrompts = starterPromptsText
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean)
      .slice(0, 6);

    const isEdit = Boolean(coach?.id);
    const url = isEdit ? `/api/coaches/${encodeURIComponent(coach.id)}` : "/api/coaches";
    const method = isEdit ? "PUT" : "POST";

    setSaving(true);
    setFormError("");
    try {
      const res = await fetch(url, {
        method,
        credentials: "include",
        headers: csrfHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({
          name: cleanName,
          system_prompt: cleanPrompt,
          voice,
          speech_speed: speechSpeed,
          starter_prompts: starterPrompts,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || "Could not save study coach.");
      }
      toast.success(isEdit ? `Updated "${data.coach.name}"` : `Created "${data.coach.name}"`);
      onSaved?.(data.coach, isEdit);
      onClose?.();
    } catch (err) {
      setFormError(err.message || "Failed to save study coach.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="m-auto w-[min(640px,calc(100vw-2rem))] max-h-[88dvh] rounded-2xl bg-base-100 text-base-content border border-base-300 shadow-2xl p-0 overflow-hidden"
      {...{ closedby: "any" }}
      aria-labelledby="coach-modal-title"
    >
      <div className="flex flex-col max-h-[88dvh]">
        <div className="px-5 py-4 border-b border-base-300 flex items-center justify-between bg-base-200">
          <h2 id="coach-modal-title" className="text-lg font-bold">
            {coach ? "Edit Study Coach" : "New Study Coach"}
          </h2>
          <button
            type="button"
            className="btn btn-ghost btn-sm btn-circle"
            onClick={onClose}
            aria-label="Close modal"
          >
            <XIcon className="size-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-5 overflow-y-auto space-y-4">
          {formError && (
            <div className="alert alert-error py-2 text-sm" role="alert">
              <span>{formError}</span>
            </div>
          )}

          <div className="form-control">
            <label htmlFor="coach-name-input" className="label">
              <span className="label-text font-medium">Coach Name</span>
            </label>
            <input
              id="coach-name-input"
              type="text"
              className="input input-bordered w-full"
              placeholder="e.g. System Design Interviewer"
              maxLength={80}
              value={name}
              onChange={(e) => setName(e.target.value)}
              required
            />
          </div>

          <div className="form-control">
            <div className="label">
              <label htmlFor="coach-prompt-input" className="label-text font-medium">
                System Prompt
              </label>
              <span className="text-xs opacity-60 font-mono">{systemPrompt.length}/4000</span>
            </div>
            <textarea
              id="coach-prompt-input"
              rows={6}
              className="textarea textarea-bordered w-full leading-relaxed"
              placeholder="Describe the coach's persona, teaching style, and how short or detailed its spoken replies should be..."
              maxLength={4000}
              value={systemPrompt}
              onChange={(e) => setSystemPrompt(e.target.value)}
              required
            />
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 items-center">
            <div className="form-control">
              <label htmlFor="coach-voice-select" className="label">
                <span className="label-text font-medium">Voice</span>
              </label>
              <select
                id="coach-voice-select"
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
              <div className="label">
                <label htmlFor="coach-speed-range" className="label-text font-medium">
                  Speaking Speed
                </label>
                <span className="badge badge-ghost font-mono text-xs">
                  {speechSpeed.toFixed(2)}×
                </span>
              </div>
              <input
                id="coach-speed-range"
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
          </div>

          <div className="form-control">
            <label htmlFor="coach-starters-input" className="label">
              <span className="label-text font-medium">Starter Prompts (optional, one per line)</span>
            </label>
            <textarea
              id="coach-starters-input"
              rows={3}
              className="textarea textarea-bordered w-full text-sm"
              placeholder={"Quiz me on OS concurrency\nAsk me a system design question"}
              value={starterPromptsText}
              onChange={(e) => setStarterPromptsText(e.target.value)}
            />
          </div>

          <div className="pt-2 flex justify-end gap-2">
            <button type="button" className="btn btn-ghost" onClick={onClose} disabled={saving}>
              Cancel
            </button>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? "Saving..." : coach ? "Save Changes" : "Create Coach"}
            </button>
          </div>
        </form>
      </div>
    </dialog>
  );
}
