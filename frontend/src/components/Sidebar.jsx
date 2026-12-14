import { ActivityIcon, AudioWaveform, HistoryIcon, HomeIcon, SettingsIcon } from "lucide-react";
import { getUserAvatar } from "../lib/avatars";

export default function Sidebar({
  user,
  navTab,
  onSelectTab,
  conversationCount = 0,
  workersReady = null,
}) {
  const isAdmin = user?.role === "admin";
  const statusDotClass =
    workersReady === true
      ? "bg-success"
      : workersReady === false
        ? "bg-warning"
        : "bg-base-content/30";

  return (
    <aside className="w-64 bg-base-200 border-r border-base-300 hidden lg:flex flex-col h-screen sticky top-0 shrink-0">
      <div className="p-5 border-b border-base-300">
        <button
          type="button"
          onClick={() => onSelectTab?.("studio")}
          className="flex items-center gap-2.5 text-left"
        >
          <AudioWaveform className="size-9 text-primary shrink-0" />
          <span className="text-2xl font-bold font-mono bg-clip-text text-transparent bg-gradient-to-r from-primary to-secondary tracking-wider">
            StudyCoach
          </span>
        </button>
      </div>

      <nav className="flex-1 p-4 space-y-1" aria-label="Workspace navigation">
        <button
          type="button"
          onClick={() => onSelectTab?.("studio")}
          className={`btn btn-ghost justify-start w-full gap-3 px-3 normal-case ${
            navTab === "studio" ? "btn-active" : ""
          }`}
        >
          <HomeIcon className="size-5 text-base-content opacity-70" />
          <span>Coach Studio</span>
        </button>

        <button
          type="button"
          onClick={() => onSelectTab?.("history")}
          className={`btn btn-ghost justify-start w-full gap-3 px-3 normal-case ${
            navTab === "history" ? "btn-active" : ""
          }`}
        >
          <HistoryIcon className="size-5 text-base-content opacity-70" />
          <span>Saved Sessions</span>
          {conversationCount > 0 && (
            <span className="badge badge-sm badge-primary ml-auto">{conversationCount}</span>
          )}
        </button>

        <button
          type="button"
          onClick={() => onSelectTab?.("settings")}
          className={`btn btn-ghost justify-start w-full gap-3 px-3 normal-case ${
            navTab === "settings" ? "btn-active" : ""
          }`}
        >
          <SettingsIcon className="size-5 text-base-content opacity-70" />
          <span>Settings</span>
        </button>

        {isAdmin && (
          <button
            type="button"
            onClick={() => onSelectTab?.("status")}
            className={`btn btn-ghost justify-start w-full gap-3 px-3 normal-case ${
              navTab === "status" ? "btn-active" : ""
            }`}
          >
            <ActivityIcon className="size-5 text-base-content opacity-70" />
            <span>System Status</span>
            <span className={`size-2 rounded-full ml-auto ${statusDotClass}`} />
          </button>
        )}
      </nav>

      <div className="p-4 border-t border-base-300 mt-auto">
        <div className="flex items-center gap-3">
          <div className="avatar">
            <div className="w-10 rounded-full ring ring-primary/30 ring-offset-base-200 ring-offset-1">
              <img src={getUserAvatar(user?.name)} alt={user?.name || "User Avatar"} />
            </div>
          </div>
          <div className="flex-1 min-w-0">
            <p className="font-semibold text-sm truncate">{user?.name}</p>
            <div className="flex items-center gap-1.5 mt-0.5">
              <span className="text-xs text-success flex items-center gap-1">
                <span className="size-2 rounded-full bg-success inline-block" />
                Online
              </span>
              <span className="badge badge-outline badge-xs uppercase font-mono">
                {user?.role || "student"}
              </span>
            </div>
          </div>
        </div>
      </div>
    </aside>
  );
}
