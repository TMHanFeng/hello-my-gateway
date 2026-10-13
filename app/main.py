import os
import time
import json
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Depends, Response
from fastapi.responses import StreamingResponse, RedirectResponse, HTMLResponse, JSONResponse
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import ValidationError
from app.core.models import ChatCompletionRequest, EmbeddingRequest, RerankRequest
from app.gateway.pool import ModelPool, ContextOverflowPassThrough
from app.core.config import load_config
from app.core.database import init_db, close_db
from app.core import database as db
from app.core import keyauth
from app.core import reasoning
from app.core.scheduler import start_scheduler, sync_all_refresh_times
from app.core.paths import STATIC_DIR, ensure_runtime_dirs
from app.admin.routes import router as admin_router, GATEWAY_VERSION, GATEWAY_COMMIT, get_gateway_version
from app.plugins.manager import plugin_center
from app.plugins.routes import router as plugins_router
from app.core.format_adapter import (
    is_anthropic_request,
    anthropic_to_openai,
    openai_to_anthropic_response,
    openai_sse_to_anthropic,
)
from app.core.responses_adapter import (
    ResponsesFormatError,
    responses_to_openai,
    openai_to_responses_response,
    openai_sse_to_responses,
)

import logging
from app.core.logging_config import setup_logging, LOG_FILE
logger = logging.getLogger(__name__)


def server_bind():
    """返回 (host, port)：优先环境变量 MODEL_GATEWAY_HOST/PORT（或 --host/--port 命令行），否则读 config.json。"""
    cfg = load_config().get("server", {})
    host = os.environ.get("MODEL_GATEWAY_HOST") or cfg.get("host", "127.0.0.1")
    port = int(os.environ.get("MODEL_GATEWAY_PORT") or cfg.get("port", 8650))
    return host, port


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_runtime_dirs()  # 全新克隆 data/ logs/ backup/ 均不在版本库，先建齐（日志/建库/配置备份依赖）
    setup_logging()
    await init_db()
    await sync_all_refresh_times()
    start_scheduler()
    # 余量监控工位：启动即覆盖落一份当前状态（cheackresult.json 恒存在）+ 独立刷新服务端口
    from app.core import quota_server
    from app.core.quota_providers import write_result_file
    try:
        await write_result_file()
    except Exception:
        logger.exception("[余量] 启动落盘 cheackresult.json 失败")
    await quota_server.start()
    # 插件中心：触发已启用插件的 on_startup（如 Headroom 预热库加载；未装库/未启用静默旁路）
    plugin_center.startup(app)
    host, port = server_bind()
    base = f"http://{host}:{port}"
    logger.info(f"Model Gateway 启动 | 后台: {base}/admin/  {base}/hfadmin | 插件: {base}/admin/plugins | 日志: {LOG_FILE}")
    yield
    plugin_center.shutdown()
    await quota_server.stop()
    await pool.close_all()
    await close_db()


app = FastAPI(title="Model Gateway", lifespan=lifespan)
# #47 面板提速：gzip 压缩大响应（双面板 HTML ~271KB → ~60KB；管理 API JSON 同样受益），
# 本地 CPU 开销微秒级，远程访问传输量降 ~78%
app.add_middleware(GZipMiddleware, minimum_size=2048)
app.include_router(admin_router)
app.include_router(plugins_router)
pool = ModelPool()


async def verify_key(request: Request) -> dict:
    """认证：服务器密钥(管理员账号) / 管理员 Key / 用户 Key。返回认证上下文。"""
    config = load_config()
    expected = config.get("server", {}).get("api_key", "")
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    # Anthropic SDK 用 x-api-key 请求头认证：无 Bearer token 时兜底
    if not token:
        token = request.headers.get("x-api-key", "").strip()
    # 未配置服务器密钥时保持向后兼容：全部放行
    if not expected:
        return {"kind": "server_admin", "key": None}
    if token and token == expected:
        return {"kind": "server_admin", "key": None}
    if token:
        rec = await db.get_api_key_by_secret_or_previous(token)
        if rec and rec.get("enabled"):
            # 到期自动轮换：旧 secret 在宽限期内仍可认证，用轮换后的新记录继续本次认证（用户无感）
            rec = await keyauth.maybe_rotate_expired(rec) or rec
            return {"kind": "key_admin" if rec["type"] == "admin" else "key_user", "key": rec}
    raise HTTPException(status_code=401, detail="Invalid API key")


