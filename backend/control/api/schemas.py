"""控制面管理 API Pydantic v2 请求与响应契约（单租户默认 t_demo，直接映射现网数据结构）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.gateway.auth import DEFAULT_TENANT_ID


class ServerUpsertRequest(BaseModel):
    """新增或编辑下游 MCP 服务表单。"""

    display_name: str = ""
    transport: Literal["streamable-http", "sse"] = "streamable-http"
    url: str = Field(min_length=1)
    is_enabled: bool = True
    timeout_sec: float = Field(default=30.0, gt=0.0, le=300.0)
    description: str = ""


class SyncRequest(BaseModel):
    """步骤 ①②③：拉取工具、描述整理与待发预入库请求。"""

    server_name: str = Field(min_length=1)
    roles: list[str] | None = None
    disable_missing: bool = False
    force: bool = False
    eval_set_name: str | None = None


class EvalCaseItem(BaseModel):
    """标准 --extra-eval 单条评测用例。"""

    id: str = Field(min_length=1)
    kind: Literal["positive", "out_of_scope", "permission", "tenant"] = "positive"
    query: str = Field(min_length=1)
    tenant_id: str = DEFAULT_TENANT_ID
    roles: list[str] = Field(default_factory=lambda: ["common"])
    expected_tools: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    expected_empty: bool = False


class EvalSetSaveRequest(BaseModel):
    """人工在线编辑确认后的冷启动评测集保存请求。"""

    server_name: str | None = None
    candidate_version: str | None = None
    note: str = ""
    cases: list[EvalCaseItem] = Field(default_factory=list)


class BaselineRefreshRequest(BaseModel):
    """对当前线上生效版本生成/刷新基线评测报告请求。"""

    baseline_name: str = "eval_baseline"
    limit: int | None = Field(default=None, ge=1)
    concurrency: int = Field(default=4, ge=1, le=16)


class GateRequest(BaseModel):
    """步骤 ④：发布前评测请求。"""

    candidate_version: str | None = None
    release_id: str | None = None
    baseline_path: str | None = None
    extra_eval_path: str | None = None
    extra_eval_set_name: str | None = None
    min_cases_per_new_tool: int = Field(default=2, ge=0)
    max_mrr_drop: float = Field(default=0.02, ge=0.0, le=1.0)
    limit: int | None = Field(default=None, ge=1)
    concurrency: int = Field(default=4, ge=1, le=16)
    policy_overrides: dict[str, Any] | None = None


class OverrideRequest(BaseModel):
    """单工具覆盖描述调优（设置或清除 description_override 生成新待发版本）。"""

    tool_name: str = Field(min_length=1)
    description_override: str | None = None
    base_version: str | None = None
    release_id: str | None = None


class ReleaseEvalCasesUpdateRequest(BaseModel):
    """批次候选评测题集保存请求（权威持久化至 PostgreSQL）。"""

    cases: list[EvalCaseItem] = Field(default_factory=list)


class PromoteRequest(BaseModel):
    """步骤 ⑤：发布上线请求。"""

    target_version: str | None = None
    release_id: str | None = None
    expected_active_version: str | None = None
    notes: str = ""
    keep_recent_versions: int = Field(default=5, ge=1, le=50)


class RollbackRequest(BaseModel):
    """一键回滚版本请求（target_version 省略时回滚至 PostgreSQL 记录的上一正式版本）。"""

    target_version: str | None = None
    expected_active_version: str | None = None


class ToggleToolRequest(BaseModel):
    """快通道工具启停请求。"""

    enabled: bool


class SetToolApprovalRequest(BaseModel):
    """快通道工具人工审批开关请求。"""

    require_approval: bool


class IdentityPreviewRequest(BaseModel):
    """对话测试台身份可见性预览请求（单租户，仅按 user_id 与 roles 计算）。"""

    user_id: str = "u_common"
    roles: list[str] = Field(default_factory=lambda: ["common"])
