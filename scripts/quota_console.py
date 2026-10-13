#!/usr/bin/env python3
"""
额度控制台余量查询脚本（消费电脑 B 8766 对外刷新接口）
=======================================================
对应规范: doc/plan/额度控制台余量刷新对外接口使用说明.md
（192.168.5.35:8766 上的 ai-quota-monitor 额度控制台；注意这独立于
 hellonew 网关自身的 8655 余量接口，两套系统 JSON 结构不同，勿混用）。

用法:
  python scripts/quota_console.py                 # GET /result 显示五平台余量（不触发刷新）
  python scripts/quota_console.py --refresh       # POST /refresh 触发刷新并显示（同步 0.4~15 秒）
  python scripts/quota_console.py --refresh --provider zhipu   # 只刷新/只显示指定平台
  python scripts/quota_console.py --json          # 原始 JSON 原样输出（供其他程序消费）
  python scripts/quota_console.py --url http://IP:8766 [--token XXX] [--timeout 30]

  URL 也可用环境变量 QUOTA_CONSOLE_URL，Token 用 QUOTA_CONSOLE_TOKEN。

退出码: 0 = 所查平台全部 ok 且数据新鲜; 1 = 有平台非 ok 或数据陈旧; 2 = 连不上控制台。
"""

import argparse
import json
import os
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime

# ── 配置 ──────────────────────────────────────────────────────────────
DEFAULT_URL = "http://192.168.5.35:8766"   # 电脑 B 额度控制台刷新服务
PROVIDER_IDS = ("minimax", "zhipu", "mimo", "qianfan", "deepseek")
RESULT_TIMEOUT = 10        # /result 只读本地文件，10 秒足够
REFRESH_TIMEOUT = 30       # 规范要求：刷新上游最坏约 15 秒，客户端超时 ≥ 30 秒
STALE_GRACE_MIN = 5        # 判活宽限：generated_at 超过「轮询间隔 + 5 分钟」视为陈旧

# 三色分级（规范 §5 建议）：剩余 ≥50 绿 / ≥20 黄 / <20 红
GREEN, YELLOW, RED, CYAN, DIM, BOLD = "32", "33", "31", "36", "2", "1"


# ── 终端着色 ──────────────────────────────────────────────────────────
def _color_enabled(args):
    if args.no_color or os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def c(enabled, code, text):
    return f"\x1b[{code}m{text}\x1b[0m" if enabled else str(text)


# ── HTTP ──────────────────────────────────────────────────────────────
def http_json(base, path, token=None, timeout=10, method="GET"):
    """请求并返回 (原始文本, 解析后的 dict)。POST 也可能返回非 JSON（如错误页），调用方自行拆包。"""
    req = urllib.request.Request(base.rstrip("/") + path, method=method)
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if method == "POST":
        req.data = b""  # urllib 无 body 时不带 method 会退化成 GET
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return raw, (json.loads(raw) if raw.strip() else {})


# ── 格式化 ────────────────────────────────────────────────────────────
def fmt_reset_at(ts, now):
    """reset_at 是浮点 unix 秒或 None（规范 §5 要点 3）。24 小时内只显示时刻，更远带日期。"""
    if not ts:
        return ""
    try:
        t = datetime.fromtimestamp(float(ts))
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    style = "%H:%M" if 0 < float(ts) - now < 86400 else "%m-%d %H:%M"
    return t.strftime(style) + "重置"


def fmt_bar(bar, now, colored):
    """进度条型条目。键一律防御式读取：label/detail/reset_at 都可能缺。"""
    rem = bar.get("remaining_pct")
    if rem is None:
        rem = 100.0 - (bar.get("used_pct") or 0.0)
    color = GREEN if rem >= 50 else (YELLOW if rem >= 20 else RED)
    out = f"{bar.get('label') or '额度'} 剩{rem:g}%"
    reset = fmt_reset_at(bar.get("reset_at"), now)
    if reset:
        out += f"（{reset}）"
    detail = bar.get("detail")
    if detail:
        out += " " + c(colored, DIM, detail)
    return c(colored, color, out)


def fmt_status(status, colored):
    table = {"ok": (GREEN, "ok"), "error": (RED, "error"), "unset": (YELLOW, "未配置"),
             "loading": (CYAN, "启动中")}
    code, text = table.get(status, (RED, status or "?"))
    return c(colored, code, text)


