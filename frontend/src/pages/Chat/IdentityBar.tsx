import { useState } from "react";
import {
  Check,
  ExternalLink,
  MessageSquare,
  Plus,
  RefreshCw,
  Shield,
  User,
  X,
} from "lucide-react";
import type { IdentityPreviewResponse } from "@/api/chat";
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
import { cn } from "@/lib/utils";

const BUILTIN_ROLES = ["common", "analyst", "admin"];

interface IdentityBarProps {
  userId: string;
  roles: string[];
  onChangeUserId: (userId: string) => void;
  onChangeRoles: (roles: string[]) => void;
  onApplyPreset: (userId: string, roles: string[]) => void;
  onNewChat: () => void;
  preview: IdentityPreviewResponse | undefined;
  isPreviewLoading: boolean;
  previewError: unknown;
  onRefreshPreview: () => void;
  disabled?: boolean;
}

export function IdentityBar({
  userId,
  roles,
  onChangeUserId,
  onChangeRoles,
  onApplyPreset,
  onNewChat,
  preview,
  isPreviewLoading,
  previewError,
  onRefreshPreview,
  disabled = false,
}: IdentityBarProps) {
  const [domainsOpen, setDomainsOpen] = useState(false);
  const [rolePickerOpen, setRolePickerOpen] = useState(false);

  const presets = preview?.role_presets ?? {
    common: { user_id: "u_common", roles: ["common"] },
    analyst: { user_id: "u_analyst", roles: ["common", "analyst"] },
    admin: { user_id: "u_admin", roles: ["admin"] },
  };

  const presetEntries = Object.entries(presets);
  const activePresetKey =
    presetEntries.find(([, p]) => {
      const a = [...p.roles].sort().join(",");
      const b = [...roles].sort().join(",");
      return p.user_id === userId.trim() && a === b;
    })?.[0] ?? null;

  const allRoleOptions = Array.from(
    new Set([
      ...BUILTIN_ROLES,
      ...presetEntries.flatMap(([, p]) => p.roles),
      ...roles,
    ]),
  );

  const toggleRole = (role: string) => {
    if (disabled) return;
    if (roles.includes(role)) {
      if (roles.length <= 1) return; // 至少保留一个角色
      onChangeRoles(roles.filter((r) => r !== role));
    } else {
      onChangeRoles([...roles, role]);
    }
  };

  return (
    <div className="space-y-3">
      {/* 标题行：去噪，仅留图标标题与新对话按钮 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <MessageSquare className="h-5 w-5 text-[#1F1E1C]" />
          <h1 className="text-xl font-semibold tracking-tight text-[#1F1E1C]">
            对话测试台
          </h1>
        </div>

        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={onNewChat}
            disabled={disabled}
            data-testid="new-chat-btn"
          >
            <Plus className="h-3.5 w-3.5" />
            新对话
          </Button>
        </div>
      </div>

      {/* 身份与版本切换条（不含 tenant_id / t_demo） */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-xl border border-[#E8E5DF] bg-white px-3.5 py-2.5 text-xs">
        {/* 快捷身份预设 */}
        <div className="flex items-center gap-1.5">
          <span className="text-[#7A746A]">预设</span>
          <div className="inline-flex rounded-lg border border-[#E6E1D7] bg-[#F7F5F0] p-0.5">
            {presetEntries.map(([key, preset]) => {
              const isActive = activePresetKey === key;
              return (
                <button
                  key={key}
                  type="button"
                  disabled={disabled}
                  data-testid={`preset-${key}`}
                  onClick={() => onApplyPreset(preset.user_id, [...preset.roles])}
                  className={cn(
                    "rounded-md px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer disabled:opacity-50",
                    isActive
                      ? "bg-white text-[#1F1E1C] shadow-2xs"
                      : "text-[#6A665E] hover:text-[#1F1E1C]",
                  )}
                >
                  {key}
                </button>
              );
            })}
          </div>
        </div>

        <span className="hidden h-4 w-px bg-[#E8E5DF] sm:inline-block" />

        {/* 用户 (user_id) */}
        <label className="flex items-center gap-1.5">
          <User className="h-3.5 w-3.5 text-[#8A8479]" />
          <span className="text-[#7A746A] whitespace-nowrap">用户 (user_id)</span>
          <input
            type="text"
            value={userId}
            disabled={disabled}
            onChange={(e) => onChangeUserId(e.target.value)}
            aria-label="user_id"
            className="h-7 w-28 rounded-md border border-[#E2DDD3] bg-[#FAF9F6] px-2 font-mono text-xs text-[#1F1E1C] focus:border-[#B4532A] focus:bg-white focus:outline-none disabled:opacity-50"
          />
        </label>

        {/* 角色 (roles) 多选 */}
        <div className="relative flex items-center gap-1.5">
          <Shield className="h-3.5 w-3.5 text-[#8A8479]" />
          <span className="text-[#7A746A] whitespace-nowrap">角色 (roles)</span>
          <div className="flex flex-wrap items-center gap-1 rounded-md border border-[#E2DDD3] bg-[#FAF9F6] px-1.5 py-0.5 min-h-7">
            {roles.map((role) => (
              <span
                key={role}
                className="inline-flex items-center gap-1 rounded bg-[#ECE8DF] px-1.5 py-0.5 font-mono text-[11px] font-medium text-[#2F2C27]"
              >
                {role}
                {roles.length > 1 && (
                  <button
                    type="button"
                    disabled={disabled}
                    onClick={() => toggleRole(role)}
                    className="text-[#7A746A] hover:text-[#1F1E1C] cursor-pointer"
                    aria-label={`移除角色 ${role}`}
                  >
                    <X className="h-3 w-3" />
                  </button>
                )}
              </span>
            ))}
            <button
              type="button"
              disabled={disabled}
              onClick={() => setRolePickerOpen((v) => !v)}
              className="rounded px-1.5 py-0.5 text-[11px] text-[#6A665E] hover:bg-[#E8E3D9] hover:text-[#1F1E1C] cursor-pointer"
              title="切换多选角色"
            >
              +
            </button>
          </div>

          {rolePickerOpen && (
            <>
              <div
                className="fixed inset-0 z-30"
                onClick={() => setRolePickerOpen(false)}
              />
              <div className="absolute left-0 top-9 z-40 w-44 rounded-lg border border-[#E4DFD5] bg-white p-1.5 shadow-lg">
                {allRoleOptions.map((role) => {
                  const selected = roles.includes(role);
                  return (
                    <button
                      key={role}
                      type="button"
                      onClick={() => toggleRole(role)}
                      className="flex w-full items-center justify-between rounded-md px-2.5 py-1.5 text-left font-mono text-xs text-[#2F2C27] hover:bg-[#F5F3EE] cursor-pointer"
                    >
                      <span>{role}</span>
                      {selected && <Check className="h-3.5 w-3.5 text-[#B4532A]" />}
                    </button>
                  );
                })}
              </div>
            </>
          )}
        </div>

        <span className="hidden h-4 w-px bg-[#E8E5DF] lg:inline-block" />

        {/* active_index_version + 可见工具域/数 */}
        <div className="ml-auto flex flex-wrap items-center gap-2.5">
          <div className="flex items-center gap-1.5">
            <span className="text-[#7A746A]">active_index_version</span>
            <Badge
              variant="success"
              className="font-mono text-[11px]"
              data-testid="active-index-version"
            >
              {preview?.active_index_version ?? "—"}
            </Badge>
          </div>

          <button
            type="button"
            onClick={() => setDomainsOpen(true)}
            disabled={!preview}
            data-testid="visible-tools-trigger"
            className="inline-flex items-center gap-1 rounded-md px-2 py-1 font-medium text-[#245C94] hover:bg-[#EEF5FC] disabled:opacity-50 cursor-pointer"
          >
            <span>
              可见工具 {preview?.visible_categories_count ?? "—"} 域 /{" "}
              {preview?.visible_tools_count ?? "—"} 个
            </span>
            <ExternalLink className="h-3 w-3" />
          </button>

          <button
            type="button"
            onClick={onRefreshPreview}
            title="刷新身份可见性与版本"
            className="rounded-md p-1 text-[#7A746A] hover:bg-[#F5F3EE] hover:text-[#1F1E1C] cursor-pointer"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", isPreviewLoading && "animate-spin")} />
          </button>
        </div>
      </div>

      {previewError ? (
        <ErrorAlert error={previewError} title="身份可见性预览失败" />
      ) : null}

      {/* 可见工具域详情弹窗 */}
      <Dialog open={domainsOpen} onOpenChange={setDomainsOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>当前身份可见工具域</DialogTitle>
            <DialogDescription>
              用户 <span className="font-mono">{preview?.user_id}</span> · 角色{" "}
              <span className="font-mono">{preview?.roles.join(", ")}</span> · 版本{" "}
              <span className="font-mono">{preview?.active_index_version}</span>
            </DialogDescription>
          </DialogHeader>

          {preview ? (
            <div className="mt-4 space-y-4">
              <div className="grid grid-cols-3 gap-2.5 text-xs">
                <div className="rounded-lg border border-[#E8E5DF] bg-[#FAF9F6] px-3 py-2">
                  <div className="text-[#7A746A]">可见工具总数</div>
                  <div className="mt-0.5 font-mono text-base font-semibold text-[#1F1E1C]">
                    {preview.visible_tools_count}
                  </div>
                </div>
                <div className="rounded-lg border border-[#E8E5DF] bg-[#FAF9F6] px-3 py-2">
                  <div className="text-[#7A746A]">可见能力域</div>
                  <div className="mt-0.5 font-mono text-base font-semibold text-[#1F1E1C]">
                    {preview.visible_categories_count}
                  </div>
                </div>
                <div className="rounded-lg border border-[#E8E5DF] bg-[#FAF9F6] px-3 py-2">
                  <div className="text-[#7A746A]">注册 / 权限版本</div>
                  <div className="mt-0.5 font-mono text-xs font-medium text-[#1F1E1C]">
                    {preview.registry_version} / {preview.perm_version}
                  </div>
                </div>
              </div>

              <div className="overflow-hidden rounded-lg border border-[#E8E5DF]">
                <table className="w-full text-left text-xs">
                  <thead className="border-b border-[#E8E5DF] bg-[#F8F6F2] text-[#6A665E]">
                    <tr>
                      <th className="px-3 py-2 font-medium">能力域 (category)</th>
                      <th className="px-3 py-2 text-right font-medium">可见工具数</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#F0EDE6]">
                    {preview.categories.map((cat) => (
                      <tr key={cat.category} className="hover:bg-[#FAF9F6]">
                        <td className="px-3 py-2 font-mono text-[#1F1E1C]">
                          {cat.category}
                        </td>
                        <td className="px-3 py-2 text-right font-mono text-[#4D4942]">
                          {cat.tool_count}
                        </td>
                      </tr>
                    ))}
                    {preview.categories.length === 0 && (
                      <tr>
                        <td
                          colSpan={2}
                          className="px-3 py-6 text-center text-[#8A8479]"
                        >
                          当前身份无可见启用工具
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          ) : null}
        </DialogContent>
      </Dialog>
    </div>
  );
}
