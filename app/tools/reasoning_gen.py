"""思考映射「文档生成器」：把用户粘贴的模型官方接入文档交给一次 LLM 调用，
解析成中转站统一六档 reasoning_map JSON。v2.18.0。

与探测器（probe_reasoning：真实打上游逐参数族试写法）互补：
- 探测 = 实证校准（消耗上游请求，结论最可信）
- 文档生成 = 零上游成本快速上手（读文档一次出结果，RESERVED_KEYS 兜底防幻觉）

调用模式照抄 search_summary（baidusearch 总结）：进程内 pool.execute_with_fallback
选池直调，429 冷却/候选切换/用量入账/决策日志白拿；allow_search_summary=False 杜绝递归。

extract_and_validate 三态判定（对齐产品语义）：
- ok    → 建议映射合法（档位键 ⊆ LEVELS、片段为非空 dict、不触保留键）
- empty → 无 JSON / 空映射 / 输出没提思考参数（文档问题，提示用户重新提供）
- bad   → 拿到了非空 JSON 但格式不合规（解析失败/未知档位键/片段形态错/保留键），
          带错误清单供修复轮（build_repair_messages 再调一次 LLM 修复）修正。
"""
from __future__ import annotations

import json
import re

from app.core.reasoning import LEVELS, RESERVED_KEYS, _LEVEL_INDEX

DOC_MAX_CHARS = 40000          # 送进 LLM 的文档全文上限（超出截断，报告里标注）
GEN_MAX_TOKENS = 2000          # 生成调用输出上限（六档 JSON 很小，足够冗余）
SUPPORTED_PROTOCOLS = ("openai", "openai_responses", "anthropic")

_LEVELS_TEXT = "/".join(LEVELS)
_RESERVED_TEXT = "、".join(sorted(RESERVED_KEYS))

# 各协议常用写法（文档与惯例冲突时，以文档为准）
_PROTOCOL_CONVENTIONS = """- OpenAI Compatible / OpenAI Responses 上游（片段注入 chat 请求体，Responses 协议由网关自动翻译）：
  档位 {"reasoning_effort": "minimal|low|medium|high|max"}；关闭思考常见写法
  {"reasoning": {"enabled": false}}（OpenRouter）、{"enable_thinking": false}（DeepSeek/Qwen）、
  {"thinking": {"type": "disabled"}}；本地 vLLM Qwen3 用 {"chat_template_kwargs": {"enable_thinking": false}}；
  不支持真正关闭时省略 off 档
- Anthropic 上游：档位 {"thinking": {"type": "enabled", "budget_tokens": N}}，
  预算阶梯 minimal=1024、low=4096、medium=10240、high=20480、max=32768；关闭 {"thinking": {"type": "disabled"}}"""

_GEN_RULES = f"""目标 JSON 格式：
1. 顶层键只能取：{_LEVELS_TEXT}（统一思考档位，从关到最强）
2. 每档的值是一个 JSON 对象：请求该上游时应注入到请求体顶层的参数片段
3. 只写文档支持的档位：思考不可关闭则省略 off；只有开/关无档位梯度则 minimal~max 全部用同一段落写"开"
4. 禁止出现这些键（网关保留传输字段，出现即校验失败）：{_RESERVED_TEXT}

各协议常用写法（{_PROTOCOL_CONVENTIONS}）

输出要求：只输出一个 JSON 对象，不要任何解释文字或 markdown 代码围栏。
若文档中完全没有任何思考/推理参数相关内容，输出 {{}}。"""

GEN_SYSTEM = (
    "你是 LLM API 网关的思考参数映射配置专家。任务：阅读给定模型的官方接入文档，"
    "产出该模型思考（推理/思维链）参数的统一档位映射 JSON。\n\n" + _GEN_RULES
)


def build_gen_messages(doc_text: str, protocol: str, upstream_name: str, hint: str = "") -> list[dict]:
    """首轮生成：文档全文（超 DOC_MAX_CHARS 截断）+ 上游身份 + 可选同源兄弟实测提示。"""
    doc = (doc_text or "").strip()[:DOC_MAX_CHARS]
    user = (f"【上游模型名】{upstream_name}\n【上游协议】{protocol}\n"
            f"【官方接入文档全文】\n{doc}{hint}")
    return [{"role": "system", "content": GEN_SYSTEM}, {"role": "user", "content": user}]


