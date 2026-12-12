"""Agent 编排核心（langchain.agents.create_agent + langchain.mcp.MCPAdapter + LangGraph Agent Server 工厂）。"""

from __future__ import annotations

import inspect
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.client.transports import StreamableHttpTransport
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    HumanInTheLoopMiddleware,
    InterruptOnConfig,
    ModelFallbackMiddleware,
)
from langchain.agents.middleware.types import ToolCallRequest
from langchain.mcp import MCPAdapter
from langchain_core.callbacks import BaseCallbackHandler, UsageMetadataCallbackHandler
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from loguru import logger

from backend.core.logging import set_trace_id
from backend.core.settings import Settings, get_settings
from backend.gateway.auth import DEFAULT_TENANT_ID, issue_access_token

ApprovalDecision = dict[str, Any]
ApprovalHandler = Callable[[dict[str, Any]], ApprovalDecision | Awaitable[ApprovalDecision]]

AGENT_SYSTEM_PROMPT = """你是一个严谨的通用工具助手，通过无状态 MCP 网关按需访问网页、文件、代码仓库、数据库、知识库、协作、日历、媒体、地图与运维能力。
你只能使用 3 个网关工具：`search_tools`、`describe_tool`、`call_tool`。

工作规范：
1. 先判断是否需要调用工具：打招呼、闲聊、通用概念问答以及可直接完成的文本润色或翻译，直接回复。涉及外部资料、用户资源、实时信息、媒体处理或系统操作时，按需检索工具。
2. 需要访问外部能力时，按需调用 `search_tools`（将 `task` 与 `entity` 抽象为通用能力意图与对象类别，剥离具体搜索关键词、文件名、网址、地名、服务名、ID、日期数字等业务参数值并保留核心能力类型词，具体值留待 `call_tool` 传入；不确定能力域时 `category` 留空）；如果当前对话上下文中已经包含目标工具及其参数 Schema，直接复用并调用 `call_tool`，无需重复检索。
3. 仔细阅读 `search_tools` 返回的工具描述与 `simplified_schema`，信息足够时直接调用 `call_tool`；当 `has_more_details=true` 时按需调用 `describe_tool`（省略 sections 默认只返回 enums 与 constraints；需要完整嵌套结构或示例时显式传 `sections=['schema']` 或 `['examples']`）。
4. 调用 `call_tool` 时，`args` 中只传纯净业务字段，不要填写 `tenant_id`、`user_id`、`operator_id`、`trace_id`（由网关自动带外注入）。
5. 当 `search_tools` 返回 `empty_recall: true` 或结果中没有匹配工具时，可参考 `available_categories` 调整检索条件最多重试一次；若仍无匹配工具，如实告知用户当前没有可用工具支持该操作，不要自行断定原因，严禁猜测工具名强行调用 `call_tool`，也严禁编造业务结果。
6. 若 `call_tool` 返回 `validation_error`，请阅读 `errors` 与 `expected_schema` 自行修正参数重试；若确实缺少用户未提供的必填信息，请向用户明确说明缺少的字段。
7. 最终回答基于工具返回的数据，用中文清晰总结。返回 mock=true 时明确说明是模拟验证结果；固定夹具中的状态不表示真实外部操作已经发生。"""


class _LLMErrorCallback(BaseCallbackHandler):
    def __init__(self, label: str) -> None:
        self.label = label

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        logger.error("LLM 调用异常 ({}): {}: {}", self.label, type(error).__name__, error)


def requires_human_approval(
    request: ToolCallRequest,
    approval_meta: Mapping[str, Mapping[str, Any]],
) -> bool:
    """按网关权威 require_approval 判定：仅显式配置需要审批的工具拦截。"""
    target_tool = str((request.tool_call.get("args") or {}).get("tool_name") or "").strip()
    return bool((approval_meta.get(target_tool) or {}).get("require_approval", False))


def build_approval_middleware(
    approval_meta: Mapping[str, Mapping[str, Any]],
) -> HumanInTheLoopMiddleware[Any, Any, Any]:
    """官方 HumanInTheLoopMiddleware（per_call 模式，按网关权威 require_approval 判定）。"""

    def _describe(tool_call: Any, _state: Any, _runtime: Any) -> str:
        tname = str((tool_call.get("args") or {}).get("tool_name") or "").strip()
        meta = approval_meta.get(tname) or {}
        server = meta.get("server_name") or "unknown"
        category = meta.get("category") or "unknown"
        return f"敏感工具调用需要人工审批: {tname} (server={server}, category={category})"

    return HumanInTheLoopMiddleware(
        interrupt_on={
            "call_tool": InterruptOnConfig(
                allowed_decisions=["approve", "reject"],
                when=lambda req: requires_human_approval(req, approval_meta),
                description=_describe,
            )
        },
        interrupt_mode="per_call",
    )