async def require_admin(auth: dict = Depends(verify_key)):
    """仅管理员（服务器密钥或管理员 Key）可访问：用量统计 / 测速。"""
    if auth["kind"] == "key_user":
        raise HTTPException(status_code=403, detail="用户 API Key 无权访问该接口")
    return auth


def _resolve(model_field: str) -> str | None:
    # Externally only model pools are callable; individual models are not exposed.
    if not model_field or model_field == "auto":
        return "auto"
    if model_field in pool.pools:
        return model_field
    return None


def _wrap_key_stream(stream, key: dict, billing_mode: str):
    """流式响应 Key 计量（用户 Key / 管理员类型 Key）：按 token 捕获 usage，按次则计 1；流结束后入账。"""
    captured = 0

    async def gen():
        nonlocal captured
        try:
            async for chunk in stream:
                # 仅 usage 行需要解析：'"usage"' 子串预筛后其余行直接透传，零解析（对齐 pool._wrap_stream）
                if isinstance(chunk, str) and chunk.startswith("data: ") and "[DONE]" not in chunk and '"usage"' in chunk:
                    try:
                        obj = json.loads(chunk[6:].strip())
                        u = obj.get("usage")
                        if u and u.get("total_tokens"):
                            captured = u["total_tokens"]
                    except Exception:
                        pass
                yield chunk
        finally:
            # 问题31（v2.12.3）：async for 退出不会 aclose 被迭代对象——客户端断开时下游
            # pool/httpx 生成器链只能等 GC，连接池租约会滞留成"幽灵租约"堵死该模型。确定性关闭。
            try:
                await stream.aclose()
            except Exception:
                pass
            amount = 1 if billing_mode == "request" else captured
            if amount > 0:
                await keyauth.charge_key_usage(key, amount)

    return gen()


def _overflow_passthrough_response(e: ContextOverflowPassThrough):
    """上下文超限整池透传：原样返回上游 400 错误体（与直连行为一致，客户端可据此自愈）"""
    try:
        body_obj = json.loads(e.body) if e.body else None
    except Exception:
        body_obj = None
    if not isinstance(body_obj, dict):
        body_obj = {"error": {"message": e.body or "context length exceeded",
                              "type": "BadRequestError", "param": None, "code": e.status_code}}
    logger.warning(f"[上下文超限透传] status={e.status_code} body={str(e.body)[:220]}")
    return JSONResponse(status_code=e.status_code, content=body_obj)


def _responses_store_cb(ctx: dict | None):
    """Responses 状态化（v2.16.0）：流式 response.completed 事件前把完整 response 对象落库。
    store=false 或无 ctx 时返回 None（转换器零开销旁路）；落库失败不影响事件流收尾。"""
    if not ctx or not ctx.get("store"):
        return None

    async def _store(resp_obj: dict):
        await db.store_response(
            resp_obj.get("id", ""), ctx.get("input_items") or [], resp_obj,
            key_id=ctx.get("key_id"), ttl_hours=ctx.get("ttl_hours", 720),
        )

    return _store


