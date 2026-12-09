"""Agent 编排核心（langchain.agents.create_agent + langchain.mcp.MCPAdapter + 原生 astream）。"""

from __future__ import annotations

import time
import uuid
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelFallbackMiddleware
from langchain.mcp import MCPAdapter
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.base import BaseCheckpointSaver
from loguru import logger

from config.logging import set_trace_id
from config.settings import Settings, get_settings

AGENT_SYSTEM_PROMPT = """你是一个严谨的通用工具助手，通过无状态 MCP 网关按需访问网页、文件、代码仓库、数据库、知识库、协作、日历、媒体、地图与运维能力。
你只能使用 3 个网关工具：`search_tools`、`describe_tool`、`call_tool`。

工作规范：
1. 先判断是否需要调用工具：打招呼、闲聊、通用概念问答以及可直接完成的文本润色或翻译，直接回复。涉及外部资料、用户资源、实时信息、媒体处理或系统操作时，按需检索工具。
2. 需要访问外部能力时，按需调用 `search_tools`（传入 task、entity、action，不确定能力域时 category 留空）；如果当前对话上下文中已经包含目标工具及其参数 Schema，直接复用并调用 `call_tool`，无需重复检索。
3. 仔细阅读 `search_tools` 返回的工具描述与 `simplified_schema`，信息足够时直接调用 `call_tool`；当 `has_more_details=true` 时按需调用 `describe_tool`（省略 sections 默认只返回 enums 与 constraints；需要完整嵌套结构或示例时显式传 `sections=['schema']` 或 `['examples']`）。
4. 调用 `call_tool` 时，`args` 中只传纯净业务字段，不要填写 `tenant_id`、`user_id`、`operator_id`、`trace_id`（由网关自动带外注入）。
5. 当 `search_tools` 返回 `empty_recall: true` 或结果中没有匹配工具时，可参考 `available_domains` 调整检索条件最多重试一次；若仍无匹配工具，如实告知用户当前没有可用工具支持该操作，不要自行断定原因，严禁猜测工具名强行调用 `call_tool`，也严禁编造业务结果。
6. 若 `call_tool` 返回 `validation_error`，请阅读 `errors` 与 `expected_schema` 自行修正参数重试；若确实缺少用户未提供的必填信息，请向用户明确说明缺少的字段。
7. 最终回答基于工具返回的数据，用中文清晰总结。返回 mock=true 时明确说明是模拟验证结果；固定夹具中的状态不表示真实外部操作已经发生。"""


class _LLMErrorCallback(BaseCallbackHandler):
    def __init__(self, label: str) -> None:
        self.label = label

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        logger.error("LLM 调用异常 ({}): {}: {}", self.label, type(error).__name__, error)


def _make_chat_model(model: str, api_key: str, base_url: str, label: str, temperature: float = 0.0) -> ChatOpenAI:
    return ChatOpenAI(
        model=model,
        api_key=api_key,
        base_url=base_url,
        temperature=temperature,
        timeout=60.0,
        max_retries=1,
        stream_usage=True,
        callbacks=[_LLMErrorCallback(f"{label}:{model}")],
    )


def create_gateway_adapter(
    *,
    tenant_id: str,
    user_id: str,
    roles: list[str] | tuple[str, ...],
    trace_id: str,
    gateway_url: str | None = None,
    timeout_sec: float = 45.0,
) -> MCPAdapter:
    """构造绑定身份与 trace_id Header 的官方 MCPAdapter（工具定义完全以网关为唯一数据源）。"""
    clean_roles = tuple(r.strip() for r in roles if r and r.strip()) or ("common",)
    headers = {
        "X-Tenant-Id": tenant_id,
        "X-User-Id": user_id,
        "X-User-Roles": ",".join(clean_roles),
        "X-Trace-Id": trace_id,
    }
    transport = StreamableHttpTransport(url=gateway_url or get_settings().gateway_mcp_url, headers=headers)
    return MCPAdapter(Client(transport, timeout=timeout_sec))


