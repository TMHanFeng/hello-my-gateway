import aiosqlite
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
import asyncio
import time
import json
from pathlib import Path

from app.core.paths import DB_PATH  # 统一路径常量（data/gateway.db，运行时产物与代码隔离）


def _bj_today() -> str:
    """今日日期（YYYY-MM-DD，北京时间自然日）。
    与 keyauth._today 一致（不 from app.core import keyauth 避免循环依赖，独立实现）。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def _logical_today(now: float, refresh_time: str = "") -> str:
    """按模型的 refresh_time 计算逻辑日期。
    语义：refresh_time 是新窗口的起点。
    - refresh_time 为空或缺失 → 按北京时间自然日（00:00 为新窗口起点）
    - refresh_time=14:00 → 15:00 落到"明天"，13:00 落到"今天"
    返回 YYYY-MM-DD，供 get_daily_usage / add_daily_usage 做窗口判定。"""
    if not refresh_time:
        return _bj_today()
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    try:
        h, m = map(int, refresh_time.split(":"))
    except (ValueError, IndexError):
        return _bj_today()
    now_dt = datetime.fromtimestamp(now, ZoneInfo("Asia/Shanghai"))
    cutoff = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
    if now_dt < cutoff:
        # 尚未到达今天的窗口起点，逻辑日期为"昨天"
        return (now_dt.date() - timedelta(days=1)).isoformat()
    else:
        # 已到今天的窗口起点，逻辑日期为"今天"
        return now_dt.date().isoformat()

# Persistent connection + lock: avoids the per-query connect/close overhead that
# dominated request latency (every _check_available call used to open 1-4 new
# connections). WAL + NORMAL synchronous keep writes fast and readers unblocked.
_conn: aiosqlite.Connection | None = None
_lock = asyncio.Lock()


# bulk() 事务深度（任务本地）：>0 表示当前任务处于 bulk 窗口——写函数跳过加锁与
# commit，由 bulk() 统一提交（v2.10.8 写合并）。用 ContextVar 而非全局计数：
# 并发下其它请求的普通写不受影响（照常排队拿锁），不再被吞进 bulk 的事务
# （修复 v2.10.8 全局 _bulk 计数的"延迟持久/回滚越界/部分提交/取消悬空"四缺陷）。
_bulk_depth: ContextVar[int] = ContextVar("_bulk_depth", default=0)


async def _commit(conn):
    if _bulk_depth.get() == 0:
        await conn.commit()


@asynccontextmanager
async def _maybe_lock():
    """bulk() 持有 _lock 期间（本任务 _bulk_depth>0）免锁直进（asyncio.Lock 不可重入）；
    平时与 async with _lock 等价——非 bulk 任务的写照常串行排队。"""
    if _bulk_depth.get() > 0:
        yield
    else:
        await _lock.acquire()
        try:
            yield
        finally:
            _lock.release()


@asynccontextmanager
async def bulk():
    """把多个既有写函数合并为单一事务：各自内部的 commit 被抑制，退出时统一提交。

    并发语义（v2.11.38 修复）：最外层进门获取 _lock 并全程持有，退出最外层才提交/回滚——
    bulk 窗口内其它协程的 DB 操作一律排队到事务外，本任务内的嵌套调用免锁直进。
    - 延迟持久：本 bulk 的写由自己 commit，不再依赖他人顺手提交；
    - 回滚越界：rollback 只影响本窗口内的写（他人在窗口外排队）；
    - 部分提交：嵌套层异常向上传播，由最外层统一回滚；
    - 取消悬空：BaseException 接住 CancelledError（客户端断连），回滚后重抛。
    嵌套安全（同任务内深度计数）。约束：bulk 窗口只应包含 DB 语句，
    绝不跨上游 HTTP 调用（会长时间持有全局锁阻塞所有 DB 操作）。
    """
    depth = _bulk_depth.get()
    if depth == 0:
        await _lock.acquire()
    token = _bulk_depth.set(depth + 1)
    conn = None
    try:
        conn = await _get_conn()
        yield conn
        if depth == 0:
            await conn.commit()
    except BaseException:
        if depth == 0 and conn is not None:
            try:
                await conn.rollback()
            except Exception:
                pass
        raise
    finally:
        _bulk_depth.reset(token)
        if depth == 0:
            _lock.release()


async def _get_conn() -> aiosqlite.Connection:
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)  # 全新环境 data/ 不存在则先建（测试/工具可能早于启动调用）
        _conn = await aiosqlite.connect(str(DB_PATH))
        _conn.row_factory = aiosqlite.Row
        await _conn.execute("PRAGMA journal_mode=WAL")
        await _conn.execute("PRAGMA synchronous=NORMAL")
    return _conn


async def close_db():
    global _conn
    if _conn is not None:
        await _conn.close()
        _conn = None


async def init_db():
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("""
            CREATE TABLE IF NOT EXISTS token_usage (
                model_name TEXT PRIMARY KEY,
                used_tokens INTEGER DEFAULT 0,
                last_reset_date TEXT DEFAULT '',
                refresh_time TEXT DEFAULT ''
            )
        """)
        # 老库迁移：token_usage 补充 refresh_time 列（v2.9.6，14:00 窗口 bug 修复）
        cols = [r[1] for r in await (await db.execute("PRAGMA table_info(token_usage)")).fetchall()]
        if "refresh_time" not in cols:
            await db.execute("ALTER TABLE token_usage ADD COLUMN refresh_time TEXT DEFAULT ''")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS request_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_name TEXT NOT NULL,
                timestamp REAL NOT NULL,
                tokens INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_request_log_model_ts
            ON request_log (model_name, timestamp)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS one_time_state (
                model_name TEXT PRIMARY KEY,
                used_tokens INTEGER DEFAULT 0,
                created_at REAL NOT NULL,
                expired INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS decision_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                pool_name TEXT,
                requested TEXT,
                selected TEXT,
                estimated_tokens INTEGER,
                actual_tokens INTEGER,
                steps TEXT,
                caller TEXT
            )
        """)
        # 老库迁移：decision_log 补充 caller 列
        cols = [r[1] for r in await (await db.execute("PRAGMA table_info(decision_log)")).fetchall()]
        if "caller" not in cols:
            await db.execute("ALTER TABLE decision_log ADD COLUMN caller TEXT")
        # 老库迁移（v2.10.4，问题24）：decision_log 补充 actual_tokens 列（调用完成后的真实 usage.total_tokens）
        if "actual_tokens" not in cols:
            await db.execute("ALTER TABLE decision_log ADD COLUMN actual_tokens INTEGER")
        # 问题22：call_metrics 校准样本表（独立于 decision_log，全量保留，供吞吐/输出长度 EMA 校准）
        await db.execute("""
            CREATE TABLE IF NOT EXISTS call_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_name TEXT NOT NULL,
                ts REAL NOT NULL,
                estimated_tokens INTEGER,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                total_tokens INTEGER,
                max_tokens INTEGER,
                latency_ms REAL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_call_metrics_model ON call_metrics(model_name, id)")
        # v2.13.0 Headroom 选配插件统计：dry_run 与 live 都记录（灰度决策数据源）。
        # 有界性：测试期数据量极小；正式启用后照 decision_log 模式接 scheduler 低频裁剪
        await db.execute("""
            CREATE TABLE IF NOT EXISTS headroom_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                caller TEXT DEFAULT '',
                pool TEXT DEFAULT '',
                model TEXT DEFAULT '',
                mode TEXT DEFAULT 'live',
                tokens_before INTEGER DEFAULT 0,
                tokens_after INTEGER DEFAULT 0,
                tokens_saved INTEGER DEFAULT 0,
                compression_ratio REAL DEFAULT 0,
                transforms TEXT DEFAULT '',
                latency_ms REAL DEFAULT 0,
                error TEXT DEFAULT ''
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_headroom_stats_model ON headroom_stats(model, id)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS rolling5h_state (
                model_name TEXT PRIMARY KEY,
                used_amount INTEGER DEFAULT 0,
                window_start REAL NOT NULL
            )
        """)
        # 余额返还制（token_type=gift 显式选择）：连续余额账本，无"清零重置"；
        # refresh_time 时刻补入 min(上一自然日用量, cap)，预检 balance <= 0 即额度耗尽。
        # window_start_balance = 本窗口起始可用量（每次补账后刷新），统计进度条分母随窗口变化
        await db.execute("""
            CREATE TABLE IF NOT EXISTS gift_state (
                model_name TEXT PRIMARY KEY,
                balance INTEGER DEFAULT 0,
                last_grant_date TEXT DEFAULT '',
                window_start_balance INTEGER DEFAULT 0,
                last_grant_amount INTEGER DEFAULT 0,
                yesterday_leftover INTEGER DEFAULT 0,
                grant_date TEXT DEFAULT '',
                snapshot_date TEXT DEFAULT ''
            )
        """)
        cols = [r[1] for r in await (await db.execute("PRAGMA table_info(gift_state)")).fetchall()]
        if cols and "window_start_balance" not in cols:
            await db.execute("ALTER TABLE gift_state ADD COLUMN window_start_balance INTEGER DEFAULT 0")
        if cols and "last_grant_amount" not in cols:
            await db.execute("ALTER TABLE gift_state ADD COLUMN last_grant_amount INTEGER DEFAULT 0")
        for extra, typedef in (("yesterday_leftover", "INTEGER DEFAULT 0"), ("grant_date", "TEXT DEFAULT ''"), ("snapshot_date", "TEXT DEFAULT ''")):
            if cols and extra not in cols:
                await db.execute(f"ALTER TABLE gift_state ADD COLUMN {extra} {typedef}")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                secret TEXT NOT NULL UNIQUE,
                type TEXT NOT NULL DEFAULT 'user',
                allowed_pools TEXT DEFAULT '[]',
                token_type TEXT DEFAULT '',
                billing_mode TEXT DEFAULT 'token',
                limit_amount INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                created_at REAL NOT NULL,
                expire_seconds INTEGER DEFAULT 0,
                rotated_at REAL,
                previous_secret TEXT,
                previous_secret_expires REAL
            )
        """)
        # 老库迁移：api_keys 补充 expire_seconds / rotated_at / 宽限期列
        kcols = [r[1] for r in await (await db.execute("PRAGMA table_info(api_keys)")).fetchall()]
        if "expire_seconds" not in kcols:
            await db.execute("ALTER TABLE api_keys ADD COLUMN expire_seconds INTEGER DEFAULT 0")
        if "rotated_at" not in kcols:
            await db.execute("ALTER TABLE api_keys ADD COLUMN rotated_at REAL")
        if "previous_secret" not in kcols:
            await db.execute("ALTER TABLE api_keys ADD COLUMN previous_secret TEXT")
        if "previous_secret_expires" not in kcols:
            await db.execute("ALTER TABLE api_keys ADD COLUMN previous_secret_expires REAL")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS key_rotation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_id INTEGER NOT NULL,
                old_prefix TEXT,
                new_prefix TEXT,
                ts REAL NOT NULL,
                note TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_key_usage (
                key_id INTEGER PRIMARY KEY,
                used_amount INTEGER DEFAULT 0,
                window_start REAL,
                created_at REAL,
                expired INTEGER DEFAULT 0,
                last_reset_date TEXT DEFAULT ''
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT DEFAULT 'user',
                created_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_key_hourly_usage (
                key_id INTEGER NOT NULL,
                hour_key TEXT NOT NULL,
                used_amount INTEGER DEFAULT 0,
                PRIMARY KEY (key_id, hour_key)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS model_daily_stats (
                model_name TEXT NOT NULL,
                date TEXT NOT NULL,
                request_count INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,
                PRIMARY KEY (model_name, date)
            )
        """)
        # 缓存计费统计（模型勾选 cost_enabled 才写）：按小时桶聚合缓存命中/未命中/输出 token。
        # 小时粒度是高峰期分段计价的最小单位——价格改动后可对历史桶任意窗口重算，不在写入时冻结价格。
        await db.execute("""
            CREATE TABLE IF NOT EXISTS model_cache_stats (
                model_name TEXT NOT NULL,
                hour_key TEXT NOT NULL,
                calls INTEGER DEFAULT 0,
                hit_tokens INTEGER DEFAULT 0,
                miss_tokens INTEGER DEFAULT 0,
                out_tokens INTEGER DEFAULT 0,
                PRIMARY KEY (model_name, hour_key)
            )
        """)
        # v2.16.0 Responses API 状态化：previous_response_id 引用的响应存档
        # （input_items 为链展开后的完整输入；response_json 为返回给客户端的完整 response 对象，
        #  GET /v1/responses/{id} 原样重建。有界性：store 时顺带清理过期行，TTL 由 config
        #  responses_store_ttl_hours 控制，默认 720h）
        await db.execute("""
            CREATE TABLE IF NOT EXISTS responses_store (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                key_id INTEGER,
                input_items TEXT DEFAULT '[]',
                response_json TEXT DEFAULT '{}'
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_responses_store_expires ON responses_store(expires_at)")
        # v2.17.0 账号权限管理（自 model-gateway 移植）：共享账号库账号 ↔ 网关 Key 绑定
        # （账号本体在 MySQL gginfo.users，只读见 accountdb.py）。同一把 Key 可在同账号叠
        # 多类型、也可绑给多个账号，仅「账号×Key×类型」三元组唯一（完全重复无意义）。
        await db.execute("""
            CREATE TABLE IF NOT EXISTS account_key_bindings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                account_email TEXT DEFAULT '',
                key_id INTEGER NOT NULL,
                key_type TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (account_id, key_id, key_type)
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_akb_account ON account_key_bindings(account_id)")
        # 余量监控工位：绑定（平台×凭证声明）/ 最新快照（每绑定一行 UPSERT）/ 历史流水。
        # 凭证只存人工字段与手动 Key（provider 来源的 api_key 查询时实时取 config，不冗余入库）。
        await db.execute("""
            CREATE TABLE IF NOT EXISTS quota_bindings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                source TEXT NOT NULL DEFAULT 'provider',
                provider_id TEXT NOT NULL DEFAULT '',
                api_key TEXT NOT NULL DEFAULT '',
                base_url TEXT NOT NULL DEFAULT '',
                extra TEXT NOT NULL DEFAULT '{}',
                mimo_service_cookie TEXT NOT NULL DEFAULT '',
                script_id TEXT NOT NULL DEFAULT '',
                params_raw TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            )
        """)
        # v2.22.5 自定义脚本绑定：script_id + params_raw（原样透传串，网关不解析）
        _qcols = [r[1] for r in await (await db.execute("PRAGMA table_info(quota_bindings)")).fetchall()]
        for _new in ("script_id", "params_raw"):
            if _new not in _qcols:
                await db.execute(f"ALTER TABLE quota_bindings ADD COLUMN {_new} TEXT NOT NULL DEFAULT ''")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS quota_snapshots (
                binding_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'pending',
                plan TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL DEFAULT '{}',
                error TEXT NOT NULL DEFAULT '',
                fetched_at REAL NOT NULL DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS quota_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                binding_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                fetched_at REAL NOT NULL DEFAULT 0
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_quota_history_binding ON quota_history(binding_id, fetched_at)")
        await db.commit()


async def get_daily_usage(model_name: str) -> int:
    """读取当日已用 token；按模型的 refresh_time 判断窗口（幂等）。
    - last_reset_date == _logical_today(now, refresh_time): 直接返回 used_tokens
    - last_reset_date != 逻辑日期: 自动 UPDATE used_tokens=0, last_reset_date=逻辑日期，返回 0
    - 无记录: 返回 0
    _lock 保证并发安全；多次调用跨窗口后只产生一次 UPDATE。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT used_tokens, last_reset_date, refresh_time FROM token_usage WHERE model_name = ?",
            (model_name,),
        )
        row = await cursor.fetchone()
        if not row:
            return 0
        logical = _logical_today(time.time(), row[2])
        if row[1] != logical:
            await db.execute(
                "UPDATE token_usage SET used_tokens = 0, last_reset_date = ? WHERE model_name = ?",
                (logical, model_name),
            )
            await _commit(db)
            return 0
        return row[0]


async def add_daily_usage(model_name: str, tokens: int):
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT last_reset_date, refresh_time FROM token_usage WHERE model_name = ?",
            (model_name,),
        )
        row = await cursor.fetchone()
        if row and row[1]:
            logical = _logical_today(time.time(), row[1])
        else:
            logical = _bj_today()
        # SQL 占位符：INSERT VALUES 3 个 + subquery 1 个 + ON CONFLICT 4 个 = 8 个
        # CASE WHEN last_reset_date = 同窗口 THEN 追加 tokens ELSE 跨窗口直接写 tokens（新窗口首笔）
        await db.execute(
            """INSERT INTO token_usage (model_name, used_tokens, last_reset_date, refresh_time)
               VALUES (?, ?, ?, COALESCE((SELECT refresh_time FROM token_usage WHERE model_name = ?), ''))
               ON CONFLICT(model_name) DO UPDATE SET
                   used_tokens = CASE WHEN last_reset_date = ? THEN used_tokens + ? ELSE ? END,
                   last_reset_date = ?""",
            (model_name, tokens, logical, model_name, logical, tokens, tokens, logical),
        )
        await _commit(db)


async def reset_daily_usage(model_name: str):
    """显式重置某个 daily 模型的用量（由 scheduler 14:00 触发 / 手动调用）。
    用逻辑日期作为窗口锚点，保证 14:00 触发后 last_reset_date 立即切换到新窗口日期。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT refresh_time FROM token_usage WHERE model_name = ?",
            (model_name,),
        )
        row = await cursor.fetchone()
        if row and row[0]:
            logical = _logical_today(time.time(), row[0])
        else:
            logical = _bj_today()
        await db.execute(
            "UPDATE token_usage SET used_tokens = 0, last_reset_date = ? WHERE model_name = ?",
            (logical, model_name),
        )
        await _commit(db)


async def sync_model_refresh_time(model_name: str, refresh_time: str):
    """同步 config 中模型的 refresh_time 到 token_usage 表（供 init_db / scheduler 使用）。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE token_usage SET refresh_time = ? WHERE model_name = ?",
            (refresh_time, model_name),
        )
        await _commit(db)