async def _chat_handler(request: Request, auth: dict, forced_pool: str | None = None,
                        switch_role: str = "", body: dict | None = None,
                        inbound_format: str | None = None, responses_ctx: dict | None = None):
    # 请求体大小预检：Content-Length 超 20MB 直接拒绝（在解析 JSON 之前）
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="请求体过大（上限 20MB）")
    if body is None:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")
    # v2.13.3 Switch 切换（POST /{池名}）：池名来自 URL 路径，body.model 一律改写为池名
    if forced_pool:
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        body["model"] = forced_pool

    # responses 入站在端点层已归一为 chat：跳过 anthropic 嗅探（防 anthropic-version 头误判二次转换）
    is_anthropic = False if inbound_format == "responses" else is_anthropic_request(dict(request.headers), body)
    if is_anthropic:
        body = anthropic_to_openai(body)

    try:
        req = ChatCompletionRequest(**body)
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail="请求格式错误: " + str(e.errors(include_input=False, include_url=False))[:500],
        )

    if req.reasoning_effort is not None:
        _re = str(req.reasoning_effort).strip().lower()
        if _re != "auto" and reasoning.normalize_effort(_re) is None:
            raise HTTPException(
                status_code=422,
                detail=f"非法 reasoning_effort '{req.reasoning_effort}'，支持: {'/'.join(reasoning.LEVELS + ['auto'])}",
            )

    pool_name = forced_pool or _resolve(req.model or "auto")
    if pool_name is None:
        raise HTTPException(
            status_code=404,
            detail=f"未知模型池 '{req.model}'：对外仅可调用模型池（如 auto），不能直接指定单个模型",
        )

    key = auth.get("key")
    is_user_key = auth["kind"] == "key_user"
    if auth["kind"] == "server_admin":
        caller = "管理员"
    else:
        caller = key.get("name", "") if key else ""
    # v2.16.2 缓存亲和：路由亲和按 key id 绑定（改 Key 名不打散亲和）；服务器密钥直连无
    # key 记录 → None 不亲和。详见 pool._select_from_pool 的 affinity hook。
    caller_key_id = (key.get("id") if key else None) or None
    if is_user_key:
        if not keyauth.is_pool_allowed(key, pool_name):
            raise HTTPException(status_code=403, detail=f"该 API Key 无权访问模型池 '{pool_name}'")
        ok, reason = await keyauth.key_usage_available(key)
        if not ok:
            raise HTTPException(status_code=429, detail=f"API Key 用量已达限额: {reason}")

    has_images = pool._has_images(req)
    # json 输出硬门槛：请求带 response_format(type 以 json 开头) 时仅选 json_output=True 模型
    try:
        rf = req.response_format or {}
        required_json_output = isinstance(rf, dict) and str(rf.get("type", "")).lower().startswith("json")
    except Exception:
        required_json_output = False

    if req.stream:
        try:
            stream, entry, steps = await pool.execute_stream_with_fallback(
                pool_name, req, None, caller, required_json_output=required_json_output,
                switch_role=switch_role, caller_key_id=caller_key_id)
        except ContextOverflowPassThrough as e:
            return _overflow_passthrough_response(e)
        if stream is None:
            _detail = pool.failure_detail(steps, has_images)
            logger.error(f"[调用失败-流式] pool={pool_name} caller={caller!r} detail={_detail}")
            logger.error(f"[调用失败-流式] 决策明细: {steps}")
            raise HTTPException(status_code=503, detail=_detail)
        # v2.22.9：计费入账放宽为「带 Key 即入账」（管理员类型 Key 也写小时桶，用量历史不再全 0）；
        # 配额预检（上方 is_pool_allowed/key_usage_available）保持 is_user_key，管理员 Key 继续绕过
        if key:
            stream = _wrap_key_stream(stream, key, key.get("billing_mode", "token"))
        if is_anthropic:
            stream = openai_sse_to_anthropic(stream)
        elif inbound_format == "responses":
            stream = openai_sse_to_responses(stream, on_complete=_responses_store_cb(responses_ctx))

        async def generate():
            # 问题31（v2.12.3）：最外层确定性关闭——客户端断开/取消时由 finally 逐层传播
            # aclose 到 pool/_wrap_stream/httpx，租约即时归还，不再依赖 GC 兜底
            try:
                async for chunk in stream:
                    yield chunk
            finally:
                try:
                    await stream.aclose()
                except Exception:
                    pass

        return StreamingResponse(generate(), media_type="text/event-stream")

    try:
        response, tokens, steps = await pool.execute_with_fallback(pool_name, req, None, caller,
                                                                   required_json_output=required_json_output,
                                                                   switch_role=switch_role,
                                                                   caller_key_id=caller_key_id)
    except ContextOverflowPassThrough as e:
        return _overflow_passthrough_response(e)
    # === Issue 6 诊断日志（DEBUG 级别）===
    # 截断 content 再记日志：根 logger 为 DEBUG 时此分支恒真，整包 model_dump_json
    # 会序列化全部 choices 全文（推理模型可达数百 KB），拖慢每个非流式请求
    if logger.isEnabledFor(logging.DEBUG):
        if response is None:
            logger.debug("[gateway return] None")
        else:
            try:
                _c0 = response.choices[0] if response.choices else None
                logger.debug(
                    f"[gateway return] model={response.model} usage={response.usage.total_tokens}tok "
                    f"finish={_c0.finish_reason if _c0 else '-'} "
                    f"content={((_c0.message.content or '') if _c0 else '')[:200]!r} "
                    f"tool_calls={bool(_c0.message.tool_calls) if _c0 else False}"
                )
            except Exception:
                logger.debug("[gateway return] <日志序列化失败>")
    if response is None:
        _detail = pool.failure_detail(steps, has_images)
        logger.error(f"[调用失败] pool={pool_name} caller={caller!r} detail={_detail}")
        logger.error(f"[调用失败] 决策明细: {steps}")
        raise HTTPException(status_code=503, detail=_detail)
    if key:   # v2.22.9：带 Key 即入账（管理员类型 Key 也写小时桶）；服务器密钥 key=None 跳过
        amount = 1 if key.get("billing_mode") == "request" else response.usage.total_tokens
        if amount > 0:
            await keyauth.charge_key_usage(key, amount)
    if is_anthropic:
        return openai_to_anthropic_response(response.model_dump())
    if inbound_format == "responses":
        resp_obj = openai_to_responses_response(response)
        if responses_ctx and responses_ctx.get("store"):
            try:
                await db.store_response(resp_obj["id"], responses_ctx.get("input_items") or [], resp_obj,
                                        key_id=responses_ctx.get("key_id"),
                                        ttl_hours=responses_ctx.get("ttl_hours", 720))
            except Exception:
                logger.warning(f"[Responses存档失败] id={resp_obj.get('id')}", exc_info=True)
        return resp_obj
    return response


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, auth: dict = Depends(verify_key)):
    return await _chat_handler(request, auth)


