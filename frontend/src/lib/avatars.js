const AVATAR_PALETTES = [
  ["#0ea5e9", "#6366f1"],
  ["#10b981", "#059669"],
  ["#f59e0b", "#ea580c"],
  ["#ec4899", "#8b5cf6"],
  ["#14b8a6", "#2563eb"],
];

function hashSeed(str) {
  let h = 0;
  for (let i = 0; i < str.length; i += 1) {
    h = (h * 31 + str.charCodeAt(i)) >>> 0;
  }
  return h;
}

export function getUserAvatar(name = "User") {
  const clean = (name || "U").trim();
  const idx = hashSeed(clean) % AVATAR_PALETTES.length;
  const [c1, c2] = AVATAR_PALETTES[idx];

  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 80"><defs><linearGradient id="g" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="${c1}"/><stop offset="100%" stop-color="${c2}"/></linearGradient><clipPath id="c"><circle cx="40" cy="40" r="40"/></clipPath></defs><circle cx="40" cy="40" r="40" fill="url(#g)"/><g clip-path="url(#c)" fill="#ffffff" fill-opacity="0.9"><circle cx="40" cy="30" r="13"/><path d="M16 74c0-13.5 10.7-24 24-24s24 10.5 24 24"/></g></svg>`;

  return `data:image/svg+xml;utf8,${encodeURIComponent(svg)}`;
}
