import time
import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from dataclasses import dataclass, field
import httpx
from app.providers.openai_provider import OpenAIProvider, RateLimitError
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.responses_provider import ResponsesProvider
from app.providers.qianfan_search import QianfanSearchProvider
from app.gateway import search_summary
from app.core import reasoning
from app.core.models import cached_tokens_of, EmbeddingRequest, RerankRequest
from app.core.config import load_config, save_config  # re-export：旧调用方兼容
from app.core.paths import CONFIG_PATH  # 统一路径常量（项目根 config.json）
from app.core import database as db
from app.plugins.manager import plugin_center  # 插件中心：压缩等请求管线 hook 经此路由到插件
from app.core.quota_providers import provider_circuit  # 供应商余量熔断（惰性推导）

logger = logging.getLogger(__name__)


# 输入规模估算安全系数（v2.17.30）：估算器对「输入 token 数」实测低估 1.4~2 倍
# （CJK 1 字 1 token 的假设对多数上游 tokenizer 偏乐观——实测 call_metrics 里
# estimated/prompt 低至 0.51）。不放大就会让超窗请求一路打到上游才报 400：
# 白等上游往返、拖长 fallback 链、还把请求降级到 ctx 更大的模型继续烧钱。
# 1.0 = 关闭（旧口径）。config.json 的 estimate_safety_factor 可覆盖。
_EST_SAFETY_DEFAULT = 2.0


@dataclass
class ModelEntry:
    id: str
    name: str
    provider: str
    base_url: str
    api_key: str
    daily_token_limit: int = 0
    rpm_limit: int = 0
    tpm_limit: int = 0
    token_type: str = "daily"
    max_tokens: int = 0
    ttl_seconds: int = 0
    refresh_time: str = ""
    timezone: str = "Asia/Shanghai"
    context_window: int = 0
    # v2.17.30 输入规模硬上限（0=不限）：输入估算超过此值直接判 prompt_too_large 跳过本候选，
    # 让「无候选能承载」快速失败（400）而不是沿 fallback 链降级到 ctx 更大的模型继续烧钱。
    max_input_tokens: int = 0
    max_concurrency: int = 0  # 0 = unlimited (no semaphore gating)
    timeout_seconds: int | None = None  # None=系统默认120s；0=无限等待（本地非流式慢模型）；>0=指定秒数
    billing_mode: str = "token"
    is_free: bool = True
    modality: str = "text"
    gift_refund: bool = False  # 余额返还制（token_type=gift）：配额走连续余额账本而非每日清零
    gift_grant_cap: int = 5_000_000  # 每日返还上限（对应火山"每日采集额度"），超出部分不返还
    json_output: bool = False  # 支持格式输出（json）——请求带 response_format json 时只选 true 的模型
    extra_params: dict = field(default_factory=dict)  # 用户自定义参数（注入上游 payload，黑名单过滤）
    reasoning_map: dict = field(default_factory=dict)  # 统一思考档位 -> 上游请求体片段（reasoning.py 解析）
    smart_estimate: bool = False  # 问题22：智能估算超时（true=按 token 量动态计算超时，忽略手动秒数）
    no_stream_options: bool = False  # 问题21-B：本地 vllm 等不认 stream_options 时关闭注入（该流将无 usage 统计）
    # 缓存计费统计：勾选后该模型每次成功调用按小时桶记录 缓存命中/未命中/输出 token
    # （model_cache_stats），用量统计卡片出现「预估费用」入口；未勾选模型零额外写入
    cost_enabled: bool = False
    # v2.15.0 付费模型·仅闲时可用（token_type=idle_only）：高峰时段（cost_peak.windows，与
    # 缓存计费的高峰期同源共享）内不路由；构建时解析为 [(起分钟,止分钟),...]，空=全天闲时（不限制）
    # v2.15.1 高峰三维：每日高峰 windows × 每周高峰 weekdays（1=周一…7=周日，空=不限星期）
    # × 特定谷峰 exdates（MMDD 整型集合，谷峰日全天视为闲时，优先级最高）
    peak_windows: list = field(default_factory=list)
    peak_weekdays: set = field(default_factory=set)
    peak_exdates: set = field(default_factory=set)
    peak_exdates_raw: str = ""  # v2.15.2 谷峰日原始串（含区间记法），供决策日志 detail 展示
    # Headroom 选配插件（非必装）：勾选模型在接单时压缩出站 messages 省 token；判定在回退循环内，
    # 未勾选候选收原文——同池勾选/不勾选并存即天然 A/B。库未安装/总开关关闭时自动旁路（headroom_plugin.py）
    headroom: bool = False
    valve_pct: int = 100  # 使用量安全阀 k（%）：已用+预估 ≥ k×最大量限制 即跳过路由；0=停用该模型；上限 0（不限量）不生效
    # v2.12.3 搜索 AI 总结（仅 qianfan_web_search 协议生效）：目标 LLM 池名 + 自由字数（原样拼进提示词）
    summary_pool: str = ""      # "" = 不总结（返回原始结果列表，行为与旧版一致）
    summary_length: str = ""    # 自由文本，如 "500"；"" = 不加字数要求
    # 问题22 运行时校准状态（call_metrics 冷启动聚合 + 成功调用增量更新）
    throughput_ema: float | None = None   # 输出吞吐 tok/s
    avg_completion_ema: float | None = None  # 输出 token 均值
    sample_count: int = 0
    provider_id: str = ""
    proxy_url: str = ""
    expire_date: str = ""
    latency_ms: float | None = None
    cooldown_until: float = 0.0
    pool_timeout_streak: int = 0  # 问题31：连续 PoolTimeout 计数，≥3 触发重建 client（幽灵租约自愈）
    one_time_created_at: float | None = None
    rolling5h_window_start: float | None = None
    # v2.11.44 并发负载计数（运行时状态，不持久）：active=持有槽正在上游处理中，waiting=排队等槽
    active_requests: int = 0
    waiting_requests: int = 0
    semaphore: asyncio.Semaphore = field(default=None, repr=False)

    def __post_init__(self):
        if self.semaphore is None:
            # max_concurrency=0 means "unlimited". asyncio.Semaphore(0) blocks all
            # acquires, so substitute a very large permit count (effectively unlimited).
            permits = self.max_concurrency if self.max_concurrency > 0 else (1 << 31)
            self.semaphore = asyncio.Semaphore(permits)


ROLLING_5H_SECONDS = 5 * 3600


def _parse_peak_windows(raw) -> list:
    """解析高峰时段串（与前端 _parsePeakWindows 同规则）：段间 ; ，，、换行均可，
    区间符 - — ～ ~ 至 到 均可，时间 9:00/09:00/9:30 均可；起≥止=跨零点段；
    无法解析的段忽略。返回 [(起分钟, 止分钟), ...]。"""
    out = []
    for seg in str(raw or "").replace("；", ";").replace("，", ";").replace(",", ";").replace("\n", ";").split(";"):
        seg = seg.strip()
        m = re.match(r"^(\d{1,2})(?::(\d{1,2}))?\s*(?:-|—|－|~|～|→|至|到)\s*(\d{1,2})(?::(\d{1,2}))?$", seg)
        if not m:
            continue
        h1, mi1, h2, mi2 = int(m[1]), int(m[2] or 0), int(m[3]), int(m[4] or 0)
        if h1 > 23 or h2 > 23 or mi1 > 59 or mi2 > 59:
            continue
        a, b = h1 * 60 + mi1, h2 * 60 + mi2
        if a == b:
            continue  # 空段忽略
        out.append((a, b))
    return out


def _fmt_peak_windows(wins: list) -> str:
    return ";".join(f"{a // 60:02d}:{a % 60:02d}-{b // 60:02d}:{b % 60:02d}" for a, b in wins)


def _in_peak_windows(minute: int, wins: list) -> bool:
    """分钟数是否落在任一高峰段内（跨零点段 a>=b 按 a..24:00∪0:00..b 判定）"""
    return any((a < b and a <= minute < b) or (a >= b and (minute >= a or minute < b)) for a, b in wins)


def _parse_peak_weekdays(raw) -> set:
    """每周高峰：从串中取 1-7 的数字（1=周一…7=周日），其余字符忽略；空集=不限星期"""
    return {int(c) for c in str(raw or "") if c.isdigit() and 1 <= int(c) <= 7}


def _parse_peak_exdates(raw) -> set:
    """特定谷峰日：MMDD 四位，或 MMDD-MMDD 区间（v2.15.2，如 1001-1007 含首尾；起>止=跨年经元旦），
    段间 ; ，，空白均可；区间端点按真实日历校验（闰年 2/29 支持），非法段忽略。
    返回展开后的 {MMDD 整型} 集合。"""
    out = set()
    for seg in re.split(r"[;；,，\s]+", str(raw or "")):
        seg = seg.strip()
        m = re.fullmatch(r"(\d{4})\s*(?:-|—|－|~|～|至|到)\s*(\d{4})", seg)
        if m:
            try:
                d0 = datetime(2000, int(m[1][:2]), int(m[1][2:]))   # 闰年锚点：支持 0229
                d1 = datetime(2000, int(m[2][:2]), int(m[2][2:]))
            except ValueError:
                continue
            if d0 <= d1:                    # 常规区间：含首尾逐日展开
                while d0 <= d1:
                    out.add(d0.month * 100 + d0.day)
                    d0 += timedelta(days=1)
            else:                           # 跨年区间：起 → 年末，年初 → 止
                eoy = datetime(2000, 12, 31)
                while d0 <= eoy:
                    out.add(d0.month * 100 + d0.day)
                    d0 += timedelta(days=1)
                d0 = datetime(2000, 1, 1)
                while d0 <= d1:
                    out.add(d0.month * 100 + d0.day)
                    d0 += timedelta(days=1)
            continue
        if re.fullmatch(r"\d{4}", seg):
            mm, dd = int(seg[:2]), int(seg[2:])
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                out.add(mm * 100 + dd)
    return out

# 配额预检缓存秒数（问题19）：预检结果短缓存，避免每个候选模型每次选择都串行打 sqlite；
# 该模型的每次调用计费后（log_request 处）立即失效，保证自身计数新鲜
QUOTA_CACHE_TTL = 5.0

# 供应商余量熔断判定缓存秒数：与配额预检同陈旧度，熔断经 provider 级 TTL 缓存减少快照重推
PROVIDER_CIRCUIT_TTL = 5.0


class ContextOverflowPassThrough(Exception):
    """上游 400 上下文超限：请求过大、与模型健康无关——不冷却；
    整池无候选可容纳时携带上游 400 原文抛出，由 main.py 原样透传给客户端（与直连行为一致）。"""
    def __init__(self, status_code: int, body: str):
        self.status_code = status_code
        self.body = body
        super().__init__(f"upstream 400 context overflow: {body[:200]}")


def _is_context_overflow_error(e: Exception) -> bool:
    """判定上游错误是否为上下文超限类 400（sglang/vllm/openai 等常见报错文案）"""
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    if status != 400:
        return False
    text = str(e)
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            text += " " + (resp.text or "")
        except Exception:
            pass
    low = text.lower()
    return ("context length" in low or "maximum context" in low
            or "token count exceeds" in low or "longer than the model" in low)


def _is_request_defect_error(e: Exception) -> bool:
    """问题30（v2.12.3）：判定 400 是否为确定性请求缺陷（图片不合法/参数错误）。

    此类请求换池内任何上游模型都会被拒（如 DashScope 对 <10×10 图片返回
    InternalError.Algo.InvalidParameter），冷却+切换只会让同一坏请求整池串行重演，
    应不冷却、不切换，直接把 400 原样透传给客户端。"""
    text = str(e).lower()
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            text += " " + (resp.text or "").lower()
        except Exception:
            pass
    return any(k in text for k in ("invalidparameter", "invalid_parameter", "invalid_request_error",
                                   "must be larger than 10", "invalid image", "broken image stream"))


def _is_image_unsupported_error(e: Exception) -> bool:
    """判定 400 是否为上游不支持该图片格式（书生 "inline image type is not supported: image/jpg"、
    Anthropic "image media type ... is not supported" 同类）。

    与请求缺陷不同：请求本身合法，差别在上游能力——宽松上游/兜底池可能接受同一张图。
    应不冷却、换下一候选直至兜底池，整链失败才透传原文。须在 _is_request_defect_error
    之前判定（此类报错体同含 invalid_request_error，会被缺陷分类先截胡）。"""
    text = str(e).lower()
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            text += " " + (resp.text or "").lower()
        except Exception:
            pass
    return "image" in text and "not supported" in text


def _upstream_error_body(e: Exception) -> str:
    """取上游错误响应体原文；取不到时退化为异常消息"""
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            t = resp.text or ""
            if t:
                return t
        except Exception:
            pass
    return str(e)


# load_config / save_config 已迁至 app.core.config（横切能力与业务解耦），此处 import 后 re-export


