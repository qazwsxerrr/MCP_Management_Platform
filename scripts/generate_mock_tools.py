"""生成 100 个覆盖 8 大业务域的 Mock 工具元数据，并执行 JSON Schema 2020-12 与安全约束校验。

运行方式：
    .venv\\Scripts\\python.exe scripts\\generate_mock_tools.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_PATH = PROJECT_ROOT / "data" / "mock_tools_data.json"

SCHEMA_URI = "https://json-schema.org/draft/2020-12/schema"
FORBIDDEN_PARAM_FIELDS = {"tenant_id", "operator_id", "user_id", "trace_id"}


def _schema(
    properties: dict[str, Any],
    required: list[str] | None = None,
    *,
    additional_properties: bool = False,
) -> dict[str, Any]:
    return {
        "$schema": SCHEMA_URI,
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": additional_properties,
    }


def _str(desc: str, *, enum: list[str] | None = None, min_len: int | None = None, pattern: str | None = None) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "string", "description": desc}
    if enum is not None:
        prop["enum"] = enum
    if min_len is not None:
        prop["minLength"] = min_len
    if pattern is not None:
        prop["pattern"] = pattern
    return prop


def _int(desc: str, *, minimum: int | None = None, maximum: int | None = None, default: int | None = None) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "integer", "description": desc}
    if minimum is not None:
        prop["minimum"] = minimum
    if maximum is not None:
        prop["maximum"] = maximum
    if default is not None:
        prop["default"] = default
    return prop


def _num(desc: str, *, minimum: float | None = None, maximum: float | None = None) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "number", "description": desc}
    if minimum is not None:
        prop["minimum"] = minimum
    if maximum is not None:
        prop["maximum"] = maximum
    return prop


def _bool(desc: str, *, default: bool | None = None) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "boolean", "description": desc}
    if default is not None:
        prop["default"] = default
    return prop


def _arr(desc: str, item_schema: dict[str, Any], *, min_items: int | None = None) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "array", "description": desc, "items": item_schema}
    if min_items is not None:
        prop["minItems"] = min_items
    return prop


def _tool(
    name: str,
    domain: str,
    action: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
    *,
    roles: list[str] | None = None,
    examples: list[dict[str, Any]] | None = None,
    constraints: list[str] | None = None,
    confused_pair: str | None = None,
    cacheable: bool = False,
    cache_ttl_sec: int = 0,
    additional_properties: bool = False,
) -> dict[str, Any]:
    return {
        "tool_name": name,
        "server_name": "mock_fleet",
        "domain": domain,
        "action": action,
        "description": description,
        "input_schema": _schema(
            properties,
            required=required,
            additional_properties=additional_properties,
        ),
        "roles": roles or ["common", "admin"],
        "examples": examples or [],
        "constraints": constraints or [],
        "confused_pair": confused_pair,
        "schema_version": "1.0.0",
        "cacheable": cacheable,
        "cache_ttl_sec": cache_ttl_sec,
        "is_enabled": True,
    }


def build_100_mock_tools() -> list[dict[str, Any]]:
    """构造 8 大业务域共 100 个结构化 Mock 工具（含 12 组易混淆工具对与全部代表性工具）。"""
    tools: list[dict[str, Any]] = []

    # =========================================================================
    # 1. 订单域 order (14 个)
    # =========================================================================
    tools.extend([
        _tool(
            "order_fulfillment_track",
            "order",
            "read",
            "查询订单履约与干线物流实时轨迹，返回承运商、干线节点、当前所在分拨中心及预计送达时间（适用订单号追踪干线运输进度）。",
            {
                "order_no": _str(
                    "订单编号，例如 ORD_9981；用于查询对应订单在履约中心、承运商分拨节点及干线物流全链路的实时签收状态、在途轨迹事件、中转仓停留时长与预计送达时间等完整履约信息（此字段完整说明刻意超过八十个字符用于验证网关精简截断规则）。",
                    min_len=3,
                ),
                "include_raw_events": _bool("是否返回承运商原始扫描事件列表", default=False),
                "segment_type": _str(
                    "物流段过滤类型",
                    enum=["all", "trunk", "last_mile", "customs"],
                ),
            },
            required=["order_no"],
            roles=["common", "support", "ops", "admin"],
            examples=[{"order_no": "ORD_9981", "segment_type": "trunk"}],
            constraints=["仅支持查询近 180 天内的订单履约物流轨迹"],
            confused_pair="logistics_waybill_trace",
            cacheable=False,
        ),
        _tool(
            "order_buyer_profile_get",
            "order",
            "read",
            "根据订单编号反查该笔订单下单买家的联系画像、收货地址等级与风控标签（以订单为主键查买家信息，不查历史订单列表）。",
            {
                "order_no": _str("订单编号，例如 ORD_9981", min_len=3),
                "mask_phone": _bool("是否对买家手机号脱敏返回", default=True),
            },
            required=["order_no"],
            roles=["common", "support", "admin"],
            examples=[{"order_no": "ORD_9981", "mask_phone": True}],
            constraints=["仅返回与该订单关联的买家快照信息"],
            confused_pair="user_order_history_list",
        ),
        _tool(
            "order_detail_get",
            "order",
            "read",
            "按订单号查询订单基础明细，包括商品行、成交金额、优惠分摊、订单状态与下单时间。",
            {
                "order_no": _str("订单编号", min_len=3),
                "include_items": _bool("是否包含商品明细行", default=True),
            },
            required=["order_no"],
            examples=[{"order_no": "ORD_9981", "include_items": True}],
            confused_pair="order_payment_status_get",
        ),
        _tool(
            "order_payment_status_get",
            "order",
            "read",
            "查询订单支付状态、支付渠道、第三方交易流水号及实付金额（聚焦收款支付状态而非商品明细）。",
            {
                "order_no": _str("订单编号", min_len=3),
            },
            required=["order_no"],
            examples=[{"order_no": "ORD_9981"}],
            confused_pair="order_detail_get",
        ),
        _tool(
            "order_status_list",
            "order",
            "read",
            "按订单状态和时间窗口筛选订单摘要列表，用于客服巡检或异常积压排查。",
            {
                "status": _str(
                    "订单状态枚举",
                    enum=["pending_pay", "paid", "shipped", "delivered", "cancelled", "refunding"],
                ),
                "days": _int("回溯天数", minimum=1, maximum=90, default=7),
                "limit": _int("最大返回条数", minimum=1, maximum=100, default=20),
            },
            required=["status"],
            examples=[{"status": "shipped", "days": 7}],
        ),
        _tool(
            "order_cancel_execute",
            "order",
            "write",
            "取消尚未出库的订单并触发释放预占库存，已发货订单请走售后退货流程。",
            {
                "order_no": _str("待取消订单编号", min_len=3),
                "cancel_reason": _str(
                    "取消原因分类",
                    enum=["buyer_request", "out_of_stock", "payment_timeout", "risk_control"],
                ),
                "remark": _str("补充取消说明"),
            },
            required=["order_no", "cancel_reason"],
            roles=["common", "support", "admin"],
            examples=[{"order_no": "ORD_9981", "cancel_reason": "buyer_request"}],
            confused_pair="order_aftersale_return_create",
        ),
        _tool(
            "order_aftersale_return_create",
            "order",
            "write",
            "为已签收或已发货订单创建售后退货申请单，生成退货寄回地址与 RMA 编号。",
            {
                "order_no": _str("订单编号", min_len=3),
                "sku_code": _str("申请退货的 SKU 编码", min_len=2),
                "return_reason": _str("退货原因", enum=["damaged", "wrong_item", "not_needed", "quality_issue"]),
                "quantity": _int("退货数量", minimum=1, maximum=999),
            },
            required=["order_no", "sku_code", "return_reason", "quantity"],
            examples=[{"order_no": "ORD_9981", "sku_code": "SKU-1001", "return_reason": "damaged", "quantity": 1}],
            confused_pair="order_cancel_execute",
        ),
        _tool(
            "order_address_modify",
            "order",
            "write",
            "修改未揽收订单的收货地址与收件人联系方式，已出库拦截需另行发起物流改派。",
            {
                "order_no": _str("订单编号", min_len=3),
                "receiver_name": _str("新收件人姓名", min_len=1),
                "receiver_phone": _str("新收件人手机号", min_len=7),
                "full_address": _str("完整收货地址", min_len=5),
            },
            required=["order_no", "receiver_name", "receiver_phone", "full_address"],
            examples=[{"order_no": "ORD_9981", "receiver_name": "张三", "receiver_phone": "13800138000", "full_address": "上海市浦东新区张江路88号"}],
        ),
        _tool(
            "order_invoice_issue",
            "order",
            "write",
            "为已完成订单开具电子普通发票或增值税专用发票并返回开票申请单号。",
            {
                "order_no": _str("订单编号", min_len=3),
                "invoice_type": _str("发票类型", enum=["personal_e_invoice", "company_e_invoice", "vat_special"]),
                "title": _str("发票抬头", min_len=1),
                "tax_no": _str("企业税号（企业发票必填）"),
            },
            required=["order_no", "invoice_type", "title"],
            examples=[{"order_no": "ORD_9981", "invoice_type": "personal_e_invoice", "title": "个人"}],
        ),
        _tool(
            "order_split_packages_get",
            "order",
            "read",
            "查询拆单发货后的子包裹清单及每个子包裹包含的 SKU 与对应运单号。",
            {
                "order_no": _str("母订单编号", min_len=3),
            },
            required=["order_no"],
            examples=[{"order_no": "ORD_9981"}],
        ),
        _tool(
            "order_note_append",
            "order",
            "write",
            "向指定订单追加客服或运营内部备注记录，不对外展示给买家。",
            {
                "order_no": _str("订单编号", min_len=3),
                "note_content": _str("备注正文内容", min_len=1),
                "priority": _str("备注级别", enum=["normal", "high", "urgent"]),
            },
            required=["order_no", "note_content"],
            examples=[{"order_no": "ORD_9981", "note_content": "买家要求周末派送", "priority": "normal"}],
        ),
        _tool(
            "order_risk_score_check",
            "order",
            "read",
            "获取订单实时反欺诈风控评分、命中规则列表与建议处置动作。",
            {
                "order_no": _str("订单编号", min_len=3),
            },
            required=["order_no"],
            roles=["common", "risk", "admin"],
            examples=[{"order_no": "ORD_9981"}],
        ),
        _tool(
            "order_sla_breach_list",
            "order",
            "read",
            "查询当前超时未发货或承诺时效即将违约的预警订单清单。",
            {
                "warehouse_code": _str("仓库编码（可选）"),
                "hours_threshold": _int("距离超时阈值小时数", minimum=1, maximum=72, default=12),
            },
            required=[],
            examples=[{"hours_threshold": 12}],
        ),
        _tool(
            "order_draft_delete",
            "order",
            "delete",
            "删除 B2B 渠道尚未正式提交的草稿订单记录（已提交正式订单不可删除）。",
            {
                "draft_order_id": _str("草稿订单ID", min_len=3),
            },
            required=["draft_order_id"],
            roles=["support", "ops", "admin"],
            examples=[{"draft_order_id": "DRF_10021"}],
        ),
    ])

    # =========================================================================
    # 2. 库存域 inventory (13 个)
    # =========================================================================
    tools.extend([
        _tool(
            "inventory_stock_lock",
            "inventory",
            "write",
            "为指定订单在目标仓库预占锁定 SKU 可售库存，防止并发超卖（必填校验与上下文回显核心工具）。",
            {
                "sku_code": _str("商品 SKU 编码，例如 SKU-IPHONE16-256", min_len=2),
                "warehouse_code": _str("仓库编码，例如 WH-SH-01", min_len=2),
                "quantity": _int("需要锁定的正整数库存数量", minimum=1, maximum=10000),
                "order_no": _str("关联锁定单据或订单编号", min_len=3),
                "ttl_minutes": _int("锁库超时自动释放分钟数", minimum=5, maximum=1440, default=30),
            },
            required=["sku_code", "warehouse_code", "quantity", "order_no"],
            roles=["common", "warehouse", "ops", "admin"],
            examples=[{"sku_code": "SKU-1001", "warehouse_code": "WH-SH-01", "quantity": 2, "order_no": "ORD_9981"}],
            constraints=["quantity 必须为正整数且不超过仓库当前可用库存"],
            confused_pair="inventory_stock_release",
        ),
        _tool(
            "inventory_stock_release",
            "inventory",
            "write",
            "释放指定锁库单号或订单已预占的库存，使其恢复为可售状态。",
            {
                "lock_id": _str("锁库单号或关联订单号", min_len=3),
                "reason": _str("释放原因", enum=["order_cancelled", "timeout", "manual_adjust"]),
            },
            required=["lock_id", "reason"],
            roles=["common", "warehouse", "ops", "admin"],
            examples=[{"lock_id": "LOCK_8821", "reason": "order_cancelled"}],
            confused_pair="inventory_stock_lock",
        ),
        _tool(
            "inventory_available_query",
            "inventory",
            "read",
            "查询单个 SKU 在全国各仓或指定仓的实时可售库存、锁定库存与在途库存。",
            {
                "sku_code": _str("商品 SKU 编码", min_len=2),
                "warehouse_code": _str("仓库编码（留空返回全部仓库汇总）"),
            },
            required=["sku_code"],
            examples=[{"sku_code": "SKU-1001", "warehouse_code": "WH-SH-01"}],
            confused_pair="inventory_safety_threshold_get",
        ),
        _tool(
            "inventory_safety_threshold_get",
            "inventory",
            "read",
            "查询 SKU 的安全库存预警线、补货提前期（Lead Time）及日均消耗速率配置，不返回实时剩余件数。",
            {
                "sku_code": _str("商品 SKU 编码", min_len=2),
                "warehouse_code": _str("仓库编码"),
            },
            required=["sku_code"],
            examples=[{"sku_code": "SKU-1001"}],
            confused_pair="inventory_available_query",
        ),
        _tool(
            "inventory_transfer_create",
            "inventory",
            "write",
            "创建跨仓调拨单，将指定数量的 SKU 从调出仓调往调入仓。",
            {
                "sku_code": _str("SKU 编码", min_len=2),
                "from_warehouse": _str("调出仓编码", min_len=2),
                "to_warehouse": _str("调入仓编码", min_len=2),
                "quantity": _int("调拨数量", minimum=1, maximum=50000),
            },
            required=["sku_code", "from_warehouse", "to_warehouse", "quantity"],
            roles=["warehouse", "ops", "admin"],
            examples=[{"sku_code": "SKU-1001", "from_warehouse": "WH-SH-01", "to_warehouse": "WH-BJ-02", "quantity": 100}],
        ),
        _tool(
            "inventory_batch_expiry_list",
            "inventory",
            "read",
            "查询临期或即将过期的批次库存清单，便于及时促销清仓或下架报损。",
            {
                "warehouse_code": _str("仓库编码", min_len=2),
                "expire_within_days": _int("距离过期剩余天数上限", minimum=1, maximum=365, default=30),
            },
            required=["warehouse_code"],
            examples=[{"warehouse_code": "WH-SH-01", "expire_within_days": 30}],
        ),
        _tool(
            "inventory_stock_adjust",
            "inventory",
            "write",
            "执行盘点盈亏后的库存台账手工调整（盘盈增加或盘亏扣减）。",
            {
                "sku_code": _str("SKU 编码", min_len=2),
                "warehouse_code": _str("仓库编码", min_len=2),
                "delta": _int("库存变更增量（正数盘盈，负数盘亏）"),
                "audit_ticket": _str("盘点审批工单号", min_len=3),
            },
            required=["sku_code", "warehouse_code", "delta", "audit_ticket"],
            roles=["warehouse", "admin"],
            examples=[{"sku_code": "SKU-1001", "warehouse_code": "WH-SH-01", "delta": -3, "audit_ticket": "AUD-2026-01"}],
        ),
        _tool(
            "inventory_inbound_asn_get",
            "inventory",
            "read",
            "查询供应商采购入库预约单（ASN）的收货进度、质检合格数与上架状态。",
            {
                "asn_no": _str("入库预约单号", min_len=3),
            },
            required=["asn_no"],
            examples=[{"asn_no": "ASN_20260501"}],
        ),
        _tool(
            "inventory_sku_spec_get",
            "inventory",
            "read",
            "查询 SKU 物理规格信息（重量、长宽高、温层要求、条形码及类目编码）。",
            {
                "sku_code": _str("SKU 编码", min_len=2),
            },
            required=["sku_code"],
            examples=[{"sku_code": "SKU-1001"}],
        ),
        _tool(
            "inventory_warehouse_capacity_get",
            "inventory",
            "read",
            "查询仓库库容利用率、剩余可用库位数及当日出库峰值承载情况。",
            {
                "warehouse_code": _str(
                    "仓库编码（含超过10项枚举，测试精简规则不内联超大枚举）",
                    enum=[
                        "WH-SH-01", "WH-SH-02", "WH-BJ-01", "WH-BJ-02",
                        "WH-GZ-01", "WH-SZ-01", "WH-CD-01", "WH-WH-01",
                        "WH-HZ-01", "WH-NJ-01", "WH-XA-01", "WH-TJ-01",
                    ],
                ),
            },
            required=["warehouse_code"],
            examples=[{"warehouse_code": "WH-SH-01"}],
        ),
        _tool(
            "inventory_replenish_plan_list",
            "inventory",
            "read",
            "获取系统基于销量预测生成的智能补货建议清单。",
            {
                "category_code": _str("商品类目编码"),
                "urgency": _str("紧急程度", enum=["low", "medium", "high", "critical"]),
            },
            required=[],
            examples=[{"urgency": "high"}],
        ),
        _tool(
            "inventory_damaged_report_create",
            "inventory",
            "write",
            "登记仓内残次品或破损货品报损单，将其从良品库存隔离至残次品库位。",
            {
                "sku_code": _str("SKU 编码", min_len=2),
                "warehouse_code": _str("仓库编码", min_len=2),
                "quantity": _int("残次品数量", minimum=1, maximum=10000),
                "damage_type": _str("破损类型", enum=["package_broken", "expired", "water_damage", "missing_parts"]),
            },
            required=["sku_code", "warehouse_code", "quantity", "damage_type"],
            roles=["warehouse", "ops", "admin"],
            examples=[{"sku_code": "SKU-1001", "warehouse_code": "WH-SH-01", "quantity": 2, "damage_type": "package_broken"}],
        ),
        _tool(
            "inventory_reserve_rule_delete",
            "inventory",
            "delete",
            "删除已过期的活动大促库存专属预留规则，释放回公共可售池。",
            {
                "rule_id": _str("预留规则ID", min_len=3),
            },
            required=["rule_id"],
            roles=["warehouse", "admin"],
            examples=[{"rule_id": "RES_PROMO_618"}],
        ),
    ])

    # =========================================================================
    # 3. 用户域 user (13 个)
    # =========================================================================
    tools.extend([
        _tool(
            "user_order_history_list",
            "user",
            "read",
            "根据客户/会员编号查询该用户历史全部订单列表与消费频次统计（以用户为主键查历史订单，不接收订单号）。",
            {
                "customer_id": _str("客户唯一标识，例如 CUST_8801", min_len=3),
                "status_filter": _str("订单状态过滤", enum=["all", "paid", "completed", "refunded"]),
                "limit": _int("返回最近订单条数", minimum=1, maximum=50, default=10),
            },
            required=["customer_id"],
            roles=["common", "support", "admin"],
            examples=[{"customer_id": "CUST_8801", "status_filter": "all", "limit": 10}],
            confused_pair="order_buyer_profile_get",
        ),
        _tool(
            "user_profile_get",
            "user",
            "read",
            "根据客户编号查询用户基础资料、注册渠道、实名认证状态及偏好语言。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
            },
            required=["customer_id"],
            examples=[{"customer_id": "CUST_8801"}],
            confused_pair="user_membership_tier_get",
        ),
        _tool(
            "user_membership_tier_get",
            "user",
            "read",
            "查询客户当前 VIP 会员等级、成长值进度、积分余额与会员权益到期日。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
            },
            required=["customer_id"],
            examples=[{"customer_id": "CUST_8801"}],
            confused_pair="user_profile_get",
        ),
        _tool(
            "user_points_adjust",
            "user",
            "write",
            "为指定客户补发或扣减会员积分，需注明业务原因与工单依据。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "points_delta": _int("积分增减值（正数发放，负数扣减）"),
                "reason": _str("变动原因说明", min_len=2),
            },
            required=["customer_id", "points_delta", "reason"],
            roles=["support", "marketing", "admin"],
            examples=[{"customer_id": "CUST_8801", "points_delta": 500, "reason": "物流延迟补偿"}],
        ),
        _tool(
            "user_address_book_list",
            "user",
            "read",
            "查询客户名下维护的常用收货地址簿及默认地址标记。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
            },
            required=["customer_id"],
            examples=[{"customer_id": "CUST_8801"}],
        ),
        _tool(
            "user_tag_assign",
            "user",
            "write",
            "为客户打上运营分群或客服服务标签（如高价值客户、敏感客诉等）。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "tags": _arr("待添加标签列表", {"type": "string"}, min_items=1),
            },
            required=["customer_id", "tags"],
            roles=["common", "marketing", "support", "admin"],
            examples=[{"customer_id": "CUST_8801", "tags": ["vip_care", "fast_track"]}],
        ),
        _tool(
            "user_ticket_history_list",
            "user",
            "read",
            "查询客户历史客服工单、投诉记录及满意度评分明细。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "days": _int("查询最近天数", minimum=1, maximum=365, default=90),
            },
            required=["customer_id"],
            examples=[{"customer_id": "CUST_8801", "days": 90}],
        ),
        _tool(
            "user_blacklist_status_check",
            "user",
            "read",
            "检查客户是否处于羊毛党、恶意拒收或支付风控黑名单中。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
            },
            required=["customer_id"],
            roles=["common", "risk", "admin"],
            examples=[{"customer_id": "CUST_8801"}],
        ),
        _tool(
            "user_session_revoke",
            "user",
            "write",
            "强制注销指定客户所有终端的登录会话令牌，用于账号被盗应急处置。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "reason": _str("注销原因", enum=["account_compromised", "user_request", "compliance"]),
            },
            required=["customer_id", "reason"],
            roles=["support", "ops", "admin"],
            examples=[{"customer_id": "CUST_8801", "reason": "account_compromised"}],
        ),
        _tool(
            "user_contact_update",
            "user",
            "write",
            "更新客户的绑定邮箱或通知手机号（需先通过身份核验）。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "email": _str("新电子邮箱"),
                "phone": _str("新手机号"),
            },
            required=["customer_id"],
            roles=["support", "admin"],
            examples=[{"customer_id": "CUST_8801", "email": "alice@example.com"}],
        ),
        _tool(
            "user_notification_send",
            "user",
            "write",
            "通过短信、App 推送或邮件向客户发送模板化服务通知。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "channel": _str("通知渠道", enum=["sms", "push", "email"]),
                "template_code": _str("消息模板编码", min_len=2),
            },
            required=["customer_id", "channel", "template_code"],
            examples=[{"customer_id": "CUST_8801", "channel": "sms", "template_code": "TPL_DELIVERY_DELAY"}],
        ),
        _tool(
            "user_device_list",
            "user",
            "read",
            "查询客户近期活跃登录设备指纹、操作系统版本及最近登录地区。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
            },
            required=["customer_id"],
            roles=["support", "risk", "admin"],
            examples=[{"customer_id": "CUST_8801"}],
        ),
        _tool(
            "user_consent_withdraw",
            "user",
            "delete",
            "撤回客户的营销隐私授权同意记录，停止个性化广告与外呼触达。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "scope": _str("撤回范围", enum=["marketing_sms", "personalized_ads", "all"]),
            },
            required=["customer_id", "scope"],
            roles=["support", "admin"],
            examples=[{"customer_id": "CUST_8801", "scope": "marketing_sms"}],
        ),
    ])

    # =========================================================================
    # 4. 财务域 finance (13 个)
    # =========================================================================
    tools.extend([
        _tool(
            "finance_account_balance_deduct",
            "finance",
            "write",
            "从指定商户或企业资金账户直接扣减可用余额并生成财务记账凭证（高敏资金操作，仅限 finance 与 admin 角色可见可调）。",
            {
                "account_id": _str("企业资金账户ID", min_len=3),
                "amount": _num("扣款金额（单位：元，必须大于 0）", minimum=0.01, maximum=1000000),
                "currency": _str("币种代码", enum=["CNY", "USD", "EUR"]),
                "biz_order_no": _str("关联业务单号或审批号", min_len=3),
                "remark": _str("财务记账摘要", min_len=2),
            },
            required=["account_id", "amount", "currency", "biz_order_no", "remark"],
            roles=["finance", "admin"],
            examples=[{"account_id": "ACC_CORP_001", "amount": 250.0, "currency": "CNY", "biz_order_no": "SETTLE_889", "remark": "违约金扣款"}],
            constraints=["仅 finance/admin 角色可见；单笔扣款不可超过账户可用余额"],
            confused_pair="finance_account_balance_get",
        ),
        _tool(
            "finance_account_balance_get",
            "finance",
            "read",
            "只读查询企业或商户资金账户的可用余额、冻结金额及待结算金额，不发生资金变动。",
            {
                "account_id": _str("资金账户ID", min_len=3),
            },
            required=["account_id"],
            roles=["finance", "admin"],
            examples=[{"account_id": "ACC_CORP_001"}],
            confused_pair="finance_account_balance_deduct",
        ),
        _tool(
            "finance_batch_refund",
            "finance",
            "write",
            "批量向多笔订单原路发起资金退款（高危策略代表工具：一期将对总金额超限触发审批拦截）。",
            {
                "batch_no": _str("批量退款批次号", min_len=3),
                "order_nos": _arr("待退款订单号列表", {"type": "string"}, min_items=1),
                "total_amount": _num("本批次退款总金额（元）", minimum=0.01),
                "reason": _str("批量退款原因", min_len=2),
            },
            required=["batch_no", "order_nos", "total_amount", "reason"],
            roles=["finance", "admin"],
            examples=[{"batch_no": "REF_BATCH_01", "order_nos": ["ORD_9981", "ORD_9982"], "total_amount": 1200.0, "reason": "活动价差统一退还"}],
            constraints=["单批次金额超过 5000 元需财务总监复核审批"],
            confused_pair="finance_single_refund_status_get",
        ),
        _tool(
            "finance_single_refund_status_get",
            "finance",
            "read",
            "查询单笔订单退款单的处理进度、渠道到账时间及失败原因（只读查询，不发起退款）。",
            {
                "refund_no": _str("退款单号或原订单号", min_len=3),
            },
            required=["refund_no"],
            roles=["common", "support", "finance", "admin"],
            examples=[{"refund_no": "RF_20260501"}],
            confused_pair="finance_batch_refund",
        ),
        _tool(
            "finance_settlement_bill_list",
            "finance",
            "read",
            "查询商户周期性结算对账单列表与应结净额明细。",
            {
                "merchant_id": _str("商户编号", min_len=3),
                "month": _str("账期月份，格式 YYYY-MM", pattern=r"^\d{4}-\d{2}$"),
            },
            required=["merchant_id", "month"],
            roles=["finance", "admin"],
            examples=[{"merchant_id": "MCH_1001", "month": "2026-11"}],
        ),
        _tool(
            "finance_ledger_entry_list",
            "finance",
            "read",
            "查询指定资金账户的借贷流水明细与凭证号。",
            {
                "account_id": _str("资金账户ID", min_len=3),
                "days": _int("查询天数", minimum=1, maximum=90, default=14),
            },
            required=["account_id"],
            roles=["finance", "admin"],
            examples=[{"account_id": "ACC_CORP_001", "days": 14}],
        ),
        _tool(
            "finance_reconcile_diff_list",
            "finance",
            "read",
            "获取支付渠道对账差异单（长款/短款/掉单）明细列表。",
            {
                "channel": _str("支付渠道", enum=["alipay", "wechatpay", "unionpay", "stripe"]),
                "bill_date": _str("对账日期 YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$"),
            },
            required=["channel", "bill_date"],
            roles=["finance", "admin"],
            examples=[{"channel": "alipay", "bill_date": "2026-12-01"}],
        ),
        _tool(
            "finance_payout_schedule_get",
            "finance",
            "read",
            "查询供应商或商户打款排期计划及打款银行账户掩码信息。",
            {
                "merchant_id": _str("商户编号", min_len=3),
            },
            required=["merchant_id"],
            roles=["finance", "admin"],
            examples=[{"merchant_id": "MCH_1001"}],
        ),
        _tool(
            "finance_tax_rate_query",
            "finance",
            "read",
            "按商品税收分类编码查询适用增值税税率与免税政策标识。",
            {
                "tax_category_code": _str("税收分类编码", min_len=4),
            },
            required=["tax_category_code"],
            roles=["common", "finance", "admin"],
            examples=[{"tax_category_code": "109051101"}],
        ),
        _tool(
            "finance_credit_limit_get",
            "finance",
            "read",
            "查询 B2B 账期客户的授信总额、已用额度及逾期账款金额。",
            {
                "enterprise_id": _str("企业客户ID", min_len=3),
            },
            required=["enterprise_id"],
            roles=["common", "finance", "admin"],
            examples=[{"enterprise_id": "ENT_501"}],
        ),
        _tool(
            "finance_voucher_export",
            "finance",
            "read",
            "导出指定账期的 ERP 记账凭证汇总文件元信息与校验摘要。",
            {
                "period": _str("会计期间 YYYY-MM", pattern=r"^\d{4}-\d{2}$"),
                "erp_format": _str("ERP 导出格式", enum=["sap", "kingdee", "yonyou"]),
            },
            required=["period", "erp_format"],
            roles=["finance", "admin"],
            examples=[{"period": "2026-11", "erp_format": "kingdee"}],
        ),
        _tool(
            "finance_deposit_freeze",
            "finance",
            "write",
            "冻结商户保证金账户中的指定金额用于争议赔付担保。",
            {
                "merchant_id": _str("商户编号", min_len=3),
                "amount": _num("冻结金额（元）", minimum=1.0),
                "case_no": _str("争议案件号", min_len=3),
            },
            required=["merchant_id", "amount", "case_no"],
            roles=["finance", "admin"],
            examples=[{"merchant_id": "MCH_1001", "amount": 1000.0, "case_no": "CASE_209"}],
        ),
        _tool(
            "finance_draft_voucher_delete",
            "finance",
            "delete",
            "作废删除尚未过账的财务草稿凭证。",
            {
                "voucher_id": _str("草稿凭证ID", min_len=3),
            },
            required=["voucher_id"],
            roles=["finance", "admin"],
            examples=[{"voucher_id": "VCH_DRAFT_91"}],
        ),
    ])

    # =========================================================================
    # 5. 物流域 logistics (12 个)
    # =========================================================================
    tools.extend([
        _tool(
            "logistics_waybill_trace",
            "logistics",
            "read",
            "按快递承运商运单号直接查询物流轨迹（输入必须是快递运单号如 SF123456，而非平台订单号）。",
            {
                "waybill_no": _str("快递承运商运单号，例如 SF1029384756", min_len=5),
                "carrier_code": _str("承运商编码", enum=["sf", "jd", "yto", "zto", "ems", "dhl"]),
            },
            required=["waybill_no", "carrier_code"],
            roles=["common", "support", "ops", "admin"],
            examples=[{"waybill_no": "SF1029384756", "carrier_code": "sf"}],
            confused_pair="order_fulfillment_track",
        ),
        _tool(
            "logistics_carrier_rate_quote",
            "logistics",
            "read",
            "根据起止城市、包裹重量与时效产品测算各承运商运费报价与预计时效。",
            {
                "origin_city": _str("始发城市", min_len=2),
                "dest_city": _str("目的城市", min_len=2),
                "weight_kg": _num("包裹计费重量（千克）", minimum=0.1, maximum=1000.0),
                "service_level": _str("时效等级", enum=["standard", "express", "same_day"]),
            },
            required=["origin_city", "dest_city", "weight_kg"],
            examples=[{"origin_city": "上海", "dest_city": "北京", "weight_kg": 2.5, "service_level": "express"}],
        ),
        _tool(
            "logistics_pickup_schedule",
            "logistics",
            "write",
            "预约快递员上门揽件取件时间窗口并返回预约回执编号。",
            {
                "warehouse_code": _str("发货仓或取件地址编码", min_len=2),
                "carrier_code": _str("承运商编码", enum=["sf", "jd", "yto", "zto"]),
                "pickup_slot": _str("预约揽件时间段，如 2026-12-06 14:00-16:00", min_len=8),
                "package_count": _int("预计包裹数量", minimum=1, maximum=5000),
            },
            required=["warehouse_code", "carrier_code", "pickup_slot", "package_count"],
            examples=[{"warehouse_code": "WH-SH-01", "carrier_code": "sf", "pickup_slot": "2026-12-06 14:00-16:00", "package_count": 35}],
        ),
        _tool(
            "logistics_intercept_request",
            "logistics",
            "write",
            "向承运商发起在途包裹拦截退回申请，拦截成功后包裹将原路退回发货仓。",
            {
                "waybill_no": _str("快递运单号", min_len=5),
                "carrier_code": _str("承运商编码", enum=["sf", "jd", "yto", "zto"]),
                "reason": _str("拦截原因", min_len=2),
            },
            required=["waybill_no", "carrier_code", "reason"],
            roles=["common", "support", "ops", "admin"],
            examples=[{"waybill_no": "SF1029384756", "carrier_code": "sf", "reason": "买家取消订单"}],
            confused_pair="logistics_reroute_request",
        ),
        _tool(
            "logistics_reroute_request",
            "logistics",
            "write",
            "向承运商申请将已发出的在途包裹改派至新的收货地址（不退回发货仓）。",
            {
                "waybill_no": _str("快递运单号", min_len=5),
                "carrier_code": _str("承运商编码", enum=["sf", "jd", "yto", "zto"]),
                "new_address": _str("改派新地址", min_len=5),
            },
            required=["waybill_no", "carrier_code", "new_address"],
            roles=["common", "support", "ops", "admin"],
            examples=[{"waybill_no": "SF1029384756", "carrier_code": "sf", "new_address": "北京市朝阳区建国路100号"}],
            confused_pair="logistics_intercept_request",
        ),
        _tool(
            "logistics_hub_congestion_get",
            "logistics",
            "read",
            "查询全国主要干线分拨中心当前的拥堵指数、积压件数与天气影响预警。",
            {
                "hub_code": _str("分拨中心编码，如 HUB-HZ-01", min_len=3),
            },
            required=["hub_code"],
            examples=[{"hub_code": "HUB-HZ-01"}],
        ),
        _tool(
            "logistics_claim_create",
            "logistics",
            "write",
            "就丢件或运输破损包裹向承运商发起物流理赔工单。",
            {
                "waybill_no": _str("快递运单号", min_len=5),
                "claim_type": _str("理赔类型", enum=["lost", "damaged", "delay_penalty"]),
                "claim_amount": _num("索赔金额（元）", minimum=1.0),
            },
            required=["waybill_no", "claim_type", "claim_amount"],
            roles=["support", "ops", "admin"],
            examples=[{"waybill_no": "SF1029384756", "claim_type": "lost", "claim_amount": 399.0}],
        ),
        _tool(
            "logistics_customs_status_get",
            "logistics",
            "read",
            "查询跨境包裹的海关申报清关状态、查验通知及关税缴纳信息。",
            {
                "waybill_no": _str("跨境运单号", min_len=5),
            },
            required=["waybill_no"],
            examples=[{"waybill_no": "DHL99887766"}],
        ),
        _tool(
            "logistics_delivery_proof_get",
            "logistics",
            "read",
            "获取包裹妥投电子签收凭证（POD）摘要、签收人类型与签收时间戳。",
            {
                "waybill_no": _str("快递运单号", min_len=5),
            },
            required=["waybill_no"],
            examples=[{"waybill_no": "SF1029384756"}],
        ),
        _tool(
            "logistics_linehaul_eta_predict",
            "logistics",
            "read",
            "预测指定干线线路发车后的预计到达时间与准点率置信区间。",
            {
                "origin_hub": _str("始发分拨中心编码", min_len=3),
                "dest_hub": _str("目的分拨中心编码", min_len=3),
            },
            required=["origin_hub", "dest_hub"],
            examples=[{"origin_hub": "HUB-SH-01", "dest_hub": "HUB-BJ-01"}],
        ),
        _tool(
            "logistics_carrier_sla_report",
            "logistics",
            "read",
            "查询承运商近 30 天揽收及时率、干线准点率与客诉破损率考核报表。",
            {
                "carrier_code": _str("承运商编码", enum=["sf", "jd", "yto", "zto", "ems"]),
                "days": _int("统计周期天数", minimum=7, maximum=90, default=30),
            },
            required=["carrier_code"],
            examples=[{"carrier_code": "sf", "days": 30}],
        ),
        _tool(
            "logistics_waybill_cancel",
            "logistics",
            "delete",
            "取消已取号但尚未实际打印发运的电子面单号，避免产生空号计费。",
            {
                "waybill_no": _str("待回收电子面单号", min_len=5),
                "carrier_code": _str("承运商编码", enum=["sf", "jd", "yto", "zto"]),
            },
            required=["waybill_no", "carrier_code"],
            roles=["warehouse", "ops", "admin"],
            examples=[{"waybill_no": "SF1029384756", "carrier_code": "sf"}],
        ),
    ])

    # =========================================================================
    # 6. 营销域 marketing (12 个)
    # =========================================================================
    tools.extend([
        _tool(
            "marketing_coupon_issue",
            "marketing",
            "write",
            "向指定客户定向发放单张优惠券并返回发券流水号（实际发放优惠券动作）。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "coupon_template_id": _str("优惠券模板ID", min_len=3),
                "reason": _str("发券场景说明", min_len=2),
            },
            required=["customer_id", "coupon_template_id"],
            roles=["common", "marketing", "support", "admin"],
            examples=[{"customer_id": "CUST_8801", "coupon_template_id": "CPN_50OFF", "reason": "客诉关怀"}],
            confused_pair="marketing_coupon_eligibility_check",
        ),
        _tool(
            "marketing_coupon_eligibility_check",
            "marketing",
            "read",
            "仅校验客户是否满足某张优惠券的领取门槛与限领规则，不执行实际发券。",
            {
                "customer_id": _str("客户唯一标识", min_len=3),
                "coupon_template_id": _str("优惠券模板ID", min_len=3),
            },
            required=["customer_id", "coupon_template_id"],
            examples=[{"customer_id": "CUST_8801", "coupon_template_id": "CPN_50OFF"}],
            confused_pair="marketing_coupon_issue",
        ),
        _tool(
            "marketing_campaign_metrics_get",
            "marketing",
            "read",
            "查询营销活动实时的曝光量、点击转化率、核销成本及 ROI 指标。",
            {
                "campaign_id": _str("营销活动ID", min_len=3),
            },
            required=["campaign_id"],
            examples=[{"campaign_id": "CMP_DOUBLE12"}],
            confused_pair="marketing_campaign_config_get",
        ),
        _tool(
            "marketing_campaign_config_get",
            "marketing",
            "read",
            "查询营销活动规则配置（生效起止时间、满减阶梯、适用商品池与预算上限），不含投放效果数据。",
            {
                "campaign_id": _str("营销活动ID", min_len=3),
            },
            required=["campaign_id"],
            examples=[{"campaign_id": "CMP_DOUBLE12"}],
            confused_pair="marketing_campaign_metrics_get",
        ),
        _tool(
            "marketing_flashsale_slot_list",
            "marketing",
            "read",
            "查询未来 7 天秒杀坑位排期、剩余可报名名额及锁定折扣门槛。",
            {
                "channel": _str("投放频道", enum=["app_home", "mini_program", "live_room"]),
            },
            required=["channel"],
            examples=[{"channel": "app_home"}],
        ),
        _tool(
            "marketing_segment_size_estimate",
            "marketing",
            "read",
            "根据客群筛选条件预估圈选人数与近 30 天活跃占比。",
            {
                "segment_code": _str("客群规则编码", min_len=3),
            },
            required=["segment_code"],
            examples=[{"segment_code": "SEG_HIGH_VALUE_90D"}],
        ),
        _tool(
            "marketing_promo_price_simulate",
            "marketing",
            "read",
            "模拟计算多个满减、券与会员折扣叠加后的最终到手价与毛利率预警。",
            {
                "sku_code": _str("SKU 编码", min_len=2),
                "quantity": _int("购买件数", minimum=1, maximum=100, default=1),
                "coupon_template_id": _str("叠加优惠券模板ID（可选）"),
            },
            required=["sku_code"],
            examples=[{"sku_code": "SKU-1001", "quantity": 2}],
        ),
        _tool(
            "marketing_push_task_create",
            "marketing",
            "write",
            "创建定时人群触达推送任务并提交合规频控审核。",
            {
                "segment_code": _str("目标客群编码", min_len=3),
                "channel": _str("推送渠道", enum=["push", "sms", "wechat_template"]),
                "schedule_time": _str("计划发送时间 ISO8601", min_len=10),
                "content_title": _str("推送标题", min_len=2),
            },
            required=["segment_code", "channel", "schedule_time", "content_title"],
            roles=["marketing", "admin"],
            examples=[{"segment_code": "SEG_VIP", "channel": "push", "schedule_time": "2026-12-06T10:00:00+08:00", "content_title": "会员专享日开启"}],
        ),
        _tool(
            "marketing_banner_publish",
            "marketing",
            "write",
            "发布或切换首页金刚区/轮播位营销 Banner 物料配置。",
            {
                "slot_id": _str("展位ID", min_len=2),
                "creative_id": _str("素材ID", min_len=2),
                "priority": _int("排序优先级", minimum=1, maximum=100, default=10),
            },
            required=["slot_id", "creative_id"],
            roles=["marketing", "admin"],
            examples=[{"slot_id": "HOME_TOP_1", "creative_id": "CRT_2026_12"}],
        ),
        _tool(
            "marketing_referral_reward_get",
            "marketing",
            "read",
            "查询裂变拉新活动中推荐人的成功邀请人数及奖励发放状态。",
            {
                "customer_id": _str("推荐人客户ID", min_len=3),
            },
            required=["customer_id"],
            examples=[{"customer_id": "CUST_8801"}],
        ),
        _tool(
            "marketing_abtest_result_get",
            "marketing",
            "read",
            "查询营销落地页或推荐位 A/B 实验的置信度与核心指标提升对比。",
            {
                "experiment_id": _str("实验ID", min_len=3),
            },
            required=["experiment_id"],
            examples=[{"experiment_id": "EXP_CHECKOUT_V2"}],
        ),
        _tool(
            "marketing_coupon_revoke",
            "marketing",
            "delete",
            "撤销作废客户账户中尚未核销的错发优惠券实例。",
            {
                "coupon_instance_id": _str("优惠券实例ID", min_len=3),
                "reason": _str("作废原因", min_len=2),
            },
            required=["coupon_instance_id", "reason"],
            roles=["marketing", "admin"],
            examples=[{"coupon_instance_id": "CPN_INST_901", "reason": "运营误发回收"}],
        ),
    ])

    # =========================================================================
    # 7. 数据分析域 bi (12 个)
    # =========================================================================
    tools.extend([
        _tool(
            "bi_raw_sql_query",
            "bi",
            "read",
            "在分析型数仓上执行自定义只读 SQL 查询并返回结果集（高危策略代表工具：一期将使用 sqlparse 拦截 DROP/TRUNCATE/ALTER/DELETE 等写操作）。",
            {
                "sql": _str("待执行的 SQL 查询语句（仅允许 SELECT 只读查询）", min_len=6),
                "database": _str("目标数仓逻辑库", enum=["dw_trade", "dw_logistics", "dw_marketing"]),
                "max_rows": _int("最大返回行数", minimum=1, maximum=1000, default=100),
            },
            required=["sql", "database"],
            roles=["bi", "analyst", "admin"],
            examples=[{"sql": "SELECT domain, COUNT(*) FROM dws_order_daily GROUP BY domain LIMIT 10", "database": "dw_trade", "max_rows": 100}],
            constraints=["严禁执行 DDL/DML 语句（DROP/TRUNCATE/ALTER/DELETE/UPDATE）"],
            confused_pair="bi_kpi_dashboard_get",
        ),
        _tool(
            "bi_kpi_dashboard_get",
            "bi",
            "read",
            "读取预聚合的经营驾驶舱标准化 KPI 指标（GMV、单量、退货率、毛利率），无需编写 SQL。",
            {
                "date_range": _str("统计时间窗", enum=["today", "yesterday", "last_7d", "last_30d", "mtd"]),
                "business_line": _str("业务线", enum=["all", "retail", "b2b", "cross_border"]),
            },
            required=["date_range"],
            roles=["common", "bi", "analyst", "admin"],
            examples=[{"date_range": "last_7d", "business_line": "all"}],
            confused_pair="bi_raw_sql_query",
        ),
        _tool(
            "bi_gmv_trend_query",
            "bi",
            "read",
            "按日或按小时查询 GMV 成交额与支付转化趋势序列数据。",
            {
                "granularity": _str("时间粒度", enum=["hour", "day", "week"]),
                "days": _int("回溯天数", minimum=1, maximum=180, default=14),
            },
            required=["granularity"],
            examples=[{"granularity": "day", "days": 14}],
        ),
        _tool(
            "bi_funnel_conversion_get",
            "bi",
            "read",
            "查询浏览→加购→下单→支付全链路转化漏斗及各环节流失率。",
            {
                "platform": _str("终端平台", enum=["all", "ios", "android", "web", "mini_program"]),
                "date": _str("统计日期 YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$"),
            },
            required=["platform", "date"],
            examples=[{"platform": "all", "date": "2026-12-04"}],
        ),
        _tool(
            "bi_cohort_retention_get",
            "bi",
            "read",
            "查询新客首单后的 7 日、30 日、90 日复购留存矩阵。",
            {
                "cohort_month": _str("首购月份 YYYY-MM", pattern=r"^\d{4}-\d{2}$"),
            },
            required=["cohort_month"],
            examples=[{"cohort_month": "2026-10"}],
        ),
        _tool(
            "bi_sku_sales_rank_list",
            "bi",
            "read",
            "查询指定类目下销量或销售额排名前列的爆款 SKU 榜单。",
            {
                "category_code": _str("类目编码", min_len=2),
                "sort_by": _str("排序口径", enum=["gmv", "units", "profit"]),
                "top_n": _int("榜单条数", minimum=1, maximum=100, default=20),
            },
            required=["category_code", "sort_by"],
            examples=[{"category_code": "CAT_3C", "sort_by": "gmv", "top_n": 10}],
        ),
        _tool(
            "bi_anomaly_alert_list",
            "bi",
            "read",
            "查询经营指标波动异常检测告警列表（如支付成功率骤降、退款率飙升）。",
            {
                "severity": _str("告警级别", enum=["all", "warning", "critical"]),
            },
            required=[],
            examples=[{"severity": "critical"}],
        ),
        _tool(
            "bi_table_lineage_get",
            "bi",
            "read",
            "查询数仓表上下游血缘依赖关系、负责同学及最近一次 ETL 产出时间。",
            {
                "table_name": _str("数仓表全名，如 dw_trade.dws_order_daily", min_len=3),
            },
            required=["table_name"],
            roles=["bi", "analyst", "ops", "admin"],
            examples=[{"table_name": "dw_trade.dws_order_daily"}],
        ),
        _tool(
            "bi_metric_definition_get",
            "bi",
            "read",
            "查询指标口径词典中的正式业务定义、计算公式与排除规则。",
            {
                "metric_code": _str("指标编码，如 net_gmv", min_len=2),
            },
            required=["metric_code"],
            examples=[{"metric_code": "net_gmv"}],
        ),
        _tool(
            "bi_report_snapshot_create",
            "bi",
            "write",
            "生成指定报表当前数据的静态快照并归档供周报评审引用。",
            {
                "report_id": _str("报表ID", min_len=3),
                "snapshot_label": _str("快照标签", min_len=2),
            },
            required=["report_id", "snapshot_label"],
            roles=["bi", "analyst", "admin"],
            examples=[{"report_id": "RPT_WEEKLY_OPS", "snapshot_label": "2026-W49"}],
        ),
        _tool(
            "bi_dataset_refresh_trigger",
            "bi",
            "write",
            "手动触发 BI 加速数据集增量刷新任务。",
            {
                "dataset_id": _str("数据集ID", min_len=3),
            },
            required=["dataset_id"],
            roles=["bi", "admin"],
            examples=[{"dataset_id": "DS_TRADE_RT"}],
        ),
        _tool(
            "bi_temp_table_drop",
            "bi",
            "delete",
            "清理分析沙箱库中已过期的临时中间表释放存储配额。",
            {
                "temp_table_name": _str("沙箱临时表名（必须以 tmp_ 开头）", pattern=r"^tmp_[a-zA-Z0-9_]+$"),
            },
            required=["temp_table_name"],
            roles=["bi", "admin"],
            examples=[{"temp_table_name": "tmp_q4_cohort_check"}],
        ),
    ])

    # =========================================================================
    # 8. 运维域 ops (11 个)
    # =========================================================================
    tools.extend([
        _tool(
            "ops_server_file_tail",
            "ops",
            "read",
            "读取指定应用服务器日志或配置文件尾部若干行内容（高危策略代表工具：一期将限制仅允许访问白名单目录，拦截路径穿越）。",
            {
                "host": _str("目标主机名或实例IP", min_len=3),
                "file_path": _str("待读取文件绝对路径，例如 /var/log/app/gateway.log", min_len=3),
                "lines": _int("读取尾部行数", minimum=1, maximum=500, default=100),
            },
            required=["host", "file_path"],
            roles=["ops", "admin"],
            examples=[{"host": "gw-prod-01", "file_path": "/var/log/app/gateway.log", "lines": 50}],
            constraints=["仅允许访问 /var/log/app/ 与 /data/tenant/ 下的受控日志路径"],
            confused_pair="ops_log_search_query",
        ),
        _tool(
            "ops_log_search_query",
            "ops",
            "read",
            "在集中式日志平台按关键词、服务名与时间窗口检索结构化应用日志，不直接访问服务器本地文件。",
            {
                "service_name": _str("微服务名称", min_len=2),
                "keyword": _str("检索关键词或错误码", min_len=1),
                "minutes": _int("回溯分钟数", minimum=1, maximum=1440, default=30),
            },
            required=["service_name", "keyword"],
            roles=["common", "ops", "admin"],
            examples=[{"service_name": "order-service", "keyword": "TimeoutError", "minutes": 30}],
            confused_pair="ops_server_file_tail",
        ),
        _tool(
            "ops_service_health_check",
            "ops",
            "read",
            "检查微服务的实时健康探针状态、实例存活数、CPU/内存占用与 P99 延迟。",
            {
                "service_name": _str("微服务名称", min_len=2),
                "env": _str("部署环境", enum=["dev", "staging", "prod"]),
            },
            required=["service_name"],
            roles=["common", "ops", "admin"],
            examples=[{"service_name": "mcp-gateway", "env": "prod"}],
            confused_pair="ops_service_deploy_history_list",
        ),
        _tool(
            "ops_service_deploy_history_list",
            "ops",
            "read",
            "查询微服务近期发布变更记录、镜像版本、发布人及回滚状态，不返回实时运行负载。",
            {
                "service_name": _str("微服务名称", min_len=2),
                "limit": _int("返回发布条数", minimum=1, maximum=50, default=10),
            },
            required=["service_name"],
            roles=["common", "ops", "admin"],
            examples=[{"service_name": "mcp-gateway", "limit": 5}],
            confused_pair="ops_service_health_check",
        ),
        _tool(
            "ops_alert_incident_list",
            "ops",
            "read",
            "查询当前未恢复的监控告警事件及值班响应状态。",
            {
                "severity": _str("告警等级", enum=["P0", "P1", "P2", "all"]),
            },
            required=[],
            roles=["common", "ops", "admin"],
            examples=[{"severity": "P0"}],
        ),
        _tool(
            "ops_pod_restart_trigger",
            "ops",
            "write",
            "对异常卡死的 Kubernetes Pod 执行滚动平滑重启。",
            {
                "namespace": _str("K8s 命名空间", min_len=2),
                "pod_name": _str("Pod 名称", min_len=3),
                "reason": _str("重启原因", min_len=2),
            },
            required=["namespace", "pod_name", "reason"],
            roles=["ops", "admin"],
            examples=[{"namespace": "trade-prod", "pod_name": "order-svc-7d8f9", "reason": "内存泄漏应急恢复"}],
        ),
        _tool(
            "ops_cache_key_purge",
            "ops",
            "delete",
            "清理 Redis 缓存集群中匹配指定前缀的失效缓存键。",
            {
                "cluster": _str("缓存集群名称", enum=["gateway-cache", "session-cache", "catalog-cache"]),
                "key_prefix": _str("键前缀（禁止使用 * 全量清空）", min_len=3),
            },
            required=["cluster", "key_prefix"],
            roles=["ops", "admin"],
            examples=[{"cluster": "catalog-cache", "key_prefix": "sku:price:"}],
        ),
        _tool(
            "ops_db_slow_query_list",
            "ops",
            "read",
            "获取 PostgreSQL 数据库近期慢查询 Top SQL 与执行耗时统计。",
            {
                "db_instance": _str("数据库实例名", min_len=2),
                "min_ms": _int("慢查询耗时阈值（毫秒）", minimum=50, maximum=60000, default=500),
            },
            required=["db_instance"],
            roles=["ops", "admin"],
            examples=[{"db_instance": "ai-postgres", "min_ms": 500}],
        ),
        _tool(
            "ops_feature_flag_toggle",
            "ops",
            "write",
            "切换运行时灰度特性开关的启用状态或灰度放量百分比。",
            {
                "flag_key": _str("特性开关标识", min_len=3),
                "enabled": _bool("是否开启"),
                "rollout_percent": _int("放量比例 0~100", minimum=0, maximum=100, default=100),
            },
            required=["flag_key", "enabled"],
            roles=["ops", "admin"],
            examples=[{"flag_key": "enable_bm25_hybrid", "enabled": True, "rollout_percent": 50}],
        ),
        _tool(
            "ops_cert_expiry_check",
            "ops",
            "read",
            "检查线上域名 TLS/SSL 证书剩余有效期与自动续签状态。",
            {
                "domain_name": _str("域名", min_len=4),
            },
            required=["domain_name"],
            roles=["common", "ops", "admin"],
            examples=[{"domain_name": "api.example.com"}],
        ),
        _tool(
            "ops_rate_limit_rule_update",
            "ops",
            "write",
            "调整网关接口的 QPS 限流阈值与突发容量保护策略。",
            {
                "route_key": _str("路由标识", min_len=2),
                "qps_limit": _int("每秒允许最大请求数", minimum=1, maximum=100000),
            },
            required=["route_key", "qps_limit"],
            roles=["ops", "admin"],
            examples=[{"route_key": "order_fulfillment_track", "qps_limit": 500}],
        ),
    ])

    return tools


def validate_tools(tools: list[dict[str, Any]]) -> None:
    """校验数量、域分布、易混淆对、必填代表工具、JSON Schema 2020-12 与无租户/操作人字段约束。"""
    if len(tools) != 100:
        raise ValueError(f"工具总数必须严格为 100，当前为 {len(tools)}")

    names = [t["tool_name"] for t in tools]
    if len(set(names)) != 100:
        raise ValueError("存在重复的 tool_name")

    domain_counts: dict[str, int] = {}
    for t in tools:
        domain = t["domain"]
        domain_counts[domain] = domain_counts.get(domain, 0) + 1

    if len(domain_counts) != 8:
        raise ValueError(f"必须覆盖 8 大业务域，当前为 {len(domain_counts)}: {domain_counts}")
    for domain, count in domain_counts.items():
        if not (10 <= count <= 15):
            raise ValueError(f"业务域 {domain} 工具数为 {count}，超出 10~15 范围")

    required_tools = {
        "order_fulfillment_track",
        "order_buyer_profile_get",
        "user_order_history_list",
        "finance_account_balance_deduct",
        "inventory_stock_lock",
        "bi_raw_sql_query",
        "ops_server_file_tail",
        "finance_batch_refund",
    }
    missing = required_tools - set(names)
    if missing:
        raise ValueError(f"缺少计划要求的代表工具: {sorted(missing)}")

    # 校验权限隔离代表工具
    by_name = {t["tool_name"]: t for t in tools}
    if set(by_name["finance_account_balance_deduct"]["roles"]) != {"finance", "admin"}:
        raise ValueError("finance_account_balance_deduct 权限必须仅限 finance 与 admin")

    # 校验易混淆工具对 >= 10 组
    pairs: set[tuple[str, str]] = set()
    for t in tools:
        partner = t.get("confused_pair")
        if partner:
            if partner not in by_name:
                raise ValueError(f"工具 {t['tool_name']} 的 confused_pair={partner} 不存在")
            pair = tuple(sorted([t["tool_name"], partner]))
            pairs.add(pair)
    if len(pairs) < 10:
        raise ValueError(f"易混淆工具对数量不足 10 组，当前仅 {len(pairs)} 组")

    # 校验全部 Schema 符合 JSON Schema 2020-12 且不含禁止字段
    for t in tools:
        schema = t["input_schema"]
        Draft202012Validator.check_schema(schema)
        props = set(schema.get("properties", {}).keys())
        bad = props & FORBIDDEN_PARAM_FIELDS
        if bad:
            raise ValueError(f"工具 {t['tool_name']} 的入参包含禁止的上下文注入字段: {sorted(bad)}")

    print(
        f"[OK] 已校验 {len(tools)} 个工具 | 8 域分布: {domain_counts} | 易混淆对: {len(pairs)} 组"
    )


def main() -> None:
    tools = build_100_mock_tools()
    validate_tools(tools)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(tools, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[OK] 已写入 {OUTPUT_PATH}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] 生成 Mock 工具失败: {exc}", file=sys.stderr)
        raise
