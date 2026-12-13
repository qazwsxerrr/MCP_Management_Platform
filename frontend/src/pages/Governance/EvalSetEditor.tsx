import { type ChangeEvent, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Download, Plus, Save, Search, Trash2, Upload } from "lucide-react";
import { toast } from "sonner";
import { governanceApi, type EvalCaseItem } from "@/api/governance";
import { formatApiError } from "@/api/client";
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
  releaseId: string | null;
  releaseCases: EvalCaseItem[];
  readOnly?: boolean;
  addedTools?: string[];
}

const VALID_KINDS = new Set<EvalCaseItem["kind"]>(["positive", "out_of_scope", "permission", "tenant"]);
const splitCsv = (v: string) => v.split(",").map((s) => s.trim()).filter(Boolean);
const strList = (v: unknown) => (Array.isArray(v) ? v.map(String).filter(Boolean) : []);

function normalizeCase(raw: Record<string, unknown>): EvalCaseItem {
  const k = String(raw.kind ?? "positive") as EvalCaseItem["kind"];
  const kind = VALID_KINDS.has(k) ? k : "positive";
  const roles = strList(raw.roles);
  return {
    id: String(raw.id ?? "").trim(),
    kind,
    query: String(raw.query ?? "").trim(),
    roles: roles.length > 0 ? roles : ["admin"],
    expected_tools: strList(raw.expected_tools),
    forbidden_tools: strList(raw.forbidden_tools),
    expected_empty: Boolean(raw.expected_empty ?? kind === "out_of_scope"),
  };
}

function toEditable(cases: EvalCaseItem[], prefix = "row"): EditableCase[] {
  return cases.map((c, idx) => ({
    ...normalizeCase(c as unknown as Record<string, unknown>),
    _key: `${prefix}_${c.id}_${idx}`,
    _selected: true,
  }));
}

function stripUiFields(rows: EditableCase[]): EvalCaseItem[] {
  return rows.filter((r) => r._selected).map((r) => normalizeCase(r as unknown as Record<string, unknown>));
}

