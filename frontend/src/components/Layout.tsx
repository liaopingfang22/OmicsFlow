import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useAuth } from "@/hooks";
import {
  Activity,
  BarChart3,
  Cpu,
  Database,
  GitBranch,
  Globe,
  Layers,
  LogOut,
  Sparkles,
  Users,
} from "lucide-react";

/**
 * Navigation is grouped by what the user is doing rather than listed flat.
 * Nine equal-weight items gave no hint about where to start; the groups make
 * the workflow (submit -> run -> read) legible at a glance.
 */
const groups = [
  {
    label: "分析",
    items: [
      { path: "/", label: "总览", icon: Activity },
      { path: "/pipelines", label: "分析管线", icon: GitBranch },
      { path: "/tasks", label: "运行任务", icon: Layers },
      { path: "/results", label: "结果查看", icon: BarChart3 },
    ],
  },
  {
    label: "数据",
    items: [
      { path: "/datasets", label: "数据集", icon: Database },
      { path: "/sequencers", label: "测序仪", icon: Cpu },
      { path: "/data-browser", label: "公共数据", icon: Globe },
    ],
  },
  {
    label: "智能",
    items: [{ path: "/ai-chat", label: "AI 助手", icon: Sparkles }],
  },
  {
    label: "管理",
    items: [{ path: "/users", label: "用户", icon: Users }],
  },
];

function NavItem({ path, label, icon: Icon }: { path: string; label: string; icon: typeof Activity }) {
  return (
    <NavLink
      to={path}
      end={path === "/"}
      className={({ isActive }) =>
        [
          "group flex items-center gap-3 rounded-lg px-3 py-2 text-sm transition-colors",
          isActive
            ? "bg-primary-600 text-white shadow-sm"
            : "text-slate-300 hover:bg-slate-800 hover:text-white",
        ].join(" ")
      }
    >
      {({ isActive }) => (
        <>
          <Icon size={17} className={isActive ? "text-white" : "text-slate-400 group-hover:text-white"} />
          <span className="truncate">{label}</span>
        </>
      )}
    </NavLink>
  );
}

export default function Layout() {
  const { user, logout } = useAuth();
  const location = useLocation();

  const current =
    groups.flatMap((g) => g.items).find((i) => i.path === location.pathname)?.label ?? "";

  return (
    <div className="min-h-screen flex bg-surface-muted">
      <aside className="w-60 shrink-0 bg-slate-900 text-white flex flex-col">
        <div className="px-5 py-5 border-b border-slate-800">
          <div className="flex items-center gap-2.5">
            <div className="h-8 w-8 rounded-lg bg-primary-600 grid place-items-center shrink-0">
              <GitBranch size={17} />
            </div>
            <div className="min-w-0">
              <h1 className="text-sm font-semibold leading-tight truncate">OmicsFlow</h1>
              <p className="text-[11px] text-slate-400 leading-tight">组学分析平台</p>
            </div>
          </div>
        </div>

        <nav className="flex-1 overflow-y-auto px-3 py-4 space-y-5">
          {groups.map((group) => (
            <div key={group.label}>
              <p className="px-3 mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                {group.label}
              </p>
              <div className="space-y-1">
                {group.items.map((item) => (
                  <NavItem key={item.path} {...item} />
                ))}
              </div>
            </div>
          ))}
        </nav>

        <div className="px-4 py-3 border-t border-slate-800">
          <div className="flex items-center gap-2.5">
            <div className="h-8 w-8 rounded-full bg-slate-700 grid place-items-center text-xs font-medium shrink-0">
              {(user?.username ?? "?").slice(0, 1).toUpperCase()}
            </div>
            <div className="min-w-0 flex-1">
              <p className="text-xs font-medium truncate">{user?.username ?? "未登录"}</p>
              <p className="text-[11px] text-slate-400 truncate">{user?.email ?? "—"}</p>
            </div>
            <button
              onClick={logout}
              className="p-1.5 rounded-md text-slate-400 hover:bg-slate-800 hover:text-white transition-colors"
              title="退出登录"
              aria-label="退出登录"
            >
              <LogOut size={16} />
            </button>
          </div>
        </div>
      </aside>

      <div className="flex-1 min-w-0 flex flex-col">
        <header className="h-14 shrink-0 bg-surface border-b border-surface-border flex items-center px-6 gap-3">
          <h2 className="text-sm font-semibold text-ink">{current}</h2>
          <div className="flex-1" />
          <span className="badge bg-emerald-50 text-emerald-700">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
            本地模式
          </span>
        </header>

        <main className="flex-1 min-w-0 overflow-auto p-6">
          <div className="max-w-[1400px] mx-auto">
            <Outlet />
          </div>
        </main>
      </div>
    </div>
  );
}