@app.post("/v1/messages")
async def messages_endpoint(request: Request, auth: dict = Depends(verify_key)):
    # Anthropic Messages 格式端点：同处理逻辑（is_anthropic 因 anthropic-version 头为 True → 响应自动转 Anthropic）
    return await _chat_handler(request, auth)


def _as_input_items(effective_input) -> list:
    """状态化存档用：input 归一为 item 数组（字符串输入包成单条 user message item）。"""
    if isinstance(effective_input, list):
        return effective_input
    if isinstance(effective_input, str):
        return [{"type": "message", "role": "user", "content": effective_input}]
    return []


@app.post("/v1/responses")
async def responses_endpoint(request: Request, auth: dict = Depends(verify_key)):
    """OpenAI Responses API 端点（v2.16.0）：归一为 chat 格式后复用 _chat_handler 全链路
    （鉴权/池路由/fallback/计费/决策日志），响应侧转回 Responses 格式。
    状态化：previous_response_id 链展开 + item_reference 一级解析 + 存档（store 默认 true）。"""
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="请求体过大（上限 20MB）")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if body.get("background"):
        raise HTTPException(status_code=400, detail="background 模式暂不支持")
    if body.get("conversation"):
        raise HTTPException(status_code=400, detail="conversation 暂不支持（请使用 previous_response_id）")

    effective_input = body.get("input")
    prev_id = body.get("previous_response_id")
    if prev_id:
        prev = await db.get_response(str(prev_id))
        if prev is None:
            raise HTTPException(status_code=404, detail=f"previous_response_id '{prev_id}' 不存在或已过期")
        if isinstance(effective_input, str):
            # 字符串输入先包成 item，再与链历史拼接（list + str 会 TypeError）
            effective_input = [{"type": "message", "role": "user", "content": effective_input}]
        if isinstance(effective_input, list):
            resolved = []
            for it in effective_input:
                if isinstance(it, dict) and it.get("type") == "item_reference":
                    hit = next(
                        (o for o in prev["response"].get("output", [])
                         if isinstance(o, dict) and o.get("id") == it.get("id")),
                        None,
                    )
                    if hit is None:
                        raise HTTPException(
                            status_code=400,
                            detail=f"item_reference '{it.get('id')}' 不在所引用响应的 output 内",
                        )
                    resolved.append(hit)
                else:
                    resolved.append(it)
            effective_input = resolved
        # 链展开：存档 input_items 本就是链展开结果 → 一次查库拼接即可，无递归
        effective_input = (prev["input_items"] or []) + (prev["response"].get("output", []) or []) + (effective_input or [])
        body = {**body, "input": effective_input}

    try:
        chat_body = responses_to_openai(body)
    except ResponsesFormatError as e:
        raise HTTPException(status_code=400, detail=str(e))

    key = auth.get("key") or {}
    responses_ctx = {
        "store": bool(body.get("store", True)),
        "input_items": _as_input_items(effective_input),
        "key_id": key.get("id") if key else None,
        "ttl_hours": load_config().get("responses_store_ttl_hours", 720),
    }
    return await _chat_handler(request, auth, body=chat_body,
                               inbound_format="responses", responses_ctx=responses_ctx)


