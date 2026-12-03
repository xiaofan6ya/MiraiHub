"""Tabbit gateway: shared auth/selection/accounting and three client protocols."""
from __future__ import annotations

import json
import logging
import secrets
import time
from contextlib import closing

from starlette.responses import JSONResponse, StreamingResponse

from admin import http_shared, pool
from admin.db import SessionLocal
from admin.platform import protocol_bridge as bridge, shared
from admin.platform.tabbit.core import client

logger = logging.getLogger(__name__)
PLATFORM = "tabbit"
PATHS = frozenset({"/v1/chat/completions", "/v1/responses", "/v1/messages",
                   "/v1/messages/count_tokens", "/v1/models", "/v1/balance"})


def session_scope(key, body):
    """Minimal body for pool.stable_session_id, namespaced by API key identity."""
    key_id = int((key.get("id") if isinstance(key, dict) else getattr(key, "id", 0)) or 0)
    sticky = pool.session_key_for(body) if isinstance(body, dict) else ""
    if not sticky and isinstance(body, dict):
        import hashlib
        first = ""
        for message in body.get("messages") or []:
            if isinstance(message, dict) and message.get("role") == "user":
                content = message.get("content")
                first = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                break
        sticky = "d-" + hashlib.sha256(first.encode()).hexdigest()[:24] if first else "empty"
    return {"conversation_id": "tabbit-key-%d-%s" % (key_id, sticky)}


def _usage(data):
    if not isinstance(data, dict):
        return {}
    if not any(k in data for k in ("prompt_tokens", "input_tokens", "completion_tokens", "output_tokens")):
        return {}
    out = dict(data)
    for key, alias in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
        value = data.get(key, data.get(alias, 0))
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise client.UpstreamError("invalid_usage", "Tabbit 返回无效用量")
        out[key] = value
        out.pop(alias, None)
    out["total_tokens"] = out.get("total_tokens", out["prompt_tokens"] + out["completion_tokens"])
    return out