async def reset_all_daily():
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE token_usage SET used_tokens = 0, last_reset_date = date('now')"
        )
        await _commit(db)


# ── 余额返还制（token_type=gift 显式选择）：余额账本 ─────────────────────
# 与 daily 清零制的区别：余额跨窗口连续，refresh_time 时刻补账而非重置授权。
# 余额允许短暂为负（在途并发扣减），展示时钳 0；预检 balance <= 0 即额度耗尽。

# 余额返还制：每日返还（采集）上限——火山"每日采集额度"5,000,000；超出部分不返还
GIFT_GRANT_CAP = 5_000_000


async def get_gift_balance(model_name: str, cap: int, refresh_time: str = "", grant_cap: int = 0) -> int:
    """读取赠还余额（v2.11.30 自然日口径，对齐火山奖励计划）。

    - 0:00（自然日）：昨日剩余快照 y_left = 0 点余额；今日用量随 model_daily_stats 自然清零
      ——"0:00 修改一次今日上限"。
    - refresh_time（用户填写，如 14:00）：到账返还 G = min(昨日自然日用量, 返还上限) 加进余额
      ——"14:00 修改一次今日上限"。用户设置上限 = 今天最多用多少，预检取 min(池, 上限)。
    - balance = 实时剩余（= 昨日剩余 + 今日已补 - 今日已耗，若现在停用）；人工校准可单独修正。"""
    gcap = int(grant_cap or 0) or GIFT_GRANT_CAP
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    async with _maybe_lock():
        db = await _get_conn()
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now.date().isoformat()
        try:
            hh, mm = (int(x) for x in (refresh_time or "00:00").split(":"))
        except ValueError:
            hh, mm = 0, 0
        after_grant = (now.hour, now.minute) >= (hh, mm)
        cursor = await db.execute(
            "SELECT balance, yesterday_leftover, last_grant_amount, grant_date, snapshot_date FROM gift_state WHERE model_name = ?",
            (model_name,))
        r = await cursor.fetchone()
        if not r:
            balance = min(max(0, int(cap or 0)), gcap)
            await db.execute(
                "INSERT INTO gift_state (model_name, balance, yesterday_leftover, last_grant_amount, grant_date, last_grant_date, snapshot_date) VALUES (?, ?, ?, 0, ?, ?, ?)",
                (model_name, balance, balance, today, today, today))
            await _commit(db)
            return balance
        balance = int(r[0] or 0)
        y_left = int(r[1] or 0)
        g_amt = int(r[2] or 0)
        g_date = r[3] or ""
        snap = r[4] or ""
        cursor = await db.execute(
            "SELECT total_tokens FROM model_daily_stats WHERE model_name = ? AND date = ?",
            (model_name, today))
        rr = await cursor.fetchone()
        usage_today = int(rr[0] or 0) if rr else 0
        changed = False
        if snap != today:
            # 新自然日首见：快照昨日剩余（0 点余额 = 当前余额 + 今日已耗还原；钳 0 防止超耗负值污染池）
            y_left = max(0, balance + usage_today)
            snap = today
            changed = True
        if g_date != today and after_grant:
            # 到账时刻（refresh_time）：返还 = min(昨日自然日用量, 返还上限)
            yday = (now.date() - timedelta(days=1)).isoformat()
            cursor = await db.execute(
                "SELECT total_tokens FROM model_daily_stats WHERE model_name = ? AND date = ?",
                (model_name, yday))
            rr2 = await cursor.fetchone()
            grant = min(int(rr2[0] or 0) if rr2 else 0, gcap)
            balance += grant
            g_amt = grant
            g_date = today
            changed = True
        if changed:
            await db.execute(
                "UPDATE gift_state SET balance=?, yesterday_leftover=?, last_grant_amount=?, grant_date=?, snapshot_date=? WHERE model_name=?",
                (balance, y_left, g_amt, g_date, snap, model_name))
            await _commit(db)
        return balance