def _check_response_access(rec: dict, auth: dict):
    """GET/DELETE /v1/responses/{id} 权限：创建 Key 本人、管理员 Key 或服务器密钥。"""
    if auth["kind"] == "key_user":
        key = auth.get("key") or {}
        if not key or rec.get("key_id") != key.get("id"):
            raise HTTPException(status_code=403, detail="无权访问该 response")


@app.get("/v1/responses/{resp_id}")
async def responses_get(resp_id: str, auth: dict = Depends(verify_key)):
    """检索已存档的 response（store=true 时可用；重建完整 response 对象）。"""
    rec = await db.get_response(resp_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"response '{resp_id}' 不存在或已过期")
    _check_response_access(rec, auth)
    return rec["response"]


@app.delete("/v1/responses/{resp_id}")
async def responses_delete(resp_id: str, auth: dict = Depends(verify_key)):
    """删除已存档的 response（删除后 previous_response_id 引用将 404）。"""
    rec = await db.get_response(resp_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"response '{resp_id}' 不存在或已过期")
    _check_response_access(rec, auth)
    await db.delete_response(resp_id)
    return {"id": resp_id, "object": "response", "deleted": True}


@app.get("/v1/models")
async def list_models(auth: dict = Depends(verify_key)):
    if auth["kind"] == "key_user":
        allowed = keyauth.parse_allowed_pools(auth["key"])
        pool_names = [p for p in pool.pool_names() if p in allowed]
    else:
        pool_names = pool.pool_names()
    data = [
        {"id": pname, "object": "model", "owned_by": "gateway-pool"}
        for pname in pool_names
    ]
    return {"object": "list", "data": data}


@app.get("/v1/model/load")
async def model_load(model: str = "", auth: dict = Depends(verify_key)):
    """v2.11.44：调用方查询单个模型（而非模型池）的当前并发负载。

    GET /v1/model/load?model=模型ID → {model_id, max_concurrency, unlimited, active, waiting}
    active = 正在上游处理中（持有并发槽）；waiting = 排队等槽。"""
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")
    entry = pool.registry.get(model)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Model '{model}' not found")
    return {
        "model_id": model,
        "max_concurrency": entry.max_concurrency,
        "unlimited": entry.max_concurrency <= 0,
        "active": entry.active_requests,
        "waiting": entry.waiting_requests,
    }


