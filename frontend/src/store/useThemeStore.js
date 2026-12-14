import { create } from "zustand";

const STORAGE_KEY = "voiceai-theme";

function applyThemeAttr(theme) {
  if (typeof document !== "undefined") {
    document.documentElement.setAttribute("data-theme", theme);
  }
}

const initialTheme =
  (typeof localStorage !== "undefined" && localStorage.getItem(STORAGE_KEY)) || "coffee";
applyThemeAttr(initialTheme);

export const useThemeStore = create((set) => ({
  theme: initialTheme,
  setTheme: (theme) => {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem(STORAGE_KEY, theme);
    }
    applyThemeAttr(theme);
    set({ theme });
  },
}));