class ModelPool:
    def __init__(self):
        self.config = load_config()
        self.registry: dict[str, ModelEntry] = {}
        self.by_name: dict[str, list[ModelEntry]] = {}
        self.pools: dict[str, dict] = {}
        self.providers: dict[str, dict] = {}
        self.providers_cache: dict[str, object] = {}
        # Single-model override: pool_name -> model_id. When set, only that model is used.
        self.single_override: dict[str, str] = {}
        # 负载均衡（round-robin）：pool_name -> 下一次起始下标
        self.round_robin: dict[str, int] = {}
        # 配额预检缓存：model_id -> (expires_at, ok, reason, detail, snap)
        # snap = {"used","limit"(,"balance")}：该分支已用/上限快照，供安全阀在缓存外逐请求判定（est 因请求而异，不入缓存键）
        self._quota_cache: dict[str, tuple[float, bool, str, dict | None, dict | None]] = {}
        # 供应商余量熔断缓存：provider_id -> (expires_at, circuit|None)
        self._pcircuit_cache: dict[str, tuple[float, dict | None]] = {}
        self._load()

    def _load(self):
        for p in self.config.get("providers", []):
            self.providers[p["id"]] = {
                "id": p["id"],
                "name": p.get("name", p["id"]),
                "protocol": p.get("protocol", "openai"),
                "base_url": p.get("base_url", ""),
                "api_key": p.get("api_key", ""),
                "proxy_url": p.get("proxy_url", ""),
            }

        for m in self.config.get("models", []):
            pid = m.get("provider_id", "")
            prov = self.providers.get(pid)
            if prov:
                protocol = prov["protocol"]
                base_url = prov["base_url"]
                api_key = prov["api_key"]
                proxy_url = prov.get("proxy_url", "") or m.get("proxy_url", "")
            else:
                protocol = m.get("provider", "openai")
                base_url = m.get("base_url", "")
                api_key = m.get("api_key", "")
                proxy_url = m.get("proxy_url", "")
            try:
                valve_pct = max(0, min(100, int(m.get("valve_pct", 100))))
            except (TypeError, ValueError):
                valve_pct = 100
            entry = ModelEntry(
                id=m["id"],
                name=m["name"],
                provider=protocol,
                base_url=base_url,
                api_key=api_key,
                daily_token_limit=m.get("daily_token_limit", 0),
                rpm_limit=m.get("rpm_limit", 0),
                tpm_limit=m.get("tpm_limit", 0),
                token_type=m.get("token_type", "daily"),
                max_tokens=m.get("max_tokens", 0),
                ttl_seconds=m.get("ttl_seconds", 0),
                refresh_time=m.get("refresh_time", ""),
                timezone="Asia/Shanghai",
                context_window=m.get("context_window", 0),
                max_input_tokens=int(m.get("max_input_tokens", 0) or 0),
                max_concurrency=m.get("max_concurrency", 0),
                timeout_seconds=(None if m.get("timeout_seconds") in (None, "") else int(m["timeout_seconds"])),
                billing_mode=m.get("billing_mode", "token"),
                is_free=m.get("is_free", True),
                modality=m.get("modality", "text"),
                gift_refund=(m.get("token_type") == "gift"),
                gift_grant_cap=int(m.get("gift_grant_cap", 0) or 0) or 5_000_000,
                json_output=bool(m.get("json_output", False)),
                extra_params=(m.get("extra_params") or {}),
                reasoning_map=(m.get("reasoning_map") or {}),
                smart_estimate=bool(m.get("smart_estimate", False)),
                no_stream_options=bool(m.get("no_stream_options", False)),
                cost_enabled=bool(m.get("cost_enabled", False)),
                peak_windows=_parse_peak_windows((m.get("cost_peak") or {}).get("windows", "")),
                peak_weekdays=_parse_peak_weekdays((m.get("cost_peak") or {}).get("weekdays", "")),
                peak_exdates=_parse_peak_exdates((m.get("cost_peak") or {}).get("exdates", "")),
                peak_exdates_raw=str((m.get("cost_peak") or {}).get("exdates", "") or ""),
                headroom=bool(m.get("headroom", False)),
                valve_pct=valve_pct,
                summary_pool=(m.get("summary_pool") or "").strip(),
                summary_length=str(m.get("summary_length") or "").strip(),
                provider_id=pid,
                proxy_url=proxy_url,
                expire_date=m.get("expire_date", ""),
            )
            self.registry[entry.id] = entry
            self.by_name.setdefault(entry.name, []).append(entry)

        for pool_name, pool_cfg in self.config.get("pools", {}).items():
            self.pools[pool_name] = {
                "model_ids": pool_cfg.get("model_ids", []),
                "auto_order": bool(pool_cfg.get("auto_order", False)),
                "fallback_pool": pool_cfg.get("fallback_pool"),
                "strategy": pool_cfg.get("strategy", "sequential"),
                "slow_latency_threshold": int(pool_cfg.get("slow_latency_threshold", 3000)),
                "load_balance": pool_cfg.get("load_balance", False),
                "owner_key_id": pool_cfg.get("owner_key_id"),
                # v2.13.3 Switch 切换：开启后该池可被 POST /{池名} + switch=local|net 定向调用
                # （local=池内 token_type 为 local 的本地模型，net=其余云端模型）
                "switch_enabled": bool(pool_cfg.get("switch_enabled", False)),
            }

        # Auto-create 兜底池 (fallback pool): empty by default, user manually adds models.
        # Migrate legacy __fallback__ to 兜底池 if present.
        legacy_pool = self.pools.pop("__fallback__", None)
        if "兜底池" not in self.pools:
            self.pools["兜底池"] = {
                "model_ids": (legacy_pool or {}).get("model_ids", []),
                "auto_order": (legacy_pool or {}).get("auto_order", False),
                "fallback_pool": None,
                "strategy": (legacy_pool or {}).get("strategy", "sequential"),
                "slow_latency_threshold": int((legacy_pool or {}).get("slow_latency_threshold", 3000)),
                "load_balance": (legacy_pool or {}).get("load_balance", False),
            }
            # Persist the migration so config.json stays in sync
            if "pools" in self.config:
                self.config["pools"].pop("__fallback__", None)
                self.config["pools"]["兜底池"] = self.pools["兜底池"]
                save_config(self.config)

        # Migrate stale fallback_pool references from legacy __fallback__ to 兜底池,
        # and repair any fallback_pool that points to a missing pool. Ensure the
        # auto pool always falls back to an existing pool (prefer 兜底池).
        migrated = False
        for pname, pcfg in self.pools.items():
            fb = pcfg.get("fallback_pool")
            if fb == "__fallback__":
                pcfg["fallback_pool"] = "兜底池"
                migrated = True
            elif fb and fb not in self.pools:
                pcfg["fallback_pool"] = "兜底池" if "兜底池" in self.pools else None
                migrated = True
        if "auto" in self.pools:
            fb = self.pools["auto"].get("fallback_pool")
            if not fb or fb not in self.pools:
                self.pools["auto"]["fallback_pool"] = "兜底池" if "兜底池" in self.pools else None
                migrated = True
        if migrated:
            # Mirror the fix into config and persist so it survives restarts
            for pname, pcfg in self.config.get("pools", {}).items():
                inmem = self.pools.get(pname)
                if inmem and pcfg.get("fallback_pool") != inmem["fallback_pool"]:
                    pcfg["fallback_pool"] = inmem["fallback_pool"]
            save_config(self.config)

        # Restore single_override from config so it survives reloads
        self.single_override = {
            k: v for k, v in self.config.get("single_override", {}).items()
            if k in self.pools and v in self.registry
        }

    # ── single_override persistence ────────────────────────────────────────────

    def _persist_single_override(self):
        """Write current single_override to config.json so it survives reloads."""
        try:
            config = load_config()
        except Exception:
            config = self.config
        config["single_override"] = dict(self.single_override)
        save_config(config)
        self.config = config

    def set_single_override(self, pool_name: str, model_id: str):
        self.single_override[pool_name] = model_id
        self._persist_single_override()

    def clear_single_override(self, pool_name: str):
        cleared = self.single_override.pop(pool_name, None)
        self._persist_single_override()
        return cleared

    def reload(self):
        old_latency = {mid: e.latency_ms for mid, e in self.registry.items()}
        # 旧 provider 的 httpx 连接池后台关闭（v2.11.42）：此前 clear() 直接丢弃，
        # 连接要等 GC 才释放，每次热加载泄漏一轮连接池
        old_providers = list(self.providers_cache.values())
        self.providers_cache.clear()
        if old_providers:
            try:
                asyncio.get_running_loop().create_task(self._aclose_providers(old_providers))
            except RuntimeError:
                pass  # 无运行中事件循环（极端调用场景）：退回 GC 回收，不影响正确性
        self._quota_cache.clear()
        self._pcircuit_cache.clear()
        self.config = load_config()
        self.registry.clear()
        self.by_name.clear()
        self.pools.clear()
        self.providers.clear()
        self._load()
        for mid, e in self.registry.items():
            if mid in old_latency:
                e.latency_ms = old_latency[mid]

    @staticmethod
    async def _aclose_providers(providers):
        for p in providers:
            try:
                await p.close()
            except Exception:
                pass

    def _get_provider(self, entry: ModelEntry):
        if entry.id not in self.providers_cache:
            self.providers_cache[entry.id] = self._build_provider(entry)
        return self.providers_cache[entry.id]

    @staticmethod
    def _build_provider(entry: ModelEntry):
        """按模型条目构建上游 provider（_get_provider 与问题31 自愈重建共用）。"""
        if entry.provider == "anthropic":
            return AnthropicProvider(entry.base_url, entry.api_key, entry.proxy_url,
                                     timeout_seconds=entry.timeout_seconds)
        if entry.provider == "openai_responses":
            return ResponsesProvider(entry.base_url, entry.api_key, entry.proxy_url,
                                     timeout_seconds=entry.timeout_seconds)
        if entry.provider == "qianfan_search":
            return QianfanSearchProvider(entry.base_url, entry.api_key, entry.proxy_url,
                                         timeout_seconds=entry.timeout_seconds,
                                         extra_params=entry.extra_params)
        if entry.provider == "qianfan_web_search":
            return QianfanSearchProvider(entry.base_url, entry.api_key, entry.proxy_url,
                                         timeout_seconds=entry.timeout_seconds,
                                         extra_params=entry.extra_params, variant="web_search")
        return OpenAIProvider(entry.base_url, entry.api_key, entry.proxy_url,
                              timeout_seconds=entry.timeout_seconds)

    async def _note_pool_timeout(self, entry: ModelEntry):
        """问题31（v2.12.3）自愈熔断：连续 PoolTimeout ≥3 → 重建该模型的 httpx client。

        连接池账本被幽灵租约占满时（流式响应弃置不归还，物理 socket 早已消失而
        httpcore 仍视为全部在租），等待只会每个请求空耗满 pool 超时，唯一出路是
        丢弃旧 client。成功不清零：堵死态下每个请求都会 PoolTimeout，阈值数秒内
        必达；部分占用态偶尔多重建一次亦无害（aclose 只影响在途的已损坏连接）。"""
        entry.pool_timeout_streak += 1
        if entry.pool_timeout_streak < 3:
            return
        entry.pool_timeout_streak = 0
        old = self.providers_cache.pop(entry.id, None)
        await self._aclose_providers([old] if old is not None else [])
        self.providers_cache[entry.id] = self._build_provider(entry)
        logger.warning(f"[连接池自愈] model={entry.id} 连续3次PoolTimeout，已重建上游 client 清理幽灵租约")

    async def close_all(self):
        for p in self.providers_cache.values():
            await p.close()

    @staticmethod
    def _estimate_text_tokens(text: str) -> int:
        """按字符类型估算 token：CJK 字符约 1 字 = 1 token（GLM 等国产模型 tokenizer 实测），
        ASCII/拉丁约 4 字符 = 1 token。旧的 len//3 公式对中文低估约 3 倍，
        导致超长请求通过预检打到上游才报 400。"""
        if not text:
            return 0
        cjk = 0
        other = 0
        for ch in text:
            # CJK 统一表意文字/扩展、假名、谚文、全角标点等（> U+2E7F）按 1 字 1 token
            if ord(ch) > 0x2E7F:
                cjk += 1
            else:
                other += 1
        return cjk + (other + 3) // 4 + 1

    def _estimate_input_tokens(self, req) -> int:
        """仅估算输入（提示词+图片折算），不含 max_tokens——问题22/23 的估算基线。

        按请求实例缓存：同一请求在 fallback/动态超时/决策日志等多处复用，避免大请求重复全文扫描。
        """
        cached = getattr(req, "_est_input_cache", None)
        if cached is not None:
            return cached
        total = 0
        for m in getattr(req, "messages", None) or []:
            content = m.content
            if isinstance(content, str):
                total += self._estimate_text_tokens(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            total += self._estimate_text_tokens(part.get("text", ""))
                        elif part.get("type") in ("image_url", "image"):
                            total += 300
        try:
            object.__setattr__(req, "_est_input_cache", total)
        except Exception:
            pass
        return total

    def _estimate_tokens(self, req) -> int:
        """窗口预检用保守估算 = 输入 + max_tokens 全额（est_window，防超窗，保持现状）。"""
        total = self._estimate_input_tokens(req)
        if req.max_tokens:
            total += req.max_tokens
        return total

    def _estimate_effective(self, entry: ModelEntry, req) -> int:
        """问题22：显示/预估用有效估算（est_effective）= 输入 + 该模型历史平均输出（EMA）。

        样本不足 10 条（未校准）时退回保守窗口估算。仅用于决策日志展示（问题23 配额预检已于
        v2.10.10 回退为 used >= limit 旧口径），消除客户端大 max_tokens（如 64k）导致的估算虚高。
        """
        est_input = self._estimate_input_tokens(req)
        if entry.sample_count >= 10 and entry.avg_completion_ema:
            return est_input + int(entry.avg_completion_ema)
        return est_input + (getattr(req, "max_tokens", 0) or 0)

    def _has_images(self, req) -> bool:
        # 结果缓存到请求实例：main._chat_handler 与 fallback 循环会各调一次，
        # 多模态请求避免重复遍历全部 content 块（同 _est_input_cache 模式）
        cached = getattr(req, "_has_images_cache", None)
        if cached is not None:
            return cached
        result = False
        for m in getattr(req, "messages", None) or []:
            content = m.content
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in ("image_url", "image"):
                        result = True
                        break
            if result:
                break
        try:
            req._has_images_cache = result
        except Exception:
            pass
        return result

    async def _quota_check(self, entry: ModelEntry, now: float) -> tuple[bool, str, dict | None, dict | None]:
        """配额与限速预检（读 sqlite 的部分，由 _check_available 短缓存包装）。
        返回 (ok, reason, detail, snap)。口径：已用 used >= limit 拒绝（v2.10.10 旧口径保留）；
        另携 snap={"used","limit"(,"balance")} 快照，供 _check_available 在缓存外做安全阀判定
        （v2.11.44：已用+预估 ≥ k×最大量限制 → 跳过，k=valve_pct%，100% 同样启用）。"""
        snap = None
        if entry.token_type == "one_time":
            state = await db.get_one_time_state(entry.id)
            if state is None:
                await db.init_one_time(entry.id)
                state = {"used_tokens": 0, "created_at": now, "expired": 0}
            entry.one_time_created_at = state["created_at"]  # cache for _time_to_expiry
            if state["expired"]:
                return False, "one_time_expired", {"reason_detail": "已标记过期"}, None
            if entry.expire_date:
                try:
                    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
                    if today > datetime.strptime(entry.expire_date, "%Y-%m-%d").date():
                        await db.expire_one_time(entry.id)
                        return False, "one_time_expired", {"reason_detail": f"过期日期 {entry.expire_date} 已过"}, None
                except ValueError:
                    pass
            if entry.ttl_seconds > 0 and (now - state["created_at"]) > entry.ttl_seconds:
                await db.expire_one_time(entry.id)
                age = int(now - state["created_at"])
                return False, "one_time_expired", {
                    "reason_detail": "TTL 已过",
                    "age_sec": age,
                    "ttl_sec": entry.ttl_seconds,
                }, None
            if entry.max_tokens > 0 and state["used_tokens"] >= entry.max_tokens:
                await db.expire_one_time(entry.id)
                return False, "one_time_expired", {
                    "reason_detail": "用量触顶",
                    "used": state["used_tokens"],
                    "limit": entry.max_tokens,
                }, None
            snap = {"used": state["used_tokens"], "limit": entry.max_tokens}
        elif entry.token_type == "rolling_5h":
            state = await db.get_5h_state(entry.id)
            r_used = 0
            if state is not None and (now - state["window_start"]) < ROLLING_5H_SECONDS:
                entry.rolling5h_window_start = state["window_start"]
                r_used = state["used_amount"]
                if entry.daily_token_limit > 0 and state["used_amount"] >= entry.daily_token_limit:
                    remaining = int(ROLLING_5H_SECONDS - (now - state["window_start"]))
                    return False, "quota_exhausted", {
                        "used": state["used_amount"],
                        "limit": entry.daily_token_limit,
                        "window_remaining_sec": remaining,
                    }, None
            else:
                entry.rolling5h_window_start = None
            snap = {"used": r_used, "limit": entry.daily_token_limit}
        elif entry.token_type == "gift" and entry.daily_token_limit > 0:
            # 余额返还制预检（v2.11.28）：可用量 = 账本余额（若现在停用的剩余量，逐日按
            # min(昨日用量, 返还上限) 补账、实时扣减）。余额 ≤ 0 即拒绝——直到 refresh_time
            # 补账恢复；用户设置上限 = 今天最多用多少，同样拒绝。
            # 注意：不能用 window_start（跨天后是旧窗口的池，会放行已耗尽模型）。
            balance = await db.get_gift_balance(entry.id, entry.daily_token_limit, entry.refresh_time, entry.gift_grant_cap)
            if balance <= 0:
                return False, "quota_exhausted", {
                    "gift_balance": 0,
                    "limit": entry.daily_token_limit,
                    "reason_detail": "赠还余额已耗尽（补账时刻恢复）",
                }, None
            used = int((await db.get_model_daily_stats(entry.id)).get("total_tokens", 0) or 0)
            if used >= entry.daily_token_limit:
                return False, "quota_exhausted", {
                    "used": used,
                    "limit": entry.daily_token_limit,
                    "reason_detail": "今日消耗达用户设置上限",
                }, None
            # 安全阀分母与统计卡片同源：min(当前可用总额池, 用户上限)；池=昨日剩余+(今日已补，过到账时刻才计)
            state = await db.get_gift_state(entry.id) or {}
            y_left = int(state.get("yesterday_leftover", 0) or 0)
            g_amt = int(state.get("last_grant_amount", 0) or 0)
            try:
                gh, gm = (int(x) for x in (entry.refresh_time or "00:00").split(":"))
            except ValueError:
                gh, gm = 0, 0
            grant_dt = datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=gh, minute=gm, second=0, microsecond=0)
            pool_now = y_left + (g_amt if datetime.now(ZoneInfo("Asia/Shanghai")) >= grant_dt else 0)
            snap = {"used": used, "limit": min(pool_now, entry.daily_token_limit), "balance": balance}
        elif entry.token_type == "local":
            # 本地模型（LAN 自建推理，如局域网千问）：不计费、不限量，仅记录用量。
            # 预检永不拒绝；usage 照常写入 daily 账本（token_usage/model_daily_stats 照记）；
            # snap.limit=0 令安全阀自动不生效（_check_available 仅在 limit>0 时启用阀门）。
            used = await db.get_daily_usage(entry.id)
            snap = {"used": used, "limit": 0}
        elif entry.daily_token_limit > 0:
            used = await db.get_daily_usage(entry.id)
            if used >= entry.daily_token_limit:
                return False, "quota_exhausted", {
                    "used": used,
                    "limit": entry.daily_token_limit,
                }, None
            snap = {"used": used, "limit": entry.daily_token_limit}


        if entry.rpm_limit > 0:
            rpm = db.get_rpm(entry.id)
            if rpm >= entry.rpm_limit:
                return False, "rpm_limited", {"current": rpm, "limit": entry.rpm_limit}, None

        if entry.tpm_limit > 0:
            tpm = db.get_tpm(entry.id)
            if tpm >= entry.tpm_limit:
                return False, "tpm_limited", {"current": tpm, "limit": entry.tpm_limit}, None

        return True, "ok", None, snap

    def _est_safety_factor(self) -> float:
        """输入规模估算安全系数：config.json → estimate_safety_factor，默认 _EST_SAFETY_DEFAULT。

        1.0 = 关闭（旧口径：估算值直接与 context_window 比较）。
        """
        try:
            v = float(self.config.get("estimate_safety_factor", _EST_SAFETY_DEFAULT) or 0)
        except (TypeError, ValueError, AttributeError):
            v = _EST_SAFETY_DEFAULT
        return v if v > 0 else 1.0

    def _invalidate_quota_cache(self, model_id: str):
        """该模型发生计费/调用后调用：使配额预检缓存立即失效，保证下一次预检读到最新用量"""
        self._quota_cache.pop(model_id, None)

    async def _check_available(self, entry: ModelEntry, estimated_tokens: int = 0, has_images: bool = False,
                               required_modality: str | None = None, required_json_output: bool = False,
                               est_input: int = 0) -> tuple[bool, str, dict | None]:
        """返回 (ok, reason, detail)。detail 用于调用记录展示具体数值（已用/上限、冷却剩余秒等）。
        required_modality：要求特定模态（如 "embedding"/"rerank"）时，不匹配的模型一律排除；
                        None 表示普通 chat/通用调用（此时 embedding/rerank 模型也应被排除）。
        required_json_output：请求要求 json 输出时，仅 json_output=True 的模型可用。
        estimated_tokens：窗口保守估算（含 max_tokens），仅用于上下文窗口门槛。
        est_input：仅输入估算（问题22/23 基线），供安全阀预检用——v2.11.44 起配额预检恢复计入
                  本次预估（问题23 以安全阀形式复活：已用+预估 ≥ k×最大量限制 → 跳过，k=100% 同样启用；
                  预估输出用 EMA 校准×1.1，未校准回退仅输入，避免 max_tokens 虚高误杀——v2.10.6 教训）。"""
        now = time.time()
        detail = None

        # v2.15.0/1 付费模型·仅闲时可用（token_type=idle_only）：高峰期内不路由。
        # 高峰取自 cost_peak（与缓存计费同源共享）：高峰 = 每周高峰日（weekdays，空=每天）
        # ∩ 每日高峰时段（windows，空=当天全天）− 特定谷峰日（exdates，谷峰日全天闲时、优先级最高）。
        # 仅配置谷峰日不构成任何高峰。纯时钟计算，放在配额缓存之外逐请求判定。
        if entry.token_type == "idle_only" and (entry.peak_windows or entry.peak_weekdays):
            bj = datetime.now(ZoneInfo("Asia/Shanghai"))
            if (bj.month * 100 + bj.day) not in entry.peak_exdates:
                day_ok = (not entry.peak_weekdays) or (bj.isoweekday() in entry.peak_weekdays)
                hour_ok = (not entry.peak_windows) or _in_peak_windows(bj.hour * 60 + bj.minute, entry.peak_windows)
                if day_ok and hour_ok:
                    wd_label = "".join(str(d) for d in sorted(entry.peak_weekdays))
                    # 谷峰日优先展示原始串（保留区间记法），无原始串时退回展开集
                    ex_label = entry.peak_exdates_raw or ";".join(f"{d // 100:02d}{d % 100:02d}" for d in sorted(entry.peak_exdates))
                    parts = []
                    if entry.peak_windows:
                        parts.append("每日 " + _fmt_peak_windows(entry.peak_windows))
                    if wd_label:
                        parts.append("周" + wd_label)
                    if ex_label:
                        parts.append("谷峰 " + ex_label)
                    return False, "peak_blocked", {
                        "peak_windows": _fmt_peak_windows(entry.peak_windows) if entry.peak_windows else "",
                        "peak_weekdays": wd_label,
                        "peak_exdates": ex_label,
                        "reason_detail": "高峰时段（" + "；".join(parts) + "，北京时间）内不路由，仅闲时可用",
                    }

        # 供应商余量熔断：余量工位查得该供应商耗尽（bars 任一条 100% 且未到 reset_at /
        # 余额≤0）→ fail-close 整体跳过，reset_at 到期或下次刷新回升自动恢复。
        # 判定经 provider 级 TTL 缓存（与配额预检同陈旧度），放在配额预检之前——被熔断的候选
        # 不必再跑每候选 1-4 次的串行 sqlite 预检；内联 api_key 模型（无 provider_id）不参与熔断。
        if entry.provider_id:
            pc = self._pcircuit_cache.get(entry.provider_id)
            if pc and pc[0] > now:
                circ = pc[1]
            else:
                circ = await provider_circuit(entry.provider_id)
                self._pcircuit_cache[entry.provider_id] = (now + PROVIDER_CIRCUIT_TTL, circ)
            if circ:
                return False, "provider_quota_exhausted", {
                    "reset_at": int(circ["reset_at"]) if circ["reset_at"] else None,
                    "remaining_sec": int(circ["reset_at"] - now) if circ["reset_at"] else None,
                    "binding": circ["binding"], "bar": circ["bar"],
                    "reason_detail": circ["detail"],
                }

        # 配额/限速预检（问题19）：这部分需读 sqlite（每候选 1-4 次串行查询），
        # 结果短缓存 QUOTA_CACHE_TTL 秒；该模型每次调用计费后立即失效，自身计数保持新鲜
        cached = self._quota_cache.get(entry.id)
        if cached and cached[0] > now:
            quota_ok, quota_reason, quota_detail, quota_snap = cached[1], cached[2], cached[3], cached[4]
        else:
            quota_ok, quota_reason, quota_detail, quota_snap = await self._quota_check(entry, now)
            self._quota_cache[entry.id] = (now + QUOTA_CACHE_TTL, quota_ok, quota_reason, quota_detail, quota_snap)
        if not quota_ok:
            return False, quota_reason, quota_detail

        # 安全阀（v2.11.44）：已用+预估 ≥ k×最大量限制 → 跳过路由。判定依赖本次请求的 est
        # （因请求而异），故放在缓存之外逐请求计算；快照 used/limit 随缓存至多陈旧 QUOTA_CACHE_TTL 秒，
        # 与既有配额预检同一边界。上限 0（不限量）不生效；按次计费预估记 1 次（单位对齐）。
        if quota_snap and quota_snap.get("limit", 0) > 0:
            await self._hydrate_metrics(entry)
            if entry.billing_mode == "request":
                est_valve = 1
            elif entry.sample_count >= 10 and entry.avg_completion_ema:
                est_valve = est_input + int(entry.avg_completion_ema * 1.1)  # 1.1 保底系数
            else:
                est_valve = est_input  # 未校准（样本<10）回退仅输入，防 max_tokens 虚高误杀
            used = int(quota_snap.get("used", 0) or 0)
            limit = int(quota_snap["limit"])
            if (used + est_valve) * 100 >= limit * entry.valve_pct:
                return False, "valve_exceeded", {
                    "used": used,
                    "estimated": est_valve,
                    "limit": limit,
                    "valve_pct": entry.valve_pct,
                    "effective_limit": limit * entry.valve_pct // 100,
                    "reason_detail": "安全阀：已用+预估达到 k×最大量限制，跳过路由",
                }

        if has_images and entry.modality != "vision":
            return False, "no_vision", {"modality": entry.modality}

        # 模态双向硬门槛：chat 调用（required_modality=None）排除 embedding/rerank 模型；
        # embedding/rerank/专用调用要求特定模态时排除不匹配的。anthropic provider 无 embedding/rerank 端点也在此拦截。
        if required_modality is not None:
            if entry.modality != required_modality:
                return False, "wrong_modality", {"required": required_modality, "got": entry.modality}
            if entry.provider == "anthropic":
                return False, "wrong_modality", {"required": required_modality, "got": f"{entry.modality}（anthropic 协议无此端点）"}
        else:
            if entry.modality in ("embedding", "rerank"):
                return False, "wrong_modality", {"required": "chat", "got": entry.modality}

        # json 输出硬门槛：请求带 response_format json 时只允许 json_output=True 模型
        if required_json_output and not entry.json_output:
            return False, "no_json_output", {"modality": entry.modality, "json_output": entry.json_output}

        if entry.cooldown_until > now:
            remaining = int(entry.cooldown_until - now)
            return False, "cooldown", {"remaining_sec": remaining}

        # v2.17.30 输入规模硬上限（模型级 max_input_tokens，0=不限）：显式拒绝超大输入，
        # 避免请求沿 fallback 链一路降级到 ctx 更大的模型继续烧钱。未配置时行为与旧版完全一致。
        if entry.max_input_tokens > 0 and est_input > entry.max_input_tokens:
            return False, "prompt_too_large", {
                "estimated": est_input,
                "limit": entry.max_input_tokens,
            }

        # 上下文窗口门槛：估算器实测低估 1.4~2 倍，不放大就会让超窗请求打到上游才报 400。
        # 只对「输入」放大——max_tokens 是客户端声明的输出上限（已知值），不该再放大。
        out_cap = max(0, estimated_tokens - est_input)
        eff_win = int(est_input * self._est_safety_factor()) + out_cap
        if entry.context_window > 0 and eff_win > entry.context_window:
            return False, "context_exceeded", {
                "estimated": estimated_tokens,
                "window": entry.context_window,
                "eff_estimated": eff_win,
            }

        return True, "ok", None

    # Untested models get a moderate default so they still participate in
    # auto-order selection instead of being pushed to infinity.
    _UNTESTED_LATENCY = 1500.0

    def _unit_latency(self, kind: str, val, visiting: set, threshold: int = 3000) -> float:
        if kind == "model":
            lat = val.latency_ms
            if lat is None:
                return self._UNTESTED_LATENCY
            # Hard deprioritize slow models (> threshold) so the next model is preferred.
            if threshold > 0 and lat > threshold:
                return float("inf")
            return lat
        name = val
        if name in visiting:
            return float("inf")
        meta = self.pools.get(name) or {}
        sub_threshold = int(meta.get("slow_latency_threshold", 3000))
        best = float("inf")
        for raw in meta.get("model_ids", []):
            if raw.startswith("pool:"):
                best = min(best, self._unit_latency("pool", raw[5:], visiting | {name}, sub_threshold))
            elif raw in self.registry:
                best = min(best, self._unit_latency("model", self.registry[raw], visiting, sub_threshold))
        return best

    def _time_to_expiry(self, entry: ModelEntry) -> float:
        """Seconds until this model's quota is lost. Lower = more urgent (use it first).
        inf = no meaningful expiry."""
        now = time.time()
        if entry.token_type == "one_time":
            if entry.expire_date:
                try:
                    exp = datetime.strptime(entry.expire_date, "%Y-%m-%d").replace(
                        hour=23, minute=59, second=59, tzinfo=ZoneInfo("Asia/Shanghai")
                    )
                    return max(0.0, exp.timestamp() - now)
                except ValueError:
                    pass
            if entry.ttl_seconds > 0:
                if entry.one_time_created_at is not None:
                    return max(0.0, entry.one_time_created_at + entry.ttl_seconds - now)
                return float(entry.ttl_seconds)  # not started yet — treat full TTL as remaining
            return float("inf")
        if entry.token_type == "rolling_5h":
            if entry.rolling5h_window_start is not None:
                return max(0.0, entry.rolling5h_window_start + ROLLING_5H_SECONDS - now)
            return float(ROLLING_5H_SECONDS)
        # daily model: quota is lost at the next refresh
        if entry.refresh_time and entry.daily_token_limit > 0:
            try:
                h, m = map(int, entry.refresh_time.split(":"))
                now_dt = datetime.now(ZoneInfo("Asia/Shanghai"))
                refresh = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
                if refresh <= now_dt:
                    refresh += timedelta(days=1)
                return (refresh - now_dt).total_seconds()
            except (ValueError, IndexError):
                pass
        return float("inf")

    def _auto_order_key(self, kind: str, val, visiting: set, threshold: int = 3000):
        """Sort key for auto_order: (time-to-expiry, latency). Lower = chosen first.
        Prefers models whose quota is about to be lost, then faster ones.
        Untested models get a moderate default latency so they still participate."""
        if kind == "model":
            lat = val.latency_ms
            if lat is None:
                lat = self._UNTESTED_LATENCY
            elif threshold > 0 and lat > threshold:
                lat = float("inf")
            return (self._time_to_expiry(val), lat)
        name = val
        if name in visiting:
            return (float("inf"), float("inf"))
        meta = self.pools.get(name) or {}
        sub_threshold = int(meta.get("slow_latency_threshold", 3000))
        best = (float("inf"), float("inf"))
        for raw in meta.get("model_ids", []):
            if raw.startswith("pool:"):
                child = self._auto_order_key("pool", raw[5:], visiting | {name}, sub_threshold)
            elif raw in self.registry:
                child = self._auto_order_key("model", self.registry[raw], visiting, sub_threshold)
            else:
                continue
            if child < best:
                best = child
        return best

    def _collect_pool_models(self, pool_name: str, visiting: set | None = None) -> list[str]:
        """Recursively collect all model IDs reachable from a pool (including sub-pools)."""
        visiting = visiting or set()
        if pool_name in visiting:
            return []
        visiting = visiting | {pool_name}
        meta = self.pools.get(pool_name) or {}
        models = []
        for raw in meta.get("model_ids", []):
            if raw.startswith("pool:"):
                models.extend(self._collect_pool_models(raw[5:], visiting))
            elif raw in self.registry:
                models.append(raw)
        return models

    async def _select_from_pool(self, pool_name: str, estimated_tokens: int = 0, exclude: set | None = None,
                                has_images: bool = False, visiting: set | None = None,
                                required_modality: str | None = None, required_json_output: bool = False,
                                est_input: int = 0, switch_role: str = "",
                                switch_seen: set | None = None, caller_key_id: str | None = None):
        exclude = exclude or set()
        visiting = visiting or set()
        is_root = not visiting  # 根池调用（select_model 直入）；子池递归时 visiting 已含父池
        if pool_name in visiting:
            return None, [{"model": f"pool:{pool_name}", "reason": "cycle"}]
        visiting = visiting | {pool_name}

        meta = self.pools.get(pool_name) or self.pools.get("auto") or {}

        # Single-model override: when set, only use the specified model.
        # v2.13.3 Switch 切换请求旁路：锁定模型可能属于另一侧，会绕过侧别过滤
        # （switch:local 静默落到 net 侧 = 脱敏语义破坏），故 switch 请求一律忽略锁定。
        override_id = self.single_override.get(pool_name)
        if override_id and not switch_role and override_id not in exclude:
            entry = self.registry.get(override_id)
            if entry:
                ok, reason, detail = await self._check_available(
                    entry, estimated_tokens, has_images,
                    required_modality=required_modality, required_json_output=required_json_output,
                    est_input=est_input
                )
                if ok:
                    steps = [{"model": override_id, "reason": "single_override_selected"}]
                    return entry, steps
                step = {"model": override_id, "reason": f"single_override_unavailable:{reason}"}
                if detail:
                    step["detail"] = detail
                return None, [step]
            return None, [{"model": override_id, "reason": "single_override_not_found"}]

        # v2.16.2 缓存亲和（插件 hook，问题：中转池轮询/排序路由打散同一调用方的连续请求，
        # 上游提示词缓存每次冷启动）：同一 Key 在本池候选集上确定性优先同一模型条目。
        # 粘性粒度是条目而非模型名——缓存跟随 上游账号×模型×前缀，同名模型挂多供应商时
        # 只有条目级粘性能命中。仅根池问一次（子池递归不重复问）；Switch 定向请求旁路
        # （亲和目标可能属另一侧，同 single_override 理由）；单模型锁定优先级更高（上面已 return）。
        # 亲和只是优先：候选先按本请求的稳定约束预筛（模态/json/视觉，避免跨模态空耗），
        # 完整可用性检查不过则记一条 affinity_unavailable 落回池内正常次序，恢复后自动回粘。
        aff_steps: list = []
        if is_root and caller_key_id and not switch_role:
            aff_cand = []
            for mid in self._collect_pool_models(pool_name):
                e = self.registry.get(mid)
                if e is None or mid in exclude:
                    continue
                if required_modality is not None:
                    if e.modality != required_modality:
                        continue
                elif e.modality in ("embedding", "rerank"):
                    continue
                if required_json_output and not e.json_output:
                    continue
                if has_images and e.modality != "vision":
                    continue
                aff_cand.append(mid)
            if len(aff_cand) >= 2:
                pref = plugin_center.preferred_model(pool_name, caller_key_id, aff_cand)
                entry = self.registry.get(pref or "")
                if entry is not None:
                    ok, reason, detail = await self._check_available(
                        entry, estimated_tokens, has_images,
                        required_modality=required_modality, required_json_output=required_json_output,
                        est_input=est_input
                    )
                    if ok:
                        return entry, [{"model": entry.id, "reason": "affinity_selected"}]
                    step = {"model": entry.id, "reason": f"affinity_unavailable:{reason}"}
                    if detail:
                        step["detail"] = detail
                    aff_steps.append(step)

        units = []
        broken_refs = []
        switch_matched = 0
        # v2.14.1 Switch 子池穿透：switch_seen 在整棵选择树中共享（根池创建、递归下传），
        # 凡通过侧别过滤的模型（含 pool: 子池内的）都计入；「整树无该侧候选」只能在遍历
        # 结束后由根池汇总判定——此前只数根池直挂模型，纯子池结构的池（如 default 挂
        # 两个子池）每次切换调用都会误记 switch_no_match（成功也记，失败还盖掉真实原因）
        switch_root = bool(switch_role) and switch_seen is None
        if switch_root:
            switch_seen = set()
        for raw in meta.get("model_ids", []):
            if raw.startswith("pool:"):
                if raw[5:] in self.pools:
                    units.append(("pool", raw[5:]))
                else:
                    broken_refs.append(raw)
            elif raw in self.registry:
                entry = self.registry[raw]
                # v2.13.3 Switch 侧别过滤：local=token_type 为 local 的本地模型，net=其余云端模型；
                # 过滤之后可用性检查/按序重试/冷却照旧（同侧多模型仍可在同侧内换）
                if switch_role and (entry.token_type == "local") != (switch_role == "local"):
                    continue
                switch_matched += 1
                if switch_seen is not None:
                    switch_seen.add(entry.id)
                units.append(("model", entry))
            else:
                broken_refs.append(raw)

        if meta.get("auto_order"):
            threshold = int(meta.get("slow_latency_threshold", 3000))
            units = sorted(units, key=lambda u: self._auto_order_key(u[0], u[1], visiting, threshold))
        elif meta.get("load_balance"):
            # 负载均衡：每次从 round_robin 指针处开始轮转（子池也是独立槽位）
            if units:
                idx = self.round_robin.get(pool_name, 0) % len(units)
                units = units[idx:] + units[:idx]
                self.round_robin[pool_name] = (idx + 1) % len(units)

        steps = list(aff_steps)
        # 引用失效显式记录：不再静默跳过（此前断裂引用会让 json 判定/选模无声失败）
        for ref in broken_refs:
            steps.append({"model": ref, "reason": "ref_not_found",
                          "detail": {"hint": "引用的池或模型不存在，请检查池配置"}})
            logger.warning(f"[引用失效] 池 '{pool_name}' 中的 '{ref}' 不存在，已跳过")
        for kind, val in units:
            if kind == "model":
                entry = val
                if entry.id in exclude:
                    steps.append({"model": entry.id, "reason": "already_tried"})
                    continue
                ok, reason, detail = await self._check_available(
                    entry, estimated_tokens, has_images,
                    required_modality=required_modality, required_json_output=required_json_output,
                    est_input=est_input
                )
                if ok:
                    steps.append({"model": entry.id, "reason": "selected"})
                    return entry, steps
                step = {"model": entry.id, "reason": reason}
                if detail:
                    step["detail"] = detail
                steps.append(step)
            else:
                sub_entry, sub_steps = await self._select_from_pool(
                    val, estimated_tokens, exclude, has_images, visiting,
                    required_modality=required_modality, required_json_output=required_json_output,
                    est_input=est_input, switch_role=switch_role, switch_seen=switch_seen,
                )
                steps.extend(sub_steps)
                if sub_entry is not None:
                    return sub_entry, steps
                steps.append({"model": f"pool:{val}", "reason": "pool_exhausted"})
        # v2.14.1 Switch：遍历结束后由根池汇总判定——整棵子树（含 pool: 子池递归）都不存在该侧
        # 候选时才记 switch_no_match（failure_detail 据此给出明确指引）；子树里该侧只是暂时
        # 不可用（冷却/限流/模态不符等）时不记，503 归因走通用「所有候选均不可用」而非误导性补齐指引
        if switch_root and switch_matched == 0 and not switch_seen:
            steps.append({"model": f"switch:{switch_role}", "reason": "switch_no_match",
                          "detail": {"hint": "池内没有该侧模型（local=token_type 为 local 的本地模型，net=其余云端模型）"}})
        return None, steps

    async def select_model(self, pool_name: str, requested_model: str | None = None, estimated_tokens: int = 0,
                           exclude: set | None = None, has_images: bool = False,
                           required_modality: str | None = None, required_json_output: bool = False,
                           est_input: int = 0, switch_role: str = "", caller_key_id: str | None = None):
        exclude = exclude or set()
        steps = []

        if requested_model:
            if requested_model in self.registry:
                entries = [self.registry[requested_model]]
            else:
                entries = self.by_name.get(requested_model, [])
            for entry in entries:
                if entry.id in exclude:
                    steps.append({"model": entry.id, "reason": "already_tried"})
                    continue
                ok, reason, detail = await self._check_available(
                    entry, estimated_tokens, has_images,
                    required_modality=required_modality, required_json_output=required_json_output,
                    est_input=est_input
                )
                if ok:
                    steps.append({"model": entry.id, "reason": "selected"})
                    return entry, steps
                step = {"model": entry.id, "reason": reason}
                if detail:
                    step["detail"] = detail
                steps.append(step)
            return None, steps

        return await self._select_from_pool(
            pool_name, estimated_tokens, exclude, has_images,
            required_modality=required_modality, required_json_output=required_json_output,
            est_input=est_input, switch_role=switch_role, caller_key_id=caller_key_id
        )

    @asynccontextmanager
    async def _gate(self, entry: ModelEntry):
        """v2.11.44 并发占槽：max_concurrency 信号量 + 负载计数。

        active = 正在上游处理中（持有槽）；waiting = 排队等槽（acquire 挂起中）。
        事件循环单线程，计数自增自减无需锁。排队语义不变：第 X+1 个请求挂起等待槽位，
        不跳模型不拒绝。"""
        entry.waiting_requests += 1
        try:
            await entry.semaphore.acquire()
        finally:
            entry.waiting_requests -= 1
        entry.active_requests += 1
        try:
            yield
        finally:
            entry.semaphore.release()
            entry.active_requests -= 1

    def _record_latency(self, entry: ModelEntry, ms: float):
        if entry.latency_ms is None:
            entry.latency_ms = ms
        else:
            entry.latency_ms = round(0.7 * entry.latency_ms + 0.3 * ms, 1)

    async def _charge_rolling_5h(self, entry: ModelEntry, amount: int):
        """5h 滚动窗口计费：窗口过期（或首次）则重置并开启新窗口，再累加用量"""
        state = await db.get_5h_state(entry.id)
        now = time.time()
        if state is None or (now - state["window_start"]) >= ROLLING_5H_SECONDS:
            await db.reset_5h_window(entry.id)
            entry.rolling5h_window_start = now
        await db.add_5h_usage(entry.id, amount)

    def _reasoning_fragment(self, entry: ModelEntry, req) -> dict | None:
        """按思考档位 + 模型 reasoning_map 解析出上游请求体片段。

        档位来源：客户端显式传参优先（auto = 本次用模型默认，不注入）；未传时用配置
        default_reasoning_effort（缺省 low，设为 auto/"" 等同样 = 模型默认）。
        无映射/无档位时返回 None。
        """
        raw = getattr(req, "reasoning_effort", None)
        if raw is not None and str(raw).strip().lower() == "auto":
            return None  # 客户端显式 auto：本次请求不注入，保持模型默认行为
        effort = reasoning.normalize_effort(raw)
        if effort is None:
            raw = self.config.get("default_reasoning_effort", "low")
            effort = reasoning.normalize_effort(raw)
            if effort is None and str(raw).strip().lower() not in ("auto", "", "default"):
                effort = "low"  # 配了非法值 → 回落默认档；auto/""/default = 不注入（模型默认）
        if effort is None:
            return None
        return reasoning.resolve_fragment(entry.reasoning_map, effort)

    def _update_metrics_ema(self, entry: ModelEntry, total_tokens, latency_ms, completion_tokens):
        """问题22：增量更新吞吐/输出长度 EMA（α=1/min(n,20)），样本数累计。尽力而为不抛错。"""
        try:
            entry.sample_count += 1
            a = 1.0 / min(entry.sample_count, 20)
            lat = float(latency_ms) / 1000.0
            t = float(total_tokens or 0)
            if lat > 0 and t > 0:
                x = t / lat
                entry.throughput_ema = x if entry.throughput_ema is None else entry.throughput_ema * (1 - a) + x * a
            c = float(completion_tokens or 0)
            if c > 0:
                entry.avg_completion_ema = c if entry.avg_completion_ema is None else entry.avg_completion_ema * (1 - a) + c * a
        except (TypeError, ValueError, ZeroDivisionError):
            pass

    @staticmethod
    async def _record_cache_usage(entry: ModelEntry, prompt_tokens, completion_tokens, cached_tokens):
        """缓存计费统计：hit=上游回报的缓存命中，miss=prompt-命中（含缓存写入侧），out=输出。
        失败只记日志不抛错（统计旁路，绝不影响计费主流程）。"""
        try:
            p = int(prompt_tokens or 0)
            hit = int(cached_tokens or 0)
            hit = max(0, min(hit, p)) if p > 0 else 0
            await db.add_cache_usage(entry.id, hit, max(0, p - hit), int(completion_tokens or 0))
        except Exception:
            # 防御：异常处理器自身不能再抛（entry 误传字符串时 entry.id 会二次抛错，
            # 把 finally 事务带崩 —— 流式路径曾因此整体回滚）
            try:
                _mid = entry.id
            except Exception:
                _mid = entry
            logger.debug(f"[cache_stats] 写入失败 model={_mid}", exc_info=True)


    async def _hydrate_metrics(self, entry: ModelEntry):
        """问题22：运行时首次用到该模型时，用 call_metrics 历史聚合预热 EMA（_load 是同步的，查不了库）。"""
        if getattr(entry, "_metrics_hydrated", False):
            return
        entry._metrics_hydrated = True
        try:
            m = await db.get_model_metrics(entry.id)
            if m.get("sample_count"):
                entry.sample_count = m["sample_count"]
                entry.throughput_ema = m.get("throughput")
                entry.avg_completion_ema = m.get("avg_completion")
        except Exception:
            pass

    def _dynamic_timeout(self, entry: ModelEntry, req) -> float | None:
        """问题22：smart_estimate=true 且样本充足时，按 token 量动态计算非流式总超时（秒）。

        timeout = connect(10) + (输入 + 平均输出 EMA) / 吞吐 EMA × 1.3
        样本 <10 或无吞吐数据 → 返回 None（回退 provider 固定 timeout_seconds）。
        流式不适用：每 chunk 间超时由 client 默认 120s 保底，不会误杀流式。
        """
        if not entry.smart_estimate or entry.sample_count < 10:
            return None
        if not entry.throughput_ema or entry.throughput_ema <= 0:
            return None
        est_total = self._estimate_input_tokens(req) + (entry.avg_completion_ema or 0)
        if est_total <= 0:
            return None
        return round(10 + est_total / entry.throughput_ema * 1.3, 1)

    async def execute(self, entry: ModelEntry, req) -> tuple:
        provider = self._get_provider(entry)
        fragment = self._reasoning_fragment(entry, req)
        if entry.smart_estimate:
            await self._hydrate_metrics(entry)
        dyn_timeout = self._dynamic_timeout(entry, req)
        t0 = time.perf_counter()
        async with self._gate(entry):
            try:
                response = await provider.chat(req, entry.name, reasoning_fragment=fragment, timeout=dyn_timeout)
            except RateLimitError:
                entry.cooldown_until = time.time() + 2
                # 问题24：429 也写一条调用记录（此前失败请求完全不可见，
                # 无法事后统计真实请求量与失败率）。
                try:
                    await db.add_call_metric(
                        entry.id, None, None, None, None, 0,
                        round((time.perf_counter() - t0) * 1000, 1), status="429")
                except Exception:
                    logger.debug(f"[call_metrics] 429 样本写入失败 model={entry.id}", exc_info=True)
                raise
        latency_ms = (time.perf_counter() - t0) * 1000
        self._record_latency(entry, latency_ms)

        tokens_used = response.usage.total_tokens
        self._invalidate_quota_cache(entry.id)
        # v2.10.8 写合并：log_request/model_call/配额入账/校准样本 单一事务（5 commit → 1）
        async with db.bulk():
            db.log_request(entry.id, tokens_used)
            await db.add_model_call(entry.id, tokens_used)
            # 问题22：写校准样本（成功调用）；失败不影响主流程与事务
            try:
                await db.add_call_metric(
                    entry.id,
                    self._estimate_effective(entry, req),
                    getattr(response.usage, "prompt_tokens", None),
                    getattr(response.usage, "completion_tokens", None),
                    tokens_used,
                    (req.max_tokens if req is not None else 0) or 0,
                    round(latency_ms, 1),
                    status="ok",
                )
            except Exception:
                logger.debug(f"[call_metrics] 非流式样本写入失败 model={entry.id}", exc_info=True)
            if entry.cost_enabled:
                # 缓存计费统计：usage 里带缓存命中（openai cached_tokens / anthropic cache_read 已归一）
                await self._record_cache_usage(entry, getattr(response.usage, "prompt_tokens", None),
                                               getattr(response.usage, "completion_tokens", None),
                                               getattr(response.usage, "cached_tokens", None))
            if entry.token_type == "gift":
                charge = 1 if entry.billing_mode == "request" else tokens_used
                await db.add_gift_usage(entry.id, charge)
            elif entry.token_type == "one_time":
                charge = 1 if entry.billing_mode == "request" else tokens_used
                await db.add_one_time_usage(entry.id, charge)
                state = await db.get_one_time_state(entry.id)
                if state and entry.max_tokens > 0 and state["used_tokens"] >= entry.max_tokens:
                    await db.expire_one_time(entry.id)
            elif entry.token_type == "rolling_5h":
                charge = 1 if entry.billing_mode == "request" else tokens_used
                await self._charge_rolling_5h(entry, charge)
            else:
                charge = 1 if entry.billing_mode == "request" else tokens_used
                await db.add_daily_usage(entry.id, charge)
        self._update_metrics_ema(entry, tokens_used, latency_ms,
                                 getattr(response.usage, "completion_tokens", None))

        return response, tokens_used

    async def execute_stream(self, entry: ModelEntry, req, decision_ctx: dict | None = None):
        provider = self._get_provider(entry)
        fragment = self._reasoning_fragment(entry, req)
        t0 = time.perf_counter()
        # 计费在 execute_stream_with_fallback 验证首个分片（真正建连）成功之后进行，
        # 避免"连接即失败"的流式请求被错误计入配额。
        raw = provider.chat_stream(req, entry.name, reasoning_fragment=fragment,
                                   no_stream_options=entry.no_stream_options)
        return self._wrap_stream(entry, raw, t0, req=req, decision_ctx=decision_ctx)

    async def _wrap_stream(self, entry: ModelEntry, raw, t0: float, req=None, decision_ctx: dict | None = None):
        """v2.11.44：流全程占并发槽——首次迭代（真正建连发上游请求）时 acquire，
        流结束/中断（fallback 切换 aclose 传播）先执行 body 的 finally 计费落盘、再释放槽。
        与非流式语义统一：正在上游处理中的请求数（含流全程）≤ max_concurrency。"""
        inner = self._wrap_stream_body(entry, raw, t0, req=req, decision_ctx=decision_ctx)
        async with self._gate(entry):
            try:
                async for chunk in inner:
                    yield chunk
            finally:
                # 正常耗尽时 aclose 是无害 no-op；中断/切换时触发 body 的 finally（计费落盘）后再释放槽
                await inner.aclose()

    async def _wrap_stream_body(self, entry: ModelEntry, raw, t0: float, req=None, decision_ctx: dict | None = None):
        captured = 0
        usage_detail = {"prompt_tokens": None, "completion_tokens": None, "cached_tokens": None}
        billed = False          # 问题24：防重复计费——usage 到达即记一次；finally 仅补记未计过的流
        estimated = 0           # 校准样本的 est_effective，兼作告警上下文，不参与计费口径
        # v2.14.1 流以异常收场（上游 5xx/网络/客户端中断）的标记：finally 的「缺失usage 补记 0 tok +
        # 决策日志」不再执行——异常 unwind 会先跑 finally，原实现把失败尝试记成 ✓ 0 tok 假成功，
        # 且给死模型虚增调用次数；失败请求的 ✕ 记录由 fallback 层（selected=None）统一写入
        stream_failed = False
        try:
            try:
                estimated = self._estimate_effective(entry, req) if req is not None else 0
            except Exception:
                estimated = 0
            async for chunk in raw:
                if isinstance(chunk, str) and chunk.startswith("data: ") and "[DONE]" not in chunk:
                    # 仅 usage 行需要解析(每 stream 仅一次)：其余行子串预筛后直接透传，零解析
                    if '"usage"' in chunk:
                        try:
                            obj = json.loads(chunk[6:].strip())
                            usage = obj.get("usage")
                            total = usage.get("total_tokens") if usage else 0
                            if total and int(total) > 0:
                                captured = int(total)
                                usage_detail = {
                                    "prompt_tokens": usage.get("prompt_tokens"),
                                    "completion_tokens": usage.get("completion_tokens"),
                                    "cached_tokens": cached_tokens_of(usage),
                                }
                                if not billed:  # 问题24：同一请求只计费一次
                                    try:
                                        billed = True
                                        # v2.17.30：明细与总额同事务入账（不再依赖流的 finally）
                                        await self._settle_stream_tokens(entry, captured, detail=self._stream_detail(
                                            entry, req, decision_ctx, estimated, usage_detail, t0))
                                    except Exception:
                                        # 入账抛错时回退 billed，交由 finally 兜底重试，避免静默漏计
                                        billed = False
                                        logger.warning(
                                            f"[流式计费失败] 已捕获 usage 但入账抛错，将由 finally 兜底 "
                                            f"(模型={entry.id}, tokens={captured})"
                                        )
                                        raise
                        except Exception:
                            pass
                yield chunk
        except BaseException:
            stream_failed = True
            raise
        finally:
            self._record_latency(entry, (time.perf_counter() - t0) * 1000)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            # v2.11.39 写合并：流收尾的 入账兜底/缺失usage补记/校准样本/决策日志 单一事务
            # （此前 3~4 个独立事务各抢一次锁各 commit）。同步完成、不后台化——保住
            # "最后一个字节发出后、响应收尾前落盘"的时序（回归 T1c/T2a 断言依赖）。
            async with db.bulk():
                if captured > 0 and not billed:
                    # 问题24 兜底：usage 已捕获但尚未入账（如 usage 在最后一个 chunk 后才被解析）
                    try:
                        await self._settle_stream_tokens(entry, captured, detail=self._stream_detail(
                            entry, req, decision_ctx, estimated, usage_detail, t0))
                    except Exception:
                        logger.warning(
                            f"[流式计费兜底失败] usage 已捕获但两次入账均抛错，需人工核查 "
                            f"(模型={entry.id}, tokens={captured})"
                        )
                        raise  # 异常传出 with 触发整组回滚（与原行为一致：后续写一并跳过）
                elif captured == 0 and not stream_failed:
                    # 问题24：上游全程未返回 usage——绝不静默丢，至少记调用次数并告警
                    logger.warning(f"[流式缺失usage] 流式请求未返回 usage，未计 token，需核查 (模型={entry.id}, 估算={estimated}tok)")
                    try:
                        db.log_request(entry.id, 0)
                        self._invalidate_quota_cache(entry.id)
                        await db.add_model_call(entry.id, 0)
                    except Exception:
                        logger.warning(f"[流式缺失usage] 补记调用次数失败 (模型={entry.id})")
                    # 无 usage 可结算，但这次调用在明细层仍要留痕（否则事后完全查不到这次调用）
                    if decision_ctx:
                        try:
                            await db.log_decision(decision_ctx["pool"], decision_ctx["requested"], entry.id,
                                                  decision_ctx["estimated"], decision_ctx["steps"], decision_ctx["caller"],
                                                  actual_tokens=0)
                        except Exception:
                            logger.warning(f"[决策日志写入失败] model={entry.id}", exc_info=True)
                elif stream_failed and captured == 0:
                    # 问题24：流式中断/429/超时——此前完全不可见，补一条 failed 记录
                    # 守卫 captured == 0：usage 已到达时（captured > 0），明细已随入账同事务落库
                    # （status='ok'，含真实 token）；此时再补一条 failed 会让同一次调用落两行，
                    # 事后按 call_metrics 统计请求量/失败率时重复计数，且 failed 行 token 为 NULL
                    # 会稀释 EMA 校准样本池。只有"全程没拿到 usage"的中断才需要补这条。
                    try:
                        await db.add_call_metric(
                            entry.id, None, None, None, None, 0,
                            round(latency_ms, 1), status="failed")
                    except Exception:
                        logger.warning(f"[call_metrics] 流式失败样本写入失败 model={entry.id}", exc_info=True)
                if captured > 0:
                    # v2.17.30：校准样本（call_metrics）与决策记录已随「入账」同事务落库，此处不再重复写——
                    # 原来挂在本 finally 的明细在客户端断开/取消时会被取消信号打断而整组回滚（总额在、明细丢）。
                    # 本块只保留 EMA 增量与缓存计费统计（纯内存/独立表，不影响明细一致性）。
                    try:
                        self._update_metrics_ema(entry, captured, latency_ms, usage_detail.get("completion_tokens"))
                    except Exception:
                        logger.debug(f"[metrics EMA] 流式增量更新失败 model={entry.id}", exc_info=True)
                    if entry.cost_enabled:
                        # 缓存计费统计（成功流）：与非流式 execute() 同口径
                        # 注意：必须传 entry（ModelEntry），传 entry.id（字符串）会让函数内
                        # entry.id 抛 AttributeError，并把 finally 事务一起带崩。
                        await self._record_cache_usage(entry, usage_detail.get("prompt_tokens"),
                                                       usage_detail.get("completion_tokens"),
                                                       usage_detail.get("cached_tokens"))
            # v2.17.30：流式结算可观测性——此前流式路径零日志，"上游请求日志"与"明细"两处全盲，
            # 大额调用只能从天级总数反推（GLM-5.2 118 万 token 无明细事件即由此而来）。
            if stream_failed and captured > 0:
                logger.warning(
                    f"[流式中断-已计费] model={entry.id} tokens={captured} "
                    f"prompt={usage_detail.get('prompt_tokens')} latency_ms={latency_ms} "
                    f"（明细已随入账同事务落库，不会因中断丢失）"
                )
            logger.debug(
                f"[流式结算] model={entry.id} captured={captured} prompt={usage_detail.get('prompt_tokens')} "
                f"completion={usage_detail.get('completion_tokens')} latency_ms={latency_ms} failed={stream_failed}"
            )

    def _stream_detail(self, entry: ModelEntry, req, decision_ctx: dict | None,
                       estimated: int, usage_detail: dict, t0: float) -> dict:
        """流式「明细」入账载荷（call_metrics 校准样本 + decision_log 决策记录）。

        v2.17.30：明细随「总额」同事务落库（见 _settle_stream_tokens）——不再挂在流的 finally 上。
        latency_ms 是写入时刻的已耗时：OpenAI 系流式 usage 在末帧才到，故与整流耗时基本一致；
        少数上游提前报 usage 时会偏小（只影响吞吐校准样本，不影响计费口径）。
        """
        return {
            "estimated": estimated or None,
            "prompt_tokens": usage_detail.get("prompt_tokens"),
            "completion_tokens": usage_detail.get("completion_tokens"),
            "max_tokens": (req.max_tokens if req is not None else 0) or 0,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "decision_ctx": decision_ctx,
        }

    async def _settle_stream_tokens(self, entry: ModelEntry, tokens: int, detail: dict | None = None):
        """问题24：按流式真实 usage.total_tokens 入账，计费口径与非流式 execute() 一致。

        计费单位一致：request 型按次记 1，token 型按真实 token 数。差异在于：流式路径的
        request 型已在流建立时按次预扣 1 次（见 execute_stream_with_fallback），流式不重复计；
        one_time 从不预扣，故必须在此入账。
        v2.11.39：整组入账合并为单一事务（3~5 commit → 1）——中途入账半写失败时整组回滚，
        finally 兜底重试不会再叠加重复的 log_request。

        v2.17.30（GLM-5.2 118 万 token 无明细事件）：detail 非空时，call_metrics 校准样本与
        decision_log 决策记录与「总额」在同一事务内一并落库。
        此前二者写在流生成器的 finally 里——客户端断开/取消时 finally 链被取消信号打断，
        事务整体回滚：总额（usage 到达即单独提交）留存而明细全丢，事后无法追溯单次调用
        （10-19 63 万 / 10-21 118 万两次同型事件）。改为与总额同生共死。
        """
        detail = detail or {}
        async with db.bulk():
            db.log_request(entry.id, tokens)
            self._invalidate_quota_cache(entry.id)
            await db.add_model_call(entry.id, tokens)
            charge = 1 if entry.billing_mode == "request" else tokens
            if entry.token_type == "gift":
                await db.add_gift_usage(entry.id, charge)
            elif entry.token_type == "one_time":
                await db.add_one_time_usage(entry.id, charge)
                state = await db.get_one_time_state(entry.id)
                if state and entry.max_tokens > 0 and state["used_tokens"] >= entry.max_tokens:
                    await db.expire_one_time(entry.id)
            elif entry.token_type == "rolling_5h" and entry.billing_mode == "token":
                await self._charge_rolling_5h(entry, charge)
            elif entry.billing_mode == "token":
                await db.add_daily_usage(entry.id, charge)
            # ── 明细同事务（与总额同 commit：总额在、明细必在）──
            if detail:
                try:
                    await db.add_call_metric(entry.id, detail.get("estimated"), detail.get("prompt_tokens"),
                                             detail.get("completion_tokens"), tokens,
                                             detail.get("max_tokens") or 0, detail.get("latency_ms"))
                except Exception:
                    logger.debug(f"[call_metrics] 流式样本写入失败 model={entry.id}", exc_info=True)
                dctx = detail.get("decision_ctx")
                if dctx:
                    try:
                        await db.log_decision(dctx["pool"], dctx["requested"], entry.id,
                                              dctx["estimated"], dctx["steps"], dctx["caller"],
                                              actual_tokens=tokens)
                    except Exception:
                        logger.warning(f"[决策日志写入失败] model={entry.id}", exc_info=True)


    async def execute_embedding(self, entry: ModelEntry, req) -> tuple[dict, int]:
        """执行 embedding 调用：走 provider.embeddings()，按 prompt_tokens 计费（复用现有 quota/token_type）。"""
        provider = self._get_provider(entry)
        t0 = time.perf_counter()
        async with self._gate(entry):
            try:
                response = await provider.embeddings(req, entry.name, entry.extra_params or {})
            except RateLimitError:
                entry.cooldown_until = time.time() + 2
                raise
        self._record_latency(entry, (time.perf_counter() - t0) * 1000)

        usage = response.get("usage") or {}
        tokens_used = int(usage.get("prompt_tokens", 0) or usage.get("total_tokens", 0))
        db.log_request(entry.id, tokens_used)
        self._invalidate_quota_cache(entry.id)
        await db.add_model_call(entry.id, tokens_used)

        if entry.token_type == "gift":
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await db.add_gift_usage(entry.id, charge)
        elif entry.token_type == "one_time":
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await db.add_one_time_usage(entry.id, charge)
            state = await db.get_one_time_state(entry.id)
            if state and entry.max_tokens > 0 and state["used_tokens"] >= entry.max_tokens:
                await db.expire_one_time(entry.id)
        elif entry.token_type == "rolling_5h":
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await self._charge_rolling_5h(entry, charge)
        else:
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await db.add_daily_usage(entry.id, charge)

        return response, tokens_used

    async def execute_rerank(self, entry: ModelEntry, req) -> tuple[dict, int]:
        """执行 rerank 调用：走 provider.rerank()，按上游 usage 计费（复用现有 quota/token_type）。"""
        provider = self._get_provider(entry)
        t0 = time.perf_counter()
        async with self._gate(entry):
            try:
                response = await provider.rerank(req, entry.name, entry.extra_params or {})
            except RateLimitError:
                entry.cooldown_until = time.time() + 2
                raise
        self._record_latency(entry, (time.perf_counter() - t0) * 1000)

        usage = response.get("usage") or {}
        tokens_used = int(usage.get("total_tokens", 0) or usage.get("prompt_tokens", 0))
        db.log_request(entry.id, tokens_used)
        self._invalidate_quota_cache(entry.id)
        await db.add_model_call(entry.id, tokens_used)

        if entry.token_type == "gift":
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await db.add_gift_usage(entry.id, charge)
        elif entry.token_type == "one_time":
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await db.add_one_time_usage(entry.id, charge)
            state = await db.get_one_time_state(entry.id)
            if state and entry.max_tokens > 0 and state["used_tokens"] >= entry.max_tokens:
                await db.expire_one_time(entry.id)
        elif entry.token_type == "rolling_5h":
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await self._charge_rolling_5h(entry, charge)
        else:
            charge = 1 if entry.billing_mode == "request" else tokens_used
            await db.add_daily_usage(entry.id, charge)

        return response, tokens_used

    async def execute_embedding_with_fallback(self, pool_name: str, req, requested_model: str | None = None, caller: str = "",
                                              caller_key_id: str | None = None):
        """embedding 专用：仅选 modality==embedding 的模型；禁用 fallback（chat 池不能兜底 embedding）。"""
        tried: set[str] = set()
        # EmbeddingRequest 无 messages 字段，需按 input 长度安全估算
        est_base = 0
        try:
            for msg in getattr(req, "messages", []) or []:
                c = msg.content
                if isinstance(c, str):
                    est_base += len(c) // 3 + 1
        except Exception:
            pass
        _inp = getattr(req, "input", "") or ""
        if isinstance(_inp, str):
            est_base += max(1, len(_inp) // 3)
        elif isinstance(_inp, list):
            est_base += sum(max(1, (len(x) + 2) // 3) for x in _inp if isinstance(x, str))
        estimated = est_base
        max_attempts = len(self.registry) + 1
        actual_calls: list[dict] = []
        override_id = self.single_override.get(pool_name)

        for _ in range(max_attempts):
            entry, steps = await self.select_model(pool_name, requested_model, estimated, exclude=tried,
                                                   required_modality="embedding", caller_key_id=caller_key_id)
            if steps:
                actual_calls.extend(st for st in steps if st["reason"] != "already_tried")
            if entry is None:
                break
            tried.add(entry.id)
            try:
                response, tokens = await self.execute_embedding(entry, req)
                last_reason = actual_calls[-1]["reason"] if actual_calls else ""
                if last_reason in ("selected", "single_override_selected", "affinity_selected") and actual_calls[-1]["model"] == entry.id:
                    pass
                else:
                    actual_calls.append({"model": entry.id, "reason": "selected"})
                # embedding 估算本就是输入口径(无 messages/max_tokens),直接用 estimated,不能走 est_effective
                await db.log_decision(pool_name, requested_model, entry.id, estimated,
                                      actual_calls, caller, actual_tokens=tokens)
                return response, tokens, actual_calls
            except RateLimitError:
                logger.warning(
                    f"[上游429-embedding] pool={pool_name} model={entry.id} caller={caller!r} 冷却2s"
                )
                actual_calls.append({"model": entry.id, "reason": "switch_429", "detail": {"cooldown_sec": 2, "status": 429}})
                continue
            except Exception as e:
                entry.cooldown_until = time.time() + 2
                err_type = type(e).__name__
                status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
                detail = {"cooldown_sec": 2, "error_type": err_type}
                if status is not None:
                    detail["status"] = status
                if str(e) and len(str(e)) < 200:
                    detail["error"] = str(e)
                resp_obj = getattr(e, "response", None)
                resp_body = ""
                if resp_obj is not None:
                    try:
                        await resp_obj.aread()
                        resp_body = resp_obj.text or ""
                    except Exception:
                        resp_body = ""  # 流式响应未读 body 时降级为空，避免 ResponseNotRead 二次异常
                entry_url = getattr(entry, "base_url", "") or ""
                logger.error(
                    f"[上游错误-embedding] pool={pool_name} model={entry.id} caller={caller!r} "
                    f"status={status} type={err_type} cooldown=15s url={entry_url}"
                )
                if str(e):
                    logger.error(f"[上游错误-embedding] 异常消息: {str(e)[:300]}")
                if resp_body:
                    logger.error(f"[上游错误-embedding] 上游响应体: {resp_body[:600]}")
                actual_calls.append({"model": entry.id, "reason": "switch_error", "detail": detail})
                continue

        await db.log_decision(pool_name, requested_model, None, estimated, actual_calls, caller)
        return None, 0, actual_calls

    async def execute_rerank_with_fallback(self, pool_name: str, req, requested_model: str | None = None, caller: str = "",
                                           caller_key_id: str | None = None):
        """rerank 专用：仅选 modality==rerank 的模型；禁用 fallback（chat 池不能兜底 rerank）。"""
        tried: set[str] = set()
        # RerankRequest 无 messages 字段，按 query + documents 长度安全估算
        _q = getattr(req, "query", "") or ""
        estimated = max(1, len(_q) // 3)
        for _d in getattr(req, "documents", []) or []:
            _txt = _d if isinstance(_d, str) else (str(_d.get("text", "")) if isinstance(_d, dict) else str(_d))
            estimated += max(1, len(_txt) // 3)
        max_attempts = len(self.registry) + 1
        actual_calls: list[dict] = []

        for _ in range(max_attempts):
            entry, steps = await self.select_model(pool_name, requested_model, estimated, exclude=tried,
                                                   required_modality="rerank", caller_key_id=caller_key_id)
            if steps:
                actual_calls.extend(st for st in steps if st["reason"] != "already_tried")
            if entry is None:
                break
            tried.add(entry.id)
            try:
                response, tokens = await self.execute_rerank(entry, req)
                last_reason = actual_calls[-1]["reason"] if actual_calls else ""
                if last_reason in ("selected", "single_override_selected", "affinity_selected") and actual_calls[-1]["model"] == entry.id:
                    pass
                else:
                    actual_calls.append({"model": entry.id, "reason": "selected"})
                await db.log_decision(pool_name, requested_model, entry.id, estimated, actual_calls, caller, actual_tokens=tokens)
                return response, tokens, actual_calls
            except RateLimitError:
                logger.warning(
                    f"[上游429-rerank] pool={pool_name} model={entry.id} caller={caller!r} 冷却2s"
                )
                actual_calls.append({"model": entry.id, "reason": "switch_429", "detail": {"cooldown_sec": 2, "status": 429}})
                continue
            except Exception as e:
                entry.cooldown_until = time.time() + 2
                err_type = type(e).__name__
                status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
                detail = {"cooldown_sec": 2, "error_type": err_type}
                if status is not None:
                    detail["status"] = status
                if str(e) and len(str(e)) < 200:
                    detail["error"] = str(e)
                resp_obj = getattr(e, "response", None)
                resp_body = ""
                if resp_obj is not None:
                    try:
                        await resp_obj.aread()
                        resp_body = resp_obj.text or ""
                    except Exception:
                        resp_body = ""  # 流式响应未读 body 时降级为空，避免 ResponseNotRead 二次异常
                entry_url = getattr(entry, "base_url", "") or ""
                logger.error(
                    f"[上游错误-rerank] pool={pool_name} model={entry.id} caller={caller!r} "
                    f"status={status} type={err_type} cooldown=15s url={entry_url}"
                )
                if str(e):
                    logger.error(f"[上游错误-rerank] 异常消息: {str(e)[:300]}")
                if resp_body:
                    logger.error(f"[上游错误-rerank] 上游响应体: {resp_body[:600]}")
                actual_calls.append({"model": entry.id, "reason": "switch_error", "detail": detail})
                continue

        await db.log_decision(pool_name, requested_model, None, estimated, actual_calls, caller)
        return None, 0, actual_calls

    def failure_detail(self, steps: list[dict], has_images: bool) -> str:
        attempted = any(s.get("reason") in ("selected", "single_override_selected", "switch_429", "switch_error") for s in steps)
        locked = any(str(s.get("reason", "")).startswith("single_override") for s in steps)
        if has_images and not attempted:
            return "请求包含图片，但池内没有可用的多模态模型（均为纯文本或不可用）"
        if locked:
            return "单模型锁定：锁定模型不可用或调用失败，且兜底池无可用模型"
        if not steps:
            return "池为空或无匹配模型"
        # 引用断裂：池配置里引用了不存在的池/模型（此前完全静默，只报笼统不可用）
        broken = [str(s.get("model")) for s in steps if s.get("reason") == "ref_not_found"]
        if broken:
            return f"池配置存在失效引用: {'、'.join(broken[:5])}（引用的池或模型不存在）。请到模型池管理检查引用名称"
        # v2.13.3 Switch：该侧无候选——明确指引而非笼统的不可用提示
        if any(s.get("reason") == "switch_no_match" for s in steps):
            return "Switch 切换无候选：池内没有该侧模型（local=token_type 为 local 的本地模型，net=其余云端模型）。请到模型池管理补齐对应侧模型"
        # json 硬门槛：全部候选因 no_json_output 被拦 → 明确指引而非笼统的不可用提示
        if any(s.get("reason") == "no_json_output" for s in steps) and not attempted:
            return "请求要求 JSON 格式输出，但该池没有任何支持格式输出（json）的模型。请在模型管理勾选“支持格式输出（json）”（默认不支持）"
        # 模态硬门槛：全部候选因模态不匹配被拦（rerank/embedding 请求打进无此类模型的池）→ 明确指引
        if not attempted and steps and all(s.get("reason") == "wrong_modality" for s in steps):
            _required = {str(s["detail"].get("required")) for s in steps if isinstance(s.get("detail"), dict)}
            if "rerank" in _required:
                return "请求要求 rerank（重排）模型，但该池没有任何 rerank 模型。请在模型管理将对应模型的模态设为 rerank"
            if "embedding" in _required:
                return "请求要求 embedding（嵌入）模型，但该池没有任何 embedding 模型。请在模型管理将对应模型的模态设为 embedding"
        return "所有候选模型均不可用：用量用尽 / 安全阀触顶 / RPM·TPM 触顶 / 冷却 / 超上下文"

    async def execute_with_fallback(self, pool_name: str, req, requested_model: str | None = None, caller: str = "",
                                    required_json_output: bool = False, allow_search_summary: bool = True,
                                    switch_role: str = "", caller_key_id: str | None = None):
        tried: set[str] = set()
        _hr_cache: dict = {}  # Headroom：本请求的压缩结果缓存（同请求多个勾选候选复用一次压缩）
        compressor = plugin_center.active_compressor()  # 已启用的压缩插件，未启用为 None（零开销旁路）
        # v2.13.3 Switch 切换：决策日志 requested 记 switch:local/net（面板调用记录即显示走了哪侧）
        _req_log = f"switch:{switch_role}" if switch_role else requested_model
        estimated = self._estimate_tokens(req)
        est_input = self._estimate_input_tokens(req)
        has_images = self._has_images(req)
        max_attempts = len(self.registry) + 1
        actual_calls: list[dict] = []
        override_id = self.single_override.get(pool_name)
        fb_name = self.pools.get(pool_name, {}).get("fallback_pool")
        # When the locked single model fails (or the main pool is exhausted), escalate to the fallback pool.
        use_fallback = False
        last_overflow = None            # 最近一次"上下文超限 400"（用于整池失败时透传原文）
        last_failure_overflow = False   # 最后一次上游失败是否为上下文超限

        for _ in range(max_attempts):
            _t_sel = time.perf_counter()
            if use_fallback:
                if not fb_name:
                    break
                entry, steps = await self.select_model(fb_name, None, estimated, exclude=tried, has_images=has_images,
                                                       required_json_output=required_json_output, est_input=est_input,
                                                       caller_key_id=caller_key_id)
            else:
                entry, steps = await self.select_model(pool_name, requested_model, estimated, exclude=tried, has_images=has_images,
                                                       required_json_output=required_json_output, est_input=est_input,
                                                       switch_role=switch_role, caller_key_id=caller_key_id)
            route_ms = round((time.perf_counter() - _t_sel) * 1000, 1)

            if steps:
                actual_calls.extend(s for s in steps if s["reason"] != "already_tried")

            if entry is None:
                # Main pool / single model cannot serve — escalate to fallback pool once.
                # v2.13.3 Switch 请求不升级兜底：兜底池模型不属于任何侧，滑过去=静默跨侧，宁可 503 让客户端重试
                if not use_fallback and fb_name and not switch_role:
                    use_fallback = True
                    continue
                break
            tried.add(entry.id)

            # Headroom 选配插件（方案A）：勾选压缩的模型接单时才压缩，失败/未启用一律原文旁路
            # 压缩 hook 由插件中心路由：Headroom 插件启用且该模型勾选时才压缩，其余一律原文旁路
            req_use = (await compressor.compress_entry(entry, req, pool_name, caller, _hr_cache)) if compressor else req

            t0 = time.perf_counter()
            try:
                response, tokens = await self.execute(entry, req_use)
                upstream_ms = round((time.perf_counter() - t0) * 1000, 1)
                last_reason = actual_calls[-1]["reason"] if actual_calls else ""
                if last_reason in ("selected", "single_override_selected", "affinity_selected") and actual_calls[-1]["model"] == entry.id:
                    if use_fallback:
                        actual_calls[-1]["reason"] = "fallback_selected"
                else:
                    actual_calls.append({"model": entry.id, "reason": "fallback_selected" if use_fallback else "selected"})
                if actual_calls and actual_calls[-1]["model"] == entry.id:
                    actual_calls[-1]["detail"] = {"route_ms": route_ms, "upstream_ms": upstream_ms}
                # v2.12.3 搜索两步式第 2 步：网页搜索的裸结果交给指定 LLM 池总结。
                # 失败/超时/整池报错一律返回 None → 保持原始结果列表，绝不让搜索请求本身失败。
                if allow_search_summary and getattr(entry, "summary_pool", ""):
                    _summary_text = await search_summary.summarize_text(self, entry, req, response, caller)
                    if _summary_text:
                        try:
                            response.choices[0].message.content = _summary_text
                        except Exception:
                            pass
                await db.log_decision(pool_name, _req_log, entry.id, self._estimate_effective(entry, req),
                                      actual_calls, caller, actual_tokens=tokens)
                return response, tokens, actual_calls
            except RateLimitError:
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                detail = {"cooldown_sec": 2, "status": 429, "latency_ms": latency_ms}
                logger.warning(
                    f"[上游429] pool={pool_name} model={entry.id} req_model={requested_model or '-'} "
                    f"caller={caller!r} latency={latency_ms}ms 冷却2s"
                )
                actual_calls.append({
                    "model": entry.id,
                    "reason": "fallback_switch_429" if use_fallback else "switch_429",
                    "detail": detail,
                })
                if override_id and not use_fallback and not switch_role:
                    use_fallback = True
                continue
            except Exception as e:
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                error_type = type(e).__name__
                status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
                # 上下文超限（400 + context length 类报错）：请求过大、模型本身健康——不冷却，
                # 继续尝试其他候选；整池都容不下时把该 400 原样透传给客户端（与直连行为一致）
                if status == 400 and _is_context_overflow_error(e):
                    last_overflow = e
                    last_failure_overflow = True
                    logger.warning(
                        f"[上游上下文超限] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=400 不冷却，尝试下一候选 | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "context_overflow",
                        "detail": {"status": 400, "no_cooldown": True, "error": str(e)[:500]},
                    })
                    if override_id and not use_fallback and not switch_role:
                        use_fallback = True
                    continue
                # 图片格式上游不认（2026-10-09 书生 image/jpg 694 连拒）：可切换类 400——
                # 不冷却换下一候选直至兜底池，宽松上游可能接受同一图片；整链失败借道
                # last_overflow 透传原文。须在缺陷分类之前判定（同含 invalid_request_error）
                if status == 400 and _is_image_unsupported_error(e):
                    last_overflow = e
                    last_failure_overflow = True
                    logger.warning(
                        f"[图片格式不支持] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=400 不冷却，换下一候选 | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "image_format_unsupported",
                        "detail": {"status": 400, "no_cooldown": True, "error": str(e)[:500]},
                    })
                    if override_id and not use_fallback and not switch_role:
                        use_fallback = True
                    continue
                # 问题30（v2.12.3）：确定性请求缺陷 400——请求本身有问题，不冷却不切换，
                # 结束重试并借道 last_overflow 通道把上游 400 原样透传给客户端
                if status == 400 and _is_request_defect_error(e):
                    last_overflow = e
                    last_failure_overflow = True
                    logger.warning(
                        f"[请求缺陷400透传] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=400 不冷却不切换，结束重试 | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "request_defect_400",
                        "detail": {"status": 400, "no_cooldown": True, "no_switch": True, "error": str(e)[:500]},
                    })
                    await db.log_decision(pool_name, _req_log, None,
                                          self._estimate_effective(entry, req), actual_calls, caller)
                    break
                # 本地模型切换窗口（如局域网千问 503 qwen_switching + retry_after）：显卡在
                # 视频↔聊天间切换属暂态而非故障——不冷却不切换，借道 ContextOverflowPassThrough
                # 通道原样透传给客户端，由其按 retry_after 重试（教训同问题30/31：不该烧池的错误别烧池）
                if status == 503 and "qwen_switching" in _upstream_error_body(e).lower():
                    logger.warning(
                        f"[切换中透传] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=503 不冷却不切换，透传 retry_after | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "switching_passthrough",
                        "detail": {"status": 503, "no_cooldown": True, "no_switch": True},
                    })
                    await db.log_decision(pool_name, _req_log, None,
                                          self._estimate_effective(entry, req), actual_calls, caller)
                    raise ContextOverflowPassThrough(503, _upstream_error_body(e))
                last_failure_overflow = False
                # 按异常类型决定冷却时长（v2.11.44 统一 5s：429/5xx/网络/其他；上下文超限 400 不冷却）
                if isinstance(e, httpx.HTTPStatusError) and status is not None and 500 <= status < 600:
                    cooldown_sec = 2
                elif isinstance(e, (httpx.TimeoutException, httpx.ConnectError)):
                    cooldown_sec = 2
                else:
                    cooldown_sec = 2
                entry.cooldown_until = time.time() + cooldown_sec
                if isinstance(e, httpx.PoolTimeout):
                    await self._note_pool_timeout(entry)  # 问题31 自愈熔断
                detail = {
                    "cooldown_sec": cooldown_sec,
                    "error_type": error_type,
                    "latency_ms": latency_ms,
                }
                if status is not None:
                    detail["status"] = status
                err_msg = str(e)
                if err_msg:
                    detail["error"] = err_msg[:500]
                # 详细错误日志：含上游原始响应体（前 600 字符），用于定位 4xx/5xx 根因
                resp_obj = getattr(e, "response", None)
                resp_body = ""
                if resp_obj is not None:
                    try:
                        await resp_obj.aread()
                        resp_body = resp_obj.text or ""
                    except Exception:
                        resp_body = ""  # 流式响应未读 body 时降级为空，避免 ResponseNotRead 二次异常
                entry_url = getattr(entry, "base_url", "") or ""
                logger.error(
                    f"[上游错误] pool={pool_name} model={entry.id} req_model={requested_model or '-'} "
                    f"caller={caller!r} status={status} type={error_type} "
                    f"cooldown={cooldown_sec}s latency={latency_ms}ms url={entry_url}"
                )
                if err_msg:
                    logger.error(f"[上游错误] 异常消息: {err_msg[:300]}")
                if resp_body:
                    logger.error(f"[上游错误] 上游响应体: {resp_body[:600]}")
                actual_calls.append({
                    "model": entry.id,
                    "reason": "fallback_switch_error" if use_fallback else "switch_error",
                    "detail": detail,
                })
                if override_id and not use_fallback and not switch_role:
                    use_fallback = True
                continue

        if last_failure_overflow and last_overflow is not None:
            # 整池都无法容纳该请求：把上游上下文超限 400 原样透传（与直连一致，客户端可据此自愈）
            await db.log_decision(pool_name, _req_log, None, estimated, actual_calls, caller)
            raise ContextOverflowPassThrough(400, _upstream_error_body(last_overflow))
        await db.log_decision(pool_name, _req_log, None, estimated, actual_calls, caller)
        return None, 0, actual_calls

    async def _search_summary_stream(self, entry, req, pool_name: str, requested_model: str | None,
                                     caller: str, actual_calls: list):
        """搜索两步式（流式）：先同步取回搜索结果，再把总结池的流原样透传。

        上游 web_search 不支持流式，所以搜索阶段必须走非流式——计费、并发槽、耗时统计
        与 execute_with_fallback 完全一致（execute() 内部已入账）。
        ★ 调用方拿到非 None 后必须直接 return：否则会再落到流式预扣分支，搜索模型被计两次。
        返回 None 表示总结不可用，调用方继续走原有合成流（即返回裸列表）。
        """
        response, tokens = await self.execute(entry, req)
        await db.log_decision(pool_name, requested_model, entry.id,
                              self._estimate_effective(entry, req), actual_calls, caller,
                              actual_tokens=tokens)
        return await search_summary.summarize_stream(self, entry, req, response, caller)

    async def execute_stream_with_fallback(self, pool_name: str, req, requested_model: str | None = None, caller: str = "",
                                           required_json_output: bool = False, allow_search_summary: bool = True,
                                           switch_role: str = "", caller_key_id: str | None = None):
        tried: set[str] = set()
        _hr_cache: dict = {}  # Headroom：本请求的压缩结果缓存（同请求多个勾选候选复用一次压缩）
        compressor = plugin_center.active_compressor()  # 已启用的压缩插件，未启用为 None（零开销旁路）
        # v2.13.3 Switch 切换：决策日志 requested 记 switch:local/net（面板调用记录即显示走了哪侧）
        _req_log = f"switch:{switch_role}" if switch_role else requested_model
        estimated = self._estimate_tokens(req)
        est_input = self._estimate_input_tokens(req)
        has_images = self._has_images(req)
        max_attempts = len(self.registry) + 1
        actual_calls: list[dict] = []
        override_id = self.single_override.get(pool_name)
        fb_name = self.pools.get(pool_name, {}).get("fallback_pool")
        use_fallback = False
        last_overflow = None            # 最近一次"上下文超限 400"（用于整池失败时透传原文）
        last_failure_overflow = False

        for _ in range(max_attempts):
            if use_fallback:
                if not fb_name:
                    break
                entry, steps = await self.select_model(fb_name, None, estimated, exclude=tried, has_images=has_images,
                                                       required_json_output=required_json_output, est_input=est_input,
                                                       caller_key_id=caller_key_id)
            else:
                entry, steps = await self.select_model(pool_name, requested_model, estimated, exclude=tried, has_images=has_images,
                                                       required_json_output=required_json_output, est_input=est_input,
                                                       switch_role=switch_role, caller_key_id=caller_key_id)
            if steps:
                actual_calls.extend(s for s in steps if s["reason"] != "already_tried")

            if entry is None:
                # v2.13.3 Switch 请求不升级兜底：兜底池模型不属于任何侧，滑过去=静默跨侧，宁可 503 让客户端重试
                if not use_fallback and fb_name and not switch_role:
                    use_fallback = True
                    continue
                break
            tried.add(entry.id)

            # Headroom 选配插件（方案A）：同非流式——勾选模型接单时才压缩，旁路语义一致
            # 压缩 hook 由插件中心路由：Headroom 插件启用且该模型勾选时才压缩，其余一律原文旁路
            req_use = (await compressor.compress_entry(entry, req, pool_name, caller, _hr_cache)) if compressor else req

            try:
                last_reason = actual_calls[-1]["reason"] if actual_calls else ""
                if last_reason in ("selected", "single_override_selected", "affinity_selected") and actual_calls[-1]["model"] == entry.id:
                    if use_fallback:
                        actual_calls[-1]["reason"] = "fallback_selected"
                else:
                    actual_calls.append({"model": entry.id, "reason": "fallback_selected" if use_fallback else "selected"})
                # v2.12.3 搜索两步式第 2 步（流式）：见 _search_summary_stream 注释。
                # 返回 None（总结不可用）时不 return，继续走下面的原有合成流 → 客户端拿到裸列表。
                if allow_search_summary and getattr(entry, "summary_pool", ""):
                    _sstream = await self._search_summary_stream(entry, req, pool_name, _req_log,
                                                                 caller, actual_calls)
                    if _sstream is not None:
                        return _sstream, entry, actual_calls
                # 决策日志后置（v2.10.8）：由 _wrap_stream 结束时一次性写入（含 final actual_tokens），
                # INSERT 移出 TTFB 关键路径；预取即失败的尝试不产生独立行，其切换步骤随后续尝试/最终失败日志记录
                dctx = {"pool": pool_name, "requested": _req_log,
                        "estimated": self._estimate_effective(entry, req), "caller": caller,
                        "steps": actual_calls}
                stream = await self.execute_stream(entry, req_use, decision_ctx=dctx)
                # 预取首个分片：真正发起上游连接并检查 HTTP 状态。
                # 连接失败 / 429 / HTTP 错误会在此处抛出，从而触发下面的回退逻辑；
                # 否则流式请求会"假成功"（日志显示选中但实际无响应、不兜底）。
                got_first = False
                first = None
                try:
                    first = await stream.__anext__()
                    got_first = True
                except StopAsyncIteration:
                    got_first = False

                async def _replay(got=got_first, first=first, rest=stream):
                    if got:
                        yield first
                    async for chunk in rest:
                        yield chunk

                # 流建立成功后才计费（按次计费计 1 次；按 token 计费由 _wrap_stream 结束时按实际 token 计）
                # v2.11.39：预扣入 bulk 单事务——_charge_rolling_5h 的"重置窗口+入账"原子化，
                # 不再出现窗口已重置而用量未记的半写状态
                async with db.bulk():
                    if entry.token_type == "gift" and entry.billing_mode == "request":
                        await db.add_gift_usage(entry.id, 1)
                    elif entry.token_type == "daily" and entry.billing_mode == "request":
                        await db.add_daily_usage(entry.id, 1)
                    elif entry.token_type == "rolling_5h" and entry.billing_mode == "request":
                        await self._charge_rolling_5h(entry, 1)
                self._invalidate_quota_cache(entry.id)

                last_reason = actual_calls[-1]["reason"] if actual_calls else ""
                if last_reason in ("selected", "single_override_selected") and actual_calls[-1]["model"] == entry.id:
                    if use_fallback:
                        actual_calls[-1]["reason"] = "fallback_selected"
                else:
                    actual_calls.append({"model": entry.id, "reason": "fallback_selected" if use_fallback else "selected"})
                return _replay(), entry, actual_calls
            except RateLimitError:
                entry.cooldown_until = time.time() + 2
                logger.warning(
                    f"[上游429-流式] pool={pool_name} model={entry.id} req_model={requested_model or '-'} "
                    f"caller={caller!r} 冷却2s"
                )
                actual_calls.append({
                    "model": entry.id,
                    "reason": "fallback_switch_429" if use_fallback else "switch_429",
                    "detail": {"cooldown_sec": 2, "status": 429},
                })
                if override_id and not use_fallback and not switch_role:
                    use_fallback = True
                continue
            except Exception as e:
                # 按异常类型分发冷却（v2.10.5）：5xx→5s，网络→5s，其他→5s（上下文超限 400 不冷却）
                status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
                # 上下文超限（400 + context length 类报错）：请求过大、模型本身健康——不冷却，
                # 继续尝试其他候选；整池都容不下时把该 400 原样透传给客户端（与直连行为一致）
                if status == 400 and _is_context_overflow_error(e):
                    last_overflow = e
                    last_failure_overflow = True
                    logger.warning(
                        f"[上游上下文超限-流式] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=400 不冷却，尝试下一候选 | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "context_overflow",
                        "detail": {"status": 400, "no_cooldown": True, "error": str(e)[:500]},
                    })
                    if override_id and not use_fallback and not switch_role:
                        use_fallback = True
                    continue
                # 图片格式上游不认——同非流式分支：不冷却换下一候选直至兜底池，整链失败透传原文
                if status == 400 and _is_image_unsupported_error(e):
                    last_overflow = e
                    last_failure_overflow = True
                    logger.warning(
                        f"[图片格式不支持-流式] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=400 不冷却，换下一候选 | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "image_format_unsupported",
                        "detail": {"status": 400, "no_cooldown": True, "error": str(e)[:500]},
                    })
                    if override_id and not use_fallback and not switch_role:
                        use_fallback = True
                    continue
                # 问题30（v2.12.3）：确定性请求缺陷 400——同非流式分支，不冷却不切换直接透传
                if status == 400 and _is_request_defect_error(e):
                    last_overflow = e
                    last_failure_overflow = True
                    logger.warning(
                        f"[请求缺陷400透传-流式] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=400 不冷却不切换，结束重试 | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "request_defect_400",
                        "detail": {"status": 400, "no_cooldown": True, "no_switch": True, "error": str(e)[:500]},
                    })
                    await db.log_decision(pool_name, _req_log, None,
                                          self._estimate_effective(entry, req), actual_calls, caller)
                    break
                # 本地模型切换窗口透传——同非流式分支，503 qwen_switching 不冷却不切换直接透传
                if status == 503 and "qwen_switching" in _upstream_error_body(e).lower():
                    logger.warning(
                        f"[切换中透传-流式] pool={pool_name} model={entry.id} caller={caller!r} "
                        f"status=503 不冷却不切换，透传 retry_after | {str(e)[:180]}"
                    )
                    actual_calls.append({
                        "model": entry.id,
                        "reason": "switching_passthrough",
                        "detail": {"status": 503, "no_cooldown": True, "no_switch": True},
                    })
                    await db.log_decision(pool_name, _req_log, None,
                                          self._estimate_effective(entry, req), actual_calls, caller)
                    raise ContextOverflowPassThrough(503, _upstream_error_body(e))
                last_failure_overflow = False
                if isinstance(e, httpx.HTTPStatusError) and status is not None and 500 <= status < 600:
                    cooldown_sec = 2
                elif isinstance(e, (httpx.TimeoutException, httpx.ConnectError)):
                    cooldown_sec = 2
                else:
                    cooldown_sec = 2
                entry.cooldown_until = time.time() + cooldown_sec
                if isinstance(e, httpx.PoolTimeout):
                    await self._note_pool_timeout(entry)  # 问题31 自愈熔断
                detail = {"cooldown_sec": cooldown_sec, "error_type": type(e).__name__}
                if status is not None:
                    detail["status"] = status
                err_msg = str(e)
                if err_msg:
                    detail["error"] = err_msg[:500]
                # 详细错误日志：含上游原始响应体（前 600 字符）
                resp_obj = getattr(e, "response", None)
                resp_body = ""
                if resp_obj is not None:
                    try:
                        await resp_obj.aread()
                        resp_body = resp_obj.text or ""
                    except Exception:
                        resp_body = ""  # 流式响应未读 body 时降级为空，避免 ResponseNotRead 二次异常
                entry_url = getattr(entry, "base_url", "") or ""
                logger.error(
                    f"[上游错误-流式] pool={pool_name} model={entry.id} req_model={requested_model or '-'} "
                    f"caller={caller!r} status={status} type={type(e).__name__} "
                    f"cooldown={cooldown_sec}s url={entry_url}"
                )
                if err_msg:
                    logger.error(f"[上游错误-流式] 异常消息: {err_msg[:300]}")
                if resp_body:
                    logger.error(f"[上游错误-流式] 上游响应体: {resp_body[:600]}")
                actual_calls.append({
                    "model": entry.id,
                    "reason": "fallback_switch_error" if use_fallback else "switch_error",
                    "detail": detail,
                })
                if override_id and not use_fallback and not switch_role:
                    use_fallback = True
                continue

        if last_failure_overflow and last_overflow is not None:
            # 整池都无法容纳该请求：把上游上下文超限 400 原样透传（与直连一致，客户端可据此自愈）
            await db.log_decision(pool_name, _req_log, None, estimated, actual_calls, caller)
            raise ContextOverflowPassThrough(400, _upstream_error_body(last_overflow))
        await db.log_decision(pool_name, _req_log, None, estimated, actual_calls, caller)
        return None, None, actual_calls

    @staticmethod
    async def _speedtest_embedding(provider, entry: ModelEntry) -> dict:
        """嵌入模型测速：/embeddings 短文本（chat/completions 对嵌入模型必然 400，
        与编辑界面 /admin/test_model 的 embedding 分支同口径）。"""
        start = time.perf_counter()
        try:
            data = await provider.embeddings(
                EmbeddingRequest(model=entry.name, input="speed test"), entry.name, {})
            elapsed = time.perf_counter() - start
            tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
            return {"status": "ok", "latency_ms": round(elapsed * 1000), "tokens": tokens,
                    "tps": round(tokens / elapsed, 1) if elapsed > 0 and tokens else 0}
        except RateLimitError:
            return {"status": "rate_limited", "latency_ms": round((time.perf_counter() - start) * 1000)}
        except Exception as e:
            return {"status": "error", "error": str(e), "latency_ms": round((time.perf_counter() - start) * 1000)}

    @staticmethod
    async def _speedtest_rerank(provider, entry: ModelEntry) -> dict:
        """重排模型测速：/rerank 短文本（chat/completions 对重排模型必然 400）。"""
        start = time.perf_counter()
        try:
            data = await provider.rerank(
                RerankRequest(model=entry.name, query="speed test",
                              documents=["hello world", "gateway rerank test"]), entry.name, {})
            elapsed = time.perf_counter() - start
            tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
            return {"status": "ok", "latency_ms": round(elapsed * 1000), "tokens": tokens,
                    "tps": round(tokens / elapsed, 1) if elapsed > 0 and tokens else 0}
        except RateLimitError:
            return {"status": "rate_limited", "latency_ms": round((time.perf_counter() - start) * 1000)}
        except Exception as e:
            return {"status": "error", "error": str(e), "latency_ms": round((time.perf_counter() - start) * 1000)}

    async def speedtest(self, model_ids: list[str] | None = None) -> list[dict]:
        if model_ids is None:
            targets = list(self.registry.keys())
        else:
            targets = list(model_ids)
        results = []

        async def test_one(mid: str):
            entry = self.registry.get(mid)
            if not entry:
                return {"model_id": mid, "status": "not_found"}
            provider = self._get_provider(entry)
            # embedding/rerank 按模态走对应协议短测（provider 无该方法时回退 chat 测速）
            if entry.modality == "embedding" and hasattr(provider, "embeddings"):
                r = await self._speedtest_embedding(provider, entry)
            elif entry.modality == "rerank" and hasattr(provider, "rerank"):
                r = await self._speedtest_rerank(provider, entry)
            else:
                r = await provider.speedtest(entry.name)
            r["model_id"] = mid
            r["model_name"] = entry.name
            r["provider"] = entry.provider
            if r.get("status") == "ok" and r.get("latency_ms") is not None:
                self._record_latency(entry, r["latency_ms"])
                # Record usage from speed test
                tokens = r.get("tokens", 0)
                if tokens > 0:
                    await db.add_model_call(entry.id, tokens)
                    if entry.token_type == "gift":
                        await db.add_gift_usage(entry.id, tokens)
                    elif entry.token_type == "one_time":
                        await db.add_one_time_usage(entry.id, tokens)
                    elif entry.token_type == "rolling_5h":
                        await self._charge_rolling_5h(entry, tokens)
                    else:
                        await db.add_daily_usage(entry.id, tokens)
                    self._invalidate_quota_cache(entry.id)
                    r["usage_recorded"] = tokens
            return r

        tasks = [test_one(mid) for mid in targets]
        results = await asyncio.gather(*tasks)
        return list(results)

    async def get_stats(self) -> list[dict]:
        # v2.11.41 批量化：今昨两天统计 + token_usage（含懒重置）+ one_time/5h 状态
        # 一次临界区取回（原每模型 4~8 次锁内查询 × 48 模型 → 1 次快照 + gift 逐个结算）
        from zoneinfo import ZoneInfo as _ZI
        now_dt = datetime.now(_ZI("Asia/Shanghai"))
        today = now_dt.date().isoformat()
        yday = (now_dt.date() - timedelta(days=1)).isoformat()
        snap = await db.get_stats_snapshot([today, yday])
        stats = []
        for entry in self.registry.values():
            s = {
                "id": entry.id,
                "name": entry.name,
                "provider": entry.provider,
                "provider_id": entry.provider_id,   # 按供应商分组视图用（entry.provider 是协议名，非供应商）
                "token_type": entry.token_type,
                "billing_mode": entry.billing_mode,
                "is_free": entry.is_free,
                "modality": entry.modality,
                "valve_pct": entry.valve_pct,
                "unit": "次" if entry.billing_mode == "request" else "tokens",
                "context_window": entry.context_window,
                "rpm_limit": entry.rpm_limit,
                "tpm_limit": entry.tpm_limit,
                "max_concurrency": entry.max_concurrency,
                "active_requests": entry.active_requests,
                "waiting_requests": entry.waiting_requests,
                "cooldown_until": entry.cooldown_until,
                "current_rpm": db.get_rpm(entry.id),
                "current_tpm": db.get_tpm(entry.id),
                "latency_ms": entry.latency_ms,
                "cost_enabled": entry.cost_enabled,
            }
            td = snap["stats"].get(entry.id, {}).get(today, {"request_count": 0, "total_tokens": 0})
            s["today_requests"] = td["request_count"]
            s["today_tokens"] = td["total_tokens"]
            # 累计口径（按付费量视图排序用）：全历史次数/token + 缓存计费累计（单价在前端 cost_prices 配置）
            lt = snap.get("lifetime", {}).get(entry.id) or {}
            s["total_requests_all"] = int(lt.get("requests") or 0)
            s["total_tokens_all"] = int(lt.get("tokens") or 0)
            ct = snap.get("cache_totals", {}).get(entry.id) or {}
            s["cost_tokens"] = {"calls": int(ct.get("calls") or 0), "hit": int(ct.get("hit") or 0),
                                "miss": int(ct.get("miss") or 0), "out": int(ct.get("out") or 0)}
            if entry.token_type == "one_time":
                state = snap["one_time"].get(entry.id)
                if state:
                    s["used_tokens"] = state["used_tokens"]
                    s["max_tokens"] = entry.max_tokens
                    s["expired"] = bool(state["expired"])
                    s["created_at"] = state["created_at"]
                else:
                    s["used_tokens"] = 0
                    s["max_tokens"] = entry.max_tokens
                    s["expired"] = False
            elif entry.token_type == "rolling_5h":
                state = snap["rolling5h"].get(entry.id)
                now = time.time()
                if state and (now - state["window_start"]) < ROLLING_5H_SECONDS:
                    used = state["used_amount"]
                    remaining = int(ROLLING_5H_SECONDS - (now - state["window_start"]))
                else:
                    used = 0
                    remaining = ROLLING_5H_SECONDS
                s["daily_used_tokens"] = used
                s["daily_token_limit"] = entry.daily_token_limit
                s["daily_remaining"] = max(0, entry.daily_token_limit - used) if entry.daily_token_limit > 0 else -1
                s["refresh_time"] = ""
                s["window_remaining_sec"] = remaining
            elif entry.token_type == "gift" and entry.daily_token_limit > 0:
                # 余额返还制统计口径（用户确认）：
                # 使用量 = 今日自然日消耗（真实值，不随补账窗口变化、不被上限钳制）；
                # 当前可用总额（分母候选）分两段——补账时刻前 = 昨日剩余，补账时刻后 = 昨日剩余 + 今日已补，
                # 计费上限 = min(当前可用总额, 用户设置上限)；预检同源（balance≤0 或 今日消耗≥上限 即拒）。
                # 预计补账 = min(最近一个自然日消耗, 返还上限)——14:00 前指今日将到账的（按昨日），
                # 14:00 后指明日将到账的（按今日已耗）。人工校准值持久于 gift_state/自然日统计，优先于系统重算。
                balance = await db.get_gift_balance(entry.id, entry.daily_token_limit, entry.refresh_time, entry.gift_grant_cap)
                today_usage = int(td.get("total_tokens", 0) or 0)
                ystat = snap["stats"].get(entry.id, {}).get(yday, {"total_tokens": 0})
                yday_usage = int(ystat.get("total_tokens", 0) or 0)
                try:
                    hh, mm = (int(x) for x in (entry.refresh_time or "00:00").split(":"))
                except ValueError:
                    hh, mm = 0, 0
                grant_dt = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
                after_grant = now_dt >= grant_dt
                state = await db.get_gift_state(entry.id)
                y_left = int(state.get("yesterday_leftover", 0) or 0)
                g_amt = int(state.get("last_grant_amount", 0) or 0)
                pool = y_left + (g_amt if after_grant else 0)  # 今日总额池（14:00 前=昨日剩余，后=昨日剩余+今日已补）
                pending = min((today_usage if after_grant else yday_usage), entry.gift_grant_cap)  # 补账量只受"每日采集额度"限制，不受用户本地上限钳制
                s["gift_refund"] = True
                s["gift_grant_cap"] = entry.gift_grant_cap  # 每日返还上限（编辑界面可填）
                s["gift_balance"] = max(0, balance)       # 剩余（若现在停用）
                s["gift_pool"] = pool                     # 当前可用总额（ⓘ 展示 + 分母候选）
                s["gift_yesterday_leftover"] = y_left     # 昨日剩余（0 点快照，校准同步）
                s["gift_last_grant_amount"] = g_amt if after_grant else 0  # 今日已到账（14:00 前恒 0）
                s["gift_usage_today"] = today_usage       # 大数字：今日自然日真实消耗（不被上限钳制）
                s["gift_pending_grant"] = pending         # 右下角：预计补账额度（下次到账）
                s["gift_cal_yesterday"] = y_left
                s["gift_cal_grant"] = g_amt if after_grant else pending  # 校准注记：14:00 前显示预计到账（含校准改写值），后显示已到账
                s["gift_cal_usage"] = today_usage
                s["gift_yesterday_usage"] = yday_usage
                s["daily_used_tokens"] = today_usage
                s["daily_token_limit"] = entry.daily_token_limit
                s["daily_remaining"] = max(0, balance)
                s["refresh_time"] = entry.refresh_time
            else:
                used = snap["daily"].get(entry.id, {}).get("used_tokens", 0)
                s["daily_used_tokens"] = used
                s["daily_token_limit"] = entry.daily_token_limit
                s["daily_remaining"] = max(0, entry.daily_token_limit - used) if entry.daily_token_limit > 0 else -1
                s["refresh_time"] = entry.refresh_time
                s["timezone"] = entry.timezone
            stats.append(s)
        return stats

    def list_models(self) -> list[dict]:
        result = []
        for entry in self.registry.values():
            result.append({
                "id": entry.id,
                "name": entry.name,
                "provider": entry.provider,
                "token_type": entry.token_type,
                "billing_mode": entry.billing_mode,
                "is_free": entry.is_free,
                "modality": entry.modality,
                "context_window": entry.context_window,
            })
        return result

    def pool_names(self) -> list[str]:
        return list(self.pools.keys())

    def list_model_names(self) -> list[str]:
        return list(self.by_name.keys())
