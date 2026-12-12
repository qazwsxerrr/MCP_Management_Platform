import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, Plus, Save, Search, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { governanceApi, type EvalCaseItem } from "@/api/governance";
import { formatApiError } from "@/api/client";
import { formatEvalSetLabel } from "@/lib/utils";
import { ErrorAlert } from "@/components/ErrorAlert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input, NativeSelect } from "@/components/ui/input";

interface EditableCase extends EvalCaseItem {
  _key: string;
  _selected: boolean;
}

interface EvalSetEditorProps {
  releaseId?: string | null;
  releaseCases?: EvalCaseItem[];
  readOnly?: boolean;
  selectedSetName: string;
  onSelectSetName: (name: string) => void;
  defaultServerName?: string | null;
  defaultCandidateVersion?: string | null;
  addedTools?: string[];
}

export function EvalSetEditor({
  releaseId,
  releaseCases,
  readOnly = false,
  selectedSetName,
  onSelectSetName,
  defaultServerName,
  defaultCandidateVersion,
  addedTools = [],
}: EvalSetEditorProps) {
  const qc = useQueryClient();
  const isBatchMode = Boolean(releaseId);
  const [rows, setRows] = useState<EditableCase[]>([]);
  const [note, setNote] = useState("");
  const [toolFilter, setToolFilter] = useState("");
  const [keyword, setKeyword] = useState("");
  const [saveAsName, setSaveAsName] = useState(selectedSetName);

  const setsQuery = useQuery({
    queryKey: ["eval-sets"],
    queryFn: governanceApi.listEvalSets,
    enabled: !isBatchMode,
  });

  const detailQuery = useQuery({
    queryKey: ["eval-set", selectedSetName],
    queryFn: () => governanceApi.getEvalSet(selectedSetName),
    enabled: !isBatchMode && Boolean(selectedSetName),
  });

  useEffect(() => {
    setSaveAsName(selectedSetName);
  }, [selectedSetName]);

  const toEditable = (cases: EvalCaseItem[]): EditableCase[] =>
    cases.map((c, idx) => ({
      id: c.id,
      kind: c.kind || "positive",
      query: c.query,
      roles: c.roles && c.roles.length > 0 ? c.roles : ["admin"],
      expected_tools: c.expected_tools || [],
      forbidden_tools: c.forbidden_tools || [],
      expected_empty: Boolean(c.expected_empty),
      _key: `${c.id}_${idx}`,
      _selected: true,
    }));

  useEffect(() => {
    if (isBatchMode) {
      setRows(toEditable(releaseCases ?? []));
      return;
    }
    if (!detailQuery.data) return;
    setNote(detailQuery.data.note || "");
    setRows(toEditable(detailQuery.data.cases || []));
  }, [isBatchMode, releaseCases, detailQuery.data]);

  const allToolsInSet = useMemo(() => {
    const s = new Set<string>(addedTools);
    for (const r of rows) {
      for (const t of r.expected_tools) s.add(t);
    }
    return Array.from(s).sort();
  }, [rows, addedTools]);

  const filteredRows = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    return rows.filter((r) => {
      if (toolFilter && !r.expected_tools.includes(toolFilter)) return false;
      if (
        kw &&
        !r.query.toLowerCase().includes(kw) &&
        !r.id.toLowerCase().includes(kw) &&
        !r.expected_tools.some((t) => t.toLowerCase().includes(kw))
      ) {
        return false;
      }
      return true;
    });
  }, [rows, toolFilter, keyword]);

  const selectedCount = useMemo(() => rows.filter((r) => r._selected).length, [rows]);

  const saveMutation = useMutation({
    mutationFn: async () => {
      const activeCases: EvalCaseItem[] = rows
        .filter((r) => r._selected)
        .map((r) => ({
          id: r.id.trim(),
          kind: r.kind,
          query: r.query.trim(),
          roles: r.roles.filter(Boolean).length > 0 ? r.roles.filter(Boolean) : ["admin"],
          expected_tools: r.expected_tools.filter(Boolean),
          forbidden_tools: r.forbidden_tools ?? [],
          expected_empty: Boolean(r.expected_empty),
        }));

      for (const c of activeCases) {
        if (!c.id || !c.query) {
          throw new Error("存在空的用例 ID 或 query，请补全后再保存");
        }
      }

      if (isBatchMode && releaseId) {
        await governanceApi.saveReleaseEvalCases(releaseId, activeCases);
        return { count: activeCases.length, label: `批次 ${releaseId} (PostgreSQL)` };
      }

      const targetName = saveAsName.trim();
      if (!targetName) throw new Error("请填写评测集文件名");
      if (activeCases.length === 0) throw new Error("至少保留 1 条已勾选的测试题再保存");
      const res = await governanceApi.saveEvalSet(targetName, {
        server_name: detailQuery.data?.server_name ?? defaultServerName ?? null,
        candidate_version: detailQuery.data?.candidate_version ?? defaultCandidateVersion ?? null,
        note: note.trim(),
        cases: activeCases,
      });
      return { count: res.case_count, label: res.path, name: res.name };
    },
    onSuccess: (res) => {
      toast.success(`已保存 ${res.count} 条测试题至 ${res.label}`);
      if (isBatchMode && releaseId) {
        qc.invalidateQueries({ queryKey: ["release", releaseId] });
        qc.invalidateQueries({ queryKey: ["releases"] });
      } else if (res.name) {
        qc.invalidateQueries({ queryKey: ["eval-sets"] });
        qc.invalidateQueries({ queryKey: ["eval-set", res.name] });
        onSelectSetName(res.name);
      }
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (name: string) => governanceApi.deleteEvalSet(name),
    onSuccess: (res) => {
      toast.success(`已删除评测集 ${res.name}`);
      qc.invalidateQueries({ queryKey: ["eval-sets"] });
      setRows([]);
      onSelectSetName("");
    },
    onError: (err) => {
      toast.error(formatApiError(err));
    },
  });

  const updateRow = (key: string, patch: Partial<EditableCase>) => {
    setRows((prev) => prev.map((r) => (r._key === key ? { ...r, ...patch } : r)));
  };

  const addNewRow = () => {
    const defaultTool = toolFilter || addedTools[0] || "";
    const ts = Date.now().toString(36).slice(-4);
    const idPrefix = defaultTool || "custom_case";
    setRows((prev) => [
      {
        _key: `new_${Date.now()}_${Math.random()}`,
        _selected: true,
        id: `${idPrefix}:manual_${ts}`,
        kind: "positive",
        query: "",
        roles: ["admin"],
        expected_tools: defaultTool ? [defaultTool] : [],
        forbidden_tools: [],
        expected_empty: false,
      },
      ...prev,
    ]);
  };

  const removeRow = (key: string) => {
    setRows((prev) => prev.filter((r) => r._key !== key));
  };

  return (
    <div className="space-y-4">
      {/* 顶部工具栏 */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#E8E5DF] bg-white p-4">
        <div className="flex flex-wrap items-center gap-2.5">
          {isBatchMode ? (
            <span className="text-xs text-[#6A665E]">
              当前批次新增测试题 <code className="font-mono font-medium text-[#1F1E1C]">{releaseId}</code>（保存至 PostgreSQL；评测时将自动与正式基线历史题集合并去重）
            </span>
          ) : (
            <>
              <div className="flex items-center gap-2">
                <span className="text-xs font-medium text-[#6A665E]">评测集</span>
                <NativeSelect
                  value={selectedSetName}
                  onChange={(e) => onSelectSetName(e.target.value)}
                  className="min-w-52 text-xs"
                >
                  <option value="">请选择或新建评测集</option>
                  {(setsQuery.data?.sets ?? []).map((s) => (
                    <option key={s.name} value={s.name}>
                      {formatEvalSetLabel(s)}
                    </option>
                  ))}
                </NativeSelect>
                {selectedSetName && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={deleteMutation.isPending}
                    onClick={() => deleteMutation.mutate(selectedSetName)}
                    title="删除当前评测集"
                  >
                    <Trash2 className="h-3.5 w-3.5 text-[#B9382C]" />
                  </Button>
                )}
              </div>

              <div className="flex items-center gap-1.5">
                <span className="text-xs text-[#6A665E]">保存为</span>
                <Input
                  value={saveAsName}
                  onChange={(e) => setSaveAsName(e.target.value)}
                  placeholder="eval_set_name"
                  className="h-9 w-52 font-mono text-xs"
                />
              </div>
            </>
          )}

          <Badge variant="neutral">
            已勾选 {selectedCount} / {rows.length} 条
          </Badge>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="outline" size="sm" disabled={readOnly} onClick={addNewRow}>
            <Plus className="h-3.5 w-3.5" />
            新增测试题
          </Button>
          {isBatchMode ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={rows.length === 0}
              onClick={() => {
                const blob = new Blob([JSON.stringify({ release_id: releaseId, cases: rows.filter((r) => r._selected) }, null, 2)], { type: "application/json" });
                const u = URL.createObjectURL(blob);
                const a = document.createElement("a");
                a.href = u;
                a.download = `${releaseId}_eval_cases.json`;
                a.click();
                URL.revokeObjectURL(u);
              }}
            >
              <Download className="h-3.5 w-3.5" />
              导出 JSON
            </Button>
          ) : (
            selectedSetName && (
              <Button type="button" variant="outline" size="sm" asChild>
                <a
                  href={governanceApi.getEvalSetDownloadUrl(selectedSetName)}
                  download={`${selectedSetName}.json`}
                >
                  <Download className="h-3.5 w-3.5" />
                  导出 JSON
                </a>
              </Button>
            )
          )}
          <Button
            type="button"
            size="sm"
            disabled={readOnly || saveMutation.isPending || (!isBatchMode && rows.length === 0)}
            onClick={() => saveMutation.mutate()}
          >
            <Save className="h-3.5 w-3.5" />
            {saveMutation.isPending ? "保存中..." : "保存题集"}
          </Button>
        </div>
      </div>

      {detailQuery.error && <ErrorAlert error={detailQuery.error} title="加载评测集失败" />}
      {saveMutation.error && <ErrorAlert error={saveMutation.error} title="保存评测集失败" />}

      {/* 筛选条 */}
      <div className="flex flex-wrap items-center gap-3">
        <div className="relative min-w-60 flex-1 max-w-xs">
          <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-[#969086]" />
          <Input
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
            placeholder="按 query / 用例 ID / 工具名搜索"
            className="pl-8 text-xs"
          />
        </div>
        <NativeSelect
          value={toolFilter}
          onChange={(e) => setToolFilter(e.target.value)}
          className="text-xs font-mono"
        >
          <option value="">全部工具 ({allToolsInSet.length})</option>
          {allToolsInSet.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </NativeSelect>
        <Input
          value={note}
          onChange={(e) => setNote(e.target.value)}
          placeholder="备注说明（可选）"
          className="flex-1 min-w-48 text-xs"
        />
      </div>

      {/* 测试题编辑表格 */}
      <div className="overflow-x-auto rounded-xl border border-[#E8E5DF] bg-white">
        <table className="w-full border-collapse text-left text-xs">
          <thead>
            <tr className="border-b border-[#EAE6DF] bg-[#FAF8F4] text-[#6A665E]">
              <th className="w-10 px-3 py-2.5 text-center">保留</th>
              <th className="w-44 px-3 py-2.5 font-medium">用例 ID / 类型</th>
              <th className="min-w-72 px-3 py-2.5 font-medium">自然口语提问 (query)</th>
              <th className="w-52 px-3 py-2.5 font-medium">期望工具 (expected_tools)</th>
              <th className="w-36 px-3 py-2.5 font-medium">角色 (roles)</th>
              <th className="w-12 px-2 py-2.5" />
            </tr>
          </thead>
          <tbody className="divide-y divide-[#F0ECE5]">
            {filteredRows.length === 0 ? (
              <tr>
                <td colSpan={6} className="px-4 py-10 text-center text-[#8C867B]">
                  {detailQuery.isLoading
                    ? "正在加载测试题..."
                    : "暂无测试题。请先执行步骤 ①② 同步第三方服务，或点击「新增测试题」。"}
                </td>
              </tr>
            ) : (
              filteredRows.map((row) => (
                <tr
                  key={row._key}
                  className={row._selected ? "bg-white" : "bg-[#FAF9F7] opacity-60"}
                >
                  <td className="px-3 py-2.5 text-center align-top">
                    <Checkbox
                      checked={row._selected}
                      onCheckedChange={(v) => updateRow(row._key, { _selected: Boolean(v) })}
                    />
                  </td>
                  <td className="space-y-1.5 px-3 py-2 align-top">
                    <Input
                      value={row.id}
                      onChange={(e) => updateRow(row._key, { id: e.target.value })}
                      className="h-7 px-2 font-mono text-[11px]"
                    />
                    <NativeSelect
                      value={row.kind}
                      onChange={(e) =>
                        updateRow(row._key, {
                          kind: e.target.value as EvalCaseItem["kind"],
                        })
                      }
                      className="h-7 w-full px-1.5 text-[11px]"
                    >
                      <option value="positive">positive (正例)</option>
                      <option value="out_of_scope">out_of_scope (域外)</option>
                      <option value="permission">permission (权限负例)</option>
                    </NativeSelect>
                  </td>
                  <td className="px-3 py-2 align-top">
                    <Input
                      value={row.query}
                      onChange={(e) => updateRow(row._key, { query: e.target.value })}
                      placeholder="输入模拟真实用户的口语提问"
                      className="h-8 text-xs"
                    />
                  </td>
                  <td className="px-3 py-2 align-top">
                    <Input
                      value={row.expected_tools.join(", ")}
                      onChange={(e) =>
                        updateRow(row._key, {
                          expected_tools: e.target.value
                            .split(",")
                            .map((s) => s.trim())
                            .filter(Boolean),
                        })
                      }
                      placeholder="tool_a, tool_b"
                      className="h-8 font-mono text-[11px]"
                    />
                  </td>
                  <td className="px-3 py-2 align-top">
                    <Input
                      value={row.roles.join(", ")}
                      onChange={(e) =>
                        updateRow(row._key, {
                          roles: e.target.value
                            .split(",")
                            .map((s) => s.trim())
                            .filter(Boolean),
                        })
                      }
                      placeholder="common, admin"
                      className="h-8 font-mono text-[11px]"
                    />
                  </td>
                  <td className="px-2 py-2.5 text-center align-top">
                    <button
                      type="button"
                      onClick={() => removeRow(row._key)}
                      title="删除本条"
                      className="rounded p-1 text-[#8C867B] hover:bg-[#FDF0EE] hover:text-[#B9382C] cursor-pointer"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
