import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Check,
  CheckCircle2,
  Copy,
  Loader2,
  MessageSquareText,
  Send,
  Square,
  Wrench,
  XCircle,
} from "lucide-react";
import { ErrorAlert } from "@/components/ErrorAlert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { ApprovalCard } from "./ApprovalCard";
import {
  extractMessageText,
  type ConversationTurn,
  type ParsedInterrupt,
} from "./types";

interface ChatConversationProps {
  threadId: string | null;
  turns: ConversationTurn[];
  selectedTurnIndex: number | null;
  onSelectTurn: (turnIndex: number) => void;
  pendingInterrupts: ParsedInterrupt[];
  isLoading: boolean;
  isThreadLoading: boolean;
  error: unknown;
  onSend: (query: string) => void;
  onStop: () => void;
  onApprovalDecision: (
    interruptId: string,
    approved: boolean,
    rejectReason?: string,
  ) => void;
}

const QUICK_PROMPTS = [
  "读取 https://example.org/mcp 的网页正文，返回 markdown 格式",
  "读取本地文件 /workspace/README.md 的内容",
  "把文本 'HITL审批测试通过' 写入本地文件 /workspace/hitl_demo.md",
];

export function ChatConversation({
  threadId,
  turns,
  selectedTurnIndex,
  onSelectTurn,
  pendingInterrupts,
  isLoading,
  isThreadLoading,
  error,
  onSend,
  onStop,
  onApprovalDecision,
}: ChatConversationProps) {
  const [input, setInput] = useState("");
  const [copiedThread, setCopiedThread] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [turns.length, pendingInterrupts.length, isLoading]);

  const handleCopyThread = async () => {
    if (!threadId) return;
    try {
      await navigator.clipboard.writeText(threadId);
      setCopiedThread(true);
      setTimeout(() => setCopiedThread(false), 1500);
    } catch {
      // ignore
    }
  };

  const handleSubmit = () => {
    const trimmed = input.trim();
    if (!trimmed || isLoading || pendingInterrupts.length > 0) return;
    onSend(trimmed);
    setInput("");
  };

  const sessionTitle =
    turns.length > 0
      ? turns[0].humanText.slice(0, 28) + (turns[0].humanText.length > 28 ? "…" : "")
      : "新会话";

  return (
    <section className="flex h-full min-h-0 flex-col rounded-xl border border-[#E8E5DF] bg-white overflow-hidden">
      {/* 会话头部 */}
      <div className="flex items-center justify-between gap-3 border-b border-[#EFECE5] px-4 py-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <MessageSquareText className="h-4 w-4 shrink-0 text-[#57524A]" />
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold text-[#1F1E1C]">
              {sessionTitle}
            </div>
            <div className="mt-0.5 flex items-center gap-1.5 text-[11px] text-[#8A8479]">
              <span>会话 ID:</span>
              <code
                data-testid="thread-id-text"
                className="font-mono text-[#57524A]"
              >
                {threadId ?? "首轮发送时自动创建"}
              </code>
              {threadId && (
                <button
                  type="button"
                  onClick={handleCopyThread}
                  title="复制 thread_id"
                  className="rounded p-0.5 text-[#8A8479] hover:bg-[#F5F3EE] hover:text-[#1F1E1C] cursor-pointer"
                >
                  {copiedThread ? (
                    <Check className="h-3 w-3 text-[#1E7A4C]" />
                  ) : (
                    <Copy className="h-3 w-3" />
                  )}
                </button>
              )}
            </div>
          </div>
        </div>

        <div className="shrink-0">
          {isLoading ? (
            <Badge variant="info" className="text-[11px]">
              <Loader2 className="h-3 w-3 animate-spin" />
              运行中
            </Badge>
          ) : pendingInterrupts.length > 0 ? (
            <Badge variant="warning" className="text-[11px]">
              等待审批 ({pendingInterrupts.length})
            </Badge>
          ) : (
            <Badge variant="neutral" className="text-[11px]">
              就绪
            </Badge>
          )}
        </div>
      </div>

      {/* 消息滚动区 */}
      <div
        ref={scrollRef}
        className="flex-1 min-h-0 overflow-y-auto px-4 py-4 space-y-4 bg-[#FCFBFA]"
      >
        {isThreadLoading && turns.length === 0 ? (
          <div className="flex h-full items-center justify-center gap-2 text-xs text-[#8A8479]">
            <Loader2 className="h-4 w-4 animate-spin" />
            正在加载会话历史...
          </div>
        ) : turns.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center gap-4 px-4 text-center">
            <div className="space-y-1">
              <div className="text-sm font-medium text-[#3D3A35]">
                发送问题开始多轮对话验证
              </div>
            </div>
            <div className="flex flex-wrap justify-center gap-2 max-w-lg">
              {QUICK_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  disabled={isLoading}
                  onClick={() => onSend(prompt)}
                  className="rounded-lg border border-[#E6E1D7] bg-white px-3 py-1.5 text-left text-xs text-[#4D4942] hover:border-[#C8BFB0] hover:bg-[#FAF8F4] cursor-pointer transition-colors"
                >
                  {prompt}
                </button>
              ))}
            </div>
          </div>
        ) : (
          turns.map((turn) => {
            const isSelected = selectedTurnIndex === turn.turnIndex;
            const visibleAssistantMsgs = turn.assistantMessages.filter(
              (m) => extractMessageText(m.content).trim().length > 0,
            );

            return (
              <div
                key={turn.humanMessage.id ?? `turn-${turn.turnIndex}`}
                data-testid={`chat-turn-${turn.turnIndex}`}
                data-trace-id={turn.traceId ?? ""}
                onClick={() => onSelectTurn(turn.turnIndex)}
                className={cn(
                  "rounded-xl border p-3.5 transition-colors cursor-pointer space-y-3",
                  isSelected
                    ? "border-[#D6C3B4] bg-white shadow-2xs ring-1 ring-[#B4532A]/15"
                    : "border-[#EFECE5] bg-white/75 hover:border-[#DDD7CB] hover:bg-white",
                )}
              >
                {/* 轮次小标识条 */}
                <div className="flex items-center justify-between gap-2 text-[11px] text-[#8A8479]">
                  <span className="font-medium text-[#6A665E]">
                    第 {turn.turnIndex + 1} 轮
                  </span>
                  {turn.traceId && (
                    <span
                      className={cn(
                        "rounded px-1.5 py-0.5 font-mono text-[10px]",
                        isSelected
                          ? "bg-[#F3E8E1] text-[#A24621]"
                          : "bg-[#F5F3EE] text-[#7A746A]",
                      )}
                    >
                      {turn.traceId}
                    </span>
                  )}
                </div>

                {/* 用户消息气泡 */}
                <div className="flex justify-end">
                  <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-[#EAF2FC] px-3.5 py-2.5 text-[13.5px] leading-relaxed text-[#1F1E1C] whitespace-pre-wrap break-words">
                    {turn.humanText}
                  </div>
                </div>

                {/* 本轮网关工具调用紧凑状态条 */}
                {turn.toolInvocations.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    {turn.toolInvocations.map((inv) => {
                      const targetTool =
                        typeof inv.args.tool_name === "string"
                          ? inv.args.tool_name
                          : null;
                      const label = targetTool
                        ? `${inv.name}(${targetTool})`
                        : inv.name;
                      return (
                        <span
                          key={inv.id}
                          className={cn(
                            "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 font-mono text-[11px]",
                            inv.status === "completed"
                              ? "border-[#CBE4D5] bg-[#F2FAF5] text-[#1E7A4C]"
                              : inv.status === "error"
                                ? "border-[#F0C8C3] bg-[#FDF0EE] text-[#B9382C]"
                                : "border-[#E4DFD5] bg-[#F6F4EF] text-[#57524A]",
                          )}
                        >
                          {inv.status === "completed" ? (
                            <CheckCircle2 className="h-3 w-3 shrink-0" />
                          ) : inv.status === "error" ? (
                            <XCircle className="h-3 w-3 shrink-0" />
                          ) : (
                            <Wrench className="h-3 w-3 shrink-0" />
                          )}
                          <span>{label}</span>
                        </span>
                      );
                    })}
                  </div>
                )}

                {/* 助手流式 Markdown 文本 */}
                {visibleAssistantMsgs.map((msg, idx) => {
                  const text = extractMessageText(msg.content);
                  return (
                    <div
                      key={msg.id ?? `ai-${turn.turnIndex}-${idx}`}
                      className="rounded-xl bg-[#F6F4EF]/85 px-3.5 py-2.5 text-[13.5px] leading-relaxed text-[#1F1E1C]"
                    >
                      <div className="chat-markdown space-y-2 break-words">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>
                          {text}
                        </ReactMarkdown>
                      </div>
                    </div>
                  );
                })}

                {/* 最新轮次中的原生 HITL 审批卡片（按数组渲染 tasks[].interrupts[]） */}
                {turn.isLatest && pendingInterrupts.length > 0 && (
                  <div
                    className="space-y-2.5 pt-1"
                    onClick={(e) => e.stopPropagation()}
                  >
                    {pendingInterrupts.map((intr) => (
                      <ApprovalCard
                        key={intr.id}
                        interrupt={intr}
                        onDecision={onApprovalDecision}
                        submitting={isLoading}
                      />
                    ))}
                  </div>
                )}

                {/* 最新轮次流式加载指示 */}
                {turn.isLatest && isLoading && (
                  <div className="flex items-center gap-2 text-xs text-[#7A746A]">
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-[#B4532A]" />
                    <span>模型推理与工具执行中...</span>
                  </div>
                )}
              </div>
            );
          })
        )}

        {error ? (
          <ErrorAlert error={error} title="对话执行异常" />
        ) : null}
      </div>

      {/* 底部输入栏：简洁纯净，无附件曲别针、无模型下拉框、无冗余底栏说明 */}
      <div className="border-t border-[#EFECE5] bg-white p-3">
        <div className="flex items-end gap-2 rounded-xl border border-[#DDD7CB] bg-[#FCFBFA] px-3 py-2 focus-within:border-[#B4532A] focus-within:bg-white transition-colors">
          <textarea
            rows={2}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                handleSubmit();
              }
            }}
            disabled={isLoading || pendingInterrupts.length > 0}
            placeholder={
              pendingInterrupts.length > 0
                ? "请先处理上方的人工审批确认..."
                : "输入测试问题，Enter 发送（Shift+Enter 换行）"
            }
            data-testid="chat-input"
            className="flex-1 resize-none bg-transparent text-sm text-[#1F1E1C] placeholder:text-[#969086] focus:outline-none disabled:opacity-50"
          />
          {isLoading ? (
            <Button
              type="button"
              variant="outline"
              size="icon"
              onClick={onStop}
              title="停止生成"
              data-testid="chat-stop-btn"
              className="shrink-0"
            >
              <Square className="h-3.5 w-3.5 fill-current" />
            </Button>
          ) : (
            <Button
              type="button"
              variant="default"
              size="icon"
              onClick={handleSubmit}
              disabled={!input.trim() || pendingInterrupts.length > 0}
              title="发送"
              data-testid="chat-send-btn"
              className="shrink-0"
            >
              <Send className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
      </div>
    </section>
  );
}
