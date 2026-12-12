"""基于 FastMCP 原生 JWTVerifier / RSAKeyPair 的网关鉴权、PG 持久化吊销与 Token 签发辅助。"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import redis.asyncio as aioredis
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair
from loguru import logger
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from backend.core.database import PostCommitSyncError
from backend.core.settings import Settings, get_settings

DEFAULT_TENANT_ID = "t_demo"
JWT_REVOKED_PREFIX = "jwt:revoked:"

# 精简 3 角色预设（单租户默认 t_demo）
TEST_USER_PROFILES: dict[str, dict[str, Any]] = {
    "common": {"user_id": "u_common", "roles": ("common",)},
    "analyst": {"user_id": "u_analyst", "roles": ("common", "analyst")},
    "admin": {"user_id": "u_admin", "roles": ("admin",)},
}


async def is_jwt_revoked(
    jti: str,
    *,
    pool: AsyncConnectionPool | None,
    redis_client: aioredis.Redis | None,
) -> bool:
    """检查 jti 是否已吊销：先查 Redis 加速键，键缺失时必查 PostgreSQL `jwt_revocation` 并回填 Redis。

    严禁把 Redis 键缺失（如 LRU 淘汰）解释为未吊销；Redis 或 PG 调用失败直接向上抛出真实异常。
    """
    clean_jti = jti.strip()
    if not clean_jti:
        return False

    redis_key = f"{JWT_REVOKED_PREFIX}{clean_jti}"
    if redis_client is not None:
        cached = await redis_client.get(redis_key)
        if cached == "1":
            return True

    if pool is not None:
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    """
                    SELECT EXTRACT(EPOCH FROM (expires_at - NOW())) AS remaining_sec
                    FROM jwt_revocation
                    WHERE jti = %s AND expires_at > NOW();
                    """,
                    (clean_jti,),
                )
            ).fetchone()
        if row is not None:
            remaining = max(1, int(math.ceil(float(row["remaining_sec"] or 1.0))))
            if redis_client is not None:
                await redis_client.set(redis_key, "1", ex=remaining)
            return True
    return False


class GatewayJWTVerifier(JWTVerifier):
    """在 FastMCP 原生 JWTVerifier 基础上补充必填声明校验与 PG 权威 + Redis 加速的 jti 吊销检查。"""

    def __init__(
        self,
        *,
        pool_getter: Callable[[], AsyncConnectionPool | None] | None = None,
        redis_getter: Callable[[], aioredis.Redis | None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._pool_getter = pool_getter
        self._redis_getter = redis_getter

    async def load_access_token(self, token: str) -> AccessToken | None:
        access_token = await super().load_access_token(token)
        if access_token is None:
            return None

        claims = access_token.claims or {}
        if claims.get("exp") is None or not str(claims.get("sub") or "").strip():
            logger.warning("JWT 缺少必填声明 exp 或 sub，拒绝访问")
            return None

        roles = claims.get("roles")
        if not isinstance(roles, list) or not [r for r in roles if str(r).strip()]:
            logger.warning("JWT 缺少合法的 roles 列表声明 (sub={})", claims.get("sub"))
            return None

        jti = str(claims.get("jti") or "").strip()
        if jti and (self._pool_getter is not None or self._redis_getter is not None):
            pool = self._pool_getter() if self._pool_getter is not None else None
            redis_client = self._redis_getter() if self._redis_getter is not None else None
            if self._pool_getter is not None and pool is None:
                raise RuntimeError("网关 PostgreSQL 连接池尚未就绪，无法核验 JWT 吊销状态")
            if self._redis_getter is not None and redis_client is None:
                raise RuntimeError("网关 Redis 客户端尚未就绪，无法核验 JWT 吊销状态")
            if await is_jwt_revoked(jti, pool=pool, redis_client=redis_client):
                logger.info("JWT 已被吊销 (sub={}, jti={})", claims.get("sub"), jti)
                return None

        return access_token


def _resolve_public_key(settings: Settings) -> str | None:
    if settings.jwt_public_key.strip():
        return settings.jwt_public_key.replace("\\n", "\n").strip()
    if settings.jwt_public_key_path.strip():
        path = settings.resolve_project_path(settings.jwt_public_key_path.strip())
        if not path.exists():
            raise FileNotFoundError(f"JWT 公钥文件不存在: {path}")
        return path.read_text(encoding="utf-8").strip()
    return None


def build_jwt_verifier(
    settings: Settings | None = None,
    *,
    pool_getter: Callable[[], AsyncConnectionPool | None] | None = None,
    redis_getter: Callable[[], aioredis.Redis | None] | None = None,
) -> GatewayJWTVerifier:
    """按配置构造网关 JWT 验签器；未配置 JWKS 或公钥时直接报错。"""
    cfg = settings or get_settings()
    jwks_uri = cfg.jwt_jwks_uri.strip() or None
    public_key = None if jwks_uri else _resolve_public_key(cfg)
    if not jwks_uri and not public_key:
        raise ValueError("必须配置 JWT_JWKS_URI 或 JWT_PUBLIC_KEY / JWT_PUBLIC_KEY_PATH")
    return GatewayJWTVerifier(
        public_key=public_key,
        jwks_uri=jwks_uri,
        issuer=cfg.jwt_issuer.strip() or None,
        audience=cfg.jwt_audience.strip() or None,
        algorithm=cfg.jwt_algorithm.strip() or "RS256",
        pool_getter=pool_getter,
        redis_getter=redis_getter,
    )


async def revoke_jwt(
    pool: AsyncConnectionPool,
    redis_client: aioredis.Redis | None,
    jti: str,
    ttl_sec: int = 900,
    *,
    reason: str = "",
) -> None:
    """将指定 jti 持久化写入 PostgreSQL `jwt_revocation`，提交后再刷新 Redis 加速键。"""
    clean_jti = jti.strip()
    if not clean_jti:
        raise ValueError("jti 不能为空")
    ttl = max(1, int(ttl_sec))
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO jwt_revocation (jti, expires_at, revoked_at, reason)
                VALUES (%s, NOW() + (%s * INTERVAL '1 second'), NOW(), %s)
                ON CONFLICT (jti) DO UPDATE SET
                    expires_at = GREATEST(jwt_revocation.expires_at, EXCLUDED.expires_at),
                    revoked_at = NOW(),
                    reason = COALESCE(NULLIF(EXCLUDED.reason, ''), jwt_revocation.reason);
                """,
                (clean_jti, ttl, reason.strip()),
            )
    if redis_client is not None:
        try:
            await redis_client.set(f"{JWT_REVOKED_PREFIX}{clean_jti}", "1", ex=ttl)
        except Exception as exc:
            raise PostCommitSyncError(
                f"JWT 吊销记录 jti={clean_jti} 已写入 PostgreSQL，但刷新 Redis 加速键失败: {type(exc).__name__}: {exc}",
                committed_result={"jti": clean_jti, "ttl_sec": ttl},
            ) from exc