def gift_logical_today(refresh_time: str = "") -> str:
    """当前逻辑日（锚定模型 refresh_time，人工校准写账本时使用，避免与补账锚点错位）。"""
    return _logical_today(time.time(), refresh_time)


async def get_gift_last_grant_amount(model_name: str) -> int:
    """最近一次到账的补账额度（供卡片"已补 X"展示）。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT last_grant_amount FROM gift_state WHERE model_name = ?", (model_name,))
        row = await cursor.fetchone()
        return int(row[0] or 0) if row else 0


async def get_gift_window_start(model_name: str) -> int:
    """本窗口起始可用量（统计进度条分母）。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT window_start_balance FROM gift_state WHERE model_name = ?", (model_name,))
        row = await cursor.fetchone()
        return int(row[0] or 0) if row else 0


async def add_gift_usage(model_name: str, tokens: int):
    """赠还余额扣减（预检 get_gift_balance 先行，保证 gift_state 行已存在）。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("UPDATE gift_state SET balance = balance - ? WHERE model_name = ?",
                         (tokens, model_name))
        await _commit(db)


async def get_gift_state(model_name: str):
    """读取 gift_state 原始行（人工校准用）。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT balance, window_start_balance, last_grant_amount, last_grant_date, "
            "yesterday_leftover, grant_date, snapshot_date FROM gift_state WHERE model_name = ?",
            (model_name,))
        row = await cursor.fetchone()
        if not row:
            return None
        return {"balance": int(row[0] or 0), "window_start_balance": int(row[1] or 0),
                "last_grant_amount": int(row[2] or 0), "last_grant_date": row[3] or "",
                "yesterday_leftover": int(row[4] or 0), "grant_date": row[5] or "",
                "snapshot_date": row[6] or ""}


