import { useQuery } from "@tanstack/react-query";
import {
  History,
  Layers,
  MessageSquare,
  RefreshCw,
  ScrollText,
  Wrench,
} from "lucide-react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { governanceApi } from "@/api/governance";
import { formatApiError } from "@/api/client";
import { cn } from "@/lib/utils";

const PRIMARY_NAV = [
  { to: "/governance", label: "MCP 导入治理", icon: Layers },
  { to: "/chat", label: "对话测试台", icon: MessageSquare },
];

const OPS_NAV = [
  { to: "/tools", label: "服务与工具", icon: Wrench },
  { to: "/snapshots", label: "版本记录", icon: History },
  { to: "/logs", label: "运行日志", icon: ScrollText },
];

const ROUTE_TITLES: Record<string, string> = {
  "/governance": "MCP 导入治理",
  "/chat": "对话测试台",
  "/tools": "服务与工具",
  "/snapshots": "版本记录",
  "/logs": "运行日志",
};

export function AppShell() {
  const location = useLocation();
  const pageTitle = ROUTE_TITLES[location.pathname] ?? "MCP 导入治理";

  const statusQuery = useQuery({
    queryKey: ["system-status"],
    queryFn: governanceApi.getSystemStatus,
    refetchInterval: 15_000,
    retry: 1,
  });

  const sys = statusQuery.data;
  const allHealthy = Boolean(
    sys && sys.dependencies.postgres && sys.dependencies.redis && sys.dependencies.gateway,
  );
  const errorEntries = sys ? Object.entries(sys.errors || {}) : [];
  const statusTooltip = sys
    ? `PG: ${sys.dependencies.postgres ? "正常" : sys.errors?.postgres ?? "异常"} | Redis: ${
        sys.dependencies.redis ? "正常" : sys.errors?.redis ?? "异常"
      } | Gateway: ${sys.dependencies.gateway ? "正常" : sys.errors?.gateway ?? "异常"}`
    : undefined;

  return (
    <div className="flex min-h-screen bg-white text-[#1F1E1C]">
      {/* 左侧 5 栏导航（简洁无冗余） */}
      <aside className="sticky top-0 flex h-screen w-52 shrink-0 flex-col border-r border-[#EBE7DF] bg-[#F6F4EF] px-3 py-5">
        <div className="px-2.5 pb-6">
          <div className="text-[17px] font-semibold tracking-tight text-[#1F1E1C]">
            MCP 管理平台
          </div>
        </div>

        <nav className="flex flex-1 flex-col gap-0.5">
          {PRIMARY_NAV.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                className={({ isActive }) =>
                  cn(
                    "flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[13.5px] font-medium transition-colors",
                    isActive
                      ? "bg-[#EFE5DC] text-[#A24621]"
                      : "text-[#4D4942] hover:bg-[#ECE8DF] hover:text-[#1F1E1C]",
                  )
                }
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span>{item.label}</span>
              </NavLink>
            );
          })}

          <div className="my-3 h-px bg-[#E6E1D7]" />

          {OPS_NAV.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                className={({ isActive }) =>
                  cn(
                    "flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[13.5px] font-medium transition-colors",
                    isActive
                      ? "bg-[#EFE5DC] text-[#A24621]"
                      : "text-[#4D4942] hover:bg-[#ECE8DF] hover:text-[#1F1E1C]",
                  )
                }
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span>{item.label}</span>
              </NavLink>
            );
          })}
        </nav>
      </aside>

      {/* 右侧主画布 */}
      <div className="flex min-w-0 flex-1 flex-col">
        {/* 极简顶栏 */}
        <header className="sticky top-0 z-30 flex h-12 items-center justify-between gap-4 border-b border-[#F0EDE6] bg-white/95 px-8 backdrop-blur-xs">
          <div className="flex shrink-0 items-center gap-2 whitespace-nowrap text-xs text-[#8A8479]">
            <span>工作区</span>
            <span>/</span>
            <span className="font-medium text-[#3D3A35]">{pageTitle}</span>
          </div>

          <div className="flex shrink-0 items-center gap-3 text-xs">
            {statusQuery.isError ? (
              <span
                title={formatApiError(statusQuery.error)}
                className="text-[#B9382C]"
              >
                后端连接异常
              </span>
            ) : sys ? (
              <>
                <span
                  title={statusTooltip}
                  className={cn(
                    "inline-flex items-center gap-1.5 whitespace-nowrap",
                    allHealthy ? "text-[#57524A]" : "text-[#B9382C]",
                  )}
                >
                  <span
                    className={cn(
                      "h-1.5 w-1.5 rounded-full",
                      allHealthy ? "bg-[#229659]" : "bg-[#C93B2F]",
                    )}
                  />
                  <span>{allHealthy ? "服务正常" : "依赖异常"}</span>
                </span>
                <span className="text-[#E0DBD0]">|</span>
                <span className="inline-flex items-center gap-1.5 whitespace-nowrap font-mono text-[#4D4942]">
                  线上 {sys.active_index_version ?? "—"}
                </span>
              </>
            ) : (
              <span className="text-[#969086]">加载中...</span>
            )}

            <button
              type="button"
              onClick={() => statusQuery.refetch()}
              title="刷新状态"
              className="rounded-md p-1 text-[#8A8479] hover:bg-[#F5F3EE] hover:text-[#1F1E1C] cursor-pointer"
            >
              <RefreshCw className={cn("h-3.5 w-3.5", statusQuery.isFetching && "animate-spin")} />
            </button>
          </div>
        </header>

        {errorEntries.length > 0 && (
          <div className="border-b border-[#F0C8C3] bg-[#FDF0EE] px-8 py-2 text-xs text-[#9E2A21]">
            {errorEntries.map(([k, v]) => `${k}: ${v}`).join(" · ")}
          </div>
        )}

        <main className="mx-auto w-full max-w-[1360px] flex-1 px-8 py-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
