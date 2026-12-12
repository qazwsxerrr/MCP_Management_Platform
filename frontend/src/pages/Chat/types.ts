import type {
  AIMessage,
  DefaultToolCall,
  HumanMessage,
  Interrupt,
  Message,
  ToolMessage,
} from "@langchain/langgraph-sdk";

export interface ChatGraphState extends Record<string, unknown> {
  messages: Message[];
}

export interface ChatConfigurable extends Record<string, unknown> {
  user_id: string;
  roles: string[];
  trace_id: string;
  require_approval: boolean;
}

export interface ParsedInterrupt {
  id: string;
  toolName: string;
  args: Record<string, unknown>;
  schemaVersion: string | null;
  serverName: string | null;
  category: string | null;
  description: string;
  allowedDecisions: string[];
  rawValue: unknown;
}

export interface TurnToolInvocation {
  id: string;
  name: string;
  args: Record<string, unknown>;
  resultMessage?: ToolMessage;
  parsedResult: Record<string, unknown> | null;
  rawResultText: string;
  status: "pending" | "completed" | "error";
}

export interface TurnTokenUsage {
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
}

export interface ConversationTurn {
  turnIndex: number;
  humanMessage: HumanMessage;
  humanText: string;
  traceId: string | null;
  messages: Message[];
  toolInvocations: TurnToolInvocation[];
  assistantMessages: AIMessage[];
  tokenUsage: TurnTokenUsage;
  isLatest: boolean;
}

export function generateTraceId(): string {
  const bytes = new Uint8Array(6);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i++) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `tr_web_${hex}`;
}

export function extractMessageText(content: Message["content"]): string {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part;
        if (part && typeof part === "object" && "text" in part && typeof part.text === "string") {
          return part.text;
        }
        return "";
      })
      .filter(Boolean)
      .join("\n");
  }
  return "";
}

export function tryParseJsonObject(raw: unknown): Record<string, unknown> | null {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    return raw as Record<string, unknown>;
  }
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) return null;
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch {
    return null;
  }
  return null;
}

export function parseInterruptItem(intr: Interrupt<unknown>): ParsedInterrupt | null {
  if (!intr.id) return null;
  const val = intr.value;
  if (!val || typeof val !== "object" || Array.isArray(val)) return null;
  const obj = val as Record<string, unknown>;

  const outerArgs =
    obj.args && typeof obj.args === "object" && !Array.isArray(obj.args)
      ? (obj.args as Record<string, unknown>)
      : {};

  const toolName =
    typeof outerArgs.tool_name === "string" && outerArgs.tool_name.trim()
      ? outerArgs.tool_name.trim()
      : typeof obj.name === "string"
        ? obj.name
        : "unknown_tool";

  let innerArgs: Record<string, unknown> = {};
  if (outerArgs.args && typeof outerArgs.args === "object" && !Array.isArray(outerArgs.args)) {
    innerArgs = outerArgs.args as Record<string, unknown>;
  } else if (typeof outerArgs.args === "string") {
    innerArgs = tryParseJsonObject(outerArgs.args) ?? { raw: outerArgs.args };
  }

  const schemaVersion =
    typeof outerArgs.schema_version === "string" && outerArgs.schema_version.trim()
      ? outerArgs.schema_version.trim()
      : null;

  const description = typeof obj.description === "string" ? obj.description : "";
  const serverMatch = description.match(/server=([^,)\s]+)/);
  const categoryMatch = description.match(/category=([^,)\s]+)/);

  const allowedRaw = obj.allowed_decisions ?? obj.allowedDecisions;
  const allowedDecisions = Array.isArray(allowedRaw)
    ? allowedRaw.map((x) => String(x))
    : ["approve", "reject"];

  return {
    id: intr.id,
    toolName,
    args: innerArgs,
    schemaVersion,
    serverName: serverMatch ? serverMatch[1] : null,
    category: categoryMatch ? categoryMatch[1] : null,
    description,
    allowedDecisions,
    rawValue: val,
  };
}

export function groupMessagesIntoTurns(messages: Message[]): ConversationTurn[] {
  const turns: ConversationTurn[] = [];
  let currentHuman: HumanMessage | null = null;
  let currentMsgs: Message[] = [];

  const flush = () => {
    if (!currentHuman) return;

    const toolMessagesById = new Map<string, ToolMessage>();
    for (const m of currentMsgs) {
      if (m.type === "tool") {
        toolMessagesById.set(m.tool_call_id, m);
      }
    }

    const toolInvocations: TurnToolInvocation[] = [];
    const assistantMessages: AIMessage[] = [];
    let inputTokens = 0;
    let outputTokens = 0;
    let totalTokens = 0;
    let fallbackTraceId: string | null = null;

    for (const m of currentMsgs) {
      if (m.type === "ai") {
        assistantMessages.push(m);
        if (m.usage_metadata) {
          inputTokens += Number(m.usage_metadata.input_tokens || 0);
          outputTokens += Number(m.usage_metadata.output_tokens || 0);
          totalTokens += Number(m.usage_metadata.total_tokens || 0);
        }
        const calls: DefaultToolCall[] = m.tool_calls ?? [];
        for (let idx = 0; idx < calls.length; idx++) {
          const tc = calls[idx];
          const tcId = tc.id ?? `${m.id ?? "ai"}_${idx}`;
          const resMsg = tc.id ? toolMessagesById.get(tc.id) : undefined;
          const rawResultText = resMsg ? extractMessageText(resMsg.content) : "";
          const parsedResult = resMsg ? tryParseJsonObject(rawResultText) : null;
          if (!fallbackTraceId && parsedResult && typeof parsedResult.trace_id === "string") {
            fallbackTraceId = parsedResult.trace_id;
          }
          let status: TurnToolInvocation["status"] = "pending";
          if (resMsg) {
            const explicitErr =
              resMsg.status === "error" ||
              (parsedResult !== null && parsedResult.ok === false);
            status = explicitErr ? "error" : "completed";
          }
          toolInvocations.push({
            id: tcId,
            name: tc.name,
            args: tc.args && typeof tc.args === "object" ? tc.args : {},
            resultMessage: resMsg,
            parsedResult,
            rawResultText,
            status,
          });
        }
      }
    }

    const kwTraceId =
      typeof currentHuman.additional_kwargs?.trace_id === "string" &&
      currentHuman.additional_kwargs.trace_id.trim()
        ? currentHuman.additional_kwargs.trace_id.trim()
        : null;

    turns.push({
      turnIndex: turns.length,
      humanMessage: currentHuman,
      humanText: extractMessageText(currentHuman.content),
      traceId: kwTraceId ?? fallbackTraceId,
      messages: currentMsgs,
      toolInvocations,
      assistantMessages,
      tokenUsage: { inputTokens, outputTokens, totalTokens },
      isLatest: false,
    });
  };

  for (const msg of messages) {
    if (msg.type === "human") {
      flush();
      currentHuman = msg;
      currentMsgs = [];
    } else if (currentHuman) {
      currentMsgs.push(msg);
    }
  }
  flush();

  if (turns.length > 0) {
    turns[turns.length - 1].isLatest = true;
  }

  return turns;
}
