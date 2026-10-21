# -*- coding: utf-8 -*-
"""流式记账原子性回归（GLM-5.2 118 万 token 无明细事件，2026-10-21）。

背景：model_dailystats/rolling5h 记了 118 万 token，call_metrics 与 decision_log 查无此单。
根因：明细（call_metrics + decision_log）原写在流生成器的 finally 里。客户端断开/取消时
finally 链上的 await 不再完成（aclose 悬空），事务无法提交 → 明细丢失；而总额在 usage
到达瞬间已单独提交 → 账在、明细没了。

本套件固化修复后的不变量：**总额在 → 明细必在**（明细与总额同事务落库，
与流之后是否被取消/中断无关）。

用法：python tests/test_stream_atomic_ledger.py
- 直接在进程内驱动 pool._wrap_stream（不启 HTTP 实例），用桩上游产出 SSE 帧。
- 用例模型 id 前缀 zzatomic/，跑前跑后清理自身行（与 test_billing_regression.py 同约定）。
- 全部断言通过 exit 0；任何失败 exit 1。
"""
import asyncio
import os
import sqlite3
import sys
import time
from types import SimpleNamespace

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from app.core import database as db          # noqa: E402
from app.gateway.pool import ModelEntry, ModelPool  # noqa: E402

DB_PATH = os.path.join(REPO, "data", "gateway.db")
MODEL_PREFIX = "zzatomic/"
FAILURES = []


def check(name, ok, detail=None):
    print(f"{'PASS' if ok else 'FAIL'} | {name} | {detail}", flush=True)
    if not ok:
        FAILURES.append(name)


def _rows(sql, *args):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _clean():
    """清掉本套件自己的历史行（用例可重复跑）。"""
    conn = sqlite3.connect(DB_PATH)
    for sql in (
        "DELETE FROM model_daily_stats WHERE model_name LIKE ?",
        "DELETE FROM call_metrics WHERE model_name LIKE ?",
        "DELETE FROM token_usage WHERE model_name LIKE ?",
        "DELETE FROM decision_log WHERE selected LIKE ?",
    ):
        conn.execute(sql, (MODEL_PREFIX + "%",))
    conn.commit()
    conn.close()


def _sse(obj):
    import json
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _usage_frame(prompt=100, completion=33):
    return _sse({"choices": [], "usage": {"prompt_tokens": prompt,
                                          "completion_tokens": completion,
                                          "total_tokens": prompt + completion}})


def _content_frame(text="hi"):
    return _sse({"choices": [{"delta": {"content": text}}]})


def _entry(model_id):
    e = ModelEntry(id=model_id, name=model_id, provider="openai",
                   base_url="http://127.0.0.1:1/v1", api_key="x",
                   token_type="daily", billing_mode="token", context_window=0)
    e.semaphore = asyncio.Semaphore(1)      # _gate 需要（真实场景由池初始化）
    return e


def _req(max_tokens=100):
    return SimpleNamespace(messages=[], max_tokens=max_tokens)


def _dctx(model_id):
    return {"pool": "zzatomic", "requested": model_id, "estimated": 100,
            "caller": "zzatomic-test", "steps": [{"model": model_id, "reason": "selected"}]}


async def _start(pool, entry, frames, decision_ctx=None):
    """起一条流并只消费第一帧（usage 帧），流保持挂起——finally 尚未执行。"""

    async def raw():
        for f in frames:
            yield f

    stream = pool._wrap_stream(entry, raw(), time.perf_counter(),
                                req=_req(), decision_ctx=decision_ctx)
    it = stream.__aiter__()
    await it.__anext__()
    return stream