def fmt_provider(pid, p, now, colored):
    """单平台一行。规范 §5：qianfan/deepseek 没有 bars/plan；error/unset 键大量缺失。"""
    status = p.get("status")
    head = f"  {pid:<9} {fmt_status(status, colored)}"
    if status == "ok":
        parts = []
        plan = p.get("plan")
        if plan:
            parts.append(c(colored, DIM, plan))
        for bar in p.get("bars") or []:
            parts.append(fmt_bar(bar, now, colored))
        if "balance" in p:
            bal = f"{p.get('symbol', '')}{p.get('balance')}"
            if p.get("sub"):
                bal += c(colored, DIM, f"（{p['sub']}）")
            parts.append(bal)
        # available 仅 deepseek 携带（规范 §5 要点 5）；false = 账户不可用
        if p.get("available") is False:
            parts.append(c(colored, RED, "账户不可用"))
        detail = " ｜ ".join(parts) if parts else c(colored, DIM, "无数据")
        return head + "  " + detail
    if status == "error":
        return head + "  " + c(colored, RED, str(p.get("error") or "未知错误")[:120])
    if status == "unset":
        return head + "  " + c(colored, DIM, "该平台凭证未配置（控制台 ⚙ 设置面板补齐）")
    if status == "loading":
        return head + "  " + c(colored, DIM, "控制台刚启动，首轮查询未完成（可 --refresh 催一次）")
    return head + "  " + c(colored, DIM, f"未知状态: {status!r}")


# ── 主流程 ────────────────────────────────────────────────────────────
def main():
    try:  # Windows 控制台默认 GBK，中文输出兜底
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if os.name == "nt":
        os.system("")  # 让老版 cmd.exe 启用 ANSI 转义

    ap = argparse.ArgumentParser(description="额度控制台（192.168.5.35:8766）余量查询")
    ap.add_argument("--refresh", action="store_true",
                    help="POST /refresh 触发刷新（默认只 GET /result 读现成结果）")
    ap.add_argument("--provider", choices=PROVIDER_IDS,
                    help="只刷新/只显示指定平台（配 --refresh 时只刷该平台）")
    ap.add_argument("--json", dest="as_json", action="store_true", help="原样输出 JSON")
    ap.add_argument("--url", default=os.environ.get("QUOTA_CONSOLE_URL", DEFAULT_URL))
    ap.add_argument("--token", default=os.environ.get("QUOTA_CONSOLE_TOKEN", ""),
                    help="控制台设置了 refresh_server.token 时必带（也可走环境变量）")
    ap.add_argument("--timeout", type=int, default=0,
                    help=f"HTTP 超时秒数，默认 result {RESULT_TIMEOUT}s / refresh {REFRESH_TIMEOUT}s")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()

    timeout = args.timeout or (REFRESH_TIMEOUT if args.refresh else RESULT_TIMEOUT)
    path = "/refresh" if args.refresh else "/result"
    if args.refresh and args.provider:
        path += f"?provider={args.provider}"
    colored = _color_enabled(args)

    # ── 请求 ──
    try:
        raw, data = http_json(args.url, path, token=args.token or None, timeout=timeout,
                              method="POST" if args.refresh else "GET")
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(c(colored, RED, f"✗ 请求失败: {args.url}{path} → {e}"), file=sys.stderr)
        print(c(colored, DIM, "  排查（规范 §7）: 控制台没在跑（电脑 B 双击 启动额度控制台.bat）/"
                             "防火墙没放通 8766（管理员跑 开通余量刷新端口.bat）/"
                             "config 里 refresh_server.enabled 被关 / 设置了 token 未带上"), file=sys.stderr)
        return 2

    if args.as_json:
        print(raw)
        return 0

    if not isinstance(data.get("providers"), dict):
        print(c(colored, RED, f"✗ 响应结构异常，缺少 providers 节点: {raw[:200]}"), file=sys.stderr)
        return 2

    # ── 新鲜度（规范：generated_at 距今超过「轮询间隔 + 5 分钟」视为陈旧）──
    now = time.time()
    generated = data.get("generated_at") or 0
    interval = (data.get("meta") or {}).get("interval_minutes") or 60
    stale_after = (interval + STALE_GRACE_MIN) * 60
    age = now - generated
    stale = generated <= 0 or age > stale_after
    gen_str = data.get("generated_at_str") or datetime.fromtimestamp(generated).strftime("%Y-%m-%d %H:%M:%S")
    fresh_tag = (c(colored, RED, f"陈旧! 距今 {age / 60:.0f} 分钟（超过 轮询{interval}min+{STALE_GRACE_MIN}min 宽限，"
                                 f"控制台可能没在跑或处于免打扰时段）")
                 if stale else c(colored, GREEN, f"距今 {age / 60:.1f} 分钟"))

    print(f"额度控制台 {c(colored, BOLD, args.url)}  生成于 {gen_str}（{fresh_tag}）")
    if args.refresh:
        print(c(colored, DIM, f"（本次为外部显式刷新，免打扰时段也照常查询；服务端 3 秒防抖内重复调用直接回最近结果）"))

    # ── 平台明细 ──
    providers = data["providers"]
    shown = [args.provider] if args.provider else [pid for pid in PROVIDER_IDS if pid in providers]
    bad = []
    for pid in shown:
        p = providers.get(pid) or {}
        print(fmt_provider(pid, p, now, colored))
        if p.get("status") != "ok":
            bad.append(pid)

    if stale or bad:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