async def set_gift_state(model_name: str, balance: int, window_start_balance: int, last_grant_amount: int,
                         last_grant_date: str, yesterday_leftover: int = None, grant_date: str = None,
                         snapshot_date: str = None):
    """整行写回 gift_state（人工校准用）；未提供的可选列保持原值。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE gift_state SET balance=?, window_start_balance=?, last_grant_amount=?, last_grant_date=?, "
            "yesterday_leftover=COALESCE(?, yesterday_leftover), grant_date=COALESCE(?, grant_date), "
            "snapshot_date=COALESCE(?, snapshot_date) WHERE model_name=?",
            (balance, window_start_balance, last_grant_amount, last_grant_date,
             yesterday_leftover, grant_date, snapshot_date, model_name))
        await _commit(db)


async def set_model_daily_usage(model_name: str, tokens: int, date: str = None):
    """人工校准：直接改写指定自然日（默认今日）的用量。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if not date:
        date = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO model_daily_stats (model_name, date, request_count, total_tokens)
               VALUES (?, ?, 0, ?)
               ON CONFLICT(model_name, date) DO UPDATE SET total_tokens = ?""",
            (model_name, date, tokens, tokens))
        await _commit(db)


async def set_gift_balance(model_name: str, balance: int):
    """手动校准赠还余额（对齐上游真实剩余 / 测试用）。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO gift_state (model_name, balance, last_grant_date, window_start_balance)
               VALUES (?, ?, '', ?)
               ON CONFLICT(model_name) DO UPDATE SET balance = excluded.balance, window_start_balance = excluded.balance""",
            (model_name, balance, balance))
        await _commit(db)


# ── RPM/TPM 60 秒滑窗（v2.11.40 内存化：request_log 表退役）───────────────
# request_log 表只为 60 秒滑窗计数而存在（消费方仅 get_rpm/get_tpm），改为每模型
# 内存双端队列：每请求省 1 INSERT + 1 全表扫 DELETE（timestamp 无索引），
# get_rpm/get_tpm 零锁零查询。语义差异仅一点：网关重启后 60 秒窗口清零
# （RPM/TPM 限额判定逻辑不变）。单事件循环内操作原子，无需加锁。
_req_win: dict[str, "deque[tuple[float, int]]"] = {}
_REQ_WIN_SECONDS = 60.0


def _req_win_prune(dq, now: float):
    head = dq.popleft
    cutoff = now - _REQ_WIN_SECONDS
    while dq and dq[0][0] <= cutoff:
        head()


def log_request(model_name: str, tokens: int):
    """记录一次请求到 60 秒滑窗（RPM/TPM 统计与限速预检；v2.11.40 起为内存实现，同步函数）。"""
    now = time.time()
    dq = _req_win.get(model_name)
    if dq is None:
        dq = _req_win[model_name] = deque()
    _req_win_prune(dq, now)
    dq.append((now, tokens))


def get_rpm(model_name: str) -> int:
    dq = _req_win.get(model_name)
    if not dq:
        return 0
    _req_win_prune(dq, time.time())
    return len(dq)


def get_tpm(model_name: str) -> int:
    dq = _req_win.get(model_name)
    if not dq:
        return 0
    _req_win_prune(dq, time.time())
    return sum(t for _, t in dq)


def sweep_req_windows():
    """全量清扫过期滑窗条目与空队列（scheduler 维护任务低频调用，防删除模型的残留驻留）。"""
    now = time.time()
    for name in [n for n, dq in _req_win.items() if not dq or dq[-1][0] <= now - _REQ_WIN_SECONDS]:
        dq = _req_win.get(name)
        if dq is None:
            continue
        _req_win_prune(dq, now)
        if not dq:
            _req_win.pop(name, None)


async def get_rpm_tpm_all() -> dict[str, tuple[int, int]]:
    """全部模型的 (rpm, tpm) 一次性聚合（/stats 批量化用，纯内存）。"""
    now = time.time()
    out = {}
    for name, dq in _req_win.items():
        _req_win_prune(dq, now)
        out[name] = (len(dq), sum(t for _, t in dq))
    return out


async def get_stats_snapshot(dates: list[str]) -> dict:
    """/stats 批量快照（v2.11.41：每面板轮询约 250 次锁内查询 → 1 次临界区 4 条 SQL）。

    - daily: token_usage 全表 + 跨窗口懒重置（与 get_daily_usage 同口径：
      last_reset_date != 逻辑日 的行 UPDATE used_tokens=0 并计 0，通常 0 行写）
    - stats: model_daily_stats WHERE date IN (...)（调用方传今/昨两天）
    - lifetime: model_daily_stats 全历史 SUM（累计次数/累计 token，用量统计「按付费量」排序用）
    - cache_totals: model_cache_stats 全历史 SUM（累计缓存命中/未命中/输出 token，费用估算基数）
    - one_time / rolling5h: 两张小状态表全量
    gift 的余额账本不进快照：get_gift_balance 的惰性补账/校准写 + 之后读 gift_state
    的"先结算后取值"顺序原样保留（pool.get_stats 对 gift 模型逐个结算）。"""
    async with _maybe_lock():
        db = await _get_conn()
        now = time.time()
        tu_rows = await (await db.execute(
            "SELECT model_name, used_tokens, last_reset_date, refresh_time FROM token_usage")).fetchall()
        ph = ",".join("?" * len(dates))
        ds_rows = await (await db.execute(
            f"SELECT model_name, date, request_count, total_tokens FROM model_daily_stats WHERE date IN ({ph})",
            dates)).fetchall()
        ot_rows = await (await db.execute("SELECT * FROM one_time_state")).fetchall()
        fh_rows = await (await db.execute("SELECT * FROM rolling5h_state")).fetchall()
        lt_rows = await (await db.execute(
            "SELECT model_name, SUM(request_count), SUM(total_tokens) FROM model_daily_stats GROUP BY model_name")).fetchall()
        ct_rows = await (await db.execute(
            "SELECT model_name, SUM(calls), SUM(hit_tokens), SUM(miss_tokens), SUM(out_tokens) "
            "FROM model_cache_stats GROUP BY model_name")).fetchall()
        resets = []
        daily = {}
        for r in tu_rows:
            logical = _logical_today(now, r[3])
            if r[2] != logical:
                resets.append((logical, r[0]))
                daily[r[0]] = {"used_tokens": 0}
            else:
                daily[r[0]] = {"used_tokens": int(r[1] or 0)}
        if resets:
            await db.executemany(
                "UPDATE token_usage SET used_tokens = 0, last_reset_date = ? WHERE model_name = ?",
                resets)
            await _commit(db)
    stats: dict[str, dict[str, dict]] = {}
    for m, d, rc, tt in ds_rows:
        stats.setdefault(m, {})[d] = {"request_count": int(rc or 0), "total_tokens": int(tt or 0)}
    return {
        "daily": daily,
        "stats": stats,
        "one_time": {r["model_name"]: dict(r) for r in ot_rows},
        "rolling5h": {r["model_name"]: dict(r) for r in fh_rows},
        "lifetime": {r[0]: {"requests": int(r[1] or 0), "tokens": int(r[2] or 0)} for r in lt_rows},
        "cache_totals": {r[0]: {"calls": int(r[1] or 0), "hit": int(r[2] or 0),
                                "miss": int(r[3] or 0), "out": int(r[4] or 0)} for r in ct_rows},
    }


# ── 模型调用统计（请求次数 / token 用量，与计费量 token_usage 分离）────

async def add_model_call(model_name: str, tokens: int):
    """记录一次模型调用：当日 request_count+1、total_tokens+tokens。
    日期用北京时间自然日（_bj_today），与配额刷新（scheduler Asia/Shanghai）对齐；
    tokens 为该次调用实际 token 数，可为 0。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO model_daily_stats (model_name, date, request_count, total_tokens)
               VALUES (?, ?, 1, ?)
               ON CONFLICT(model_name, date) DO UPDATE SET
                   request_count = request_count + 1,
                   total_tokens = total_tokens + excluded.total_tokens""",
            (model_name, _bj_today(), tokens),
        )
        await _commit(db)


async def get_model_daily_stats(model_name: str, date_str: str | None = None) -> dict:
    """返回某模型指定日期（默认今天，北京时间自然日 _bj_today）的
    {"request_count": n, "total_tokens": n}，无记录时返回 {"request_count": 0, "total_tokens": 0}。"""
    if date_str is None:
        date_str = _bj_today()
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT request_count, total_tokens FROM model_daily_stats WHERE model_name = ? AND date = ?",
            (model_name, date_str),
        )
        row = await cursor.fetchone()
    if not row:
        return {"request_count": 0, "total_tokens": 0}
    return {"request_count": row[0], "total_tokens": row[1]}


# ── 缓存计费统计（model_cache_stats，模型勾选 cost_enabled 才写）────────────

def _bj_hour_key() -> str:
    """当前小时桶 'YYYY-MM-DD HH'（北京时间），与 _bj_today 同口径。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H")