export function EvalSetEditor({ releaseId, releaseCases, readOnly = false, addedTools = [] }: EvalSetEditorProps) {
  const qc = useQueryClient();
  const importInputRef = useRef<HTMLInputElement | null>(null);
  const [rows, setRows] = useState<EditableCase[]>([]);
  const [toolFilter, setToolFilter] = useState("");
  const [keyword, setKeyword] = useState("");

  useEffect(() => setRows(toEditable(releaseCases ?? [])), [releaseCases]);

  const allToolsInSet = useMemo(() => {
    const s = new Set<string>(addedTools);
    for (const r of rows) for (const t of r.expected_tools) s.add(t);
    return Array.from(s).sort();
  }, [rows, addedTools]);

  const filteredRows = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    return rows.filter(
      (r) =>
        (!toolFilter || r.expected_tools.includes(toolFilter)) &&
        (!kw ||
          r.query.toLowerCase().includes(kw) ||
          r.id.toLowerCase().includes(kw) ||
          r.expected_tools.some((t) => t.toLowerCase().includes(kw))),
    );
  }, [rows, toolFilter, keyword]);

  const selectedCount = useMemo(() => rows.filter((r) => r._selected).length, [rows]);
  const disabled = readOnly || !releaseId;

  const saveMutation = useMutation({
    mutationFn: async () => {
      if (!releaseId) throw new Error("请先同步创建发布批次后再保存题集");
      const activeCases = stripUiFields(rows);
      if (activeCases.some((c) => !c.id || !c.query)) throw new Error("存在空的用例 ID 或 query，请补全后再保存");
      await governanceApi.saveReleaseEvalCases(releaseId, activeCases);
      return activeCases.length;
    },
    onSuccess: (count) => {
      toast.success(`已保存 ${count} 条测试题至批次 ${releaseId} (PostgreSQL)`);
      if (releaseId) {
        qc.invalidateQueries({ queryKey: ["release", releaseId] });
        qc.invalidateQueries({ queryKey: ["releases"] });
      }
    },
    onError: (err) => toast.error(formatApiError(err)),
  });

  const updateRow = (key: string, patch: Partial<EditableCase>) =>
    setRows((prev) => prev.map((r) => (r._key === key ? { ...r, ...patch } : r)));

  const addNewRow = () => {
    const tool = toolFilter || addedTools[0] || "";
    setRows((prev) => [
      {
        _key: `new_${Date.now()}_${Math.random()}`,
        _selected: true,
        id: `${tool || "custom_case"}:manual_${Date.now().toString(36).slice(-4)}`,
        kind: "positive",
        query: "",
        roles: ["admin"],
        expected_tools: tool ? [tool] : [],
        forbidden_tools: [],
        expected_empty: false,
      },
      ...prev,
    ]);
  };

  const handleImportJson = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    try {
      const parsed = JSON.parse(await file.text()) as unknown;
      const list = Array.isArray(parsed)
        ? parsed
        : parsed && typeof parsed === "object" && Array.isArray((parsed as { cases?: unknown }).cases)
          ? (parsed as { cases: unknown[] }).cases
          : null;
      if (!list) throw new Error("JSON 格式无效：需为用例数组或含 cases 数组的对象");
      const imported = list.map((item, i) => {
        if (!item || typeof item !== "object") throw new Error(`第 ${i + 1} 条用例格式无效`);
        const norm = normalizeCase(item as Record<string, unknown>);
        if (!norm.id || !norm.query) throw new Error(`第 ${i + 1} 条用例缺少 id 或 query`);
        return norm;
      });
      setRows((prev) => {
        const merged = new Map<string, EditableCase>(prev.map((r) => [r.id.trim() || r._key, r]));
        for (const c of toEditable(imported, `imp_${Date.now()}`)) merged.set(c.id, c);
        return Array.from(merged.values());
      });
      toast.success(`已导入 ${imported.length} 条测试题（请核对后点击「保存题集」写入 PostgreSQL）`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "导入 JSON 失败");
    }
  };

  const handleExportJson = () => {
    const url = URL.createObjectURL(
      new Blob([JSON.stringify({ release_id: releaseId, cases: stripUiFields(rows) }, null, 2)], { type: "application/json" }),
    );
    const a = Object.assign(document.createElement("a"), { href: url, download: `${releaseId ?? "batch"}_eval_cases.json` });
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="space-y-4">
      <input ref={importInputRef} type="file" accept="application/json,.json" className="hidden" onChange={handleImportJson} />

      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#E8E5DF] bg-white p-4">
        <div className="flex flex-wrap items-center gap-2.5">
          <span className="text-xs text-[#6A665E]">
            {releaseId ? (
              <>当前批次新增测试题 <code className="font-mono font-medium text-[#1F1E1C]">{releaseId}</code>（权威保存至 PostgreSQL；评测时自动与正式基线历史题集合并去重）</>
            ) : (
              "请先完成步骤 ① 拉取同步以生成发布批次"
            )}
          </span>
          <Badge variant="neutral">已勾选 {selectedCount} / {rows.length} 条</Badge>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={addNewRow}>
            <Plus className="h-3.5 w-3.5" />新增测试题
          </Button>
          <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={() => importInputRef.current?.click()}>
            <Upload className="h-3.5 w-3.5" />导入 JSON
          </Button>
          <Button type="button" variant="outline" size="sm" disabled={rows.length === 0} onClick={handleExportJson}>
            <Download className="h-3.5 w-3.5" />导出 JSON
          </Button>
          <Button type="button" size="sm" disabled={disabled || saveMutation.isPending} onClick={() => saveMutation.mutate()}>
            <Save className="h-3.5 w-3.5" />{saveMutation.isPending ? "保存中..." : "保存题集"}
          </Button>
        </div>
      </div>

      {saveMutation.error && <ErrorAlert error={saveMutation.error} title="保存批次题集失败" />}

      <div className="flex flex-wrap items-center gap-3">
        <div className="relative min-w-60 flex-1 max-w-xs">
          <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-[#969086]" />
          <Input value={keyword} onChange={(e) => setKeyword(e.target.value)} placeholder="按 query / 用例 ID / 工具名搜索" className="pl-8 text-xs" />
        </div>
        <NativeSelect value={toolFilter} onChange={(e) => setToolFilter(e.target.value)} className="text-xs font-mono">
          <option value="">全部工具 ({allToolsInSet.length})</option>
          {allToolsInSet.map((t) => <option key={t} value={t}>{t}</option>)}
        </NativeSelect>
      </div>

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
                  暂无测试题。请先执行步骤 ①② 同步服务，或点击「新增测试题」/「导入 JSON」。
                </td>
              </tr>
            ) : (
              filteredRows.map((row) => (
                <tr key={row._key} className={row._selected ? "bg-white" : "bg-[#FAF9F7] opacity-60"}>
                  <td className="px-3 py-2.5 text-center align-top">
                    <Checkbox checked={row._selected} disabled={disabled} onCheckedChange={(v) => updateRow(row._key, { _selected: Boolean(v) })} />
                  </td>
                  <td className="space-y-1.5 px-3 py-2 align-top">
                    <Input value={row.id} disabled={disabled} onChange={(e) => updateRow(row._key, { id: e.target.value })} className="h-7 px-2 font-mono text-[11px]" />
                    <NativeSelect value={row.kind} disabled={disabled} onChange={(e) => updateRow(row._key, { kind: e.target.value as EvalCaseItem["kind"] })} className="h-7 w-full px-1.5 text-[11px]">
                      <option value="positive">positive (正例)</option>
                      <option value="out_of_scope">out_of_scope (域外)</option>
                      <option value="permission">permission (权限负例)</option>
                      <option value="tenant">tenant (租户负例)</option>
                    </NativeSelect>
                  </td>
                  <td className="px-3 py-2 align-top">
                    <Input value={row.query} disabled={disabled} onChange={(e) => updateRow(row._key, { query: e.target.value })} placeholder="输入模拟真实用户的口语提问" className="h-8 text-xs" />
                  </td>
                  <td className="px-3 py-2 align-top">
                    <Input value={row.expected_tools.join(", ")} disabled={disabled} onChange={(e) => updateRow(row._key, { expected_tools: splitCsv(e.target.value) })} placeholder="tool_a, tool_b" className="h-8 font-mono text-[11px]" />
                  </td>
                  <td className="px-3 py-2 align-top">
                    <Input value={row.roles.join(", ")} disabled={disabled} onChange={(e) => updateRow(row._key, { roles: splitCsv(e.target.value) })} placeholder="common, admin" className="h-8 font-mono text-[11px]" />
                  </td>
                  <td className="px-2 py-2.5 text-center align-top">
                    <button type="button" disabled={disabled} onClick={() => setRows((p) => p.filter((r) => r._key !== row._key))} title="删除本条" className="rounded p-1 text-[#8C867B] hover:bg-[#FDF0EE] hover:text-[#B9382C] disabled:opacity-40 cursor-pointer">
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