def ensure_dev_keypair(private_path: Path, public_path: Path) -> RSAKeyPair:
    """读取已有 RSA PEM 密钥对；若均不存在则通过官方 RSAKeyPair.generate() 生成并落盘。"""
    if private_path.exists() and public_path.exists():
        return RSAKeyPair(
            private_key=SecretStr(private_path.read_text(encoding="utf-8")),
            public_key=public_path.read_text(encoding="utf-8"),
        )
    pair = RSAKeyPair.generate()
    private_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.parent.mkdir(parents=True, exist_ok=True)
    private_path.write_text(pair.private_key.get_secret_value(), encoding="utf-8")
    public_path.write_text(pair.public_key, encoding="utf-8")
    logger.info("已生成本地开发 JWT RSA 密钥对: {} / {}", private_path, public_path)
    return pair


def load_signing_keypair(settings: Settings | None = None) -> RSAKeyPair:
    """从配置路径加载本地开发/测试签名密钥对。"""
    cfg = settings or get_settings()
    if not cfg.jwt_private_key_path.strip() or not cfg.jwt_public_key_path.strip():
        raise ValueError("本地签发 JWT 需要配置 JWT_PRIVATE_KEY_PATH 与 JWT_PUBLIC_KEY_PATH")
    priv_path = cfg.resolve_project_path(cfg.jwt_private_key_path.strip())
    pub_path = cfg.resolve_project_path(cfg.jwt_public_key_path.strip())
    if not priv_path.exists() or not pub_path.exists():
        raise FileNotFoundError(f"JWT 密钥文件缺失: {priv_path} / {pub_path}")
    return RSAKeyPair(
        private_key=SecretStr(priv_path.read_text(encoding="utf-8")),
        public_key=pub_path.read_text(encoding="utf-8"),
    )


def issue_access_token(
    *,
    user_id: str,
    roles: Sequence[str],
    tenant_id: str = DEFAULT_TENANT_ID,
    settings: Settings | None = None,
    expires_in_seconds: int | None = None,
    jti: str | None = None,
) -> str:
    """使用官方 RSAKeyPair 签发短效 RS256 Access Token（仅携带稳定身份声明）。"""
    cfg = settings or get_settings()
    clean_roles = [r.strip() for r in roles if r and r.strip()]
    if not clean_roles:
        raise ValueError("roles 不能为空")
    clean_tenant = (tenant_id or "").strip() or DEFAULT_TENANT_ID
    pair = load_signing_keypair(cfg)
    return pair.create_token(
        subject=user_id.strip(),
        issuer=cfg.jwt_issuer.strip() or "mcp-management-platform",
        audience=cfg.jwt_audience.strip() or None,
        expires_in_seconds=cfg.jwt_token_ttl_sec if expires_in_seconds is None else expires_in_seconds,
        additional_claims={
            "tenant_id": clean_tenant,
            "roles": clean_roles,
            "jti": jti or f"tok_{uuid.uuid4().hex[:16]}",
        },
    )


def issue_profile_token(
    profile: str,
    *,
    tenant_id: str = DEFAULT_TENANT_ID,
    settings: Settings | None = None,
    expires_in_seconds: int | None = None,
    jti: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """按预设角色名（common / analyst / admin）签发测试 Token。"""
    key = profile.strip().lower()
    if key not in TEST_USER_PROFILES:
        raise ValueError(f"未知角色预设: {profile}，可选: {sorted(TEST_USER_PROFILES)}")
    info = TEST_USER_PROFILES[key]
    token = issue_access_token(
        user_id=info["user_id"],
        roles=info["roles"],
        tenant_id=tenant_id,
        settings=settings,
        expires_in_seconds=expires_in_seconds,
        jti=jti,
    )
    return token, info