@app.post("/v1/embeddings")
async def embeddings_handler(request: Request, auth: dict = Depends(verify_key)):
    """OpenAI 兼容 embedding 端点：仅匹配 modality=embedding 的模型，响应完全透传上游。"""
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="请求体过大（上限 20MB）")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    try:
        req = EmbeddingRequest(**body)
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail="请求格式错误: " + str(e.errors(include_input=False, include_url=False))[:500],
        )

    pool_name = _resolve(req.model or "auto")
    if pool_name is None:
        raise HTTPException(
            status_code=404,
            detail=f"未知模型池 '{req.model or 'auto'}'：对外仅可调用模型池，不能直接指定单个模型",
        )

    key = auth.get("key")
    is_user_key = auth["kind"] == "key_user"
    caller = "管理员" if auth["kind"] == "server_admin" else (key.get("name", "") if key else "")
    caller_key_id = (key.get("id") if key else None) or None  # v2.16.2 缓存亲和按 key id
    if is_user_key:
        if not keyauth.is_pool_allowed(key, pool_name):
            raise HTTPException(status_code=403, detail=f"该 API Key 无权访问模型池 '{pool_name}'")
        ok, reason = await keyauth.key_usage_available(key)
        if not ok:
            raise HTTPException(status_code=429, detail=f"API Key 用量已达限额: {reason}")

    response, tokens, steps = await pool.execute_embedding_with_fallback(pool_name, req, None, caller,
                                                                         caller_key_id=caller_key_id)
    if response is None:
        _detail = pool.failure_detail(steps, has_images=False)
        logger.error(f"[调用失败-embedding] pool={pool_name} caller={caller!r} detail={_detail}")
        logger.error(f"[调用失败-embedding] 决策明细: {steps}")
        raise HTTPException(
            status_code=503,
            detail=_detail,
        )
    if key:   # v2.22.9：带 Key 即入账（管理员类型 Key 也写小时桶）；服务器密钥 key=None 跳过
        usage = response.get("usage") or {}
        amount = 1 if key.get("billing_mode") == "request" else int(usage.get("total_tokens", 0) or tokens or 0)
        if amount > 0:
            await keyauth.charge_key_usage(key, amount)
    return response


@app.post("/v1/rerank")
async def rerank_handler(request: Request, auth: dict = Depends(verify_key)):
    """Jina/Cohere/SiliconFlow 兼容 rerank 端点：仅匹配 modality=rerank 的模型，响应完全透传上游。"""
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="请求体过大（上限 20MB）")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    try:
        req = RerankRequest(**body)
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail="请求格式错误: " + str(e.errors(include_input=False, include_url=False))[:500],
        )

    pool_name = _resolve(req.model or "auto")
    if pool_name is None:
        raise HTTPException(
            status_code=404,
            detail=f"未知模型池 '{req.model or 'auto'}'：对外仅可调用模型池，不能直接指定单个模型",
        )

    key = auth.get("key")
    is_user_key = auth["kind"] == "key_user"
    caller = "管理员" if auth["kind"] == "server_admin" else (key.get("name", "") if key else "")
    caller_key_id = (key.get("id") if key else None) or None  # v2.16.2 缓存亲和按 key id
    if is_user_key:
        if not keyauth.is_pool_allowed(key, pool_name):
            raise HTTPException(status_code=403, detail=f"该 API Key 无权访问模型池 '{pool_name}'")
        ok, reason = await keyauth.key_usage_available(key)
        if not ok:
            raise HTTPException(status_code=429, detail=f"API Key 用量已达限额: {reason}")

    response, tokens, steps = await pool.execute_rerank_with_fallback(pool_name, req, None, caller,
                                                                      caller_key_id=caller_key_id)
    if response is None:
        _detail = pool.failure_detail(steps, has_images=False)
        logger.error(f"[调用失败-rerank] pool={pool_name} caller={caller!r} detail={_detail}")
        logger.error(f"[调用失败-rerank] 决策明细: {steps}")
        raise HTTPException(
            status_code=503,
            detail=_detail,
        )
    if key:   # v2.22.9：带 Key 即入账（管理员类型 Key 也写小时桶）；服务器密钥 key=None 跳过
        usage = response.get("usage") or {}
        amount = 1 if key.get("billing_mode") == "request" else int(usage.get("total_tokens", 0) or tokens or 0)
        if amount > 0:
            await keyauth.charge_key_usage(key, amount)
    return response


# ================= 探测端点兼容（Ollama / Open WebUI） =================
# 中转站 / 客户端在启动与轮询时会按 Ollama 或 Open WebUI 协议探测本网关
# （/api/tags、/api/show、/props 等）。以下端点返回合理响应，避免 404 刷屏、
# 并让客户端"连接检测"通过；真实对话仍走 OpenAI / Anthropic 协议，互不影响。