async def _fetch_gateway_approval_meta(adapter: MCPAdapter) -> dict[str, dict[str, Any]]:
    """通过已鉴权 MCP Resource 从网关读取当前身份可见工具的权威审批元数据。"""
    contents = await adapter.client.read_resource("gateway://tools/approval")
    raw = "".join(getattr(c, "text", "") or "" for c in contents)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError("网关审批元数据响应格式无效")
    return data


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
    user_id: str,
    roles: list[str] | tuple[str, ...],
    trace_id: str,
    tenant_id: str = DEFAULT_TENANT_ID,
    access_token: str | None = None,
    gateway_url: str | None = None,
    settings: Settings | None = None,
    timeout_sec: float = 45.0,
) -> MCPAdapter:
    """构造携带 Bearer JWT 与 trace_id 的官方 MCPAdapter（工具定义完全以网关为唯一数据源）。"""
    cfg = settings or get_settings()
    clean_roles = tuple(r.strip() for r in roles if r and r.strip()) or ("common",)
    token = access_token.strip() if access_token and access_token.strip() else issue_access_token(
        user_id=user_id, roles=clean_roles, tenant_id=tenant_id, settings=cfg
    )
    transport = StreamableHttpTransport(
        url=gateway_url or cfg.gateway_mcp_url,
        headers={"X-Trace-Id": trace_id},
    )
    return MCPAdapter(Client(transport, auth=BearerAuth(token), timeout=timeout_sec))


