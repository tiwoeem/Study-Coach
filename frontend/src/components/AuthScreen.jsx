import { useState } from "react";
import {
  AudioWaveform,
  EyeIcon,
  EyeOffIcon,
  LayersIcon,
  ShieldCheckIcon,
} from "lucide-react";

const DEMO_ROLES = [
  { role: "student", label: "Student", hint: "≤ small.en" },
  { role: "pro", label: "Pro", hint: "All models" },
  { role: "admin", label: "Admin", hint: "+ Telemetry" },
];

export default function AuthScreen({
  onAuthenticated,
  onOpenArch,
  headingRef,
  authMessage,
  health,
}) {
  const [mode, setMode] = useState("signin"); // signin | signup
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState(authMessage || "");
  const [fieldErrors, setFieldErrors] = useState({});

  const validateField = (field, value) => {
    const trimmed = value.trim();
    if (field === "name" && mode === "signup") {
      return trimmed.length === 0 ? "Please enter your full name." : "";
    }
    if (field === "email") {
      if (!trimmed) return "Please enter your email address.";
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(trimmed)) {
        return "Please enter a valid email address.";
      }
      return "";
    }
    if (field === "password") {
      if (!value) return "Please enter your password.";
      if (mode === "signup" && value.length < 8) {
        return "Password must be at least 8 characters.";
      }
      return "";
    }
    return "";
  };

  const handleBlur = (field, value) => {
    const msg = validateField(field, value);
    setFieldErrors((prev) => ({ ...prev, [field]: msg }));
  };

  const clearFieldError = (field) => {
    if (fieldErrors[field]) {
      setFieldErrors((prev) => ({ ...prev, [field]: "" }));
    }
    if (formError) setFormError("");
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    const nextErrors = {
      name: mode === "signup" ? validateField("name", name) : "",
      email: validateField("email", email),
      password: validateField("password", password),
    };
    setFieldErrors(nextErrors);
    if (nextErrors.name || nextErrors.email || nextErrors.password) {
      return;
    }

    setFormError("");
    setSubmitting(true);
    try {
      const endpoint = mode === "signin" ? "/api/auth/login" : "/api/auth/register";
      const payload = mode === "signin" ? { email, password } : { name, email, password };
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(
          data.detail || (mode === "signin" ? "Sign in failed." : "Account creation failed.")
        );
      }
      onAuthenticated(data.user);
    } catch (err) {
      setFormError(err.message);
    } finally {
      setSubmitting(false);
    }
  };

  const handleDemoLogin = async (role) => {
    setFormError("");
    setSubmitting(true);
    try {
      const res = await fetch("/api/auth/demo", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ role }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || "Demo sign in failed.");
      }
      onAuthenticated(data.user);
    } catch (err) {
      setFormError(err.message);
    } finally {
      setSubmitting(false);
    }
  };

  const switchMode = (nextMode) => {
    setMode(nextMode);
    setFormError("");
    setFieldErrors({});
  };

  return (
    <div
      className="min-h-screen flex items-center justify-center p-4 sm:p-6 md:p-8 bg-base-200"
      data-theme="forest"
    >
      <div className="border border-primary/25 flex flex-col lg:flex-row w-full max-w-5xl mx-auto bg-base-100 rounded-xl shadow-lg overflow-hidden">
        {/* LEFT: FORM SECTION */}
        <div className="w-full lg:w-1/2 p-6 sm:p-8 flex flex-col">
          <div className="mb-5 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <AudioWaveform className="size-9 text-primary" />
              <span className="text-3xl font-bold font-mono bg-clip-text text-transparent bg-gradient-to-r from-primary to-secondary tracking-wider">
                StudyCoach
              </span>
            </div>
            <span className="badge badge-outline badge-sm gap-1 font-mono">
              <ShieldCheckIcon className="size-3.5 text-primary" />
              JWT
            </span>
          </div>

          {formError && (
            <div className="alert alert-error mb-4 text-sm" role="alert">
              <span>{formError}</span>
            </div>
          )}

          <form onSubmit={handleSubmit} noValidate className="space-y-4">
            <div>
              <h1 ref={headingRef} tabIndex={-1} className="text-xl font-semibold focus:outline-none">
                {mode === "signin" ? "Welcome Back" : "Create an Account"}
              </h1>
              <p className="text-sm opacity-70">
                {mode === "signin"
                  ? "Sign in to launch your real-time AI interview & study coach"
                  : "Join StudyCoach and practice with local neural speech-to-speech"}
              </p>
            </div>

            <div className="space-y-3">
              {mode === "signup" && (
                <div className="form-control w-full">
                  <label htmlFor="auth-name" className="label">
                    <span className="label-text">Full Name</span>
                  </label>
                  <input
                    id="auth-name"
                    name="name"
                    type="text"
                    autoComplete="name"
                    enterKeyHint="next"
                    placeholder="Alex Rivera"
                    className={`input input-bordered w-full ${
                      fieldErrors.name ? "input-error" : ""
                    }`}
                    value={name}
                    onChange={(e) => {
                      setName(e.target.value);
                      clearFieldError("name");
                    }}
                    onBlur={(e) => handleBlur("name", e.target.value)}
                    aria-invalid={Boolean(fieldErrors.name)}
                    aria-describedby={fieldErrors.name ? "auth-name-err" : undefined}
                    required
                  />
                  {fieldErrors.name && (
                    <span id="auth-name-err" className="text-xs text-error mt-1" aria-live="polite">
                      {fieldErrors.name}
                    </span>
                  )}
                </div>
              )}

              <div className="form-control w-full">
                <label htmlFor="auth-email" className="label">
                  <span className="label-text">Email</span>
                </label>
                <input
                  id="auth-email"
                  name="email"
                  type="email"
                  autoComplete="username"
                  enterKeyHint="next"
                  placeholder="hello@example.com"
                  className={`input input-bordered w-full ${
                    fieldErrors.email ? "input-error" : ""
                  }`}
                  value={email}
                  onChange={(e) => {
                    setEmail(e.target.value);
                    clearFieldError("email");
                  }}
                  onBlur={(e) => handleBlur("email", e.target.value)}
                  aria-invalid={Boolean(fieldErrors.email)}
                  aria-describedby={fieldErrors.email ? "auth-email-err" : undefined}
                  required
                />
                {fieldErrors.email && (
                  <span id="auth-email-err" className="text-xs text-error mt-1" aria-live="polite">
                    {fieldErrors.email}
                  </span>
                )}
              </div>

              <div className="form-control w-full">
                <label htmlFor="auth-password" className="label">
                  <span className="label-text">
                    {mode === "signup" ? "Password (8+ characters)" : "Password"}
                  </span>
                </label>
                <div className="relative">
                  <input
                    id="auth-password"
                    name="password"
                    type={showPassword ? "text" : "password"}
                    autoComplete={mode === "signin" ? "current-password" : "new-password"}
                    enterKeyHint="done"
                    minLength={mode === "signup" ? 8 : undefined}
                    placeholder="••••••••"
                    className={`input input-bordered w-full pr-11 ${
                      fieldErrors.password ? "input-error" : ""
                    }`}
                    value={password}
                    onChange={(e) => {
                      setPassword(e.target.value);
                      clearFieldError("password");
                    }}
                    onBlur={(e) => handleBlur("password", e.target.value)}
                    aria-invalid={Boolean(fieldErrors.password)}
                    aria-describedby={fieldErrors.password ? "auth-password-err" : undefined}
                    required
                  />
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm btn-circle absolute right-1.5 top-1/2 -translate-y-1/2"
                    onClick={() => setShowPassword((prev) => !prev)}
                    aria-pressed={showPassword}
                    aria-label={showPassword ? "Hide password" : "Show password"}
                  >
                    {showPassword ? <EyeOffIcon className="size-4" /> : <EyeIcon className="size-4" />}
                  </button>
                </div>
                {fieldErrors.password && (
                  <span id="auth-password-err" className="text-xs text-error mt-1" aria-live="polite">
                    {fieldErrors.password}
                  </span>
                )}
              </div>

              <button type="submit" className="btn btn-primary w-full mt-2" disabled={submitting}>
                {submitting ? (
                  <>
                    <span className="loading loading-spinner loading-xs" />
                    {mode === "signin" ? "Signing in..." : "Creating account..."}
                  </>
                ) : mode === "signin" ? (
                  "Sign In"
                ) : (
                  "Create Account"
                )}
              </button>
            </div>

            <div className="text-center text-sm pt-1">
              {mode === "signin" ? (
                <p>
                  Don&apos;t have an account?{" "}
                  <button
                    type="button"
                    className="text-primary hover:underline font-medium"
                    onClick={() => switchMode("signup")}
                  >
                    Create one
                  </button>
                </p>
              ) : (
                <p>
                  Already have an account?{" "}
                  <button
                    type="button"
                    className="text-primary hover:underline font-medium"
                    onClick={() => switchMode("signin")}
                  >
                    Sign in
                  </button>
                </p>
              )}
            </div>
          </form>

          {health?.demo_auth_enabled !== false ? (
            <div className="mt-5 pt-4 border-t border-base-300">
              <p className="text-xs font-mono uppercase tracking-wider opacity-60 text-center mb-3">
                Quick RBAC Demo Access
              </p>
              <div className="grid grid-cols-3 gap-2">
                {DEMO_ROLES.map((item) => (
                  <button
                    key={item.role}
                    type="button"
                    className="btn btn-outline btn-sm h-auto py-2 flex flex-col gap-0.5 normal-case"
                    disabled={submitting}
                    onClick={() => handleDemoLogin(item.role)}
                  >
                    <span className="font-semibold text-xs">{item.label}</span>
                    <span className="text-[10px] opacity-65 font-normal">{item.hint}</span>
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <p className="text-xs opacity-60 text-center mt-5 pt-4 border-t border-base-300">
              Demo quick-login disabled (<code>ENABLE_DEMO_AUTH=false</code>).
            </p>
          )}
        </div>

        {/* RIGHT: ILLUSTRATION SECTION */}
        <div className="hidden lg:flex w-full lg:w-1/2 bg-primary/10 items-center justify-center p-8">
          <div className="max-w-md w-full text-center space-y-5">
            <div className="relative aspect-square max-w-xs mx-auto">
              <img
                src="/i.png"
                alt="Voice conversation illustration"
                className="w-full h-full object-contain"
              />
            </div>

            <div className="space-y-2">
              <h2 className="text-xl font-semibold">
                Practice technical interviews over low-latency voice
              </h2>
              <p className="text-sm opacity-75">
                Shared ONNX Silero VAD, CurveZMQ Faster-Whisper STT, Groq streaming, and local
                Kokoro-82M neural synthesis.
              </p>
            </div>

            <div className="flex flex-wrap justify-center gap-2">
              <span
                className={`badge badge-sm ${
                  health?.gateway === "ok" ? "badge-success" : "badge-ghost"
                }`}
              >
                Gateway
              </span>
              <span
                className={`badge badge-sm ${
                  health?.vad_loaded ? "badge-success" : "badge-warning"
                }`}
              >
                ONNX VAD
              </span>
              <span
                className={`badge badge-sm ${
                  health?.stt_worker ? "badge-success" : "badge-error"
                }`}
              >
                Whisper STT
              </span>
              <span
                className={`badge badge-sm ${
                  health?.tts_worker ? "badge-success" : "badge-error"
                }`}
              >
                Kokoro TTS
              </span>
            </div>

            <button
              type="button"
              className="btn btn-ghost btn-sm gap-1.5 text-primary"
              onClick={onOpenArch}
            >
              <LayersIcon className="size-4" />
              <span>Inspect System Architecture</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
