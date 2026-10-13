#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自定义余量脚本共享库：电脑 B「AI 额度控制台」(8766) 桥接逻辑
============================================================
五个平台脚本（console_minimax/console_zhipu/console_mimo/console_qianfan/console_deepseek，console_ 前缀标明第三方数据源=电脑B额度控制台，后缀即查询平台）共用本库，
下划线前缀 = /admin/quota/scripts 扫描跳过、执行器 script_id 白名单拒绝，不会被当成脚本绑定。

供网关余量监控「自定义获取（脚本）」模式调用，执行器契约见
app/core/quota_providers.py::_run_custom_script：
  调用  <python> <平台脚本>.py "<params_raw>"   # 参数串原样作 argv[1]
  输出  stdout 单个 JSON 对象：{status, plan?, bars? | balance/symbol/sub/available?, error?}
  诊断  一律走 stderr；失败 exit 1（网关按「脚本查询失败」归一化，stderr 尾部进 error 文案）

参数串（name:value; 分号分隔；全部可选，平台由脚本文件名定死，多余的 provider: 参数忽略）：
  url:http://192.168.5.35:8766   控制台刷新服务地址（缺省=电脑 B 实机）
  mode:auto|result|refresh       auto=读缓存、陈旧自动触发刷新（默认）；result=只读缓存；refresh=必刷新
  token:xxx                      控制台设置了 refresh_server.token 时必带
  timeout:10                     单次 HTTP 超时秒数（触发刷新时下限抬到 30，控制台规范要求）

上游规范：doc/plan/额度控制台余量刷新对外接口使用说明.md——status 枚举
ok/error/unset/loading（无 pending）；bars 型 reset_at 浮点秒或 null；
qianfan/deepseek 为 balance 型且无 bars/plan 键，一律防御式读取。
判活口径同该文档：条目 fetched_at 距今超过「控制台轮询间隔(meta)+5 分钟」视为陈旧。
"""
import json
import sys
import time
import urllib.request

DEFAULT_URL = "http://192.168.5.35:8766"


def parse_params(raw: str) -> dict:
    """name:value; 分号分隔 → dict。按第一个冒号切（值可含冒号）；空段/无冒号段忽略。"""
    out = {}
    for seg in (raw or "").split(";"):
        seg = seg.strip()
        if not seg or ":" not in seg:
            continue
        k, _, v = seg.partition(":")
        if k.strip():
            out[k.strip()] = v.strip()
    return out


def http_json(url: str, token: str, timeout: float, method: str = "GET") -> dict:
    req = urllib.request.Request(url, method=method)
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if method == "POST":
        req.data = b""  # urllib 无 body 时不带 method 会退化成 GET
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def is_stale(doc: dict, entry: dict, now: float) -> bool:
    """条目级判活：优先平台自己的 fetched_at，兜底文档 generated_at（同控制台文档口径）。"""
    ts = entry.get("fetched_at") or doc.get("generated_at") or 0
    interval = (doc.get("meta") or {}).get("interval_minutes") or 60
    return (now - ts) > (interval + 5) * 60


def entry_to_result(p: dict) -> dict:
    """控制台平台条目 → 网关归一化输入。两边 schema 同源（网关六平台查询规格本就
    逐字移植自该控制台），此处只做防御式挑选与 status 映射：
    ok→ok；unset→unset；loading→error（同步脚本里 loading 等下轮自愈无意义）；error→error。"""
    st = p.get("status")
    if st == "ok":
        out = {"status": "ok", "plan": str(p.get("plan") or ""), "error": ""}
        bars = p.get("bars")
        if isinstance(bars, list):
            out["bars"] = [{"label": (b.get("label") if isinstance(b, dict) else None) or "额度",
                            "used_pct": b.get("used_pct") if isinstance(b, dict) else None,
                            "remaining_pct": b.get("remaining_pct") if isinstance(b, dict) else None,
                            "reset_at": b.get("reset_at") if isinstance(b, dict) else None,
                            "detail": b.get("detail") if isinstance(b, dict) else None}
                           for b in bars]
        if p.get("balance") is not None:
            out["balance"] = p.get("balance")
            out["symbol"] = str(p.get("symbol") or "")
            out["sub"] = str(p.get("sub") or "")
            if p.get("available") is not None:  # available 仅 deepseek 携带
                out["available"] = bool(p.get("available"))
        return out
    if st == "unset":
        return {"status": "unset", "error": "控制台该平台凭证未配置（电脑 B 控制台 ⚙ 设置面板补齐）"}
    if st == "loading":
        return {"status": "error", "error": "控制台刚启动，首轮查询未完成（稍后轮询自动恢复）"}
    return {"status": "error", "error": str(p.get("error") or f"控制台回传 status={st!r}")}


def fail(msg: str) -> int:
    print(f"[{PROVIDER}] {msg}", file=sys.stderr)
    return 1


def main(provider: str) -> int:
    """平台脚本统一入口：provider 由文件名定死，多余 provider: 参数忽略（脚本自决取舍）。"""
    global PROVIDER
    PROVIDER = provider
    try:  # Windows 控制台编码兜底（网关按 utf-8 解 stdout）
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    p = parse_params(sys.argv[1] if len(sys.argv) > 1 else "")
    p.pop("provider", None)
    base = (p.get("url") or DEFAULT_URL).rstrip("/")
    token = p.get("token") or ""
    mode = (p.get("mode") or "auto").strip().lower()
    try:
        timeout = max(2.0, float(p.get("timeout") or 10))
    except ValueError:
        timeout = 10.0

    try:
        doc = http_json(base + "/result", token, timeout)
        entry = (doc.get("providers") or {}).get(provider)
    except Exception as e:
        return fail(f"控制台 /result 请求失败: {e}（控制台没在跑/防火墙没放通 8766/设了 token 未带）")
    if not isinstance(entry, dict):
        return fail(f"控制台结果里没有平台「{provider}」")

    if mode in ("auto", "refresh"):
        need = mode == "refresh" or is_stale(doc, entry, time.time())
        if need:
            try:
                doc = http_json(f"{base}/refresh?provider={provider}", token,
                                max(30.0, timeout), method="POST")
                entry = (doc.get("providers") or {}).get(provider) or entry
            except Exception as e:
                # 刷新失败不吞缓存：auto 语义下退回缓存数据；refresh 模式必须新数报错
                if mode == "refresh" or not isinstance(entry, dict):
                    return fail(f"控制台 /refresh 请求失败: {e}")
                print(f"[{PROVIDER}] 刷新失败，退回缓存: {e}", file=sys.stderr)

    print(json.dumps(entry_to_result(entry), ensure_ascii=False))
    return 0


PROVIDER = "console"  # main() 里按调用方覆盖
