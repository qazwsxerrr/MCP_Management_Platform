import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { governanceApi, type MCPServer, type ServerUpsertPayload } from "@/api/governance";
import { formatApiError } from "@/api/client";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input, NativeSelect, Textarea } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { ErrorAlert } from "@/components/ErrorAlert";

interface ServerFormDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  initialServer?: MCPServer | null;
  submitLabel?: string;
  onSaved?: (server: MCPServer) => void;
}

export function ServerFormDialog({
  open,
  onOpenChange,
  initialServer,
  submitLabel,
  onSaved,
}: ServerFormDialogProps) {
  const qc = useQueryClient();
  const isEdit = Boolean(initialServer);

  const [serverName, setServerName] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [url, setUrl] = useState("");
  const [transport, setTransport] = useState<"streamable-http" | "sse">("streamable-http");
  const [timeoutSec, setTimeoutSec] = useState("30");
  const [isEnabled, setIsEnabled] = useState(true);
  const [description, setDescription] = useState("");

  useEffect(() => {
    if (!open) return;
    if (initialServer) {
      setServerName(initialServer.server_name);
      setDisplayName(initialServer.display_name || "");
      setUrl(initialServer.url);
      setTransport(initialServer.transport);
      setTimeoutSec(String(initialServer.timeout_sec ?? 30));
      setIsEnabled(initialServer.is_enabled);
      setDescription(initialServer.description || "");
    } else {
      setServerName("");
      setDisplayName("");
      setUrl("");
      setTransport("streamable-http");
      setTimeoutSec("30");
      setIsEnabled(true);
      setDescription("");
    }
  }, [open, initialServer]);

  const mutation = useMutation({
    mutationFn: async () => {
      const name = serverName.trim();
      if (!name) throw new Error("请填写服务标识 server_name");
      const payload: ServerUpsertPayload = {
        display_name: displayName.trim(),
        transport,
        url: url.trim(),
        is_enabled: isEnabled,
        timeout_sec: Number(timeoutSec) || 30,
        description: description.trim(),
      };
      return governanceApi.upsertServer(name, payload);
    },
    onSuccess: (res) => {
      toast.success(`已保存服务 ${res.server.server_name}（已同步 YAML 与数据库）`);
      qc.invalidateQueries({ queryKey: ["servers"] });
      qc.invalidateQueries({ queryKey: ["system-status"] });
      onSaved?.(res.server);
      onOpenChange(false);
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{isEdit ? `编辑服务：${initialServer?.server_name}` : "注册下游 MCP 服务"}</DialogTitle>
          <DialogDescription>填写下游 MCP 服务连接信息。</DialogDescription>
        </DialogHeader>

        <form
          className="mt-4 space-y-3.5"
          onSubmit={(e) => {
            e.preventDefault();
            mutation.mutate();
          }}
        >
          <div className="grid grid-cols-2 gap-3">
            <label className="block space-y-1">
              <span className="text-xs font-medium text-[#4A463F]">服务标识 (server_name) *</span>
              <Input
                value={serverName}
                onChange={(e) => setServerName(e.target.value)}
                placeholder="例如 my_mcp_server"
                disabled={isEdit}
                required
              />
            </label>
            <label className="block space-y-1">
              <span className="text-xs font-medium text-[#4A463F]">显示名称</span>
              <Input
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="例如 订单查询 MCP"
              />
            </label>
          </div>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-[#4A463F]">服务地址 (URL) *</span>
            <Input
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://example.com/mcp"
              required
            />
          </label>

          <div className="grid grid-cols-2 gap-3">
            <label className="block space-y-1">
              <span className="text-xs font-medium text-[#4A463F]">传输协议</span>
              <NativeSelect
                className="w-full"
                value={transport}
                onChange={(e) => setTransport(e.target.value as "streamable-http" | "sse")}
              >
                <option value="streamable-http">streamable-http</option>
                <option value="sse">sse</option>
              </NativeSelect>
            </label>

            <label className="block space-y-1">
              <span className="text-xs font-medium text-[#4A463F]">超时 (秒)</span>
              <Input
                type="number"
                min={1}
                max={300}
                value={timeoutSec}
                onChange={(e) => setTimeoutSec(e.target.value)}
              />
            </label>
          </div>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-[#4A463F]">服务说明</span>
            <Textarea
              rows={2}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="简要说明下游 MCP 服务提供的工具范围"
            />
          </label>

          <div className="flex items-center justify-between rounded-lg border border-[#EAE6DF] bg-[#FAF8F4] px-3 py-2">
            <span className="text-xs font-medium text-[#3E3B36]">启用服务 (is_enabled)</span>
            <Switch checked={isEnabled} onCheckedChange={setIsEnabled} />
          </div>

          {mutation.error && <ErrorAlert error={mutation.error} title="保存服务失败" />}

          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              取消
            </Button>
            <Button type="submit" disabled={mutation.isPending}>
              {mutation.isPending ? "保存中..." : (submitLabel ?? "保存服务")}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