def build_repair_messages(raw: str, errors: list[str]) -> list[dict]:
    """修复轮：只带规则回顾 + 校验错误 + 上次原输出，不重发长文档。"""
    system = ("你上一次的输出未通过 JSON 校验。请修正后重新输出。\n\n" + _GEN_RULES)
    user = (f"【校验错误】\n" + "\n".join(f"- {e}" for e in errors)
            + f"\n\n【你上次的输出】\n{(raw or '')[:4000]}")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def make_request(messages: list[dict]):
    """构造一次内部 Chat Completions 请求（走 pool 完整链路；同 search_summary 模式）。"""
    from app.core.models import ChatCompletionRequest, ChatMessage
    return ChatCompletionRequest(
        model="__reasoning_gen__",
        messages=[ChatMessage(role=m["role"], content=m["content"]) for m in messages],
        stream=False,
    )


async def call_llm(pool_obj, pool_name: str, messages: list[dict]) -> str:
    """选池直调一次（非流式），返回首候选正文文本；全候选失败抛 RuntimeError。"""
    resp, _tokens, _steps = await pool_obj.execute_with_fallback(
        pool_name, make_request(messages), None, "reasoning-gen", allow_search_summary=False)
    if resp is None or not getattr(resp, "choices", None):
        raise RuntimeError(f"生成池 '{pool_name}' 全部候选失败")
    return (resp.choices[0].message.content or "").strip()


def _locate_json(text: str) -> tuple[bool, str]:
    """定位 JSON 候选串。返回 (找到与否, 候选文本)。优先 ```json 围栏，退而求首{到末}。"""
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        return True, m.group(1)
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        return False, ""
    return True, text[i:j + 1]


def extract_and_validate(raw: str, protocol: str) -> dict:
    """解析并校验 LLM 输出，返回 {status: ok|empty|bad, map, errors, warnings}。

    empty：输出里根本没有 JSON / JSON 解析后是空映射 —— 视为文档没有思考参数信息。
    bad：  有 JSON 候选但解析不过、或顶层不是对象 —— 交修复轮再试一次。
    """
    warnings: list[str] = []
    text = (raw or "").strip()
    if not text:
        return {"status": "empty", "map": {}, "errors": ["上游返回空文本"], "warnings": warnings}
    parsed = None
    brace_found, candidate = _locate_json(text)
    for cand in ([candidate] if brace_found else []) + [text]:
        try:
            parsed = json.loads(cand)
            break
        except Exception:
            continue
    if parsed is None:
        if brace_found:  # 有 JSON 块但语法坏 → 可修复
            return {"status": "bad", "map": {}, "errors": ["JSON 解析失败（语法错误）"], "warnings": warnings}
        return {"status": "empty", "map": {}, "errors": ["输出中未找到 JSON"], "warnings": warnings}
    if not isinstance(parsed, dict):
        return {"status": "bad", "map": {}, "errors": ["顶层不是 JSON 对象"], "warnings": warnings}
    if not parsed:
        return {"status": "empty", "map": {}, "errors": ["空映射（文档未包含思考参数信息）"], "warnings": warnings}

    errors: list[str] = []
    out: dict = {}
    for k, v in parsed.items():
        key = str(k).strip().lower()
        if key not in _LEVEL_INDEX:
            errors.append(f"未知档位键 '{k}'（只允许 {_LEVELS_TEXT}）")
            continue
        if not isinstance(v, dict) or not v:
            errors.append(f"档位 '{k}' 的片段必须是非空 JSON 对象")
            continue
        bad_keys = sorted(str(fk) for fk in v if str(fk) in RESERVED_KEYS)
        if bad_keys:
            errors.append(f"档位 '{k}' 含禁用键 {bad_keys}（网关保留传输字段）")
            continue
        out[key] = v
    if errors:
        return {"status": "bad", "map": {}, "errors": errors, "warnings": warnings}

    ordered = {k: out[k] for k in LEVELS if k in out}
    # 协议 sanity：形态与协议明显不符只提醒不硬拒（文档优先于惯例；off 档跨族复用常见，不做检查）
    _levels_only = {lv: f for lv, f in ordered.items() if lv != "off"}
    if protocol == "anthropic":
        if _levels_only and any("thinking" not in f for f in _levels_only.values()):
            warnings.append("anthropic 协议上游存在非 thinking 形态的档位片段，请人工确认")
    elif protocol in ("openai", "openai_responses"):
        if _levels_only and all(set(f) == {"thinking"} for f in _levels_only.values()):
            warnings.append("openai 协议上游的档位片段全部是 anthropic thinking 形态，请人工确认")
    return {"status": "ok", "map": ordered, "errors": [], "warnings": warnings}
