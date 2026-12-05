"""通过 fastmcp.Client 封装无状态 MCP 网关暴露的 3 个固定工具为 LangChain Tool。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from langchain_core.tools import BaseTool, StructuredTool
from loguru import logger
from pydantic import BaseModel, Field

from config.settings import get_settings


@dataclass(frozen=True)
class AgentTurnContext:
    """Agent 单轮对话的身份与追踪上下文。

    trace_id 在每轮用户输入时由 Agent 生成，并在本轮所有网关工具调用中透传，
    使网关在无状态架构下将 search / describe / call 归属到同一条调用链路。
    """

    tenant_id: str
    user_id: str
    roles: tuple[str, ...]
    trace_id: str
    gateway_url: str

    def to_headers(self) -> dict[str, str]:
        return {
            "X-Tenant-Id": self.tenant_id,
            "X-User-Id": self.user_id,
            "X-User-Roles": ",".join(self.roles),
            "X-Trace-Id": self.trace_id,
        }


class SearchToolsInput(BaseModel):
    task: str = Field(..., description="要完成的业务任务描述，例如：查询订单干线物流进度")
    entity: str = Field(..., description="操作对象，例如：订单、库存、资金账户、运单")
    action: str = Field("any", description="动作类型：read / write / delete / any")
    category: str | None = Field(
        None,
        description="可选业务域过滤；不确定时留空，避免误过滤（空召回时可参考网关返回的 available_domains）",
    )
    top_k: int | None = Field(None, description="返回工具数量上限（默认 5，最大 10）")


class DescribeToolInput(BaseModel):
    tool_name: str = Field(..., description="目标工具名称")
    sections: list[str] | None = Field(
        default=None,
        description="需要展开的段落列表，可选 enums / schema / examples / constraints",
    )


class CallToolInput(BaseModel):
    tool_name: str = Field(..., description="通过 search_tools 召回的目标工具名称")
    args: dict[str, Any] = Field(
        default_factory=dict,
        description="纯净业务参数字典（严禁填写 tenant_id / user_id / trace_id，由网关自动注入）",
    )
    schema_version: str | None = Field(
        default=None,
        description="可选，来自 search_tools 的 schema_version 用于一致性校验",
    )


def _make_httpx_factory(timeout_sec: float = 45.0):
    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.setdefault("timeout", httpx2.Timeout(timeout_sec, read=max(timeout_sec, 60.0)))
        return httpx2.AsyncClient(**kwargs)

    return factory


async def _invoke_gateway_tool(
    ctx: AgentTurnContext,
    gateway_tool_name: str,
    arguments: dict[str, Any],
) -> str:
    """使用 fastmcp.Client 真实调用网关 MCP 工具并返回 JSON 字符串给模型。"""
    transport = StreamableHttpTransport(
        url=ctx.gateway_url,
        headers=ctx.to_headers(),
        httpx_client_factory=_make_httpx_factory(45.0),
    )
    logger.info(
        "Agent 调用网关工具: tool={} gateway={} trace={}",
        gateway_tool_name,
        ctx.gateway_url,
        ctx.trace_id,
    )
    async with Client(transport, timeout=45.0) as client:
        result = await client.call_tool(
            gateway_tool_name,
            arguments,
            raise_on_error=True,
        )

    if result.structured_content is not None:
        return json.dumps(result.structured_content, ensure_ascii=False)
    if result.data is not None:
        return json.dumps(result.data, ensure_ascii=False)
    texts = [getattr(block, "text", "") for block in (result.content or [])]
    return "\n".join(texts)


def create_gateway_langchain_tools(turn_ctx: AgentTurnContext) -> list[BaseTool]:
    """创建固定 3 个 LangChain StructuredTool，绑定当前轮次的身份与 trace_id。"""

    async def _search_tools(
        task: str,
        entity: str,
        action: str = "any",
        category: str | None = None,
        top_k: int | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "task": task,
            "entity": entity,
            "action": action,
        }
        if category is not None:
            payload["category"] = category
        if top_k is not None:
            payload["top_k"] = top_k
        return await _invoke_gateway_tool(turn_ctx, "search_tools", payload)

    async def _describe_tool(
        tool_name: str,
        sections: list[str] | None = None,
    ) -> str:
        payload: dict[str, Any] = {"tool_name": tool_name}
        if sections is not None:
            payload["sections"] = sections
        return await _invoke_gateway_tool(turn_ctx, "describe_tool", payload)

    async def _call_tool(
        tool_name: str,
        args: dict[str, Any] | None = None,
        schema_version: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "tool_name": tool_name,
            "args": args or {},
        }
        if schema_version is not None:
            payload["schema_version"] = schema_version
        return await _invoke_gateway_tool(turn_ctx, "call_tool", payload)

    return [
        StructuredTool.from_function(
            coroutine=_search_tools,
            name="search_tools",
            description=(
                "按任务意图检索当前权限可见的下游业务工具与精简入参 Schema。"
                "仅在需要查询企业实时数据或执行业务操作，且当前对话尚未获取目标工具定义时调用；"
                "打招呼、常识问答或纯文本处理无需调用。"
            ),
            args_schema=SearchToolsInput,
        ),
        StructuredTool.from_function(
            coroutine=_describe_tool,
            name="describe_tool",
            description="按需展开某个工具的完整 Schema、超长枚举值、调用示例或安全约束（仅在信息不足时调用）。",
            args_schema=DescribeToolInput,
        ),
        StructuredTool.from_function(
            coroutine=_call_tool,
            name="call_tool",
            description="调用指定下游业务工具执行查询或操作。args 仅填业务字段，无需填 tenant_id/user_id/trace_id。",
            args_schema=CallToolInput,
        ),
    ]


def build_turn_context(
    *,
    tenant_id: str,
    user_id: str,
    roles: list[str] | tuple[str, ...],
    trace_id: str,
    gateway_url: str | None = None,
) -> AgentTurnContext:
    cfg = get_settings()
    clean_roles = tuple(r.strip() for r in roles if r and r.strip()) or ("common",)
    return AgentTurnContext(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=clean_roles,
        trace_id=trace_id,
        gateway_url=gateway_url or cfg.gateway_mcp_url,
    )