def chat_event_chunks(events, *, completion_id, model, include_usage=False):
    created = int(time.time())
    def chunk(delta, finish=None):
        return {"id": completion_id, "object": "chat.completion.chunk", "created": created,
                "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    yield chunk({"role": "assistant", "content": ""})
    usage, finished = {}, False
    for item in events:
        event, data = item["event"], item["data"]
        if event == "message_chunk":
            yield chunk(data)
        elif event == "tool_calls":
            yield chunk({"tool_calls": [{**call, "index": index}
                                       for index, call in enumerate(data["tool_calls"])]})
        elif event == "usage":
            usage.update(_usage(data))
        elif event == "finish":
            finished = True
            if usage and include_usage:
                yield {"id": completion_id, "object": "chat.completion.chunk", "created": created,
                       "model": model, "choices": [], "usage": usage}
            yield chunk({}, data["finish_reason"])
            break
    if not finished:
        raise client.UpstreamError("truncated_stream", "Tabbit 事件流未正常结束")


def completion_from_events(events, *, completion_id, model):
    message = {"role": "assistant", "content": ""}
    usage, finish = {}, ""
    for item in events:
        event, data = item["event"], item["data"]
        if event == "message_chunk":
            for field in ("content", "reasoning_content"):
                if field in data:
                    message[field] = message.get(field, "") + str(data[field])
        elif event == "tool_calls":
            message["tool_calls"] = data["tool_calls"]
        elif event == "usage":
            usage.update(_usage(data))
        elif event == "finish":
            finish = data["finish_reason"]
    if not finish:
        raise client.UpstreamError("truncated_stream", "Tabbit 事件流未正常结束")
    result = {"id": completion_id, "object": "chat.completion", "created": int(time.time()),
              "model": model, "choices": [{"index": 0, "message": message, "finish_reason": finish}]}
    if usage:
        result["usage"] = usage
    return result


def _error(exc, *, anthropic=False):
    if isinstance(exc, shared.PlatformRejected):
        return exc.anthropic() if anthropic else exc.openai()
    error = {"message": exc.message, "type": "invalid_request_error" if exc.status == 400 else "api_error",
             "code": exc.code}
    payload = {"type": "error", "error": error} if anthropic else {"error": error}
    return JSONResponse(payload, status_code=exc.status,
                        headers={"Retry-After": "3"} if exc.status == 429 else {})


def _prepare(request, body):
    from admin.platform.tabbit.services import accounts
    from admin.platform.tabbit.core.protocol import messages_to_delta_prompt, messages_to_prompt
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("缺少 model 字段")
    if body.get("n", 1) != 1:
        raise ValueError("Tabbit 仅支持 n=1")
    content = messages_to_prompt(body.get("messages"), tools=body.get("tools"),
                                 tool_choice=body.get("tool_choice"))
    delta = messages_to_delta_prompt(body.get("messages"), tools=body.get("tools"),
                                     tool_choice=body.get("tool_choice"))
    with SessionLocal() as db:
        key = shared.authenticate(db, request, platform=PLATFORM)
        rows = accounts.catalog(db, key=key)
        found = next((row for row in rows if row.get("id") == model), None)
        if found is None:
            raise shared.PlatformRejected(404, "Tabbit 模型不存在或未启用，请先导入凭证并刷新模型", code="model_not_found")
        return {"key": key, "content": content, "delta": delta,
                "upstream_model": found.get("upstream_id") or found.get("name") or model}


def _run(request, body, plan):
    from admin.platform.tabbit.core.protocol import translate_events
    from admin.platform.tabbit.services import accounts
    started, ttfb, usage = time.perf_counter(), None, {}
    account, held, completed, failure = None, False, False, "cancelled"
    key, model = plan["key"], body["model"]
    raw = None
    with SessionLocal() as db:
        try:
            # The scoped body prevents client metadata from overriding key isolation.
            scope = session_scope(key, body)
            sticky = scope["conversation_id"]
            eligible = accounts.eligible_account_ids(db, key, model)
            all_ids = {int(row.id) for row in accounts.accounts_for(db)}
            account = shared.select_account(db, storage=PLATFORM, realm="cn", key=key,
                                            model=model, sticky_key=sticky, ignore_capacity=True,
                                            exclude_ids=all_ids - eligible)
            if account is None:
                raise shared.PlatformRejected(503, "Tabbit 没有可用账号", code="no_available_account")
            held = shared.lease(account)
            if not held:
                raise shared.PlatformRejected(429, "Tabbit 账号正在使用，请稍后重试", code="account_busy")
            upstream_model = accounts.upstream_model_for(account, model)
            if not upstream_model:
                raise shared.PlatformRejected(403, "该 Tabbit 账号不支持此模型", code="model_not_allowed")
            session_key = pool.stable_session_id(PLATFORM, account.id, scope, size=32)
            raw = client.iter_chat(accounts.credentials_of(account), model=upstream_model,
                                   content=plan["content"], content_if_existing=plan["delta"],
                                   session_key=session_key)
            with closing(raw):
                for event in translate_events(raw, tools=body.get("tools"), tool_choice=body.get("tool_choice")):
                    if event["event"] in ("message_chunk", "tool_calls") and ttfb is None:
                        ttfb = max(1, int((time.perf_counter() - started) * 1000))
                    if event["event"] == "usage":
                        usage.update(_usage(event["data"]))
                    if event["event"] == "finish":
                        completed, failure = True, ""
                        shared.note_success(account)
                        try:
                            pool.POOL.sticky.bind(sticky, account.uid or "id:%s" % account.id)
                        except Exception:  # noqa: BLE001 - affinity is only an optimization
                            logger.debug("Tabbit sticky bind failed", exc_info=True)
                    yield event
        except client.UpstreamError as exc:
            failure = exc.kind
            if account is not None:
                shared.note_failure(db, account, kind=exc.kind, detail=exc.message,
                                    status=exc.status, model=model, public_platform=PLATFORM, code=exc.code)
            raise
        except shared.PlatformRejected:
            failure = "local_rejection"
            raise
        finally:
            if held:
                shared.release(account)
            if account is not None and held:
                try:
                    shared.record_usage(db, key_id=int(getattr(key, "id", 0) or 0),
                        account_id=int(account.id), model=model, usage=usage,
                        public_platform=PLATFORM, storage=PLATFORM,
                        error_kind=failure or ("usage_unavailable" if not usage else ""),
                        client_ip=getattr(getattr(request, "client", None), "host", "") or "",
                        use_case="tabbit-chat", seq=1, ttfb_ms=ttfb,
                        latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
                        reasoning_effort=shared.reasoning_effort_of(body))
                except Exception:
                    logger.exception("Tabbit usage recording failed")


def _sse(source, *, completion_id, model, include_usage):
    try:
        with closing(source):
            for chunk in chat_event_chunks(source, completion_id=completion_id, model=model,
                                            include_usage=include_usage):
                yield ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode()
            yield b"data: [DONE]\n\n"
    except (client.UpstreamError, shared.PlatformRejected) as exc:
        yield ("data: " + json.dumps({"error": {"message": exc.message, "code": exc.code,
                                                    "type": "api_error"}}, ensure_ascii=False) + "\n\n").encode()


def _collect(request, body, plan, cid):
    with closing(_run(request, body, plan)) as events:
        return completion_from_events(events, completion_id=cid, model=body["model"])


async def forward(request, body, *, mode="chat"):
    original = body
    try:
        if not isinstance(body, dict):
            raise ValueError("请求体必须为 JSON 对象")
        if mode == "anthropic":
            body = bridge.anthropic_to_openai(body)
        elif mode == "responses":
            body = bridge.responses_to_openai(body)
        # Bridge helpers intentionally omit vendor metadata; preserve session identity.
        for field in ("metadata", "conversation_id", "prompt_cache_key", "user"):
            if field in original:
                body[field] = original[field]
        plan = await http_shared.run_blocking(_prepare, request, body)
        cid = "chatcmpl-tabbit-" + secrets.token_hex(12)
        if not body.get("stream"):
            result = await http_shared.run_blocking(_collect, request, body, plan, cid)
            if mode == "anthropic":
                result = bridge.openai_to_anthropic(result, body["model"])
            elif mode == "responses":
                result = bridge.openai_to_responses(result, body["model"])
            return JSONResponse(result, headers={"X-Gateway-Platform": PLATFORM})
        include_usage = mode != "chat" or bool((body.get("stream_options") or {}).get("include_usage"))
        source = _sse(_run(request, body, plan), completion_id=cid, model=body["model"], include_usage=include_usage)
        ping = ("data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "model": body["model"],
                   "choices": [{"index": 0, "delta": {}, "finish_reason": None}]}) + "\n\n").encode()
        inner = StreamingResponse(http_shared.async_stream(source, ping=ping), media_type="text/event-stream",
                                  headers={"Cache-Control": "no-store", "X-Gateway-Platform": PLATFORM})
        if mode == "anthropic":
            return bridge.anthropic_stream_relay(inner, body["model"], prefix="tabbit")
        if mode == "responses":
            return bridge.responses_stream_relay(inner, body["model"], prefix="tabbit")
        return inner
    except ValueError as exc:
        return _error(client.UpstreamError("invalid_request", str(exc), 400), anthropic=mode == "anthropic")
    except (client.UpstreamError, shared.PlatformRejected) as exc:
        return _error(exc, anthropic=mode == "anthropic")