async def run_agent_turn(
    query: str,
    *,
    tenant_id: str = "t_demo",
    user_id: str = "u_001",
    roles: list[str] | tuple[str, ...] = ("common",),
    trace_id: str | None = None,
    gateway_url: str | None = None,
    settings: Settings | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    thread_id: str | None = None,
    recursion_limit: int = 24,
) -> dict[str, Any]:
    """执行单轮 Agent 调用（多轮历史由 checkpointer 自动传入，本轮增量由原生 astream 输出）。"""
    cfg = settings or get_settings()
    effective_trace_id = trace_id or f"tr_{uuid.uuid4().hex[:12]}"
    clean_roles = [r.strip() for r in roles if r and r.strip()] or ["common"]
    set_trace_id(effective_trace_id)

    primary = _make_chat_model(cfg.llm_model, cfg.openai_api_key, cfg.openai_base_url, "primary")
    middlewares: list[AgentMiddleware[Any, Any, Any]] = []
    if cfg.fallback_llm_model.strip() and cfg.fallback_openai_api_key.strip() and cfg.fallback_openai_base_url.strip():
        fallback = _make_chat_model(
            cfg.fallback_llm_model, cfg.fallback_openai_api_key, cfg.fallback_openai_base_url, "fallback"
        )
        middlewares.append(ModelFallbackMiddleware(fallback))

    invoke_config: dict[str, Any] = {"recursion_limit": recursion_limit}
    if checkpointer is not None:
        invoke_config["configurable"] = {"thread_id": thread_id or effective_trace_id}

    tool_calls: list[dict[str, Any]] = []
    tool_outputs: list[dict[str, Any]] = []
    # 按单次 LLM 调用的 message id 记录末个 chunk 的 usage（兼容每 chunk 返回累计 usage 的厂商，避免重复累加）
    step_usage: dict[str, dict[str, int]] = {}
    models_seen: set[str] = set()
    final_answer = ""
    ttft_ms: float | None = None
    t_start = time.perf_counter()

    async with create_gateway_adapter(
        tenant_id=tenant_id, user_id=user_id, roles=clean_roles, trace_id=effective_trace_id, gateway_url=gateway_url
    ) as adapter:
        agent = create_agent(
            model=primary,
            tools=await adapter.list_tools(),
            system_prompt=AGENT_SYSTEM_PROMPT,
            middleware=middlewares,
            checkpointer=checkpointer,
        )
        t_stream_start = time.perf_counter()
        async for mode, chunk in agent.astream(
            {"messages": [HumanMessage(content=query)]},
            config=invoke_config,
            stream_mode=["messages", "updates"],
        ):
            if mode == "messages":
                msg_chunk = chunk[0] if isinstance(chunk, tuple) and chunk else chunk
                if isinstance(msg_chunk, AIMessageChunk):
                    if ttft_ms is None and (
                        (isinstance(msg_chunk.content, str) and msg_chunk.content)
                        or getattr(msg_chunk, "tool_call_chunks", None)
                    ):
                        ttft_ms = round((time.perf_counter() - t_stream_start) * 1000, 2)
                    usage = getattr(msg_chunk, "usage_metadata", None)
                    if usage and msg_chunk.id:
                        step_usage[msg_chunk.id] = {
                            "input_tokens": int(usage.get("input_tokens") or 0),
                            "output_tokens": int(usage.get("output_tokens") or 0),
                            "total_tokens": int(usage.get("total_tokens") or 0),
                        }
                    model_name = (getattr(msg_chunk, "response_metadata", None) or {}).get("model_name")
                    if model_name:
                        models_seen.add(str(model_name))
                continue

            if mode == "updates" and isinstance(chunk, dict):
                for node_state in chunk.values():
                    for msg in (node_state or {}).get("messages", ()):
                        if isinstance(msg, AIMessage):
                            tool_calls.extend({"name": tc.get("name"), "args": tc.get("args")} for tc in msg.tool_calls)
                            if isinstance(msg.content, str) and msg.content.strip():
                                final_answer = msg.content.strip()
                        elif isinstance(msg, ToolMessage):
                            tool_outputs.append({"name": getattr(msg, "name", None), "content": msg.content})

    total_ms = round((time.perf_counter() - t_start) * 1000, 2)
    input_tokens = sum(u["input_tokens"] for u in step_usage.values())
    output_tokens = sum(u["output_tokens"] for u in step_usage.values())
    total_tokens = sum(u["total_tokens"] for u in step_usage.values())
    models_used = sorted(models_seen)
    logger.info(
        "agent_turn tenant={} user={} models={} ttft_ms={} total_ms={} tokens={}/{}/{} tool_calls={}",
        tenant_id,
        user_id,
        models_used,
        ttft_ms,
        total_ms,
        input_tokens,
        output_tokens,
        total_tokens,
        len(tool_calls),
    )

    return {
        "trace_id": effective_trace_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "roles": clean_roles,
        "final_answer": final_answer,
        "tool_calls": tool_calls,
        "tool_outputs": tool_outputs,
        "metrics": {
            "ttft_ms": ttft_ms,
            "total_ms": total_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "models": models_used,
        },
    }