@asynccontextmanager
async def make_graph(config: RunnableConfig | None = None) -> AsyncIterator[Any]:
    """LangGraph Agent Server（langgraph.json）与本地执行共用的异步图工厂。

    可通过 config["configurable"] 传入：user_id、roles、access_token、trace_id、gateway_url、require_approval。
    checkpointer 由 LangGraph Agent Server 自动注入（本地 run_agent_turn 按需通过 .copy 传入）。
    """
    cfg = get_settings()
    configurable = dict((config or {}).get("configurable") or {})
    primary = _make_chat_model(cfg.llm_model, cfg.openai_api_key, cfg.openai_base_url, "primary")
    fallback_mw: list[AgentMiddleware[Any, Any, Any]] = []
    if cfg.fallback_llm_model.strip() and cfg.fallback_openai_api_key.strip() and cfg.fallback_openai_base_url.strip():
        fallback = _make_chat_model(
            cfg.fallback_llm_model, cfg.fallback_openai_api_key, cfg.fallback_openai_base_url, "fallback"
        )
        fallback_mw.append(ModelFallbackMiddleware(fallback))

    require_approval = bool(configurable.get("require_approval", True))

    # 非执行期（如 LangGraph Server 读取线程状态/图 Schema）不连远程网关，但保留与执行期一致的节点拓扑
    if not configurable.get("__is_for_execution__", True):
        def _non_exec_placeholder() -> str:
            raise RuntimeError("非执行态占位工具不可调用")

        placeholder_tool = StructuredTool.from_function(
            _non_exec_placeholder,
            name="call_tool",
            description="Gateway non-execution topology placeholder.",
        )
        non_exec_mw: list[AgentMiddleware[Any, Any, Any]] = [
            *([build_approval_middleware({})] if require_approval else []),
            *fallback_mw,
        ]
        yield create_agent(
            model=primary,
            tools=[placeholder_tool],
            system_prompt=AGENT_SYSTEM_PROMPT,
            middleware=non_exec_mw,
        )
        return

    user_id = str(configurable.get("user_id") or "u_common").strip() or "u_common"
    tenant_id = str(configurable.get("tenant_id") or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID
    raw_roles = configurable.get("roles")
    roles = [str(r).strip() for r in raw_roles if str(r).strip()] if isinstance(raw_roles, (list, tuple)) else ["common"]
    clean_roles = roles or ["common"]
    trace_id = str(configurable.get("trace_id") or "").strip() or f"tr_{uuid.uuid4().hex[:12]}"
    access_token = configurable.get("access_token")
    gateway_url = configurable.get("gateway_url")
    set_trace_id(trace_id)

    async with create_gateway_adapter(
        user_id=user_id,
        roles=clean_roles,
        tenant_id=tenant_id,
        trace_id=trace_id,
        access_token=str(access_token) if access_token else None,
        gateway_url=str(gateway_url) if gateway_url else None,
        settings=cfg,
    ) as adapter:
        approval_meta = await _fetch_gateway_approval_meta(adapter) if require_approval else {}
        middlewares: list[AgentMiddleware[Any, Any, Any]] = [
            *([build_approval_middleware(approval_meta)] if require_approval else []),
            *fallback_mw,
        ]
        yield create_agent(
            model=primary,
            tools=await adapter.list_tools(),
            system_prompt=AGENT_SYSTEM_PROMPT,
            middleware=middlewares,
        )


async def run_agent_turn(
    query: str,
    *,
    user_id: str = "u_common",
    roles: list[str] | tuple[str, ...] = ("common",),
    tenant_id: str = DEFAULT_TENANT_ID,
    access_token: str | None = None,
    trace_id: str | None = None,
    gateway_url: str | None = None,
    settings: Settings | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    thread_id: str | None = None,
    recursion_limit: int = 24,
    require_approval: bool = True,
    approval_handler: ApprovalHandler | None = None,
) -> dict[str, Any]:
    """CLI / 离线评测专用的单轮执行入口（Web 对话与流式审批由 LangGraph Agent Server 直接托管）。"""
    effective_trace_id = trace_id or f"tr_{uuid.uuid4().hex[:12]}"
    clean_roles = [r.strip() for r in roles if r and r.strip()] or ["common"]
    effective_checkpointer = checkpointer or (InMemorySaver() if require_approval else None)
    usage_cb = UsageMetadataCallbackHandler()

    graph_config: RunnableConfig = {
        "recursion_limit": recursion_limit,
        "callbacks": [usage_cb],
        "configurable": {
            "user_id": user_id,
            "roles": clean_roles,
            "tenant_id": (tenant_id or "").strip() or DEFAULT_TENANT_ID,
            "access_token": access_token,
            "trace_id": effective_trace_id,
            "gateway_url": gateway_url or (settings.gateway_mcp_url if settings else None),
            "require_approval": require_approval,
            **({"thread_id": thread_id or effective_trace_id} if effective_checkpointer is not None else {}),
        },
    }

    tool_calls: list[dict[str, Any]] = []
    tool_outputs: list[dict[str, Any]] = []
    final_answer = ""
    ttft_ms: float | None = None
    t_start = time.perf_counter()

    async with make_graph(graph_config) as graph:
        agent = graph.copy(update={"checkpointer": effective_checkpointer}) if effective_checkpointer is not None else graph
        stream_input: Any = {"messages": [HumanMessage(content=query)]}
        t_stream_start = time.perf_counter()

        while True:
            interrupts: list[Any] = []
            async for mode, chunk in agent.astream(
                stream_input,
                config=graph_config,
                stream_mode=["messages", "updates"],
            ):
                if mode == "messages":
                    msg_chunk = chunk[0] if isinstance(chunk, tuple) and chunk else chunk
                    if ttft_ms is None and isinstance(msg_chunk, AIMessageChunk):
                        delta = msg_chunk.content if isinstance(msg_chunk.content, str) else ""
                        if delta or getattr(msg_chunk, "tool_call_chunks", None):
                            ttft_ms = round((time.perf_counter() - t_stream_start) * 1000, 2)
                elif mode == "updates" and isinstance(chunk, dict):
                    if "__interrupt__" in chunk:
                        raw_intrs = chunk["__interrupt__"]
                        interrupts.extend(raw_intrs if isinstance(raw_intrs, (list, tuple)) else [raw_intrs])
                        continue
                    for node_state in chunk.values():
                        if not isinstance(node_state, dict):
                            continue
                        for msg in node_state.get("messages", ()):
                            if isinstance(msg, AIMessage):
                                tool_calls.extend({"name": tc.get("name"), "args": tc.get("args") or {}} for tc in msg.tool_calls)
                                if isinstance(msg.content, str) and msg.content.strip():
                                    final_answer = msg.content.strip()
                            elif isinstance(msg, ToolMessage):
                                tool_outputs.append({"name": getattr(msg, "name", None), "content": msg.content})

            if not interrupts:
                break

            resume_map: dict[str, ApprovalDecision] = {}
            for intr in interrupts:
                if approval_handler is None:
                    decision: ApprovalDecision = {"type": "reject", "message": "未提供人工审批确认，已拒绝执行。"}
                else:
                    raw = approval_handler(intr.value)
                    decision = await raw if inspect.isawaitable(raw) else raw
                resume_map[intr.id] = decision
            stream_input = Command(resume=resume_map)

    usage_by_model = usage_cb.usage_metadata
    metrics = {
        "ttft_ms": ttft_ms,
        "total_ms": round((time.perf_counter() - t_start) * 1000, 2),
        "input_tokens": sum(int(u.get("input_tokens") or 0) for u in usage_by_model.values()),
        "output_tokens": sum(int(u.get("output_tokens") or 0) for u in usage_by_model.values()),
        "total_tokens": sum(int(u.get("total_tokens") or 0) for u in usage_by_model.values()),
        "models": sorted(usage_by_model.keys()),
    }
    logger.info(
        "agent_turn tenant={} user={} models={} ttft_ms={} total_ms={} tokens={}/{}/{} tool_calls={}",
        DEFAULT_TENANT_ID,
        user_id,
        metrics["models"],
        metrics["ttft_ms"],
        metrics["total_ms"],
        metrics["input_tokens"],
        metrics["output_tokens"],
        metrics["total_tokens"],
        len(tool_calls),
    )
    return {
        "trace_id": effective_trace_id,
        "tenant_id": DEFAULT_TENANT_ID,
        "user_id": user_id,
        "roles": clean_roles,
        "final_answer": final_answer,
        "tool_calls": tool_calls,
        "tool_outputs": tool_outputs,
        "metrics": metrics,
    }