async def add_cache_usage(model_name: str, hit_tokens: int, miss_tokens: int, out_tokens: int):
    """记一次调用的缓存命中/未命中/输出 token 到当前小时桶（UPSERT 累加）。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO model_cache_stats (model_name, hour_key, calls, hit_tokens, miss_tokens, out_tokens)
               VALUES (?, ?, 1, ?, ?, ?)
               ON CONFLICT(model_name, hour_key) DO UPDATE SET
                   calls = calls + 1,
                   hit_tokens = hit_tokens + excluded.hit_tokens,
                   miss_tokens = miss_tokens + excluded.miss_tokens,
                   out_tokens = out_tokens + excluded.out_tokens""",
            (model_name, _bj_hour_key(), int(hit_tokens), int(miss_tokens), int(out_tokens)),
        )
        await _commit(db)


async def get_cache_stats(model_name: str, hours: int = 24 * 30) -> list[dict]:
    """取该模型最近 hours 小时的小时桶聚合（升序），供费用预估按任意高峰窗口分段计算。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    cutoff = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(hours=hours)).strftime("%Y-%m-%d %H")
    async with _maybe_lock():
        db = await _get_conn()
        rows = await (await db.execute(
            "SELECT hour_key, calls, hit_tokens, miss_tokens, out_tokens FROM model_cache_stats "
            "WHERE model_name = ? AND hour_key >= ? ORDER BY hour_key",
            (model_name, cutoff),
        )).fetchall()
    return [{"hour_key": r[0], "calls": r[1], "hit_tokens": r[2], "miss_tokens": r[3], "out_tokens": r[4]} for r in rows]


async def trim_cache_stats(keep_days: int = 365):
    """裁剪缓存计费统计至最近 keep_days 天（db_maintenance 低频调用；量级 24 行/天/模型，兜底有界性）。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    cutoff = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=keep_days)).strftime("%Y-%m-%d %H")
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("DELETE FROM model_cache_stats WHERE hour_key < ?", (cutoff,))
        await _commit(db)


async def init_one_time(model_name: str):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT OR IGNORE INTO one_time_state (model_name, used_tokens, created_at, expired)
               VALUES (?, 0, ?, 0)""",
            (model_name, time.time()),
        )
        await _commit(db)


async def get_one_time_state(model_name: str) -> dict | None:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT used_tokens, created_at, expired FROM one_time_state WHERE model_name = ?",
            (model_name,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {"used_tokens": row[0], "created_at": row[1], "expired": row[2]}


async def add_one_time_usage(model_name: str, tokens: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE one_time_state SET used_tokens = used_tokens + ? WHERE model_name = ?",
            (tokens, model_name),
        )
        await _commit(db)


async def expire_one_time(model_name: str):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE one_time_state SET expired = 1 WHERE model_name = ?",
            (model_name,),
        )
        await _commit(db)


async def clear_one_time_expired(model_name: str) -> bool:
    """#46：额度调高后复位粘滞 expired（expire_one_time 的逆操作，仅翻转 1→0）。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "UPDATE one_time_state SET expired = 0 WHERE model_name = ? AND expired = 1",
            (model_name,),
        )
        await _commit(db)
        return cursor.rowcount > 0


async def get_admin_hourly_usage(start_ts: float, end_ts: float) -> dict:
    """#51：管理员（服务器密钥）调用的按小时聚合（北京时间）。

    服务器密钥无 api_keys 行（authenticate 返回 key=None），计费热路径不为其入账；
    数据源改用 decision_log（caller='管理员'，actual_tokens 失败为 0）——调用与
    token 均有账，仅缺按 Key 聚合的出口，本函数补齐该口径。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT CAST(strftime('%H', ts, 'unixepoch', '+8 hours') AS INTEGER) AS h, "
            "SUM(COALESCE(actual_tokens, 0)) AS used "
            "FROM decision_log WHERE caller = '管理员' AND ts >= ? AND ts < ? GROUP BY h",
            (start_ts, end_ts))
        return {r["h"]: int(r["used"] or 0) for r in await cursor.fetchall()}


async def delete_one_time_state(model_name: str):
    """删除模型的 one_time 状态行（模型删除时清理，防同名重建带旧 expired 粘滞位）。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "DELETE FROM one_time_state WHERE model_name = ?",
            (model_name,),
        )
        await _commit(db)


async def init_5h_state(model_name: str):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT OR IGNORE INTO rolling5h_state (model_name, used_amount, window_start)
               VALUES (?, 0, ?)""",
            (model_name, time.time()),
        )
        await _commit(db)


async def get_5h_state(model_name: str) -> dict | None:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT used_amount, window_start FROM rolling5h_state WHERE model_name = ?",
            (model_name,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {"used_amount": row[0], "window_start": row[1]}


async def add_5h_usage(model_name: str, amount: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE rolling5h_state SET used_amount = used_amount + ? WHERE model_name = ?",
            (amount, model_name),
        )
        await _commit(db)


async def reset_5h_window(model_name: str):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO rolling5h_state (model_name, used_amount, window_start)
               VALUES (?, 0, ?)
               ON CONFLICT(model_name) DO UPDATE SET used_amount = 0, window_start = excluded.window_start""",
            (model_name, time.time()),
        )
        await _commit(db)


async def add_headroom_stats(caller: str, pool: str, model: str, mode: str,
                             tokens_before: int, tokens_after: int, tokens_saved: int,
                             compression_ratio: float, transforms: str, latency_ms: float,
                             error: str = "") -> None:
    """Headroom 插件压缩统计：dry_run/live 都落库（灰度决策数据源）。异常静默——统计绝不影响转发。"""
    try:
        async with _maybe_lock():
            db = await _get_conn()
            await db.execute(
                "INSERT INTO headroom_stats (ts, caller, pool, model, mode, tokens_before, tokens_after,"
                " tokens_saved, compression_ratio, transforms, latency_ms, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), caller or "", pool or "", model or "", mode or "live",
                 tokens_before, tokens_after, tokens_saved, compression_ratio,
                 transforms or "", latency_ms, error or ""),
            )
            await _commit(db)
    except Exception:
        pass


async def get_headroom_summary(days: int = 7) -> dict:
    """Headroom 插件节省统计：近 N 天汇总 + 今日（北京时间零点起）+ 按模型分布 + 最近 50 条明细。
    dry_run 与 live 的记录都计入（mode 字段区分），供灰度对比。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    win_start = (now - timedelta(days=days)).timestamp()
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    async with _maybe_lock():
        db = await _get_conn()
        total = dict(await (await db.execute(
            "SELECT COUNT(*) AS requests, COALESCE(SUM(tokens_saved),0) AS saved,"
            " COALESCE(SUM(tokens_before),0) AS tokens_before, COALESCE(SUM(tokens_after),0) AS tokens_after,"
            " COALESCE(SUM(error<>''),0) AS errors,"
            " COALESCE(AVG(latency_ms),0) AS avg_latency_ms, COALESCE(MAX(latency_ms),0) AS max_latency_ms"
            " FROM headroom_stats WHERE ts >= ?", (win_start,))).fetchone())
        today = dict(await (await db.execute(
            "SELECT COUNT(*) AS requests, COALESCE(SUM(tokens_saved),0) AS saved"
            " FROM headroom_stats WHERE ts >= ?", (today0,))).fetchone())
        by_model = [dict(r) for r in await (await db.execute(
            "SELECT model, COUNT(*) AS requests, COALESCE(SUM(tokens_saved),0) AS saved,"
            " COALESCE(AVG(compression_ratio),0) AS avg_ratio"
            " FROM headroom_stats WHERE ts >= ? AND error='' GROUP BY model ORDER BY saved DESC LIMIT 20",
            (win_start,))).fetchall()]
        recent = [dict(r) for r in await (await db.execute(
            "SELECT ts, caller, pool, model, mode, tokens_before, tokens_after, tokens_saved,"
            " compression_ratio, latency_ms, error FROM headroom_stats ORDER BY id DESC LIMIT 50")).fetchall()]
    return {"window_days": days, "total": total, "today": today, "by_model": by_model, "recent": recent}


async def log_decision(pool_name: str, requested: str | None, selected: str | None, estimated: int, steps: list, caller: str = "", actual_tokens: int | None = None) -> int:
    """写入调用决策。actual_tokens 直接随行写入（流式在流结束时一次性写入含真实值）。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "INSERT INTO decision_log (ts, pool_name, requested, selected, estimated_tokens, actual_tokens, steps, caller) VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), pool_name, requested or "", selected or "", estimated, actual_tokens, json.dumps(steps, ensure_ascii=False), caller),
        )
        decision_id = cursor.lastrowid
        # 有界性由 trim_decision_log 低频批量裁剪保证（v2.11.40 起不再逐笔 DELETE）
        await _commit(db)
    return decision_id


