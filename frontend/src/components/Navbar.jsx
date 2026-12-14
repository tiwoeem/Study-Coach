import {
  ActivityIcon,
  AudioWaveform,
  LayersIcon,
  LogOutIcon,
} from "lucide-react";
import ThemeSelector from "./ThemeSelector";
import { getUserAvatar } from "../lib/avatars";

export default function Navbar({
  user,
  showSidebar = true,
  isInSession = false,
  navTab,
  onSelectTab,
  onOpenArch,
  onLogout,
  workersReady = null,
}) {
  const isAdmin = user?.role === "admin";

  const mobileTabs = [
    { id: "studio", label: "Studio" },
    { id: "history", label: "Saved" },
    { id: "settings", label: "Settings" },
    ...(isAdmin ? [{ id: "status", label: "Status" }] : []),
  ];

  return (
    <nav className="bg-base-200 border-b border-base-300 sticky top-0 z-30 h-16 flex items-center shrink-0">
      <div className="w-full px-4 sm:px-6">
        <div className="flex items-center justify-between w-full gap-2">
          <div className={`flex items-center gap-2.5 ${showSidebar ? "lg:hidden" : ""}`}>
            <AudioWaveform className="size-8 text-primary shrink-0" />
            <span className="text-xl sm:text-2xl font-bold font-mono bg-clip-text text-transparent bg-gradient-to-r from-primary to-secondary tracking-wider">
              StudyCoach
            </span>
          </div>

          {!isInSession && showSidebar && (
            <div className="flex lg:hidden items-center gap-1">
              {mobileTabs.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => onSelectTab?.(t.id)}
                  className={`btn btn-xs ${navTab === t.id ? "btn-primary" : "btn-ghost"}`}
                >
                  {t.label}
                </button>
              ))}
            </div>
          )}

          <div className="flex items-center gap-2 sm:gap-3 ml-auto">
            {isAdmin && workersReady !== null && (
              <span
                className={`hidden md:inline-flex badge badge-sm gap-1.5 ${
                  workersReady ? "badge-success badge-outline" : "badge-warning badge-outline"
                }`}
              >
                <span
                  className={`size-1.5 rounded-full ${
                    workersReady ? "bg-success" : "bg-warning"
                  }`}
                />
                {workersReady ? "Workers Online" : "Worker Offline"}
              </span>
            )}

            {isAdmin && (
              <button
                type="button"
                onClick={onOpenArch}
                className="btn btn-ghost btn-sm gap-1.5 normal-case"
                title="Inspect System Design Specification"
              >
                <LayersIcon className="size-4 text-base-content opacity-75" />
                <span className="hidden sm:inline">Architecture</span>
              </button>
            )}

            {isAdmin && (
              <a
                href="/dashboard"
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-ghost btn-sm gap-1.5 normal-case"
                title="Open Prometheus Telemetry Dashboard"
              >
                <ActivityIcon className="size-4 text-primary" />
                <span className="hidden sm:inline">Telemetry</span>
              </a>
            )}

            <ThemeSelector />

            <div className="avatar hidden sm:inline-flex" title={`${user?.name} (${user?.role})`}>
              <div className="w-9 rounded-full">
                <img src={getUserAvatar(user?.name)} alt={user?.name || "User Avatar"} />
              </div>
            </div>

            <button
              type="button"
              className="btn btn-ghost btn-circle"
              onClick={onLogout}
              aria-label="Sign out"
              title="Sign out"
            >
              <LogOutIcon className="h-5 w-5 text-base-content opacity-75" />
            </button>
          </div>
        </div>
      </div>
    </nav>
  );
}
