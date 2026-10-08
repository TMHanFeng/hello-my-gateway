# -*- coding: utf-8 -*-
"""共享账号库（MySQL gginfo.users）只读访问层 —— v2.17.0 自 model-gateway v2.14.1 移植。

职责边界（对齐《共享账号库（gginfo.users）对接指南》）：
- 只读：网关绝不写 users 表（账号/密码/审核状态的写操作收敛在 gg_service 一处，
  哈希格式与 token_ver 的一致性由其独占保证）
- 旁路：未装 pymysql / 未配置 account_db / 连不上时抛 AccountDBError（带中文指引与
  应答状态码），绝不影响转发与计费主链路（对齐 headroom 插件"故障旁路绝不 fail-closed"）
- 账号读缓存：新鲜期 60s 内复用上次结果（面板/取 Key 高频读不再每次实连 MySQL）；
  查询失败时回退 ≤10 分钟内的旧数据顶住（过旧如实报错）
- 测试缝隙：环境变量 MG_ACCOUNTDB_STUB 指向 JSON 文件（用户对象数组）时，用文件内容
  冒充 users 表（回归套件专用，不依赖真实 MySQL；生产环境不设置该变量）
"""
import asyncio
import json
import logging
import os
import time

from app.core.config import load_config

logger = logging.getLogger(__name__)

# Key 类型标注（纯标注：随 GET /account/keys 返回给中转站指示用途，不联动池权限/端点权限——
# Key 实际能访问什么仍由其 allowed_pools 决定）
KEY_TYPES = ("net", "local", "search", "emb", "rerank", "all")
# 每账号可绑定条数上限（一条 = 账号×Key×类型 组合；同一把 Key 可叠多类型、也可绑给多个账号）
BIND_LIMIT = 5

_COLS = "id, email, username, role, status, sectors, last_login_at"

# 账号读缓存：新鲜期 60s 内面板/取 Key 全部复用上次结果（不再每次实连 MySQL——
# 192.168.5.35 链路实测 TCP 就要 ~1s，偶发抖动曾弹「连接失败」）；查询失败时回退
# 兜底期内的旧数据顶住（过旧如实报错）。账号状态变更（驳回/删号）最多延迟 60s 生效。
CACHE_TTL = 60.0
STALE_MAX = 600.0
_acct_cache: dict = {"ts": 0.0, "rows": None}


class AccountDBError(Exception):
    """账号库不可用（未配置/未装库/连不上）。http_status 为对外端点应返回的 HTTP 状态码。"""

    def __init__(self, message: str, http_status: int = 502):
        super().__init__(message)
        self.http_status = http_status


def _stub_users() -> list[dict] | None:
    """测试缝隙：MG_ACCOUNTDB_STUB 指向 JSON 文件时返回其用户数组，否则 None。"""
    p = os.environ.get("MG_ACCOUNTDB_STUB", "")
    if not p:
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else None
    except Exception as e:
        raise AccountDBError(f"MG_ACCOUNTDB_STUB 文件不可读: {e}", http_status=503)


def _query_sync(fields: tuple, value: str, many: bool = False):
    """同步短连接查询（管理页/取 Key 均低频，无需连接池；asyncio.to_thread 包装防阻塞事件循环）。
    fields 为匹配字段优先级（many=True 时忽略、返回全部账号）。"""
    stub = _stub_users()
    if stub is not None:
        rows = sorted((u for u in stub if isinstance(u, dict)), key=lambda u: str(u.get("id", "")))
        if many:
            return rows
        for f in fields:
            for u in rows:
                if str(u.get(f, "")).casefold() == str(value).casefold():
                    return u
        return None
    try:
        import pymysql
    except ImportError:
        raise AccountDBError("服务器未安装 pymysql（pip install pymysql），账号库功能不可用；网关其余功能不受影响",
                             http_status=503)
    cfg = load_config().get("account_db")
    if not isinstance(cfg, dict) or not cfg.get("host"):
        raise AccountDBError("未配置账号库：请在 config.json 的 account_db 节点填写 MySQL 连接信息", http_status=503)
    try:
        conn = pymysql.connect(
            host=cfg["host"], port=int(cfg.get("port", 3306)),
            user=cfg.get("user", ""), password=cfg.get("password", ""),
            database=cfg.get("database", "gginfo"), charset="utf8mb4",
            connect_timeout=5, read_timeout=8, write_timeout=8,
            cursorclass=pymysql.cursors.DictCursor)
    except Exception as e:
        raise AccountDBError(
            f"账号库 {cfg['host']}:{cfg.get('port', 3306)}/{cfg.get('database', 'gginfo')} 连接失败：{e}")
    try:
        with conn.cursor() as cur:
            if many:
                cur.execute(f"SELECT {_COLS} FROM users ORDER BY id")
                return cur.fetchall()
            for f in fields:
                cur.execute(f"SELECT {_COLS} FROM users WHERE {f} = %s", (value,))
                row = cur.fetchone()
                if row:
                    return row
            return None
    finally:
        conn.close()


def _norm(r: dict) -> dict:
    """列名透传为安全类型（DATETIME 等转字符串，便于 JSON 序列化与前端展示）。"""
    return {
        "id": r.get("id"),
        "email": r.get("email") or "",
        "username": r.get("username") or "",
        "role": r.get("role") or "",
        "status": r.get("status") or "",
        "sectors": r.get("sectors") or "",
        "last_login_at": str(r["last_login_at"]) if r.get("last_login_at") is not None else "",
    }


async def list_accounts(force: bool = False) -> list[dict]:
    """全部账号（users 表只读，id 正序）。60s 内走缓存（force=True 强制实查，面板「刷新」用）；
    查询失败时回退兜底期内的缓存顶住（账号库抖动不再直接弹错），无缓存/缓存过旧才抛
    AccountDBError（由调用方转 HTTP 错误）。"""
    now = time.time()
    c = _acct_cache
    if not force and c["rows"] is not None and now - c["ts"] < CACHE_TTL:
        return [dict(r) for r in c["rows"]]
    try:
        rows = await asyncio.to_thread(_query_sync, (), "", True)
    except AccountDBError:
        if c["rows"] is not None and now - c["ts"] < STALE_MAX:
            logger.warning("[账号库] 查询失败，回退 %ds 前的缓存顶住（%d 个账号）；超过 %ds 兜底期将如实报错",
                           int(now - c["ts"]), len(c["rows"]), int(STALE_MAX))
            return [dict(r) for r in c["rows"]]
        raise
    norm = [_norm(r) for r in rows or []]
    c["rows"], c["ts"] = norm, now
    return [dict(r) for r in norm]


async def _find(fields: tuple, value: str) -> dict | None:
    """在（缓存的）账号列表里按字段优先级匹配，大小写不敏感（对齐 MySQL 默认排序规则）。"""
    for f in fields:
        for a in await list_accounts():
            if str(a.get(f, "")).casefold() == value.casefold():
                return a
    return None


async def get_account(ident: str) -> dict | None:
    """按 email（优先）/ username（兜底）取单个账号；不存在返回 None。走 60s 缓存。"""
    ident = (ident or "").strip()
    if not ident:
        return None
    return await _find(("email", "username"), ident)


async def get_account_by_id(account_id) -> dict | None:
    """按数字 id 取单个账号（绑定管理用）；不存在或非数字返回 None。走 60s 缓存。"""
    s = str(account_id).strip()
    if not s.isdigit():
        return None
    return await _find(("id",), s)
