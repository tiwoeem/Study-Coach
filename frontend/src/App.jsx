import './index.css';
import SetupScreen from './components/SetupScreen';
import SessionScreen from './components/SessionScreen';
import useAudioSession from './hooks/useAudioSession';

function App() {
  const {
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
  } = useAudioSession();

  const isInSession = status === 'connecting' || status === 'connected';

  const handleStart = (voice, model) => {
    startSession(voice, model);
  };

  const handleEnd = () => {
    endSession();
  };

  if (!isInSession) {
    return (
      <SetupScreen
        onStart={handleStart}
        error={error}
        onDismissError={clearError}
      />
    );
  }

  return (
    <SessionScreen
      status={status}
      pipeline={pipeline}
      messages={messages}
      currentAiText={currentAiText}
      analyserRef={analyserRef}
      isMuted={isMuted}
      micAvailable={micAvailable}
      error={error}
      sessionConfig={sessionConfig}
      onToggleMute={toggleMute}
      onSendText={sendTextMessage}
      onDismissError={clearError}
      onEnd={handleEnd}
    />
  );
}

export default App;
