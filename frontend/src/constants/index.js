export const THEMES = [
  {
    name: "light",
    label: "Light",
    colors: ["#ffffff", "#5a67d8", "#8b5cf6", "#1a202c"],
  },
  {
    name: "dark",
    label: "Dark",
    colors: ["#1f2937", "#8b5cf6", "#ec4899", "#1a202c"],
  },
  {
    name: "cupcake",
    label: "Cupcake",
    colors: ["#f5f5f4", "#65c3c8", "#ef9fbc", "#291334"],
  },
  {
    name: "forest",
    label: "Forest",
    colors: ["#1f1d1d", "#3ebc96", "#70c217", "#e2e8f0"],
  },
  {
    name: "bumblebee",
    label: "Bumblebee",
    colors: ["#ffffff", "#f8e36f", "#f0d50c", "#1c1917"],
  },
  {
    name: "emerald",
    label: "Emerald",
    colors: ["#ffffff", "#66cc8a", "#3b82f6", "#1e3a8a"],
  },
  {
    name: "corporate",
    label: "Corporate",
    colors: ["#ffffff", "#4b6bfb", "#7b92b2", "#1d232a"],
  },
  {
    name: "synthwave",
    label: "Synthwave",
    colors: ["#2d1b69", "#e779c1", "#58c7f3", "#f8f8f2"],
  },
  {
    name: "retro",
    label: "Retro",
    colors: ["#e4d8b4", "#ea6962", "#6aaa64", "#282425"],
  },
  {
    name: "cyberpunk",
    label: "Cyberpunk",
    colors: ["#ffee00", "#ff7598", "#75d1f0", "#1a103d"],
  },
  {
    name: "valentine",
    label: "Valentine",
    colors: ["#f0d6e8", "#e96d7b", "#a991f7", "#37243c"],
  },
  {
    name: "halloween",
    label: "Halloween",
    colors: ["#0d0d0d", "#ff7800", "#006400", "#ffffff"],
  },
  {
    name: "garden",
    label: "Garden",
    colors: ["#e9e7e7", "#ec4899", "#16a34a", "#374151"],
  },
  {
    name: "aqua",
    label: "Aqua",
    colors: ["#193549", "#4cd4e3", "#9059ff", "#f8d766"],
  },
  {
    name: "lofi",
    label: "Lofi",
    colors: ["#0f0f0f", "#1a1919", "#232323", "#2c2c2c"],
  },
  {
    name: "pastel",
    label: "Pastel",
    colors: ["#f7f3f5", "#d1c1d7", "#a1e3d8", "#4a98f1"],
  },
  {
    name: "fantasy",
    label: "Fantasy",
    colors: ["#ffe7d6", "#a21caf", "#3b82f6", "#f59e0b"],
  },
  {
    name: "wireframe",
    label: "Wireframe",
    colors: ["#e6e6e6", "#b3b3b3", "#b3b3b3", "#888888"],
  },
  {
    name: "black",
    label: "Black",
    colors: ["#000000", "#191919", "#313131", "#4a4a4a"],
  },
  {
    name: "luxury",
    label: "Luxury",
    colors: ["#171618", "#1e293b", "#94589c", "#d4a85a"],
  },
  {
    name: "dracula",
    label: "Dracula",
    colors: ["#282a36", "#ff79c6", "#bd93f9", "#f8f8f2"],
  },
  {
    name: "cmyk",
    label: "CMYK",
    colors: ["#f0f0f0", "#0891b2", "#ec4899", "#facc15"],
  },
  {
    name: "autumn",
    label: "Autumn",
    colors: ["#f2f2f2", "#8c1f11", "#f28c18", "#6f4930"],
  },
  {
    name: "business",
    label: "Business",
    colors: ["#f5f5f5", "#1e40af", "#3b82f6", "#f97316"],
  },
  {
    name: "acid",
    label: "Acid",
    colors: ["#110e0e", "#ff00f2", "#ff7a00", "#99ff01"],
  },
  {
    name: "lemonade",
    label: "Lemonade",
    colors: ["#ffffff", "#67e8f9", "#f5d742", "#2c3333"],
  },
  {
    name: "night",
    label: "Night",
    colors: ["#0f172a", "#38bdf8", "#818cf8", "#e2e8f0"],
  },
  {
    name: "coffee",
    label: "Coffee",
    colors: ["#20161f", "#dd9866", "#497174", "#eeeeee"],
  },
  {
    name: "winter",
    label: "Winter",
    colors: ["#ffffff", "#0284c7", "#d946ef", "#0f172a"],
  },
  {
    name: "dim",
    label: "Dim",
    colors: ["#1c1c27", "#10b981", "#ff5a5f", "#0f172a"],
  },
  {
    name: "nord",
    label: "Nord",
    colors: ["#eceff4", "#5e81ac", "#81a1c1", "#3b4252"],
  },
  {
    name: "sunset",
    label: "Sunset",
    colors: ["#1e293b", "#f5734c", "#ec4899", "#ffffff"],
  },
];

