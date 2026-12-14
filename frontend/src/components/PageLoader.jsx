import { LoaderIcon } from "lucide-react";
import { useThemeStore } from "../store/useThemeStore";

export default function PageLoader({ label = "Verifying Gateway Session..." }) {
  const { theme } = useThemeStore();
  return (
    <div
      className="min-h-screen flex flex-col items-center justify-center gap-3 bg-base-100 text-base-content"
      data-theme={theme}
    >
      <LoaderIcon className="animate-spin size-10 text-primary" />
      <p className="text-sm font-mono opacity-70">{label}</p>
    </div>
  );
}