async def wal_checkpoint():
    """WAL 截断 checkpoint（scheduler 每 10 分钟调用）。

    网关持续有读者（面板 5s 轮询），sqlite 被动 checkpoint 长期凑不齐"无活跃读者"窗口，
    WAL 会单调膨胀（实测 4.2MB > 库本体 1.4MB）；定期显式 TRUNCATE 回收。
    临界区拿锁执行：MB 级 WAL 毫秒级完成，对请求路径无可感知影响。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


async def trim_decision_log(keep_per_pool: int = 50, keep_per_caller: int = 50):
    """裁剪 decision_log：保留「每池最近 keep_per_pool 条」∪「每 caller 最近 keep_per_caller 条」
    （scheduler 维护任务每 60s 批量调用）。

    v2.12.6：由全局 500 条改为每池 50 条——池间记录互不挤占（原先大池高流量会把
    其他池的记录整体冲掉，面板按池查询经常为空）。
    v2.13.2：补每 caller 保底——繁忙池（arkpro/mm 等，高峰 10+ 行/分钟）的 50 条窗口
    只覆盖最近几分钟，低频突发 Key（如 505sams35，数小时一波批量调用）的记录总在
    被查看前被其他 Key 的新记录挤掉，导致其「最近调用记录」恒为空而用量曲线正常。
    两条规则取并集：池维度维持整体有界，Key 维度保证每个 Key 的面板展示不被冲掉。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "DELETE FROM decision_log WHERE id NOT IN ("
            "  SELECT id FROM ("
            "    SELECT id, ROW_NUMBER() OVER (PARTITION BY pool_name ORDER BY id DESC) AS rn"
            "    FROM decision_log) WHERE rn <= ?"
            ") AND id NOT IN ("
            "  SELECT id FROM ("
            "    SELECT id, ROW_NUMBER() OVER (PARTITION BY caller ORDER BY id DESC) AS rn"
            "    FROM decision_log) WHERE rn <= ?"
            ")",
            (keep_per_pool, keep_per_caller),
        )
        await _commit(db)


async def trim_call_metrics(keep_per_model: int = 500):
    """裁剪 call_metrics 每模型至最近 keep_per_model 条（scheduler 维护任务每 60s 批量调用）。"""
    async with _maybe_lock():
        db = await _get_conn()
        models = [r[0] for r in await (await db.execute("SELECT DISTINCT model_name FROM call_metrics")).fetchall()]
        for m in models:
            await db.execute(
                "DELETE FROM call_metrics WHERE model_name = ? AND id NOT IN "
                "(SELECT id FROM call_metrics WHERE model_name = ? ORDER BY id DESC LIMIT ?)",
                (m, m, keep_per_model),
            )
        await _commit(db)


async def add_call_metric(model_name: str, estimated_tokens: int | None, prompt_tokens: int | None,
                          completion_tokens: int | None, total_tokens: int | None,
                          max_tokens: int | None, latency_ms: float | None):
    """问题22：写入一条成功调用校准样本（call_metrics 全量保留）。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "INSERT INTO call_metrics (model_name, ts, estimated_tokens, prompt_tokens, completion_tokens, total_tokens, max_tokens, latency_ms) VALUES (?,?,?,?,?,?,?,?)",
            (model_name, time.time(), estimated_tokens, prompt_tokens, completion_tokens, total_tokens, max_tokens, latency_ms),
        )
        # 每模型有界性由 trim_call_metrics 低频批量裁剪保证（v2.11.40 起不再逐笔 DELETE）
        await _commit(db)


async def get_model_metrics(model_name: str, last_n: int = 50) -> dict:
    """问题22：取该模型最近 N 条校准样本的聚合（供 EMA 冷启动与面板 live 展示）。"""
    async with _maybe_lock():
        db = await _get_conn()
        rows = await db.execute(
            "SELECT total_tokens, latency_ms, completion_tokens FROM call_metrics "
            "WHERE model_name = ? ORDER BY id DESC LIMIT ?",
            (model_name, last_n),
        )
        rows = await rows.fetchall()
    total = completion = 0
    samples = 0
    throughput_sum = 0.0
    throughput_n = 0
    completion_sum = 0.0
    completion_n = 0
    for r_total, r_latency, r_comp in rows:
        samples += 1
        try:
            t = float(r_total or 0)
            lat = float(r_latency or 0)
            if t > 0 and lat > 0:
                throughput_sum += t / (lat / 1000.0)
                throughput_n += 1
        except (TypeError, ValueError):
            pass
        try:
            c = float(r_comp or 0)
            if c > 0:
                completion_sum += c
                completion_n += 1
        except (TypeError, ValueError):
            pass
    return {
        "sample_count": samples,
        "throughput": (throughput_sum / throughput_n) if throughput_n else None,      # tok/s
        "avg_completion": (completion_sum / completion_n) if completion_n else None,  # 输出 token 均值
    }


async def get_decisions(pool_name: str | None = None, limit: int = 100, caller: str | None = None) -> list[dict]:
    async with _maybe_lock():
        db = await _get_conn()
        cond, args = [], []
        if pool_name:
            cond.append("pool_name = ?")
            args.append(pool_name)
        if caller:
            cond.append("caller = ?")  # v2.12.6：按 Key 名过滤（密钥用量历史面板的最近调用记录）
            args.append(caller)
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        cursor = await db.execute(
            f"SELECT * FROM decision_log{where} ORDER BY id DESC LIMIT ?", (*args, limit),
        )
        rows = await cursor.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["steps"] = json.loads(d["steps"])
            except Exception:
                d["steps"] = []
            out.append(d)
        return out


async def get_usage_grouped(dim: str, since: float) -> list[dict]:
    """问题39：调用记录按维度聚合（供应商/模型/模型池/用户 Key）。

    数据源 decision_log（含失败请求；tokens 用 actual_tokens，失败为 0）。
    dim 决定分组列：model→selected、pool→pool_name、key→caller；
    provider 由调用方用 config 的模型→provider_id 映射换算（独立模型归"独立模型"）。
    since 为自然日边界时间戳（今日=当日 00:00；近 N 天=N-1 天前当日 00:00）。"""
    col = {"model": "selected", "pool": "pool_name", "key": "caller"}[dim]
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            f"SELECT {col} AS name, COUNT(*) AS calls, SUM(COALESCE(actual_tokens, 0)) AS tokens "
            f"FROM decision_log WHERE ts >= ? AND {col} != '' GROUP BY {col} ORDER BY tokens DESC, calls DESC",
            (since,),
        )
        return [dict(r) for r in await cursor.fetchall()]


# ── API Key 管理 ──────────────────────────────────────────────────────

async def create_api_key(name: str, secret: str, ktype: str, allowed_pools: list,
                         token_type: str, billing_mode: str, limit_amount: int,
                         expire_seconds: int = 0) -> int:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            """INSERT INTO api_keys (name, secret, type, allowed_pools, token_type, billing_mode, limit_amount, expire_seconds, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, secret, ktype, json.dumps(allowed_pools, ensure_ascii=False),
             token_type, billing_mode, limit_amount, expire_seconds, time.time()),
        )
        await _commit(db)
        return cursor.lastrowid