export const COACH_MODES = [
  {
    id: "interview",
    label: "Placement Interviewer",
    badge: "SYSTEMS GRILL",
    focus: "Trade-offs & Security",
    desc: "Probes architectural trade-offs, memory footprint, concurrency & security like a senior panel.",
  },
  {
    id: "socratic",
    label: "Socratic Study Coach",
    badge: "GUIDED",
    focus: "Active Recall",
    desc: "Guides you to the answer step-by-step with crisp follow-up questions instead of spoiling it.",
  },
  {
    id: "concept",
    label: "First-Principles Mentor",
    badge: "CONCEPTUAL",
    focus: "Deep Intuition",
    desc: "Breaks down dense OS, networking, and ML concepts using clear real-world analogies.",
  },
  {
    id: "quiz",
    label: "Rapid-Fire Oral Drill",
    badge: "TIMED DRILL",
    focus: "Fast Recall",
    desc: "Fast technical verification with instant one-line feedback and the next sharp prompt.",
  },
];

export const KOKORO_VOICES = [
  { id: "af_heart", label: "Heart", region: "US", gender: "Female", style: "Warm · Clear" },
  { id: "af_bella", label: "Bella", region: "US", gender: "Female", style: "Crisp · Studio" },
  { id: "af_sarah", label: "Sarah", region: "US", gender: "Female", style: "Calm · Measured" },
  { id: "am_fenrir", label: "Fenrir", region: "US", gender: "Male", style: "Focused · Deep" },
  { id: "am_michael", label: "Michael", region: "US", gender: "Male", style: "Natural · Direct" },
  { id: "bf_emma", label: "Emma", region: "UK", gender: "Female", style: "Articulate" },
  { id: "bm_george", label: "George", region: "UK", gender: "Male", style: "Authoritative" },
];

export const STT_MODELS = [
  { id: "tiny.en", label: "Tiny (EN)", params: "39M", speed: "Ultra Fast" },
  { id: "base.en", label: "Base (EN)", params: "74M", speed: "Very Fast" },
  { id: "small.en", label: "Small (EN)", params: "244M", speed: "Balanced" },
  { id: "medium.en", label: "Medium (EN)", params: "769M", speed: "Accurate" },
  { id: "distil-large-v3", label: "Distil Large v3", params: "756M", speed: "High Accuracy" },
  { id: "large-v3", label: "Large v3", params: "1.5B", speed: "Max Accuracy" },
];

export const CODECS = [
  { id: "pcm16", label: "PCM-16 Studio", rate: "640 kbps", desc: "Uncompressed 16kHz / 24kHz PCM" },
  { id: "mulaw8", label: "G.711 μ-law", rate: "320 kbps", desc: "2× wire compression · low bandwidth" },
];

export const STARTER_PROMPTS_BY_MODE = {
  interview: [
    "Grill me on why shared ONNX VAD beats copy.deepcopy",
    "Ask me about CANCEL frames and deadlines in ZeroMQ",
    "Challenge my 15m JWT refresh rotation & CSRF defense",
  ],
  socratic: [
    "Quiz me on virtual memory page faults",
    "Walk me through consistent hashing step by step",
    "Explain CAP theorem trade-offs with an example",
  ],
  concept: [
    "Explain why an anti-aliasing FIR filter prevents STT noise",
    "How does Curve25519 key exchange work conceptually?",
    "Why does an adaptive EWMA jitter buffer smooth playback?",
  ],
  quiz: [
    "Start a 5-question OS concurrency rapid-fire drill",
    "Test me on database isolation levels and anomalies",
    "Drill me on TCP congestion control vs flow control",
  ],
};
