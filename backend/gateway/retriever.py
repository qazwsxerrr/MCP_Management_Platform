"""网关四阶段混合检索子系统：Redis 缓存 + 权限预过滤 + Dense/BM25 + RRF + BGE-Reranker + 温和加权 + MMR + 丢弃诊断。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import re
import time
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import jieba
import numpy as np
import redis.asyncio as aioredis
import yaml
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from pgvector import Vector
from psycopg_pool import AsyncConnectionPool
from rank_bm25 import BM25Okapi

from backend.core.database import get_runtime_state
from backend.core.server_registry import GatewayPolicyConfig
from backend.core.settings import get_settings
from backend.gateway.auth import DEFAULT_TENANT_ID
from backend.gateway.cache import MetadataLocalCache
from backend.gateway.policy import PolicyEngine
from backend.gateway.reranker import RerankerClient

ActionFilter = Literal["read", "write", "delete", "any"]
DescribeSection = Literal["schema", "enums", "examples", "constraints"]
RetrievalMode = Literal["dense_only", "hybrid_rrf", "hybrid_rerank"]

DEFAULT_DESCRIBE_SECTIONS: tuple[str, ...] = ("enums", "constraints")
SEARCH_CACHE_PREFIX = "mcp:search:v7"

_COMPLEX_SCHEMA_KEYS = ("properties", "$ref", "$dynamicRef", "oneOf", "anyOf", "allOf", "if")
_PASSTHROUGH_SCHEMA_KEYS = (
    "format",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "pattern",
    "default",
)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-\.]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class RequestIdentity:
    """单次无状态网关请求的身份与链路追踪上下文。"""

    tenant_id: str = DEFAULT_TENANT_ID
    user_id: str = ""
    user_roles: tuple[str, ...] = field(default_factory=lambda: ("common",))
    trace_id: str = ""
    jti: str = ""


@dataclass(frozen=True)
class SynonymsConfig:
    """业务域别名表、同义词表与停用词集合。"""

    category_alias_map: dict[str, str]
    known_categories: tuple[str, ...]
    synonym_map: dict[str, tuple[str, ...]]
    stopwords: frozenset[str]


@dataclass(frozen=True)
class SearchExecutionResult:
    """单次检索的完整结果（公开载荷与内部可观测诊断分离）。"""

    payload: dict[str, Any]
    diagnostics: list[dict[str, Any]]
    timings_ms: dict[str, float]
    cache_hit: bool = False


@dataclass(frozen=True)
class _ToolCorpusEntry:
    tool_name: str
    server_name: str
    category: str
    description: str
    input_schema: dict[str, Any]
    schema_version: str
    embedding: np.ndarray
    tokens: list[str]


_ACTION_QUERY_LABELS: dict[str, str] = {
    "read": "查询读取",
    "write": "写入修改",
    "delete": "删除取消",
}


def _to_embedding_array(vec: Any) -> np.ndarray:
    """将 pgvector.Vector 或 list/ndarray 统一转换为 float32 向量。"""
    if hasattr(vec, "to_numpy"):
        return np.asarray(vec.to_numpy(), dtype=np.float32)
    return np.asarray(vec, dtype=np.float32)


def normalize_text(text: str) -> str:
    """全半角归一化并折叠连续空白。"""
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip()


def split_identifier(identifier: str) -> list[str]:
    """将 snake_case / kebab-case / camelCase 标识符切分为小写词元。"""
    norm = normalize_text(identifier)
    if not norm:
        return []
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", norm)
    spaced = re.sub(r"[_\-\./:]+", " ", spaced)
    return [part.lower() for part in spaced.split() if part]


def load_synonyms_config(path: Path | None = None) -> SynonymsConfig:
    """读取并编译同义词与能力域别名 YAML 配置。"""
    cfg_path = path or get_settings().synonyms_config_path
    if not cfg_path.exists():
        raise FileNotFoundError(f"同义词配置文件不存在: {cfg_path}")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"同义词配置文件必须为映射对象: {cfg_path}")

    category_alias_map: dict[str, str] = {}
    known_categories: list[str] = []
    for canonical, aliases in (raw.get("category_aliases") or {}).items():
        canon = normalize_text(str(canonical)).lower()
        if not canon:
            continue
        known_categories.append(canon)
        category_alias_map[canon] = canon
        for alias in aliases or []:
            key = normalize_text(str(alias)).lower()
            if key:
                category_alias_map[key] = canon

    raw_synonyms = raw.get("synonyms") or {}
    if not isinstance(raw_synonyms, dict):
        raise ValueError(f"同义词配置 synonyms 必须为单向映射对象: {cfg_path}")

    synonym_map: dict[str, tuple[str, ...]] = {}
    for raw_src, raw_targets in raw_synonyms.items():
        src = normalize_text(str(raw_src)).lower()
        if not src:
            continue
        targets = tuple(
            dict.fromkeys(
                t
                for raw_t in (raw_targets or [])
                if (t := normalize_text(str(raw_t)).lower()) and t != src
            )
        )
        if targets:
            synonym_map[src] = targets

    stopwords = frozenset(
        normalize_text(str(w)).lower() for w in (raw.get("stopwords") or []) if normalize_text(str(w))
    )
    return SynonymsConfig(
        category_alias_map=category_alias_map,
        known_categories=tuple(dict.fromkeys(known_categories)),
        synonym_map=synonym_map,
        stopwords=stopwords,
    )


@lru_cache(maxsize=1)
def get_synonyms_config() -> SynonymsConfig:
    return load_synonyms_config()


def normalize_category(category: str | None, synonyms: SynonymsConfig) -> str | None:
    """将用户输入或模型传入的业务域线索归一为标准 category 名（未知别名保留归一原值）。"""
    norm = normalize_text(category or "").lower()
    if not norm:
        return None
    return synonyms.category_alias_map.get(norm, norm)


def tokenize_text(
    text: str,
    synonyms: SynonymsConfig,
    *,
    expand_synonyms: bool = False,
) -> list[str]:
    """中英文混合切词：ASCII 驼峰/下划线切分 + jieba 搜索模式 + 停用词过滤 + 可选同义词扩展。"""
    norm = normalize_text(text)
    if not norm:
        return []

    tokens: list[str] = []
    for match in _ASCII_TOKEN_RE.findall(norm):
        low = match.lower()
        if low not in synonyms.stopwords:
            tokens.append(low)
        parts = split_identifier(match)
        if len(parts) > 1:
            tokens.extend(p for p in parts if p not in synonyms.stopwords)

    for run in _CJK_RUN_RE.findall(norm):
        for seg in jieba.cut_for_search(run):
            seg = seg.strip().lower()
            if not seg or seg in synonyms.stopwords:
                continue
            tokens.append(seg)

    if expand_synonyms and tokens:
        expanded: list[str] = list(tokens)
        seen = set(tokens)
        norm_lower = norm.lower()
        norm_compact = norm_lower.replace(" ", "")

        def _append_targets(targets: tuple[str, ...]) -> None:
            for syn in targets:
                if syn not in seen and syn not in synonyms.stopwords:
                    expanded.append(syn)
                    seen.add(syn)

        for tok in tokens:
            _append_targets(synonyms.synonym_map.get(tok, ()))

        # 命中含中文的复合短语（即使 jieba 拆成了更细粒度的词元，也按单向映射补充目标词）
        for phrase, targets in synonyms.synonym_map.items():
            if len(phrase) >= 2 and _CJK_RUN_RE.search(phrase):
                if phrase in norm_lower or phrase in norm_compact:
                    _append_targets(targets)
        return expanded
    return tokens


def strip_reserved_schema_fields(
    input_schema: dict[str, Any],
    stripped_fields: Collection[str],
) -> dict[str, Any]:
    """深拷贝 JSON Schema 并剔除由网关带外注入的保留字段（properties 与 required）。"""
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}, "required": []}
    stripped_set = set(stripped_fields)
    cleaned = copy.deepcopy(input_schema)
    props = cleaned.get("properties")
    if isinstance(props, dict):
        cleaned["properties"] = {k: v for k, v in props.items() if k not in stripped_set}
    req = cleaned.get("required")
    if isinstance(req, list):
        cleaned["required"] = [r for r in req if r not in stripped_set]
    return cleaned


def simplify_schema(input_schema: dict[str, Any], policy: GatewayPolicyConfig) -> dict[str, Any]:
    """精简工具输入 Schema：剔除保留上下文字段、截断长描述、折叠超长枚举与复杂嵌套。"""
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}, "required": []}

    stripped_set = set(policy.stripped_fields)
    simplified_props: dict[str, Any] = {}
    has_more = bool(input_schema.get("$defs") or input_schema.get("definitions"))

    for prop_name, prop_def in input_schema.get("properties", {}).items():
        if prop_name in stripped_set:
            continue
        if not isinstance(prop_def, dict):
            simplified_props[prop_name] = prop_def
            continue

        entry: dict[str, Any] = {}
        if any(k in prop_def for k in _COMPLEX_SCHEMA_KEYS):
            entry["schema_hint"] = "调用 describe_tool(sections=['schema']) 获取完整嵌套或引用定义"
            has_more = True
        if "type" in prop_def:
            entry["type"] = prop_def["type"]

        desc = prop_def.get("description")
        if isinstance(desc, str):
            if len(desc) > policy.schema_desc_max_len:
                entry["description"] = desc[: policy.schema_desc_max_len] + "…"
                has_more = True
            else:
                entry["description"] = desc

        enum_vals = prop_def.get("enum")
        if isinstance(enum_vals, list):
            if len(enum_vals) <= policy.inline_enum_max_items:
                entry["enum"] = enum_vals
            else:
                entry["enum_count"] = len(enum_vals)
                entry["enum_hint"] = f"枚举项共 {len(enum_vals)} 个，请调用 describe_tool(sections=['enums']) 获取完整枚举"
                has_more = True

        for key in _PASSTHROUGH_SCHEMA_KEYS:
            if key in prop_def:
                entry[key] = prop_def[key]

        items_def = prop_def.get("items")
        if isinstance(items_def, dict):
            if any(k in items_def for k in _COMPLEX_SCHEMA_KEYS):
                entry["items"] = {"type": items_def.get("type", "object")}
                entry["schema_hint"] = "数组元素包含嵌套结构，请调用 describe_tool(sections=['schema']) 获取完整定义"
                has_more = True
            else:
                entry["items"] = items_def
        elif items_def is not None:
            entry["items"] = items_def

        simplified_props[prop_name] = entry

    result: dict[str, Any] = {
        "type": input_schema.get("type", "object"),
        "properties": simplified_props,
        "required": [r for r in input_schema.get("required", []) if r not in stripped_set],
    }
    if has_more:
        result["has_more_details"] = True
    return result


def extract_enum_sections(input_schema: dict[str, Any], policy: GatewayPolicyConfig) -> dict[str, list[Any]]:
    """提取全部非剥离字段的枚举定义，供 describe_tool(sections=['enums']) 返回。"""
    stripped_set = set(policy.stripped_fields)
    return {
        name: prop_def["enum"]
        for name, prop_def in input_schema.get("properties", {}).items()
        if name not in stripped_set and isinstance(prop_def, dict) and isinstance(prop_def.get("enum"), list)
    }


def build_rerank_document(
    *,
    tool_name: str,
    category: str,
    description: str,
    input_schema: dict[str, Any],
    stripped_fields: Collection[str],
) -> str:
    """构造送入 Cross-Encoder Reranker 的自然语言优先工具语义卡片。"""
    stripped_set = set(stripped_fields)
    props = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
    param_names = [k for k in props if k not in stripped_set]
    params_str = ", ".join(param_names) if param_names else "无"
    return f"{description}（工具名：{tool_name}；业务域：{category}；参数：{params_str}）"


def compute_rrf_scores(
    dense_ranks: dict[str, int],
    bm25_ranks: dict[str, int],
    *,
    rrf_k: int = 60,
    dense_weight: float = 1.0,
    bm25_weight: float = 1.0,
) -> dict[str, float]:
    """计算 Dense 与 BM25 两路排名的倒数排名融合（RRF）分数。"""
    all_names = set(dense_ranks) | set(bm25_ranks)
    scores: dict[str, float] = {}
    for name in all_names:
        total = 0.0
        if name in dense_ranks:
            total += dense_weight / (rrf_k + dense_ranks[name])
        if name in bm25_ranks:
            total += bm25_weight / (rrf_k + bm25_ranks[name])
        scores[name] = total
    return scores


def select_with_mmr(
    relevance_scores: list[float],
    embeddings: list[np.ndarray],
    *,
    top_k: int,
    mmr_lambda: float = 0.85,
) -> list[int]:
    """基于重排相关性分与候选工具向量余弦相似度矩阵执行轻度 MMR 贪心选优。"""
    n = len(relevance_scores)
    if n == 0 or top_k <= 0:
        return []
    if n <= top_k:
        return list(range(n))

    mat = np.vstack([np.asarray(vec, dtype=np.float32) for vec in embeddings])
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    safe_norms = np.where(norms > 1e-12, norms, 1.0)
    unit = mat / safe_norms
    sim_matrix = np.clip(unit @ unit.T, -1.0, 1.0)

    first = int(np.argmax(relevance_scores))
    selected = [first]
    remaining = [i for i in range(n) if i != first]

    while remaining and len(selected) < top_k:
        best_idx = -1
        best_mmr = -float("inf")
        for idx in remaining:
            max_sim = max(0.0, float(np.max(sim_matrix[idx, selected])))
            # 尺度不变的轻度 MMR 阻尼：在 bge-reranker 对数 sigmoid 分值量级下防止低分噪音靠低相似度反超高相关工具
            mmr_val = float(relevance_scores[idx]) * (1.0 - (1.0 - mmr_lambda) * max_sim)
            if mmr_val > best_mmr:
                best_mmr = mmr_val
                best_idx = idx
        selected.append(best_idx)
        remaining.remove(best_idx)
    return selected


def _apply_logit_bias(prob: float, delta: float, eps: float = 1e-6) -> float:
    """在 Logit 空间对 Sigmoid 概率施加偏置，保证全分数段尺度一致且严格落在 (0, 1) 内。"""
    if delta == 0.0:
        return prob
    clamped = min(1.0 - eps, max(eps, prob))
    z = math.log(clamped / (1.0 - clamped)) + delta
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def filter_and_rank_reranked_candidates(
    candidates: list[dict[str, Any]],
    *,
    canonical_category: str | None,
    policy: GatewayPolicyConfig,
    top_k: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """对 Rerank 后候选执行：原始分双阈值过滤 → category Logit 空间温和偏置 → 可选 MMR 选优。

    注意：双阈值过滤严格基于未加权的原始 rerank_score，防止域外或低相关工具因加权被抬过门槛。
    """
    limit = top_k if top_k is not None else policy.default_top_k
    if not candidates:
        return [], []

    top1_raw = max(float(c["rerank_score"]) for c in candidates)
    rel_floor = top1_raw * policy.relative_cutoff_ratio

    passing: list[dict[str, Any]] = []
    for cand in candidates:
        raw_score = float(cand["rerank_score"])
        cand["category_matched"] = canonical_category is not None and cand["category"] == canonical_category
        cand["adjusted_score"] = raw_score
        cand["selected"] = False
        cand["drop_reason"] = None

        if raw_score < policy.min_rerank_score:
            cand["drop_reason"] = "below_rerank_threshold"
        elif len(candidates) > 1 and raw_score < rel_floor:
            cand["drop_reason"] = "relative_drop_cutoff"
        else:
            delta = policy.category_match_bonus if cand["category_matched"] else 0.0
            cand["adjusted_score"] = _apply_logit_bias(raw_score, delta)
            passing.append(cand)

    passing.sort(
        key=lambda c: (float(c["adjusted_score"]), float(c["rerank_score"]), float(c.get("rrf_score") or 0.0)),
        reverse=True,
    )

    if len(passing) > limit:
        if policy.enable_mmr:
            chosen_indices = select_with_mmr(
                [float(c["adjusted_score"]) for c in passing],
                [c["embedding"] for c in passing],
                top_k=limit,
                mmr_lambda=policy.mmr_lambda,
            )
            chosen_set = set(chosen_indices)
            selected = [passing[i] for i in chosen_indices]
            for i, cand in enumerate(passing):
                if i not in chosen_set:
                    cand["drop_reason"] = "mmr_pruned"
        else:
            selected = passing[:limit]
            for cand in passing[limit:]:
                cand["drop_reason"] = "topk_cutoff"
    else:
        selected = passing

    for cand in selected:
        cand["selected"] = True
        cand["drop_reason"] = None
    return selected, candidates


class ToolRetriever:
    """四阶段混合工具检索器（Redis 缓存 + Dense/BM25 + RRF + BGE-Reranker + 温和加权 + MMR + 丢弃诊断）。"""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        redis_client: aioredis.Redis,
        embeddings: OpenAIEmbeddings,
        reranker: RerankerClient,
        policy: GatewayPolicyConfig,
        policy_engine: PolicyEngine,
        synonyms: SynonymsConfig | None = None,
        metadata_cache: MetadataLocalCache | None = None,
    ) -> None:
        self.pool = pool
        self.redis = redis_client
        self.embeddings = embeddings
        self.reranker = reranker
        self.policy = policy
        self.policy_engine = policy_engine
        self.synonyms = synonyms or get_synonyms_config()
        self.metadata_cache = metadata_cache or MetadataLocalCache(ttl_sec=policy.meta_cache_ttl_sec)
        self._snapshot_version: tuple[str, str] | None = None
        self._corpus_snapshot: list[_ToolCorpusEntry] = []
        self._shadow_corpus_cache: dict[tuple[str, str], list[_ToolCorpusEntry]] = {}
        self._snapshot_lock = asyncio.Lock()

    async def _load_corpus_entries(
        self,
        *,
        index_version: str,
        shadow_mode: bool,
    ) -> list[_ToolCorpusEntry]:
        if shadow_mode:
            sql = """
                SELECT s_idx.tool_name, s_idx.server_name, s_idx.category,
                       s_idx.effective_description AS description,
                       s_idx.input_schema, s_idx.schema_version, s_idx.embedding
                FROM tool_index_snapshot s_idx
                JOIN mcp_server ms ON ms.server_name = s_idx.server_name
                LEFT JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND ms.is_enabled = TRUE
                  AND (
                      (t.first_published_at IS NOT NULL AND t.is_enabled = TRUE)
                      OR (t.first_published_at IS NULL AND s_idx.is_enabled = TRUE)
                  );
            """
        else:
            sql = """
                SELECT s_idx.tool_name, s_idx.server_name, s_idx.category,
                       s_idx.effective_description AS description,
                       s_idx.input_schema, s_idx.schema_version, s_idx.embedding
                FROM tool_index_snapshot s_idx
                JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                JOIN mcp_server ms ON ms.server_name = t.server_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND t.is_published = TRUE
                  AND t.is_enabled = TRUE
                  AND ms.is_enabled = TRUE;
            """
        async with self.pool.connection() as conn:
            rows = await (await conn.execute(sql, (index_version,))).fetchall()

        stripped_set = set(self.policy.stripped_fields)
        entries: list[_ToolCorpusEntry] = []
        for row in rows:
            name_tokens = [row["tool_name"].lower(), *split_identifier(row["tool_name"])]
            desc_tokens = tokenize_text(row["description"], self.synonyms, expand_synonyms=False)
            props = row["input_schema"].get("properties", {}) if isinstance(row["input_schema"], dict) else {}
            param_tokens: list[str] = []
            for pname in props:
                if pname not in stripped_set:
                    param_tokens.extend(split_identifier(pname))
            cat_tok = str(row["category"]).lower()
            doc_tokens = name_tokens * 3 + [cat_tok, cat_tok] + desc_tokens + param_tokens
            entries.append(
                _ToolCorpusEntry(
                    tool_name=row["tool_name"],
                    server_name=row["server_name"],
                    category=row["category"],
                    description=row["description"],
                    input_schema=row["input_schema"],
                    schema_version=row["schema_version"],
                    embedding=_to_embedding_array(row["embedding"]),
                    tokens=doc_tokens,
                )
            )
        return entries

    async def _ensure_corpus_snapshot(
        self,
        registry_version: str,
        *,
        index_version: str,
        shadow_mode: bool = False,
    ) -> list[_ToolCorpusEntry]:
        """按版本号懒刷新工具语料快照；影子模式与线上内存快照严格隔离。"""
        if shadow_mode:
            shadow_key = (index_version, registry_version)
            cached_shadow = self._shadow_corpus_cache.get(shadow_key)
            if cached_shadow is not None:
                return cached_shadow
            async with self._snapshot_lock:
                cached_shadow = self._shadow_corpus_cache.get(shadow_key)
                if cached_shadow is not None:
                    return cached_shadow
                entries = await self._load_corpus_entries(index_version=index_version, shadow_mode=True)
                if len(self._shadow_corpus_cache) >= 4:
                    self._shadow_corpus_cache.clear()
                self._shadow_corpus_cache[shadow_key] = entries
                logger.info(
                    "BM25 影子语料快照已加载 (index_version={}, registry_version={}, tools={})",
                    index_version,
                    registry_version,
                    len(entries),
                )
                return entries

        ver_key = (registry_version, index_version)
        if self._snapshot_version == ver_key and self._corpus_snapshot:
            return self._corpus_snapshot

        async with self._snapshot_lock:
            if self._snapshot_version == ver_key and self._corpus_snapshot:
                return self._corpus_snapshot
            entries = await self._load_corpus_entries(index_version=index_version, shadow_mode=False)
            self._corpus_snapshot = entries
            self._snapshot_version = ver_key
            logger.info(
                "BM25 内存工具语料快照已刷新 (registry_version={}, index_version={}, tools={})",
                registry_version,
                index_version,
                len(entries),
            )
            return self._corpus_snapshot

    @staticmethod
    def _build_cache_key(
        *,
        registry_version: str,
        tenant_id: str,
        visible_tools_hash: str,
        norm_task: str,
        norm_entity: str,
        norm_action: str,
        canonical_category: str | None,
        index_version: str = "default",
    ) -> str:
        raw = "|".join([
            norm_task.lower(),
            norm_entity.lower(),
            norm_action,
            canonical_category or "",
        ])
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        return f"{SEARCH_CACHE_PREFIX}:{registry_version}:{index_version}:{tenant_id}:{visible_tools_hash}:{digest}"

    async def _dense_recall(
        self,
        *,
        dense_query: str,
        visible_tools: frozenset[str],
        index_version: str,
        limit: int,
        shadow_mode: bool = False,
    ) -> tuple[list[dict[str, Any]], float, float]:
        if not visible_tools:
            return [], 0.0, 0.0
        t0 = time.perf_counter()
        query_vec = Vector(await self.embeddings.aembed_query(dense_query))
        embed_ms = round((time.perf_counter() - t0) * 1000, 2)

        t1 = time.perf_counter()
        if shadow_mode:
            sql = """
                SELECT s_idx.tool_name, s_idx.server_name, s_idx.category,
                       s_idx.effective_description AS description,
                       s_idx.input_schema, s_idx.schema_version, s_idx.embedding,
                       1 - (s_idx.embedding <=> %s) AS dense_score
                FROM tool_index_snapshot s_idx
                JOIN mcp_server ms ON ms.server_name = s_idx.server_name
                LEFT JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND ms.is_enabled = TRUE
                  AND (
                      (t.first_published_at IS NOT NULL AND t.is_enabled = TRUE)
                      OR (t.first_published_at IS NULL AND s_idx.is_enabled = TRUE)
                  )
                  AND s_idx.tool_name = ANY(%s::text[])
                ORDER BY s_idx.embedding <=> %s ASC
                LIMIT %s;
            """
        else:
            sql = """
                SELECT s_idx.tool_name, s_idx.server_name, s_idx.category,
                       s_idx.effective_description AS description,
                       s_idx.input_schema, s_idx.schema_version, s_idx.embedding,
                       1 - (s_idx.embedding <=> %s) AS dense_score
                FROM tool_index_snapshot s_idx
                JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                JOIN mcp_server ms ON ms.server_name = t.server_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND t.is_published = TRUE
                  AND t.is_enabled = TRUE
                  AND ms.is_enabled = TRUE
                  AND s_idx.tool_name = ANY(%s::text[])
                ORDER BY s_idx.embedding <=> %s ASC
                LIMIT %s;
            """
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order';")
                rows = await (
                    await conn.execute(
                        sql,
                        (query_vec, index_version, list(visible_tools), query_vec, limit),
                    )
                ).fetchall()
        dense_ms = round((time.perf_counter() - t1) * 1000, 2)

        results: list[dict[str, Any]] = []
        for row in rows:
            results.append({
                "tool_name": row["tool_name"],
                "server_name": row["server_name"],
                "category": row["category"],
                "description": row["description"],
                "input_schema": row["input_schema"],
                "schema_version": row["schema_version"],
                "embedding": _to_embedding_array(row["embedding"]),
                "dense_score": float(row["dense_score"]),
            })
        return results, embed_ms, dense_ms

    def _bm25_recall(
        self,
        *,
        snapshot: list[_ToolCorpusEntry],
        lexical_tokens: list[str],
        raw_query_lower: str,
        visible_tools: frozenset[str],
        limit: int,
    ) -> tuple[list[dict[str, Any]], float]:
        t0 = time.perf_counter()
        visible = [e for e in snapshot if e.tool_name in visible_tools]
        if not visible or not lexical_tokens:
            return [], round((time.perf_counter() - t0) * 1000, 2)

        bm25 = BM25Okapi([e.tokens for e in visible])
        raw_scores = bm25.get_scores(lexical_tokens)
        max_score = float(np.max(raw_scores)) if len(raw_scores) else 0.0

        scored: list[tuple[float, _ToolCorpusEntry]] = []
        for entry, score in zip(visible, raw_scores):
            val = float(score)
            # 精确命中工具名时保底置顶 BM25 队列
            if entry.tool_name.lower() in raw_query_lower:
                val = max(val, max_score + 10.0)
            if val > 0.0:
                scored.append((val, entry))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        results = [
            {
                "tool_name": entry.tool_name,
                "server_name": entry.server_name,
                "category": entry.category,
                "description": entry.description,
                "input_schema": entry.input_schema,
                "schema_version": entry.schema_version,
                "embedding": entry.embedding,
                "bm25_score": val,
            }
            for val, entry in scored[:limit]
        ]
        return results, round((time.perf_counter() - t0) * 1000, 2)

    @staticmethod
    def _serialize_diagnostics(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in records:
            out.append({
                "tool_name": r["tool_name"],
                "category": r["category"],
                "dense_rank": r.get("dense_rank"),
                "dense_score": round(float(r["dense_score"]), 4) if r.get("dense_score") is not None else None,
                "bm25_rank": r.get("bm25_rank"),
                "bm25_score": round(float(r["bm25_score"]), 4) if r.get("bm25_score") is not None else None,
                "rrf_score": round(float(r["rrf_score"]), 6) if r.get("rrf_score") is not None else None,
                "rerank_score": round(float(r["rerank_score"]), 4) if r.get("rerank_score") is not None else None,
                "category_matched": bool(r.get("category_matched", False)),
                "adjusted_score": round(float(r["adjusted_score"]), 4) if r.get("adjusted_score") is not None else None,
                "selected": bool(r.get("selected", False)),
                "drop_reason": r.get("drop_reason"),
            })
        return out

    def _build_grouped_payload(
        self,
        selected: list[dict[str, Any]],
        *,
        score_field: str,
        policy: GatewayPolicyConfig,
    ) -> dict[str, Any]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for rank, row in enumerate(selected, 1):
            grouped.setdefault(row["category"], []).append({
                "rank": rank,
                "tool_name": row["tool_name"],
                "category": row["category"],
                "description": row["description"],
                "schema_version": row["schema_version"],
                "score": round(float(row[score_field]), 4),
                "simplified_schema": simplify_schema(row["input_schema"], policy),
            })
        return {
            "empty_recall": False,
            "total_matched": len(selected),
            "grouped_tools": grouped,
        }

    async def search_tools(
        self,
        *,
        task: str,
        entity: str,
        action: ActionFilter = "any",
        category: str | None = None,
        identity: RequestIdentity,
        policy_override: GatewayPolicyConfig | None = None,
        use_cache: bool = True,
        mode: RetrievalMode = "hybrid_rerank",
        dense_only_min_score: float = 0.60,
        index_version: str | None = None,
    ) -> SearchExecutionResult:
        """执行四阶段混合检索（默认读线上 active_index_version；传入 index_version 时隔离查影子快照且强制禁用缓存）。"""
        t_start = time.perf_counter()
        policy = policy_override or self.policy
        norm_task = normalize_text(task)
        norm_entity = normalize_text(entity)
        norm_action = (action or "any").strip().lower()
        raw_cat = normalize_text(category or "")
        canonical_category = normalize_category(raw_cat, self.synonyms)

        shadow_mode = bool(index_version and index_version.strip())
        runtime_state = await get_runtime_state(self.pool, self.redis)
        effective_index_version = (
            index_version.strip() if shadow_mode else runtime_state.active_index_version
        )
        effective_use_cache = False if shadow_mode else use_cache
        registry_version = str(runtime_state.registry_version)

        if shadow_mode:
            effective_perms = await self.policy_engine.resolve_permissions_for_snapshot(
                index_version=effective_index_version,
                user_id=identity.user_id,
                roles=identity.user_roles,
                tenant_id=identity.tenant_id,
            )
        else:
            effective_perms = await self.policy_engine.resolve_permissions(
                user_id=identity.user_id,
                roles=identity.user_roles,
                tenant_id=identity.tenant_id,
                runtime_state=runtime_state,
            )
        visible_tools = effective_perms.visible_tools
        cache_key: str | None = None
        if (
            effective_use_cache
            and policy.search_cache_ttl_sec > 0
            and mode == "hybrid_rerank"
            and policy_override is None
        ):
            cache_key = self._build_cache_key(
                registry_version=registry_version,
                index_version=effective_index_version,
                tenant_id=identity.tenant_id,
                visible_tools_hash=effective_perms.visible_tools_hash,
                norm_task=norm_task,
                norm_entity=norm_entity,
                norm_action=norm_action,
                canonical_category=canonical_category,
            )
            cached_raw = await self.redis.get(cache_key)
            if cached_raw is not None:
                cached_body = json.loads(cached_raw)
                payload = {"trace_id": identity.trace_id, **cached_body}
                total_ms = round((time.perf_counter() - t_start) * 1000, 2)
                logger.info(
                    "search_tools Redis 缓存命中 (ver={}, idx={}, tenant={}, matched={}, total_ms={})",
                    registry_version,
                    effective_index_version,
                    identity.tenant_id,
                    payload.get("total_matched", 0),
                    total_ms,
                )
                return SearchExecutionResult(
                    payload=payload,
                    diagnostics=[],
                    timings_ms={"total_ms": total_ms},
                    cache_hit=True,
                )

        # 纯净自然语言 Dense 召回（不混入 action，也不因错传 category 污染向量）
        dense_query = f"{norm_task} {norm_entity}".strip()
        if mode == "dense_only":
            dense_rows, embed_ms, dense_ms = await self._dense_recall(
                dense_query=dense_query,
                visible_tools=visible_tools,
                index_version=effective_index_version,
                limit=policy.default_top_k,
                shadow_mode=shadow_mode,
            )
            diagnostics_raw: list[dict[str, Any]] = []
            selected: list[dict[str, Any]] = []
            for rank, row in enumerate(dense_rows, 1):
                passed = row["dense_score"] >= dense_only_min_score
                rec = {
                    **row,
                    "dense_rank": rank,
                    "selected": passed,
                    "drop_reason": None if passed else "below_dense_threshold",
                }
                diagnostics_raw.append(rec)
                if passed:
                    selected.append(rec)
            timings = {
                "embed_ms": embed_ms,
                "dense_ms": dense_ms,
                "bm25_ms": 0.0,
                "rerank_ms": 0.0,
                "total_ms": round((time.perf_counter() - t_start) * 1000, 2),
            }
            return await self._finalize_search(
                selected=selected,
                diagnostics_raw=diagnostics_raw,
                score_field="dense_score",
                timings=timings,
                identity=identity,
                visible_tools=visible_tools,
                policy=policy,
                cache_key=None,
                norm_cat=canonical_category,
                norm_action=norm_action,
                index_version=effective_index_version,
                shadow_mode=shadow_mode,
            )

        # Hybrid: 并行执行 Dense Top 20 + BM25 Top 20（先确保内存语料快照就绪）
        snapshot = await self._ensure_corpus_snapshot(
            registry_version,
            index_version=effective_index_version,
            shadow_mode=shadow_mode,
        )
        lexical_source = f"{norm_task} {norm_entity}"
        lexical_tokens = tokenize_text(lexical_source, self.synonyms, expand_synonyms=True)
        if canonical_category:
            lexical_tokens.append(canonical_category)
        if raw_cat and raw_cat.lower() != canonical_category:
            lexical_tokens.extend(tokenize_text(raw_cat, self.synonyms, expand_synonyms=False))

        dense_rows, embed_ms, dense_ms = await self._dense_recall(
            dense_query=dense_query,
            visible_tools=visible_tools,
            index_version=effective_index_version,
            limit=policy.dense_top_k,
            shadow_mode=shadow_mode,
        )
        bm25_rows, bm25_ms = self._bm25_recall(
            snapshot=snapshot,
            lexical_tokens=lexical_tokens,
            raw_query_lower=f"{norm_task} {norm_entity}".lower(),
            visible_tools=visible_tools,
            limit=policy.bm25_top_k,
        )

        # RRF 倒数排名融合
        merged: dict[str, dict[str, Any]] = {}
        dense_ranks: dict[str, int] = {}
        bm25_ranks: dict[str, int] = {}
        for rank, row in enumerate(dense_rows, 1):
            dense_ranks[row["tool_name"]] = rank
            merged[row["tool_name"]] = {**row, "dense_rank": rank, "bm25_rank": None, "bm25_score": None}
        for rank, row in enumerate(bm25_rows, 1):
            bm25_ranks[row["tool_name"]] = rank
            if row["tool_name"] in merged:
                merged[row["tool_name"]]["bm25_rank"] = rank
                merged[row["tool_name"]]["bm25_score"] = row["bm25_score"]
            else:
                merged[row["tool_name"]] = {**row, "dense_rank": None, "dense_score": None, "bm25_rank": rank}

        rrf_map = compute_rrf_scores(
            dense_ranks,
            bm25_ranks,
            rrf_k=policy.rrf_k,
            dense_weight=policy.rrf_dense_weight,
            bm25_weight=policy.rrf_bm25_weight,
        )
        all_candidates = list(merged.values())
        for cand in all_candidates:
            cand["rrf_score"] = rrf_map[cand["tool_name"]]
        all_candidates.sort(
            key=lambda c: (
                float(c["rrf_score"]),
                float(c.get("dense_score") or 0.0),
                float(c.get("bm25_score") or 0.0),
            ),
            reverse=True,
        )

        if mode == "hybrid_rrf":
            selected = all_candidates[: policy.default_top_k]
            selected_names = {c["tool_name"] for c in selected}
            for cand in all_candidates:
                cand["selected"] = cand["tool_name"] in selected_names
                cand["drop_reason"] = None if cand["selected"] else "topk_cutoff"
            timings = {
                "embed_ms": embed_ms,
                "dense_ms": dense_ms,
                "bm25_ms": bm25_ms,
                "rerank_ms": 0.0,
                "total_ms": round((time.perf_counter() - t_start) * 1000, 2),
            }
            return await self._finalize_search(
                selected=selected,
                diagnostics_raw=all_candidates,
                score_field="rrf_score",
                timings=timings,
                identity=identity,
                visible_tools=visible_tools,
                policy=policy,
                cache_key=None,
                norm_cat=canonical_category,
                norm_action=norm_action,
                index_version=effective_index_version,
                shadow_mode=shadow_mode,
            )

        # BGE-Reranker 交叉重排 + 原始分双阈值过滤 + category 温和加权 + 可选 MMR
        rrf_top = all_candidates[: policy.rrf_top_n]
        rrf_dropped = all_candidates[policy.rrf_top_n :]
        for cand in rrf_dropped:
            cand["selected"] = False
            cand["drop_reason"] = "rrf_cutoff"

        rerank_ms = 0.0
        selected_final: list[dict[str, Any]] = []
        if rrf_top:
            action_hint = _ACTION_QUERY_LABELS.get(norm_action)
            query_parts = [
                p
                for p in (
                    f"对象：{norm_entity}" if norm_entity else "",
                    f"操作：{action_hint}" if action_hint else "",
                )
                if p
            ]
            rerank_query = f"{norm_task}（{'；'.join(query_parts)}）" if query_parts else norm_task
            docs = [
                build_rerank_document(
                    tool_name=c["tool_name"],
                    category=c["category"],
                    description=c["description"],
                    input_schema=c["input_schema"],
                    stripped_fields=policy.stripped_fields,
                )
                for c in rrf_top
            ]
            t_rr = time.perf_counter()
            rerank_scores = await self.reranker.rerank(rerank_query, docs)
            rerank_ms = round((time.perf_counter() - t_rr) * 1000, 2)
            for cand, rscore in zip(rrf_top, rerank_scores):
                cand["rerank_score"] = rscore

            selected_final, _ = filter_and_rank_reranked_candidates(
                rrf_top,
                canonical_category=canonical_category,
                policy=policy,
            )

        timings = {
            "embed_ms": embed_ms,
            "dense_ms": dense_ms,
            "bm25_ms": bm25_ms,
            "rerank_ms": rerank_ms,
            "total_ms": round((time.perf_counter() - t_start) * 1000, 2),
        }
        return await self._finalize_search(
            selected=selected_final,
            diagnostics_raw=[*rrf_top, *rrf_dropped],
            score_field="rerank_score",
            timings=timings,
            identity=identity,
            visible_tools=visible_tools,
            policy=policy,
            cache_key=cache_key,
            norm_cat=canonical_category,
            norm_action=norm_action,
            index_version=effective_index_version,
            shadow_mode=shadow_mode,
        )

    async def _finalize_search(
        self,
        *,
        selected: list[dict[str, Any]],
        diagnostics_raw: list[dict[str, Any]],
        score_field: str,
        timings: dict[str, float],
        identity: RequestIdentity,
        visible_tools: frozenset[str],
        policy: GatewayPolicyConfig,
        cache_key: str | None,
        norm_cat: str | None,
        norm_action: str,
        index_version: str,
        shadow_mode: bool = False,
    ) -> SearchExecutionResult:
        diagnostics = self._serialize_diagnostics(diagnostics_raw)
        if not selected:
            categories = await self._list_visible_categories(
                visible_tools, index_version=index_version, shadow_mode=shadow_mode
            )
            body: dict[str, Any] = {
                "empty_recall": True,
                "total_matched": 0,
                "grouped_tools": {},
                "available_categories": categories,
                "hint": "当前检索条件未命中可用工具。若尚未放宽条件，可参考 available_categories 调整一次后重试；若仍为空，说明当前身份下暂无可用工具支持该操作，请直接如实告知用户，勿继续重复检索。",
            }
            logger.info(
                "search_tools 空召回 (idx={}, category={}, action={}, candidates={}, total_ms={})",
                index_version,
                norm_cat,
                norm_action,
                len(diagnostics),
                timings["total_ms"],
            )
        else:
            body = self._build_grouped_payload(selected, score_field=score_field, policy=policy)
            logger.info(
                "search_tools 召回 {} 个工具 (idx={}, roles={}, top={}, total_ms={})",
                len(selected),
                index_version,
                list(identity.user_roles),
                [r["tool_name"] for r in selected[:3]],
                timings["total_ms"],
            )

        logger.debug("search_tools diagnostics: {}", diagnostics)
        if cache_key is not None:
            await self.redis.set(
                cache_key,
                json.dumps(body, ensure_ascii=False),
                ex=policy.search_cache_ttl_sec,
            )

        return SearchExecutionResult(
            payload={"trace_id": identity.trace_id, **body},
            diagnostics=diagnostics,
            timings_ms=timings,
            cache_hit=False,
        )

    async def _list_visible_categories(
        self,
        visible_tools: frozenset[str],
        *,
        index_version: str,
        shadow_mode: bool = False,
    ) -> list[dict[str, Any]]:
        if not visible_tools:
            return []
        if shadow_mode:
            sql = """
                SELECT s_idx.category, COUNT(*)::int AS tool_count
                FROM tool_index_snapshot s_idx
                JOIN mcp_server ms ON ms.server_name = s_idx.server_name
                LEFT JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND ms.is_enabled = TRUE
                  AND (
                      (t.first_published_at IS NOT NULL AND t.is_enabled = TRUE)
                      OR (t.first_published_at IS NULL AND s_idx.is_enabled = TRUE)
                  )
                  AND s_idx.tool_name = ANY(%s::text[])
                GROUP BY s_idx.category ORDER BY s_idx.category;
            """
        else:
            sql = """
                SELECT s_idx.category, COUNT(*)::int AS tool_count
                FROM tool_index_snapshot s_idx
                JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                JOIN mcp_server ms ON ms.server_name = t.server_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND t.is_published = TRUE
                  AND t.is_enabled = TRUE
                  AND ms.is_enabled = TRUE
                  AND s_idx.tool_name = ANY(%s::text[])
                GROUP BY s_idx.category ORDER BY s_idx.category;
            """
        async with self.pool.connection() as conn:
            return list(await (await conn.execute(sql, (index_version, list(visible_tools)))).fetchall())

    async def get_visible_tool_record(
        self, tool_name: str, identity: RequestIdentity
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        """按同一正式版本查询工具定义与最新运行配置（优先命中本地 TTLCache），并依据 PolicyEngine 校验启停与可见性。"""
        runtime_state = await get_runtime_state(self.pool, self.redis)
        meta_ver = f"{runtime_state.active_index_version}:{runtime_state.registry_version}"
        rec = self.metadata_cache.get(meta_ver, tool_name)
        meta_cache_hit = rec is not None
        if rec is None:
            sql = """
                SELECT t.tool_name,
                       COALESCE(s_idx.server_name, t.server_name) AS server_name,
                       COALESCE(s_idx.category, t.category) AS category,
                       t.require_approval,
                       COALESCE(s_idx.effective_description, COALESCE(NULLIF(BTRIM(t.description_override), ''), t.description)) AS description,
                       COALESCE(s_idx.input_schema, t.input_schema) AS input_schema,
                       COALESCE(s_idx.examples, t.examples) AS examples,
                       COALESCE(s_idx.constraints, t.constraints) AS constraints,
                       t.is_published,
                       (s_idx.tool_name IS NOT NULL) AS in_active_snapshot,
                       t.is_enabled AS tool_enabled,
                       COALESCE(s_idx.schema_version, t.schema_version) AS schema_version,
                       t.cacheable, t.cache_ttl_sec,
                       t.cache_entity_type, t.cache_entity_arg, t.cache_scope,
                       s.is_enabled AS server_enabled, s.transport, s.url, s.timeout_sec
                FROM tool_registry t
                LEFT JOIN tool_index_snapshot s_idx
                  ON s_idx.index_version = %s
                 AND s_idx.tool_name = t.tool_name
                 AND s_idx.change_type <> 'disabled'
                JOIN mcp_server s ON s.server_name = COALESCE(s_idx.server_name, t.server_name)
                WHERE t.tool_name = %s;
            """
            async with self.pool.connection() as conn:
                rec = await (await conn.execute(sql, (runtime_state.active_index_version, tool_name))).fetchone()
            if rec is None:
                return None, "not_found", False
            self.metadata_cache.set(meta_ver, tool_name, rec)

        if not rec["is_published"] or not rec["in_active_snapshot"] or not rec["server_enabled"] or not rec["tool_enabled"]:
            return None, "disabled", meta_cache_hit
        effective = await self.policy_engine.resolve_permissions(
            user_id=identity.user_id,
            roles=identity.user_roles,
            tenant_id=identity.tenant_id,
            runtime_state=runtime_state,
        )
        if tool_name not in effective.visible_tools:
            return None, "forbidden", meta_cache_hit
        return rec, None, meta_cache_hit

    async def describe_tool(
        self,
        *,
        tool_name: str,
        sections: list[DescribeSection] | None = None,
        identity: RequestIdentity,
    ) -> tuple[dict[str, Any], str, str | None, bool]:
        """按需展开工具的完整 Schema（已剥离保留字段）、枚举定义、调用示例或约束说明。"""
        rec, deny_reason, meta_cache_hit = await self.get_visible_tool_record(tool_name, identity)
        if rec is None:
            status = deny_reason or "not_found"
            msg = f"工具 {tool_name} 不存在" if status == "not_found" else f"工具 {tool_name} 当前不可用或无访问权限 ({status})"
            return (
                {"trace_id": identity.trace_id, "ok": False, "error_type": status, "tool_name": tool_name, "message": msg},
                status,
                None,
                meta_cache_hit,
            )

        requested = {s.strip().lower() for s in (sections if sections else DEFAULT_DESCRIBE_SECTIONS)}
        section_builders = {
            "schema": lambda: strip_reserved_schema_fields(rec["input_schema"], self.policy.stripped_fields),
            "enums": lambda: extract_enum_sections(rec["input_schema"], self.policy),
            "examples": lambda: rec["examples"],
            "constraints": lambda: rec["constraints"],
        }
        return (
            {
                "trace_id": identity.trace_id,
                "ok": True,
                "tool_name": rec["tool_name"],
                "category": rec["category"],
                "description": rec["description"],
                "schema_version": rec["schema_version"],
                "sections": {k: fn() for k, fn in section_builders.items() if k in requested},
            },
            "ok",
            rec["server_name"],
            meta_cache_hit,
        )