async def list_api_keys() -> list[dict]:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT * FROM api_keys ORDER BY id DESC"
        )
        rows = await cursor.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["allowed_pools"] = json.loads(d["allowed_pools"])
            except Exception:
                d["allowed_pools"] = []
            out.append(d)
        return out


async def get_api_key_by_secret(secret: str) -> dict | None:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT * FROM api_keys WHERE secret = ?", (secret,)
        )
        r = await cursor.fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            d["allowed_pools"] = json.loads(d["allowed_pools"])
        except Exception:
            d["allowed_pools"] = []
        return d


async def get_api_key_by_secret_or_previous(secret: str) -> dict | None:
    """认证查找：优先匹配当前 secret，其次匹配宽限期内的 previous_secret。
    返回记录与 get_api_key_by_secret 同构（allowed_pools 已解析）；均不匹配返回 None。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT * FROM api_keys WHERE secret = ?", (secret,)
        )
        r = await cursor.fetchone()
        if not r:
            cursor = await db.execute(
                """SELECT * FROM api_keys
                   WHERE previous_secret = ? AND previous_secret_expires IS NOT NULL
                     AND previous_secret_expires > ?""",
                (secret, time.time()),
            )
            r = await cursor.fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            d["allowed_pools"] = json.loads(d["allowed_pools"])
        except Exception:
            d["allowed_pools"] = []
        return d


async def get_api_key_by_id(key_id: int) -> dict | None:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT * FROM api_keys WHERE id = ?", (key_id,)
        )
        r = await cursor.fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            d["allowed_pools"] = json.loads(d["allowed_pools"])
        except Exception:
            d["allowed_pools"] = []
        return d


async def rotate_key_secret(key_id: int, old_secret: str, new_secret: str, grace_seconds: int) -> bool:
    """到期自动轮换：把 secret 换成 new_secret 并记录轮换时间，旧 secret 转入宽限期。
    previous_secret 保留旧值，previous_secret_expires = now + grace_seconds：
    宽限期内旧 secret 仍可认证（客户端无感过渡），到期后彻底失效。
    保留 api_key_usage 用量累计（按 key_id 继续累计，跨轮换延续限额周期，不删除）。
    CAS（WHERE secret = ?）：并发两个请求都判定过期时，仅第一个真正轮换成功（返回 True）；
    第二个因 secret 已被替换而影响 0 行（返回 False），避免旧 secret 宽限期被二次覆盖丢失。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            """UPDATE api_keys
               SET secret = ?, rotated_at = ?, previous_secret = secret,
                   previous_secret_expires = ?
               WHERE id = ? AND secret = ?""",
            (new_secret, time.time(), time.time() + grace_seconds, key_id, old_secret),
        )
        await _commit(db)
        return cursor.rowcount == 1


async def log_key_rotation(key_id: int, old_prefix: str, new_prefix: str, note: str = "") -> None:
    """记录密钥轮换审计日志（只存 secret 前 8 字符前缀，绝不含明文）。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "INSERT INTO key_rotation_log (key_id, old_prefix, new_prefix, ts, note) VALUES (?, ?, ?, ?, ?)",
            (key_id, old_prefix, new_prefix, time.time(), note),
        )
        await _commit(db)


async def get_key_rotations(key_id: int, limit: int = 20) -> list[dict]:
    """查询某密钥的轮换记录（按时间倒序，新到旧）。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT * FROM key_rotation_log WHERE key_id = ? ORDER BY ts DESC LIMIT ?",
            (key_id, limit),
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def update_api_key(key_id: int, fields: dict):
    allowed = {"name", "type", "allowed_pools", "token_type", "billing_mode", "limit_amount", "enabled",
               "expire_seconds", "rotated_at"}
    sets = []
    vals = []
    for k in allowed:
        if k in fields:
            v = fields[k]
            if k == "allowed_pools":
                v = json.dumps(v, ensure_ascii=False)
            sets.append(f"{k} = ?")
            vals.append(v)
    if not sets:
        return
    vals.append(key_id)
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            f"UPDATE api_keys SET {', '.join(sets)} WHERE id = ?", vals
        )
        await _commit(db)


async def delete_api_key(key_id: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
        await db.execute("DELETE FROM api_key_usage WHERE key_id = ?", (key_id,))
        await db.execute("DELETE FROM api_key_hourly_usage WHERE key_id = ?", (key_id,))
        await db.execute("DELETE FROM key_rotation_log WHERE key_id = ?", (key_id,))
        # v2.17.0：删 Key 联动清理账号绑定（含多类型多账号的全部条目），不留孤儿
        await db.execute("DELETE FROM account_key_bindings WHERE key_id = ?", (key_id,))
        await _commit(db)


# ── 账号 Key 绑定（v2.17.0 账号权限管理：共享账号库账号 ↔ 网关 Key）──────
# 绑定关系只存网关自己的 sqlite；账号本体在 MySQL gginfo.users（只读，见 accountdb.py）。

async def list_account_bindings(account_id: str = "") -> list[dict]:
    """account_id 为空返回全部绑定（管理页 join 用），否则只返回该账号的（id 正序≈绑定先后）。"""
    async with _maybe_lock():
        db = await _get_conn()
        if account_id:
            cursor = await db.execute(
                "SELECT * FROM account_key_bindings WHERE account_id = ? ORDER BY id", (account_id,))
        else:
            cursor = await db.execute("SELECT * FROM account_key_bindings ORDER BY id")
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_account_binding(account_id: str, key_id: int, key_type: str) -> dict | None:
    """查「账号×Key×类型」三元组是否已绑定（同 Key 可叠类型/跨账号，仅完全重复拒绝）。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT * FROM account_key_bindings WHERE account_id = ? AND key_id = ? AND key_type = ?",
            (account_id, key_id, key_type),
        )
        r = await cursor.fetchone()
        return dict(r) if r else None


async def add_account_binding(account_id: str, account_email: str, key_id: int, key_type: str) -> int:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            """INSERT INTO account_key_bindings (account_id, account_email, key_id, key_type, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (account_id, account_email, key_id, key_type, time.time()),
        )
        await _commit(db)
        return cursor.lastrowid


async def remove_account_binding(binding_id: int) -> bool:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute("DELETE FROM account_key_bindings WHERE id = ?", (binding_id,))
        await _commit(db)
        return cursor.rowcount > 0


# ── API Key 用量（daily / rolling_5h / one_time 语义，与模型一致）──────

async def get_key_usage(key_id: int) -> dict | None:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT * FROM api_key_usage WHERE key_id = ?", (key_id,)
        )
        r = await cursor.fetchone()
        if not r:
            return None
        return dict(r)


async def init_key_usage(key_id: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT OR IGNORE INTO api_key_usage (key_id, used_amount, last_reset_date)
               VALUES (?, 0, ?)""",
            (key_id, ""),
        )
        await _commit(db)


async def add_key_usage(key_id: int, amount: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE api_key_usage SET used_amount = used_amount + ? WHERE key_id = ?",
            (amount, key_id),
        )
        await _commit(db)


async def reset_key_usage(key_id: int):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO api_key_usage (key_id, used_amount, window_start, created_at, expired, last_reset_date)
               VALUES (?, 0, ?, ?, 0, ?)
               ON CONFLICT(key_id) DO UPDATE SET
                   used_amount = 0, window_start = excluded.window_start,
                   created_at = excluded.created_at, expired = 0, last_reset_date = excluded.last_reset_date""",
            (key_id, time.time(), time.time(), today),
        )
        await _commit(db)


async def expire_key_usage(key_id: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "UPDATE api_key_usage SET expired = 1 WHERE key_id = ?", (key_id,)
        )
        await _commit(db)


# ── 用户（预留：未来普通用户账号体系）──────────────────────────────────

async def create_user(username: str, password_hash: str, role: str = "user") -> int:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
            (username, password_hash, role, time.time()),
        )
        await _commit(db)
        return cursor.lastrowid