async def main():
    await db.init_db()
    _clean()

    pool = ModelPool.__new__(ModelPool)              # 只用 _wrap_stream，不建连接池
    pool.registry = {}
    pool.pools = {}
    pool.config = {}
    pool._quota_cache = {}

    # ── T-A：usage 帧已到（已入账），流仍挂起（finally 未执行）──
    # 修复前：明细写在 finally 里，此刻还没写 → 查无此单（本案现场）
    # 修复后：明细随入账同事务落库，此刻已在
    mid = MODEL_PREFIX + "cancel"
    entry = _entry(mid)
    pool.registry[mid] = entry
    stream = await _start(pool, entry, [_usage_frame(), _content_frame()], _dctx(mid))
    daily = _rows("SELECT request_count, total_tokens FROM model_daily_stats WHERE model_name=? AND date=?",
                  mid, db._bj_today())
    cm = _rows("SELECT * FROM call_metrics WHERE model_name=? ORDER BY id", mid)
    dl = _rows("SELECT * FROM decision_log WHERE selected=? ORDER BY id", mid)
    check("T-A1 usage 到达后总额已入账", bool(daily) and daily[0]["total_tokens"] == 133, daily)
    check("T-A2 usage 到达后明细已落库（本案根因）", len(cm) == 1 and cm[0]["total_tokens"] == 133, cm)
    check("T-A3 usage 到达后决策记录已落库", len(dl) == 1 and dl[0]["actual_tokens"] == 133, dl)
    check("T-A4 明细 prompt_tokens 已记录", bool(cm) and cm[0]["prompt_tokens"] == 100, cm)
    await stream.aclose()

    # ── T-A2：流被取消（客户端断开）→ 总额与明细都还在 ──
    mid2 = MODEL_PREFIX + "cancel2"
    entry2 = _entry(mid2)
    pool.registry[mid2] = entry2
    stream2 = await _start(pool, entry2, [_usage_frame(), _content_frame()], _dctx(mid2))

    async def _consume():
        try:
            async for _ in stream2:
                await asyncio.sleep(10)
        finally:
            await stream2.aclose()          # 与 main.py generate() 同形

    task = asyncio.create_task(_consume())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.05)
    cm2 = _rows("SELECT * FROM call_metrics WHERE model_name=? ORDER BY id", mid2)
    dl2 = _rows("SELECT * FROM decision_log WHERE selected=? ORDER BY id", mid2)
    check("T-A5 取消后明细仍在", len(cm2) == 1, cm2)
    check("T-A6 取消后决策记录仍在", len(dl2) == 1, dl2)

    # ── T-B：正常流结束 → 明细只写一行（不重复） ──
    mid3 = MODEL_PREFIX + "normal"
    entry3 = _entry(mid3)
    pool.registry[mid3] = entry3

    async def raw3():
        yield _usage_frame()
        yield _content_frame()
        yield "data: [DONE]\n\n"

    stream3 = pool._wrap_stream(entry3, raw3(), time.perf_counter(), req=_req(), decision_ctx=_dctx(mid3))
    async for _ in stream3:
        pass
    await stream3.aclose()
    cm3 = _rows("SELECT * FROM call_metrics WHERE model_name=? ORDER BY id", mid3)
    daily3 = _rows("SELECT request_count, total_tokens FROM model_daily_stats WHERE model_name=? AND date=?",
                   mid3, db._bj_today())
    dl3 = _rows("SELECT * FROM decision_log WHERE selected=? ORDER BY id", mid3)
    check("T-B1 正常流明细 1 行（不重复写）", len(cm3) == 1, cm3)
    check("T-B2 正常流决策记录 1 行（不重复写）", len(dl3) == 1, dl3)
    check("T-B3 正常流总额 1 次 133 token",
          bool(daily3) and daily3[0]["request_count"] == 1 and daily3[0]["total_tokens"] == 133, daily3)
    check("T-B4 正常流 latency_ms 合理（< 60000）",
          bool(cm3) and 0 < (cm3[0]["latency_ms"] or 0) < 60000, cm3[0]["latency_ms"] if cm3 else None)

    # ── T-C：上游全程无 usage → 记 0 token，但调用次数仍记 ──
    mid4 = MODEL_PREFIX + "nusage"
    entry4 = _entry(mid4)
    pool.registry[mid4] = entry4

    async def raw4():
        yield _content_frame()
        yield "data: [DONE]\n\n"

    stream4 = pool._wrap_stream(entry4, raw4(), time.perf_counter(), req=_req(), decision_ctx=_dctx(mid4))
    async for _ in stream4:
        pass
    await stream4.aclose()
    daily4 = _rows("SELECT request_count, total_tokens FROM model_daily_stats WHERE model_name=? AND date=?",
                   mid4, db._bj_today())
    dl4 = _rows("SELECT * FROM decision_log WHERE selected=? ORDER BY id", mid4)
    check("T-C1 无 usage 记调用次数不计 token",
          bool(daily4) and daily4[0]["request_count"] == 1 and daily4[0]["total_tokens"] == 0, daily4)
    check("T-C2 无 usage 决策记录仍在（actual_tokens=0）",
          len(dl4) == 1 and dl4[0]["actual_tokens"] == 0, dl4)

    _clean()

    print()
    if FAILURES:
        print(f"===== 失败 {len(FAILURES)} 项：{FAILURES} =====")
        return 1
    print("===== 流式记账原子性套件 全部通过 =====")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
