"""LangGraph Agent 编排图（StateGraph(MessagesState) + ToolNode + tools_condition）。"""

from __future__ import annotations

import uuid
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from loguru import logger

from agent.gateway_tools import AgentTurnContext, build_turn_context, create_gateway_langchain_tools
from agent.llm_factory import build_chat_model
from config.logging import set_trace_id
from config.settings import Settings, get_settings

AGENT_SYSTEM_PROMPT = """你是一个严谨的企业级业务助手，通过无状态 MCP 网关按需访问企业后端能力。
你只能使用 3 个网关工具：`search_tools`、`describe_tool`、`call_tool`。

工作规范：
1. 先判断是否需要调用工具：打招呼、闲聊、通用常识/概念问答、文本润色或翻译等不涉及查询企业实时数据或执行系统操作的请求，直接回复，不要调用任何工具。
2. 仅当需要查询企业实时数据或执行业务变更操作时，再按需调用 `search_tools`（传入 task、entity、action）检索可用工具；如果当前对话上下文中已经包含目标工具及其参数 Schema，直接复用并调用 `call_tool`，无需重复检索。
3. 仔细阅读 `search_tools` 返回的工具描述与 `simplified_schema`，信息足够时直接调用 `call_tool`；仅当存在超长枚举或需要完整示例/约束时再调用 `describe_tool`。
4. 调用 `call_tool` 时，`args` 中只传纯净业务字段，不要填写 `tenant_id`、`user_id`、`operator_id`、`trace_id`（由网关自动带外注入）。
5. 当 `search_tools` 返回 `empty_recall: true` 或结果中没有匹配工具时，可参考 `available_domains` 调整检索条件最多重试一次；若仍无匹配工具，如实告知用户当前没有可用工具支持该操作，不要自行断定原因，严禁猜测工具名强行调用 `call_tool`，也严禁编造业务结果。
6. 若 `call_tool` 返回 `validation_error`，请阅读 `errors` 与 `expected_schema` 自行修正参数重试；若确实缺少用户未提供的必填信息，请向用户明确说明缺少的字段。
7. 最终回答请基于工具返回的真实数据，清晰、简洁地用中文总结结果。"""


def build_agent_graph(
    turn_ctx: AgentTurnContext,
    *,
    settings: Settings | None = None,
):
    """为单轮对话构建绑定固定 3 工具的 LangGraph StateGraph。"""
    tools = create_gateway_langchain_tools(turn_ctx)
    llm_with_tools = build_chat_model(settings=settings, tools=tools)

    async def agent_node(state: MessagesState) -> dict[str, Any]:
        messages = state["messages"]
        if not messages or not isinstance(messages[0], SystemMessage):
            messages = [SystemMessage(content=AGENT_SYSTEM_PROMPT), *messages]
        response = await llm_with_tools.ainvoke(messages)
        return {"messages": [response]}

    tool_node = ToolNode(tools)

    workflow = StateGraph(MessagesState)
    workflow.add_node("agent", agent_node)
    workflow.add_node("tools", tool_node)
    workflow.add_edge(START, "agent")
    workflow.add_conditional_edges(
        "agent",
        tools_condition,
        {
            "tools": "tools",
            END: END,
        },
    )
    workflow.add_edge("tools", "agent")
    return workflow.compile()


async def run_agent_turn(
    query: str,
    *,
    tenant_id: str = "t_demo",
    user_id: str = "u_001",
    roles: list[str] | tuple[str, ...] = ("common",),
    trace_id: str | None = None,
    gateway_url: str | None = None,
    settings: Settings | None = None,
    history: list[BaseMessage] | None = None,
    recursion_limit: int = 12,
) -> dict[str, Any]:
    """执行一轮 Agent 编排调用（支持传入多轮历史 messages），返回 trace_id、回答与本轮工具调用轨迹。"""
    effective_trace_id = trace_id or f"tr_{uuid.uuid4().hex[:12]}"
    set_trace_id(effective_trace_id)

    cfg = settings or get_settings()
    turn_ctx = build_turn_context(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        trace_id=effective_trace_id,
        gateway_url=gateway_url or cfg.gateway_mcp_url,
    )
    graph = build_agent_graph(turn_ctx, settings=cfg)

    prior_messages = [m for m in (history or []) if not isinstance(m, SystemMessage)]
    input_messages = [*prior_messages, HumanMessage(content=query)]
    turn_start_idx = len(input_messages)

    logger.info(
        "开始 Agent 单轮执行: tenant={} user={} roles={} history_len={} query={}",
        turn_ctx.tenant_id,
        turn_ctx.user_id,
        list(turn_ctx.roles),
        len(prior_messages),
        query,
    )
    state = await graph.ainvoke(
        {"messages": input_messages},
        config={"recursion_limit": recursion_limit},
    )
    messages = state["messages"]

    tool_calls: list[dict[str, Any]] = []
    final_answer = ""
    for msg in messages[turn_start_idx:]:
        if isinstance(msg, AIMessage):
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    tool_calls.append({"name": tc.get("name"), "args": tc.get("args")})
            if isinstance(msg.content, str) and msg.content.strip():
                final_answer = msg.content.strip()

    return {
        "trace_id": effective_trace_id,
        "tenant_id": turn_ctx.tenant_id,
        "user_id": turn_ctx.user_id,
        "roles": list(turn_ctx.roles),
        "final_answer": final_answer,
        "tool_calls": tool_calls,
        "messages": messages,
    }