@app.get("/api/tags")
async def oapi_tags():
    """Ollama 模型列表：列出所有池名，供客户端模型发现。"""
    _t = int(time.time())
    return {"models": [{"name": n, "model": n, "modified_at": None} for n in pool.pool_names()]}


@app.post("/api/show")
async def oapi_show(request: Request):
    """Ollama 模型详情：池名存在则返回基础信息，否则 404。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    name = (body.get("name") or body.get("model") or "").strip()
    if name not in pool.pool_names():
        raise HTTPException(status_code=404, detail=f"model '{name}' not found")
    return {
        "modelfile": "",
        "parameters": "",
        "template": "",
        "details": {
            "parent_model": "",
            "format": "gguf",
            "family": "",
            "families": None,
            "parameter_size": "",
            "quantization_level": "",
        },
        "model_info": {},
    }


@app.get("/api/v1/models")
async def oapi_v1_models():
    """部分 Ollama 兼容客户端会先探测 /api/v1/models 再回退 /v1/models。"""
    return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "model-gateway"} for n in pool.pool_names()]}


@app.get("/props")
@app.get("/v1/props")
async def webui_props():
    """Open WebUI 前端初始化探测：返回版本与能力标记，使其信任连接可用。"""
    return {
        "author": False,
        "database": True,
        "version": "v0.3.0",
        "auth": True,
        "pipelines": False,
    }


@app.get("/v1/models/{model_name}")
async def v1_model_detail(model_name: str):
    """OpenAI 模型详情端点：客户端以池名查询是否存在（如 GET /v1/models/localglm）。"""
    if model_name not in pool.pool_names():
        raise HTTPException(status_code=404, detail=f"未知模型池 '{model_name}'")
    return {"id": model_name, "object": "model", "created": int(time.time()), "owned_by": "model-gateway"}


@app.get("/stats")
async def stats(_=Depends(require_admin)):
    return {"models": await pool.get_stats()}


@app.post("/speedtest")
async def speedtest(request: Request, _=Depends(require_admin)):
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    model_ids = body.get("model_ids", None)
    results = await pool.speedtest(model_ids)
    return {"results": results}


@app.get("/")
async def root_redirect():
    """根路径友好跳转：浏览器直接打开端口时转到科技感管理面板，避免 404 造成"打不开"的错觉。"""
    return RedirectResponse("/hfadmin")


@app.get("/health")
async def health():
    return {"status": "ok", "time": int(time.time())}


@app.get("/version")
async def version_info():
    return {"version": GATEWAY_VERSION, "commit": GATEWAY_COMMIT}


# ================= 账号取 Key 端点（v2.17.0 账号权限管理，供中转站对接） =================
# GET /account/keys：Authorization: Bearer <config.account_db.query_token>（专用查询令牌，
# 与管理密码/模型调用 Key 完全分离）。account 传参：请求头 account: <email|username> 优先、
# 查询串 ?account= 兜底。返回该账号绑定的网关 Key 明文与类型标注（key_type 纯标注；已删除/
# 已禁用的 Key 不下发；非 active 账号拒绝——对齐共享账号库对接指南"pending/rejected 应拒绝"）。

async def _account_query_auth(request: Request) -> None:
    import hmac
    from app.core.config import load_config
    cfg = load_config().get("account_db") or {}
    expected = str(cfg.get("query_token") or "")
    if not expected:
        raise HTTPException(status_code=503,
                            detail="网关未配置账号查询令牌（config.json account_db.query_token），该端点不可用")
    auth = request.headers.get("Authorization", "")
    provided = auth[7:].strip() if auth.startswith("Bearer ") else ""
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid query token")


@app.get("/account/keys")
async def account_keys(request: Request):
    from app.core import accountdb, database as db
    await _account_query_auth(request)
    ident = (request.headers.get("account") or request.query_params.get("account") or "").strip()
    if not ident:
        raise HTTPException(status_code=400,
                            detail="缺少 account 参数：请在请求头 account: <email|username> 或查询串 ?account= 中提供账号")
    try:
        acct = await accountdb.get_account(ident)
    except accountdb.AccountDBError as e:
        raise HTTPException(status_code=e.http_status, detail=str(e))
    if not acct:
        raise HTTPException(status_code=404, detail=f"账号 '{ident}' 不存在（以共享账号库 gginfo.users 为准）")
    if str(acct.get("status") or "") != "active":
        raise HTTPException(status_code=403,
                            detail=f"账号 '{ident}' 状态为 {acct.get('status') or '(空)'}，非 active 账号禁止取 Key")
    keys_out = []
    for b in sorted(await db.list_account_bindings(str(acct["id"])), key=lambda x: x["created_at"]):
        k = await db.get_api_key_by_id(b["key_id"])
        if not k or not k.get("enabled"):
            continue  # 已删除/已禁用的 Key 不下发（管理面板可见绑定并提示清理）
        keys_out.append({"key": k["secret"], "type": b["key_type"]})
    logger.info(f"[账号取Key] account={acct.get('email') or ident} 下发 {len(keys_out)} 个 Key")
    return {"account": acct.get("email") or ident, "count": len(keys_out), "keys": keys_out}


# 池级 Switch 切换端点（POST /{池名}?switch=local|net）已插件化：
# 由 app/plugins/installed/switch_pool 在插件中心 load_all 时动态注册/注销（可热插拔），
# 末尾的 plugin_center.load_all(app) 保证其路由排在所有固定路径之后，不遮蔽任何既有端点。


# hfadmin 页面缓存（v2.11.42）：169KB read_text 是同步阻塞 IO，原先每次刷新都在事件循环内全量重读；
# 改 mtime 缓存——文件未变时零 IO，手工改 HTML 后自动失效；ETag 随内容一并缓存（#47：304 协商免重下）
_hfadmin_html_cache = {"mtime": None, "html": "", "etag": ""}


@app.get("/hfadmin", response_class=HTMLResponse)
async def hfadmin_page(request: Request):
    """HF 科技感管理面板：与 /admin 共用同一套后端 API（verify_admin 认证），
    页面本身无需认证（与原 /admin 一致），所有 /admin/* API 均受 Bearer 保护。"""
    try:
        mtime = (STATIC_DIR / "hfadmin.html").stat().st_mtime
    except OSError:
        mtime = None
    if _hfadmin_html_cache["html"] == "" or mtime != _hfadmin_html_cache["mtime"]:
        import hashlib
        _hfadmin_html_cache["html"] = (STATIC_DIR / "hfadmin.html").read_text(encoding="utf-8")
        _hfadmin_html_cache["mtime"] = mtime
        _hfadmin_html_cache["etag"] = '"' + hashlib.md5(
            _hfadmin_html_cache["html"].replace("__GATEWAY_VERSION__", get_gateway_version()).encode("utf-8")
        ).hexdigest()[:20] + '"'
    # no-cache：每次都需向服务器再验证，但内容未变时走 304 零传输（#47：曾因缓存旧版导致"加载慢"的
    # canvas 全屏重绘长期滞留，故不用长缓存而用 ETag 协商——新鲜性与传输量兼得）
    etag = _hfadmin_html_cache["etag"]
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return HTMLResponse(content=_hfadmin_html_cache["html"].replace("__GATEWAY_VERSION__", get_gateway_version()),
                        headers={"Cache-Control": "no-cache", "ETag": etag})


# ── 插件中心装配：扫描 installed/ 目录、挂载插件路由、恢复启用态（Switch 路由在此动态注册，排在所有固定路径之后）──
plugin_center.load_all(app)


if __name__ == "__main__":
    import argparse
    import uvicorn
    parser = argparse.ArgumentParser(description="Model Gateway 启动器")
    parser.add_argument("--host", default=None, help="监听地址（覆盖 config.json 的 server.host）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（覆盖 config.json 的 server.port）")
    args = parser.parse_args()
    if args.host is not None:
        os.environ["MODEL_GATEWAY_HOST"] = args.host
    if args.port is not None:
        os.environ["MODEL_GATEWAY_PORT"] = str(args.port)
    host, port = server_bind()
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=False,
        log_config=None,  # 使用统一日志配置（时间戳 + 控制台 + 文件），不启用 uvicorn 默认配置
    )
