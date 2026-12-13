import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, ExternalLink, History, RefreshCw, RotateCcw, Trash2 } from "lucide-react";
import { Link } from "react-router-dom";
import { toast } from "sonner";
import { governanceApi, type RollbackResponse } from "@/api/governance";
import { formatApiError } from "@/api/client";
import { formatDateTime } from "@/lib/utils";
import { ErrorAlert } from "@/components/ErrorAlert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

export function SnapshotsPage() {
  const qc = useQueryClient();
  const [confirmTarget, setConfirmTarget] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<{ version: string; isPublished: boolean; isPendingCandidate: boolean } | null>(null);
  const [lastRollback, setLastRollback] = useState<RollbackResponse | null>(null);

  const snapshotsQuery = useQuery({
    queryKey: ["snapshots"],
    queryFn: governanceApi.listSnapshots,
  });

  const rollbackMutation = useMutation({
    mutationFn: (targetVersion: string | null) =>
      governanceApi.rollback({ target_version: targetVersion }),
    onSuccess: (res) => {
      setLastRollback(res);
      setConfirmTarget(null);
      qc.invalidateQueries({ queryKey: ["snapshots"] });
      qc.invalidateQueries({ queryKey: ["system-status"] });
      qc.invalidateQueries({ queryKey: ["tools"] });
      toast.success(
        `已回滚上线版本：${res.rolled_back_from ?? "—"} → ${res.active_index_version}（恢复 ${res.restored_tools} 个工具）`,
      );
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (indexVersion: string) => governanceApi.deleteSnapshot(indexVersion),
    onSuccess: (res) => {
      setDeleteTarget(null);
      qc.invalidateQueries({ queryKey: ["snapshots"] });
      qc.invalidateQueries({ queryKey: ["releases"] });
      toast.success(`已删除快照 ${res.index_version}`);
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const data = snapshotsQuery.data;
  const snapshots = data?.snapshots ?? [];

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <h1 className="text-2xl font-semibold tracking-tight text-[#1F1E1C]">
            版本记录
          </h1>
          {data?.active_index_version && (
            <Badge variant="success" className="font-mono">
              线上运行中 {data.active_index_version}
            </Badge>
          )}
        </div>

        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => snapshotsQuery.refetch()}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新
          </Button>
          {data?.prev_index_version && (
            <Button
              type="button"
              variant="destructive-outline"
              size="sm"
              onClick={() => setConfirmTarget(data.prev_index_version!)}
            >
              <RotateCcw className="h-3.5 w-3.5" />
              一键回滚至上一版本 ({data.prev_index_version})
            </Button>
          )}
        </div>
      </div>

      {snapshotsQuery.error && <ErrorAlert error={snapshotsQuery.error} title="加载版本快照失败" />}

      {lastRollback && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#C6E5D3] bg-[#F2FAF5] px-4 py-3 text-xs text-[#145A32]">
          <div className="flex items-center gap-2">
            <CheckCircle2 className="h-4 w-4 text-[#1E7A4C]" />
            <span>
              版本回滚成功：<code className="font-mono font-semibold">{lastRollback.rolled_back_from ?? "—"}</code> →{" "}
              <code className="font-mono font-semibold">{lastRollback.active_index_version}</code>（恢复{" "}
              {lastRollback.restored_tools} 个工具，reg:{lastRollback.registry_version}）
            </span>
          </div>
          <Button type="button" variant="outline" size="xs" asChild>
            <Link to="/tools">去「服务与工具」核对</Link>
          </Button>
        </div>
      )}

      <div className="overflow-x-auto rounded-xl border border-[#E8E5DF] bg-white">
        <table className="w-full border-collapse text-left text-xs">
          <thead>
            <tr className="border-b border-[#EAE6DF] bg-[#FAF8F4] text-[#6A665E]">
              <th className="px-4 py-3 font-medium">快照版本号</th>
              <th className="px-4 py-3 font-medium">状态</th>
              <th className="px-4 py-3 font-medium">创建时间</th>
              <th className="px-4 py-3 font-medium">启用 / 总工具</th>
              <th className="px-4 py-3 font-medium">变更统计 (+新增 / ~更新 / -禁用)</th>
              <th className="px-4 py-3 font-medium">涉及服务</th>
              <th className="px-4 py-3 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[#F0ECE5]">
            {snapshotsQuery.isLoading ? (
              <tr>
                <td colSpan={7} className="px-4 py-12 text-center text-[#8C867B]">
                  正在加载版本快照...
                </td>
              </tr>
            ) : snapshots.length === 0 ? (
              <tr>
                <td colSpan={7} className="px-4 py-12 text-center text-[#8C867B]">
                  暂无版本快照记录。
                </td>
              </tr>
            ) : (
              snapshots.map((snap) => (
                <tr key={snap.index_version} className="hover:bg-[#FAF8F4]">
                  <td className="px-4 py-3 font-mono font-semibold text-[#1F1E1C]">
                    <div className="flex items-center gap-2">
                      <History className="h-3.5 w-3.5 text-[#8C867B]" />
                      {snap.index_version}
                    </div>
                  </td>
                  <td className="px-4 py-3">
                    <div className="flex flex-wrap gap-1.5">
                      {snap.is_active ? (
                        <Badge variant="success">线上运行中</Badge>
                      ) : snap.is_previous ? (
                        <Badge variant="warning">上一正式版</Badge>
                      ) : snap.is_published ? (
                        <Badge variant="neutral">已发布历史</Badge>
                      ) : snap.is_pending_candidate ? (
                        <Badge variant="accent">待发布候选</Badge>
                      ) : (
                        <Badge variant="neutral">未发布候选</Badge>
                      )}
                      {snap.has_baseline && (
                        <Badge variant="success" className="text-[10px]">
                          含基线
                        </Badge>
                      )}
                    </div>
                  </td>
                  <td className="px-4 py-3 font-mono text-[#57524A]">
                    {formatDateTime(snap.created_at)}
                  </td>
                  <td className="px-4 py-3 font-mono">
                    <span className="font-semibold text-[#1F1E1C]">{snap.enabled_tools}</span>
                    <span className="text-[#8C867B]"> / {snap.total_tools}</span>
                  </td>
                  <td className="px-4 py-3 font-mono">
                    <span className="text-[#1E7A4C]">+{snap.added_count}</span>
                    <span className="mx-1.5 text-[#D0C8BA]">/</span>
                    <span className="text-[#A86214]">~{snap.updated_count}</span>
                    <span className="mx-1.5 text-[#D0C8BA]">/</span>
                    <span className="text-[#B9382C]">-{snap.disabled_count}</span>
                  </td>
                  <td className="px-4 py-3">
                    <div className="flex flex-wrap gap-1">
                      {(snap.servers ?? []).map((s) => (
                        <Badge key={s} variant="neutral" className="font-mono text-[10px]">
                          {s}
                        </Badge>
                      ))}
                    </div>
                  </td>
                  <td className="px-4 py-3 text-right">
                    <div className="inline-flex items-center gap-2">
                      <Button type="button" variant="ghost" size="xs" asChild>
                        <Link to={`/tools?index_version=${encodeURIComponent(snap.index_version)}`}>
                          <ExternalLink className="h-3 w-3" />
                          查看工具
                        </Link>
                      </Button>
                      <Button
                        type="button"
                        variant={snap.is_previous ? "destructive-outline" : "outline"}
                        size="xs"
                        disabled={snap.is_active || !snap.is_published || rollbackMutation.isPending}
                        title={!snap.is_published ? "仅允许回滚至曾正式发布的版本" : "回滚至此正式版本"}
                        onClick={() => setConfirmTarget(snap.index_version)}
                      >
                        <RotateCcw className="h-3 w-3" />
                        回滚版本
                      </Button>
                      {!snap.is_active && !snap.is_previous && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          disabled={deleteMutation.isPending}
                          onClick={() =>
                            snap.is_published || snap.is_pending_candidate
                              ? setDeleteTarget({
                                  version: snap.index_version,
                                  isPublished: Boolean(snap.is_published),
                                  isPendingCandidate: Boolean(snap.is_pending_candidate),
                                })
                              : deleteMutation.mutate(snap.index_version)
                          }
                          title={
                            snap.is_published
                              ? "删除已发布历史快照"
                              : snap.is_pending_candidate
                                ? "删除待发布候选快照（同时清理关联待发布批次）"
                                : "删除未发布快照"
                          }
                        >
                          <Trash2 className="h-3 w-3 text-[#B9382C]" />
                        </Button>
                      )}
                    </div>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {/* 删除已发布历史确认弹窗 */}
      <Dialog open={Boolean(deleteTarget)} onOpenChange={(o) => !o && setDeleteTarget(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{deleteTarget?.isPendingCandidate ? "确认删除待发布候选" : "确认删除历史快照"}</DialogTitle>
            <DialogDescription>
              {deleteTarget?.isPendingCandidate
                ? "删除后将同时清理关联的待发布批次及未发布评测记录。"
                : "删除后将无法再回滚至此历史版本。"}
            </DialogDescription>
          </DialogHeader>
          <div className="mt-4 rounded-lg border border-[#EAE6DF] bg-[#FAF8F4] p-3 text-xs font-mono">
            <div className="font-semibold text-[#B9382C]">待删除版本：{deleteTarget?.version}</div>
          </div>
          {deleteMutation.error && <ErrorAlert error={deleteMutation.error} title="删除失败" className="mt-3" />}
          <div className="mt-5 flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setDeleteTarget(null)}>
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={deleteMutation.isPending || !deleteTarget}
              onClick={() => deleteTarget && deleteMutation.mutate(deleteTarget.version)}
            >
              {deleteMutation.isPending ? "删除中..." : "确认删除"}
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* 回滚确认弹窗 */}
      <Dialog open={Boolean(confirmTarget)} onOpenChange={(o) => !o && setConfirmTarget(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>确认回滚版本</DialogTitle>
            <DialogDescription>将线上版本切换回所选历史快照。</DialogDescription>
          </DialogHeader>
          <div className="mt-4 rounded-lg border border-[#EAE6DF] bg-[#FAF8F4] p-3 text-xs font-mono">
            <div>当前线上：{data?.active_index_version ?? "—"}</div>
            <div className="mt-1 font-semibold text-[#B9382C]">
              回滚目标：{confirmTarget}
            </div>
          </div>
          {rollbackMutation.error && <ErrorAlert error={rollbackMutation.error} title="回滚失败" className="mt-3" />}
          <div className="mt-5 flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setConfirmTarget(null)}>
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={rollbackMutation.isPending}
              onClick={() => rollbackMutation.mutate(confirmTarget)}
            >
              {rollbackMutation.isPending ? "回滚中..." : "确认回滚"}
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