async def list_users() -> list[dict]:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute("SELECT id, username, role, created_at FROM users ORDER BY id")
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def delete_user(user_id: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        await _commit(db)


# ── API Key 用量按小时记录（1h 粒度，可查询任意日期）──────────────────

async def add_hourly_usage(key_id: int, hour_key: str, amount: int):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO api_key_hourly_usage (key_id, hour_key, used_amount)
               VALUES (?, ?, ?)
               ON CONFLICT(key_id, hour_key) DO UPDATE SET used_amount = used_amount + excluded.used_amount""",
            (key_id, hour_key, amount),
        )
        await _commit(db)


async def get_hourly_usage(key_id: int, date_str: str) -> dict[str, int]:
    """返回某日期(YYYY-MM-DD)的 24 小时用量 { 'HH': amount }，无记录的小时返回 0"""
    prefix = date_str + "-"
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            "SELECT hour_key, used_amount FROM api_key_hourly_usage WHERE key_id = ? AND hour_key LIKE ?",
            (key_id, prefix + "%"),
        )
        rows = await cursor.fetchall()
    out = {}
    for r in rows:
        hour = str(r["hour_key"]).split("-")[-1]
        out[hour] = r["used_amount"]
    return out


async def store_response(resp_id: str, input_items: list, response_obj: dict,
                         key_id: int | None = None, ttl_hours: float = 720) -> None:
    """v2.16.0 Responses 状态化：存档一条 response（input_items 为链展开后的完整输入）。
    顺带清理过期行——不进 scheduler，写入频率即清理频率，表恒有界。"""
    now = time.time()
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "INSERT OR REPLACE INTO responses_store (id, created_at, expires_at, key_id, input_items, response_json)"
            " VALUES (?,?,?,?,?,?)",
            (resp_id, now, now + (ttl_hours or 720) * 3600, key_id,
             json.dumps(input_items, ensure_ascii=False), json.dumps(response_obj, ensure_ascii=False)),
        )
        await db.execute("DELETE FROM responses_store WHERE expires_at < ?", (now,))
        await _commit(db)


async def get_response(resp_id: str) -> dict | None:
    """读取一条 response 存档：{id, created_at, expires_at, key_id, input_items(list), response(dict)}。"""
    async with _maybe_lock():
        db = await _get_conn()
        row = await (await db.execute(
            "SELECT id, created_at, expires_at, key_id, input_items, response_json"
            " FROM responses_store WHERE id = ? AND expires_at >= ?",
            (resp_id, time.time()),
        )).fetchone()
    if row is None:
        return None
    try:
        input_items = json.loads(row["input_items"])
    except Exception:
        input_items = []
    try:
        response_obj = json.loads(row["response_json"])
    except Exception:
        response_obj = {}
    return {
        "id": row["id"], "created_at": row["created_at"], "expires_at": row["expires_at"],
        "key_id": row["key_id"], "input_items": input_items, "response": response_obj,
    }


async def delete_response(resp_id: str) -> bool:
    """删除一条 response 存档（DELETE /v1/responses/{id}）。返回是否删除了行。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute("DELETE FROM responses_store WHERE id = ?", (resp_id,))
        removed = cursor.rowcount or 0
        await _commit(db)
    return removed > 0


# ── 余量监控工位（绑定 / 快照 / 历史）─────────────────────────────────

QUOTA_BINDING_FIELDS = {"platform", "name", "enabled", "source", "provider_id",
                        "api_key", "base_url", "extra", "mimo_service_cookie",
                        "script_id", "params_raw"}


async def create_quota_binding(fields: dict) -> int:
    now = time.time()
    cols = {"enabled": 1, "source": "provider", "provider_id": "", "api_key": "",
            "base_url": "", "extra": "{}", "mimo_service_cookie": "",
            "created_at": now, "updated_at": now}
    cols.update({k: v for k, v in fields.items() if k in QUOTA_BINDING_FIELDS})
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            f"""INSERT INTO quota_bindings ({', '.join(cols)}, platform, name)
                VALUES ({', '.join('?' * len(cols))}, ?, ?)""",
            list(cols.values()) + [fields["platform"], fields["name"]],
        )
        await _commit(db)
        return cursor.lastrowid


async def update_quota_binding(binding_id: int, fields: dict):
    """按键更新（仅白名单字段；extra 由调用方合并后整串传入）。"""
    sets, vals = [], []
    for k, v in fields.items():
        if k in QUOTA_BINDING_FIELDS:
            sets.append(f"{k} = ?")
            vals.append(v)
    if not sets:
        return
    sets.append("updated_at = ?")
    vals.extend([time.time(), binding_id])
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(f"UPDATE quota_bindings SET {', '.join(sets)} WHERE id = ?", vals)
        await _commit(db)


async def delete_quota_binding(binding_id: int) -> bool:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute("DELETE FROM quota_bindings WHERE id = ?", (binding_id,))
        removed = cursor.rowcount or 0
        await db.execute("DELETE FROM quota_snapshots WHERE binding_id = ?", (binding_id,))
        await db.execute("DELETE FROM quota_history WHERE binding_id = ?", (binding_id,))
        await _commit(db)
    return removed > 0


async def list_quota_bindings() -> list[dict]:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute("SELECT * FROM quota_bindings ORDER BY id")
        return [dict(r) for r in await cursor.fetchall()]


async def get_quota_binding(binding_id: int) -> dict | None:
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute("SELECT * FROM quota_bindings WHERE id = ?", (binding_id,))
        r = await cursor.fetchone()
        return dict(r) if r else None


async def upsert_quota_snapshot(binding_id: int, status: str, plan: str,
                                payload: dict, error: str = ""):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            """INSERT INTO quota_snapshots (binding_id, status, plan, payload, error, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(binding_id) DO UPDATE SET
                   status = excluded.status, plan = excluded.plan,
                   payload = excluded.payload, error = excluded.error,
                   fetched_at = excluded.fetched_at""",
            (binding_id, status, plan, json.dumps(payload, ensure_ascii=False),
             error, time.time()),
        )
        await _commit(db)


async def append_quota_history(binding_id: int, status: str, payload: dict, fetched_at: float):
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(
            "INSERT INTO quota_history (binding_id, status, payload, fetched_at) VALUES (?, ?, ?, ?)",
            (binding_id, status, json.dumps(payload, ensure_ascii=False), fetched_at),
        )
        await _commit(db)


async def set_mimo_credentials(binding_id: int, service_cookie: str, pass_token: str = ""):
    """小米 302 链自动续期回写：整组 service cookie；pass_token 非空（服务端轮换）才覆盖。"""
    sets = ["mimo_service_cookie = ?", "updated_at = ?"]
    vals: list = [service_cookie, time.time()]
    if pass_token:
        extra = await get_quota_binding(binding_id)
        merged = {}
        if extra:
            try:
                merged = json.loads(extra.get("extra") or "{}")
            except Exception:
                pass
        merged["pass_token"] = pass_token
        sets.append("extra = ?")
        vals.append(json.dumps(merged, ensure_ascii=False))
    vals.append(binding_id)
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute(f"UPDATE quota_bindings SET {', '.join(sets)} WHERE id = ?", vals)
        await _commit(db)


async def set_quota_params(binding_id: int, params_raw: str):
    """自定义脚本 updated_params 原样写回（v2.22.10）：不解析不过滤，与 params_raw
    落库口径一致（R6）；调用方保证与原值不同才写，这里不做比较。"""
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("UPDATE quota_bindings SET params_raw = ?, updated_at = ? WHERE id = ?",
                         (params_raw, time.time(), binding_id))
        await _commit(db)


async def trim_quota_history(max_age_days: int = 30):
    cutoff = time.time() - max_age_days * 86400
    async with _maybe_lock():
        db = await _get_conn()
        await db.execute("DELETE FROM quota_history WHERE fetched_at < ?", (cutoff,))
        await _commit(db)


async def list_quota_with_snapshots() -> list[dict]:
    """绑定 LEFT JOIN 最新快照（无快照时快照列为 None），供结果文件与管理列表用。"""
    async with _maybe_lock():
        db = await _get_conn()
        cursor = await db.execute(
            """SELECT b.*, s.status AS snap_status, s.error AS snap_error,
                      s.fetched_at AS snap_fetched_at, s.payload AS snap_payload
               FROM quota_bindings b LEFT JOIN quota_snapshots s ON s.binding_id = b.id
               ORDER BY b.id""")
        rows = await cursor.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.pop("snap_payload") or "{}")
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out
