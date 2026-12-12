import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Edit3, Eye, Plus, RefreshCw, Search, Server, ShieldAlert, Trash2 } from "lucide-react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { governanceApi, type MCPServer } from "@/api/governance";
import { formatApiError } from "@/api/client";
import { formatDateTime, formatSnapshotLabel } from "@/lib/utils";
import { DiffViewer } from "@/components/DiffViewer";
import { ErrorAlert } from "@/components/ErrorAlert";
import { JsonBlock } from "@/components/JsonBlock";
import { ServerFormDialog } from "@/components/ServerFormDialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  SheetContent,
} from "@/components/ui/dialog";
import { Input, NativeSelect } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";

export function ToolsPage() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  const [serverFilter, setServerFilter] = useState("");
  const [categoryFilter, setCategoryFilter] = useState("");
  const [approvalFilter, setApprovalFilter] = useState<"" | "true" | "false">("");
  const [enabledFilter, setEnabledFilter] = useState<"" | "true" | "false">("");
  const [keyword, setKeyword] = useState("");
  const indexVersion = searchParams.get("index_version") ?? "";

  const [serverDialogOpen, setServerDialogOpen] = useState(false);
  const [editingServer, setEditingServer] = useState<MCPServer | null>(null);
  const [selectedToolName, setSelectedToolName] = useState<string | null>(null);

  const serversQuery = useQuery({
    queryKey: ["servers"],
    queryFn: governanceApi.getServers,
  });

  const snapshotsQuery = useQuery({
    queryKey: ["snapshots"],
    queryFn: governanceApi.listSnapshots,
  });

  const toolsQuery = useQuery({
    queryKey: [
      "tools",
      {
        serverFilter,
        categoryFilter,
        approvalFilter,
        enabledFilter,
        keyword: keyword.trim(),
        indexVersion,
      },
    ],
    queryFn: () =>
      governanceApi.listTools({
        server_name: serverFilter || undefined,
        category: categoryFilter || undefined,
        require_approval:
          approvalFilter === "" ? undefined : approvalFilter === "true",
        is_enabled: enabledFilter === "" ? undefined : enabledFilter === "true",
        search: keyword.trim() || undefined,
        index_version: indexVersion || undefined,
      }),
  });

  const detailQuery = useQuery({
    queryKey: ["tool-detail", selectedToolName, indexVersion],
    queryFn: () => governanceApi.getToolDetail(selectedToolName!, indexVersion || undefined),
    enabled: Boolean(selectedToolName),
  });

  const toggleMutation = useMutation({
    mutationFn: ({ toolName, enabled }: { toolName: string; enabled: boolean }) =>
      governanceApi.toggleTool(toolName, enabled),
    onSuccess: (res) => {
      toast.success(
        `工具 ${res.tool_name} 已${res.is_enabled ? "启用" : "停用"} (reg:${res.registry_version})`,
      );
      qc.invalidateQueries({ queryKey: ["tools"] });
      qc.invalidateQueries({ queryKey: ["tool-detail", res.tool_name] });
      qc.invalidateQueries({ queryKey: ["system-status"] });
    },
    onError: (err) => toast.error(formatApiError(err)),
  });

  const approvalMutation = useMutation({
    mutationFn: ({
      toolName,
      requireApproval,
    }: {
      toolName: string;
      requireApproval: boolean;
    }) => governanceApi.setToolApproval(toolName, requireApproval),
    onSuccess: (res) => {
      toast.success(
        `工具 ${res.tool_name} 人工审批已设为「${res.require_approval ? "需审批" : "免审批"}」(reg:${res.registry_version})`,
      );
      qc.invalidateQueries({ queryKey: ["tools"] });
      qc.invalidateQueries({ queryKey: ["tool-detail", res.tool_name] });
      qc.invalidateQueries({ queryKey: ["system-status"] });
    },
    onError: (err) => toast.error(formatApiError(err)),
  });

  const deleteServerMutation = useMutation({
    mutationFn: (serverName: string) => governanceApi.deleteServer(serverName),
    onSuccess: (res) => {
      toast.success(`已注销服务 ${res.server_name}`);
      qc.invalidateQueries({ queryKey: ["servers"] });
      qc.invalidateQueries({ queryKey: ["tools"] });
    },
    onError: (err) => toast.error(formatApiError(err)),
  });

  const tools = toolsQuery.data?.tools ?? [];
  const categories = useMemo(() => {
    const set = new Set<string>();
    for (const t of tools) if (t.category) set.add(t.category);
    if (categoryFilter) set.add(categoryFilter);
    return Array.from(set).sort();
  }, [tools, categoryFilter]);

  const isViewingSnapshot = Boolean(indexVersion);
  const setIndexVersionParam = (ver: string) => {
    const next = new URLSearchParams(searchParams);
    if (ver) next.set("index_version", ver);
    else next.delete("index_version");
    setSearchParams(next);
  };

  return (
    <div className="space-y-6">
      {/* 标题栏 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <h1 className="text-2xl font-semibold tracking-tight text-[#1F1E1C]">
            服务与工具
          </h1>
          <Badge variant="neutral" className="font-mono">
            共 {toolsQuery.data?.count ?? 0} 个工具
          </Badge>
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => {
              serversQuery.refetch();
              toolsQuery.refetch();
            }}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={() => {
              setEditingServer(null);
              setServerDialogOpen(true);
            }}
          >
            <Plus className="h-3.5 w-3.5" />
            注册新服务
          </Button>
        </div>
      </div>

      {/* 下游 MCP 服务注册表 */}
      <section className="rounded-xl border border-[#E8E5DF] bg-white p-5 space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Server className="h-4 w-4 text-[#B4532A]" />
            <h2 className="text-sm font-semibold">
              已注册下游 MCP 服务 ({serversQuery.data?.count ?? 0})
            </h2>
          </div>
          {serversQuery.data && (
            <span className="font-mono text-[11px] text-[#7A746A]">
              active={serversQuery.data.active_index_version} · reg={serversQuery.data.registry_version}
            </span>
          )}
        </div>

        {serversQuery.error && <ErrorAlert error={serversQuery.error} title="加载服务列表失败" />}

        <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2 lg:grid-cols-3">
          {(serversQuery.data?.servers ?? []).map((srv) => (
            <div
              key={srv.server_name}
              className="flex flex-col justify-between rounded-lg border border-[#EAE6DF] bg-[#FAF8F4] p-3.5 text-xs"
            >
              <div>
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate font-mono text-sm font-semibold text-[#1F1E1C]">
                    {srv.server_name}
                  </span>
                  <div className="flex items-center gap-0.5">
                    <button
                      type="button"
                      onClick={() =>
                        navigate(`/governance?server=${encodeURIComponent(srv.server_name)}`)
                      }
                      className="rounded p-1 text-[#7A746A] hover:bg-[#EFEBE3] hover:text-[#1F1E1C] cursor-pointer"
                      title="同步更新工具"
                    >
                      <RefreshCw className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setEditingServer(srv);
                        setServerDialogOpen(true);
                      }}
                      className="rounded p-1 text-[#7A746A] hover:bg-[#EFEBE3] hover:text-[#1F1E1C] cursor-pointer"
                      title="编辑服务"
                    >
                      <Edit3 className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      disabled={deleteServerMutation.isPending}
                      onClick={() => deleteServerMutation.mutate(srv.server_name)}
                      className="rounded p-1 text-[#7A746A] hover:bg-[#FDF0EE] hover:text-[#B9382C] cursor-pointer"
                      title="注销服务"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
                {srv.display_name && (
                  <div className="mt-1 text-[#4D4942]">{srv.display_name}</div>
                )}
              </div>

              <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-[#EAE6DF] pt-2 font-mono text-[11px] text-[#7A746A]">
                <span className="truncate">{srv.url}</span>
                <span className={srv.is_enabled ? "text-[#1E7A4C]" : "text-[#B9382C]"}>
                  {srv.is_enabled ? "启用" : "禁用"}
                </span>
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* 工具多维筛选条（彻底移除 action，统一使用 require_approval） */}
      <section className="rounded-xl border border-[#E8E5DF] bg-white p-5 space-y-4">
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="relative min-w-56 flex-1 max-w-xs">
            <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-[#969086]" />
            <Input
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              placeholder="按工具名或描述搜索..."
              className="pl-8 text-xs"
            />
          </div>

          <NativeSelect
            value={serverFilter}
            onChange={(e) => setServerFilter(e.target.value)}
            className="text-xs font-mono"
          >
            <option value="">全部服务</option>
            {(serversQuery.data?.servers ?? []).map((s) => (
              <option key={s.server_name} value={s.server_name}>
                {s.server_name}
              </option>
            ))}
          </NativeSelect>

          <NativeSelect
            value={categoryFilter}
            onChange={(e) => setCategoryFilter(e.target.value)}
            className="text-xs font-mono"
          >
            <option value="">全部业务域</option>
            {categories.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </NativeSelect>

          <NativeSelect
            value={approvalFilter}
            onChange={(e) => setApprovalFilter(e.target.value as "" | "true" | "false")}
            className="text-xs"
          >
            <option value="">审批：全部</option>
            <option value="true">需人工审批</option>
            <option value="false">免审批</option>
          </NativeSelect>

          <NativeSelect
            value={enabledFilter}
            onChange={(e) => setEnabledFilter(e.target.value as "" | "true" | "false")}
            className="text-xs"
          >
            <option value="">状态：全部</option>
            <option value="true">已启用</option>
            <option value="false">已停用</option>
          </NativeSelect>

          <NativeSelect
            value={indexVersion}
            onChange={(e) => setIndexVersionParam(e.target.value)}
            className="text-xs font-mono"
          >
            <option value="">数据源：线上主表 (tool_registry)</option>
            {(snapshotsQuery.data?.snapshots ?? []).map((s) => (
              <option key={s.index_version} value={s.index_version}>
                快照：{formatSnapshotLabel(s)}
              </option>
            ))}
          </NativeSelect>
        </div>

        {isViewingSnapshot && (
          <div className="flex items-center justify-between rounded-lg border border-[#F1DBB7] bg-[#FEF6EA] px-3.5 py-2 text-xs text-[#94540F]">
            <span>
              当前正在查看历史/候选快照 <code className="font-mono font-semibold">{indexVersion}</code>（只读预览；快通道启停与审批开关仅对线上主表生效）。
            </span>
            <Button type="button" variant="outline" size="xs" onClick={() => setIndexVersionParam("")}>
              切回线上主表
            </Button>
          </div>
        )}

        {toolsQuery.error && <ErrorAlert error={toolsQuery.error} title="加载工具列表失败" />}

        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[#EAE6DF] text-[#7A746A]">
                <th className="py-2.5 pr-3 font-medium">工具名 / 来源</th>
                <th className="py-2.5 pr-3 font-medium">业务域</th>
                <th className="min-w-72 py-2.5 pr-3 font-medium">生效描述</th>
                <th className="py-2.5 pr-3 font-medium">角色 / Schema</th>
                <th className="w-28 py-2.5 pr-3 font-medium">人工审批</th>
                <th className="w-24 py-2.5 pr-3 font-medium">启停状态</th>
                <th className="w-16 py-2.5 text-right font-medium">详情</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#F0ECE5]">
              {toolsQuery.isLoading ? (
                <tr>
                  <td colSpan={7} className="py-12 text-center text-[#8C867B]">
                    正在加载工具清单...
                  </td>
                </tr>
              ) : tools.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-12 text-center text-[#8C867B]">
                    无匹配工具。
                  </td>
                </tr>
              ) : (
                tools.map((t) => (
                  <tr key={t.tool_name} className="hover:bg-[#FAF8F4]">
                    <td className="py-2.5 pr-3 align-top">
                      <button
                        type="button"
                        onClick={() => setSelectedToolName(t.tool_name)}
                        className="font-mono font-semibold text-[#1F1E1C] hover:text-[#B4532A] hover:underline text-left cursor-pointer"
                      >
                        {t.tool_name}
                      </button>
                      <div className="mt-0.5 flex items-center gap-1.5 font-mono text-[10px] text-[#7A746A]">
                        <span>{t.server_name}</span>
                        {t.description_override && (
                          <Badge variant="accent" className="px-1 py-0 text-[10px]">
                            覆盖描述
                          </Badge>
                        )}
                      </div>
                    </td>
                    <td className="py-2.5 pr-3 align-top">
                      <Badge variant="neutral" className="font-mono text-[11px]">
                        {t.category}
                      </Badge>
                    </td>
                    <td className="py-2.5 pr-3 align-top">
                      <p className="line-clamp-2 max-w-md leading-relaxed text-[#3E3B36]">
                        {t.effective_description || t.description}
                      </p>
                    </td>
                    <td className="py-2.5 pr-3 align-top font-mono text-[11px] text-[#57524A]">
                      <div>{(t.roles ?? []).join(", ") || "—"}</div>
                      <div className="mt-0.5 text-[10px] text-[#8C867B]">{t.schema_version}</div>
                    </td>
                    <td className="py-2.5 pr-3 align-top">
                      <div className="flex items-center gap-2">
                        <Switch
                          tone="warning"
                          checked={t.require_approval}
                          disabled={isViewingSnapshot || approvalMutation.isPending}
                          onCheckedChange={(checked) =>
                            approvalMutation.mutate({
                              toolName: t.tool_name,
                              requireApproval: checked,
                            })
                          }
                        />
                        <span
                          className={
                            t.require_approval
                              ? "font-medium text-[#A86214]"
                              : "text-[#7A746A]"
                          }
                        >
                          {t.require_approval ? "需审批" : "免批"}
                        </span>
                      </div>
                    </td>
                    <td className="py-2.5 pr-3 align-top">
                      <div className="flex items-center gap-2">
                        <Switch
                          checked={t.is_enabled}
                          disabled={isViewingSnapshot || toggleMutation.isPending}
                          onCheckedChange={(checked) =>
                            toggleMutation.mutate({
                              toolName: t.tool_name,
                              enabled: checked,
                            })
                          }
                        />
                        <span
                          className={
                            t.is_enabled ? "text-[#1E7A4C]" : "text-[#969086]"
                          }
                        >
                          {t.is_enabled ? "启用" : "停用"}
                        </span>
                      </div>
                    </td>
                    <td className="py-2.5 text-right align-top">
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        onClick={() => setSelectedToolName(t.tool_name)}
                      >
                        <Eye className="h-3.5 w-3.5" />
                        详情
                      </Button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* 工具详情抽屉 */}
      <Dialog open={Boolean(selectedToolName)} onOpenChange={(o) => !o && setSelectedToolName(null)}>
        <SheetContent widthClass="max-w-3xl">
          <div className="border-b border-[#ECE8E1] px-6 py-4 pr-12">
            <DialogHeader>
              <div className="flex flex-wrap items-center gap-2">
                <DialogTitle className="font-mono text-base">{selectedToolName}</DialogTitle>
                {detailQuery.data && (
                  <>
                    <Badge variant="neutral" className="font-mono">
                      {detailQuery.data.category}
                    </Badge>
                    <Badge variant={detailQuery.data.require_approval ? "warning" : "success"}>
                      {detailQuery.data.require_approval ? "需人工审批" : "免审批"}
                    </Badge>
                    <Badge variant={detailQuery.data.is_enabled ? "success" : "danger"}>
                      {detailQuery.data.is_enabled ? "已启用" : "已停用"}
                    </Badge>
                  </>
                )}
              </div>
              <DialogDescription className="font-mono text-[11px]">
                {detailQuery.data
                  ? `服务: ${detailQuery.data.server_name} · Schema: ${detailQuery.data.schema_version} · 更新: ${formatDateTime(detailQuery.data.updated_at)}`
                  : "正在加载工具详情..."}
              </DialogDescription>
            </DialogHeader>
          </div>

          <div className="flex-1 space-y-5 overflow-y-auto px-6 py-5 text-xs">
            {detailQuery.error && <ErrorAlert error={detailQuery.error} title="加载工具详情失败" />}

            {detailQuery.data && (
              <>
                {/* 抽屉内快通道开关 */}
                {!isViewingSnapshot && (
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div className="flex items-center justify-between rounded-lg border border-[#EAE6DF] bg-[#FAF9F6] px-3.5 py-2.5">
                      <span className="font-medium text-[#1F1E1C]">启用状态</span>
                      <Switch
                        checked={detailQuery.data.is_enabled}
                        disabled={toggleMutation.isPending}
                        onCheckedChange={(checked) =>
                          toggleMutation.mutate({
                            toolName: detailQuery.data!.tool_name,
                            enabled: checked,
                          })
                        }
                      />
                    </div>

                    <div className="flex items-center justify-between rounded-lg border border-[#EAE6DF] bg-[#FAF9F6] px-3.5 py-2.5">
                      <span className="flex items-center gap-1 font-medium text-[#1F1E1C]">
                        <ShieldAlert className="h-3.5 w-3.5 text-[#A86214]" />
                        人工审批
                      </span>
                      <Switch
                        tone="warning"
                        checked={detailQuery.data.require_approval}
                        disabled={approvalMutation.isPending}
                        onCheckedChange={(checked) =>
                          approvalMutation.mutate({
                            toolName: detailQuery.data!.tool_name,
                            requireApproval: checked,
                          })
                        }
                      />
                    </div>
                  </div>
                )}

                {/* 描述区 */}
                <section className="space-y-2.5">
                  <h4 className="font-semibold text-[#57524A]">描述信息</h4>
                  <div className="rounded-lg border border-[#E8E5DF] bg-white p-3.5 space-y-2">
                    <div>
                      <div className="text-[11px] text-[#7A746A]">生效描述 (effective_description)</div>
                      <p className="mt-0.5 leading-relaxed text-[#1F1E1C]">
                        {detailQuery.data.effective_description}
                      </p>
                    </div>
                    {detailQuery.data.description_override && (
                      <div className="rounded-md border border-[#E8CFC2] bg-[#FCF4EF] p-2.5">
                        <div className="text-[11px] font-medium text-[#9E4420]">
                          人工覆盖描述 (description_override)
                        </div>
                        <p className="mt-0.5 text-[#2F2C27]">
                          {detailQuery.data.description_override}
                        </p>
                      </div>
                    )}
                  </div>

                  {detailQuery.data.raw_description &&
                    detailQuery.data.raw_description !== detailQuery.data.description && (
                      <DiffViewer
                        oldText={detailQuery.data.raw_description}
                        newText={detailQuery.data.description}
                      />
                    )}
                </section>

                {/* 权限、缓存与约束 */}
                <section className="grid grid-cols-2 gap-3 sm:grid-cols-3">
                  <div className="rounded-lg border border-[#E8E5DF] bg-white p-3">
                    <div className="text-[11px] text-[#7A746A]">可见角色 (roles)</div>
                    <div className="mt-1 font-mono font-medium">
                      {(detailQuery.data.roles ?? []).join(", ") || "—"}
                    </div>
                  </div>
                  <div className="rounded-lg border border-[#E8E5DF] bg-white p-3">
                    <div className="text-[11px] text-[#7A746A]">缓存策略</div>
                    <div className="mt-1 font-mono font-medium">
                      scope={detailQuery.data.cache_scope} · cacheable=
                      {String(detailQuery.data.cacheable)} · ttl={detailQuery.data.cache_ttl_sec}s
                    </div>
                  </div>
                  <div className="rounded-lg border border-[#E8E5DF] bg-white p-3">
                    <div className="text-[11px] text-[#7A746A]">实体失效标签</div>
                    <div className="mt-1 font-mono font-medium">
                      {detailQuery.data.cache_entity_type
                        ? `${detailQuery.data.cache_entity_type}:${detailQuery.data.cache_entity_arg ?? "*"}`
                        : "未配置"}
                    </div>
                  </div>
                </section>

                {/* 约束 */}
                <section className="space-y-1.5">
                  <h4 className="font-semibold text-[#57524A]">
                    能力边界与约束 (constraints · {detailQuery.data.constraints?.length ?? 0})
                  </h4>
                  <div className="rounded-lg border border-[#E8E5DF] bg-white p-3">
                    {detailQuery.data.constraints && detailQuery.data.constraints.length > 0 ? (
                      <ul className="list-disc space-y-1 pl-4 text-[#3E3B36]">
                        {detailQuery.data.constraints.map((c, i) => (
                          <li key={i}>{c}</li>
                        ))}
                      </ul>
                    ) : (
                      <span className="text-[#969086]">无约束条目</span>
                    )}
                  </div>
                </section>

                {/* Input Schema */}
                <section className="space-y-1.5">
                  <h4 className="font-semibold text-[#57524A]">
                    输入参数 Schema (input_schema · {detailQuery.data.schema_version})
                  </h4>
                  <JsonBlock data={detailQuery.data.input_schema} maxHeightClass="max-h-80" />
                </section>
              </>
            )}
          </div>
        </SheetContent>
      </Dialog>

      <ServerFormDialog
        open={serverDialogOpen}
        onOpenChange={setServerDialogOpen}
        initialServer={editingServer}
      />
    </div>
  );
}