async def dispatch(request, path):
    from admin.platform.tabbit.services import accounts
    try:
        if path in ("/v1/models", "/v1/balance"):
            with SessionLocal() as db:
                key = shared.authenticate(db, request, platform=PLATFORM)
                if path == "/v1/models":
                    return JSONResponse({"object": "list", "data": accounts.catalog(db, key=key)})
                return JSONResponse({"supported": False, "platform": PLATFORM,
                                     "message": "Tabbit 网页协议未提供已验证的余额查询接口"})
        if path == "/v1/messages/count_tokens":
            with SessionLocal() as db:
                shared.authenticate(db, request, platform=PLATFORM)
            return JSONResponse({"type": "error", "error": {"type": "not_supported_error",
                       "message": "Tabbit 不提供已验证的 token 计数接口"}}, status_code=501)
        body = await request.json()
        mode = {"/v1/chat/completions": "chat", "/v1/messages": "anthropic", "/v1/responses": "responses"}.get(path)
        if mode is None:
            return JSONResponse({"error": {"message": "Unsupported path"}}, status_code=404)
        return await forward(request, body, mode=mode)
    except ValueError:
        return _error(client.UpstreamError("invalid_json", "请求体必须为 JSON 对象", 400), anthropic=path == "/v1/messages")
    except shared.PlatformRejected as exc:
        return _error(exc, anthropic=path == "/v1/messages")
