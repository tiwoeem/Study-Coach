import Sidebar from "./Sidebar";
import Navbar from "./Navbar";

export default function Layout({
  children,
  showSidebar = false,
  user,
  navTab,
  onSelectTab,
  conversationCount,
  workersReady,
  isInSession = false,
  onOpenArch,
  onLogout,
}) {
  return (
    <div className="min-h-screen bg-base-100 text-base-content">
      <div className="flex min-h-screen">
        {showSidebar && (
          <Sidebar
            user={user}
            navTab={navTab}
            onSelectTab={onSelectTab}
            conversationCount={conversationCount}
            workersReady={workersReady}
          />
        )}

        <div className="flex-1 flex flex-col min-w-0">
          <Navbar
            user={user}
            showSidebar={showSidebar}
            isInSession={isInSession}
            navTab={navTab}
            onSelectTab={onSelectTab}
            onOpenArch={onOpenArch}
            onLogout={onLogout}
            workersReady={workersReady}
          />

          <main className="flex-1 overflow-y-auto">{children}</main>
        </div>
      </div>
    </div>
  );
}
