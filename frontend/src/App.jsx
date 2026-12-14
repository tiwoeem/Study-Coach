import { useState, useEffect, useCallback, useRef } from "react";
import { Toaster } from "react-hot-toast";
import "./index.css";
import AuthScreen from "./components/AuthScreen";
import Layout from "./components/Layout";
import PageLoader from "./components/PageLoader";
import SetupScreen from "./components/SetupScreen";
import SessionScreen from "./components/SessionScreen";
import ArchitectureModal from "./components/ArchitectureModal";
import useAudioSession, { csrfHeaders } from "./hooks/useAudioSession";
import { useThemeStore } from "./store/useThemeStore";

export default function App() {
  const { theme } = useThemeStore();
  const [user, setUser] = useState(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [authMessage, setAuthMessage] = useState("");
  const [archOpen, setArchOpen] = useState(false);
  const [health, setHealth] = useState(null);
  const [healthError, setHealthError] = useState(false);
  const [navTab, setNavTab] = useState("studio");
  const [conversations, setConversations] = useState([]);
  const [coaches, setCoaches] = useState([]);

  const authHeadingRef = useRef(null);
  const setupHeadingRef = useRef(null);
  const sessionHeadingRef = useRef(null);

  const runViewTransition = useCallback((updateFn, targetRef) => {
    const routeFocus = () => {
      requestAnimationFrame(() => {
        targetRef?.current?.focus({ preventScroll: true });
      });
    };

    if (typeof document !== "undefined" && typeof document.startViewTransition === "function") {
      const transition = document.startViewTransition(() => {
        updateFn();
      });
      transition.finished.finally(routeFocus);
    } else {
      updateFn();
      routeFocus();
    }
  }, []);

  const handleAuthExpired = useCallback(() => {
    runViewTransition(() => {
      setUser(null);
      setConversations([]);
      setCoaches([]);
      setAuthMessage("Your session expired. Please sign in again.");
    }, authHeadingRef);
  }, [runViewTransition]);

  const {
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
  } = useAudioSession({ onAuthExpired: handleAuthExpired });

  const loadConversations = useCallback(async () => {
    try {
      const res = await fetch("/api/conversations", {
        credentials: "include",
        cache: "no-store",
      });
      if (res.ok) {
        const data = await res.json();
        setConversations(data.conversations || []);
      }
    } catch {
      // Ignore transient conversation load errors
    }
  }, []);

  const loadCoaches = useCallback(async () => {
    try {
      const res = await fetch("/api/coaches", {
        credentials: "include",
        cache: "no-store",
      });
      if (res.ok) {
        const data = await res.json();
        setCoaches(data.coaches || []);
      }
    } catch {
      // Ignore transient coach load errors
    }
  }, []);

  useEffect(() => {
    let active = true;
    const bootstrap = async () => {
      try {
        const [meRes, healthRes] = await Promise.all([
          fetch("/api/auth/me", { credentials: "include", cache: "no-store" }),
          fetch("/api/health", { cache: "no-store" }),
        ]);
        if (healthRes.ok && active) {
          setHealth(await healthRes.json());
          setHealthError(false);
        } else if (active) {
          setHealthError(true);
        }

        if (meRes.ok && active) {
          const data = await meRes.json();
          setUser(data.user);
        } else if (meRes.status === 401 && active) {
          const refRes = await fetch("/api/auth/refresh", {
            method: "POST",
            credentials: "include",
            headers: csrfHeaders(),
          });
          if (refRes.ok && active) {
            const data = await refRes.json();
            setUser(data.user);
          }
        }
      } catch {
        if (active) setHealthError(true);
      } finally {
        if (active) setAuthChecked(true);
      }
    };
    bootstrap();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    const pollHealth = async () => {
      try {
        const res = await fetch("/api/health", { cache: "no-store" });
        if (!res.ok) throw new Error("Health check failed");
        const data = await res.json();
        if (active) {
          setHealth(data);
          setHealthError(false);
        }
      } catch {
        if (active) setHealthError(true);
      }
    };
    const id = setInterval(pollHealth, 5000);
    return () => {
      active = false;
      clearInterval(id);
    };
  }, []);

  useEffect(() => {
    if (user) {
      loadConversations();
      loadCoaches();
    }
  }, [user, status, loadConversations, loadCoaches]);

  const handleAuthenticated = useCallback(
    (nextUser) => {
      runViewTransition(() => {
        setAuthMessage("");
        setArchOpen(false);
        setNavTab("studio");
        setUser(nextUser);
      }, setupHeadingRef);
    },
    [runViewTransition]
  );

  const handleLogout = useCallback(async () => {
    endSession();
    try {
      await fetch("/api/auth/logout", {
        method: "POST",
        credentials: "include",
        headers: csrfHeaders(),
      });
    } catch {
      // Ignore logout network error
    }
    runViewTransition(() => {
      setArchOpen(false);
      setNavTab("studio");
      setUser(null);
      setConversations([]);
      setCoaches([]);
    }, authHeadingRef);
  }, [endSession, runViewTransition]);

  const handleStart = useCallback(
    (config) => {
      startSession(config);
      requestAnimationFrame(() => {
        sessionHeadingRef.current?.focus({ preventScroll: true });
      });
    },
    [startSession]
  );

  const handleEnd = useCallback(() => {
    runViewTransition(() => {
      endSession();
    }, setupHeadingRef);
  }, [endSession, runViewTransition]);

  const isAdmin = user?.role === "admin";
  const effectiveNavTab = !isAdmin && navTab === "status" ? "studio" : navTab;
  const handleSelectTab = useCallback(
    (nextTab) => {
      if (!isAdmin && nextTab === "status") return;
      setNavTab(nextTab);
    },
    [isAdmin]
  );

  const isInSession = Boolean(user) && (status === "connecting" || status === "connected");
  const workersReady = health ? Boolean(health.stt_worker && health.tts_worker) : null;

  if (!authChecked) {
    return <PageLoader />;
  }

  return (
    <div className="min-h-screen" data-theme={theme}>
      {!user ? (
        <AuthScreen
          onAuthenticated={handleAuthenticated}
          headingRef={authHeadingRef}
          authMessage={authMessage}
        />
      ) : !isInSession ? (
        <Layout
          showSidebar={true}
          user={user}
          navTab={effectiveNavTab}
          onSelectTab={handleSelectTab}
          conversationCount={conversations.length}
          workersReady={workersReady}
          isInSession={false}
          onOpenArch={() => setArchOpen(true)}
          onLogout={handleLogout}
        >
          <SetupScreen
            user={user}
            navTab={effectiveNavTab}
            onSelectTab={handleSelectTab}
            coaches={coaches}
            onCoachesChange={setCoaches}
            conversations={conversations}
            onConversationsChange={setConversations}
            health={health}
            healthError={healthError}
            onStart={handleStart}
            onOpenArch={() => setArchOpen(true)}
            headingRef={setupHeadingRef}
            error={error}
            onDismissError={clearError}
          />
        </Layout>
      ) : (
        <Layout
          showSidebar={false}
          user={user}
          navTab={effectiveNavTab}
          onSelectTab={handleSelectTab}
          conversationCount={conversations.length}
          workersReady={workersReady}
          isInSession={true}
          onOpenArch={() => setArchOpen(true)}
          onLogout={handleLogout}
        >
          <SessionScreen
            user={user}
            status={status}
            pipeline={pipeline}
            messages={messages}
            currentAiText={currentAiText}
            analyserRef={analyserRef}
            isMuted={isMuted}
            micAvailable={micAvailable}
            micIssue={micIssue}
            error={error}
            captureEngine={captureEngine}
            vadStateBytes={vadStateBytes}
            autoBargeIn={autoBargeIn}
            turnHistory={turnHistory}
            adaptiveJitterMs={adaptiveJitterMs}
            activeConversationId={activeConversationId}
            sessionConfig={sessionConfig}
            onToggleMute={toggleMute}
            onRetryMic={retryMicrophone}
            onInterrupt={interruptTurn}
            onToggleAutoBargeIn={setAutoBargeIn}
            onSendText={sendTextMessage}
            onDismissError={clearError}
            onEnd={handleEnd}
            headingRef={sessionHeadingRef}
          />
        </Layout>
      )}

      <ArchitectureModal
        open={archOpen && isAdmin}
        onClose={() => setArchOpen(false)}
        health={health}
      />

      <Toaster position="top-center" />
    </div>
  );
}
