"""Admin-only endpoints. Validation errors never include custom terms or trial text."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from admin.security import require_admin

router = APIRouter(prefix="/xingchi_privacy/magpie", dependencies=[Depends(require_admin)])
_LIMIT = 512 * 1024
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _unique(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError
    return data


async def _body(request):
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise HTTPException(415, "仅支持 JSON 参数。", headers=_HEADERS)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _LIMIT:
            raise HTTPException(413, "内容过长。", headers=_HEADERS)
        raw.extend(chunk)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise HTTPException(422, "无效的脱敏配置或示例。", headers=_HEADERS) from None


def _handle(action, *args):
    try:
        if action == "history":
            from admin.platform.xingchi_privacy import history
            query, = args
            if (set(query) - {"days", "kind", "action", "before"}
                    or len(query.multi_items()) != len(query)):
                raise ValueError
            result = history.summary(int(query.get("days", 7)), kind=query.get("kind", ""),
                                     action=query.get("action", ""), before=int(query.get("before", 0)))
        else:
            from admin.platform.xingchi_privacy import panel
            try:
                result = getattr(panel, action)(*args)
            except panel.Conflict:
                raise HTTPException(409, "配置已变更，请重新加载。", headers=_HEADERS) from None
        return JSONResponse(result, headers=_HEADERS)
    except HTTPException:
        raise
    except (ValueError, RecursionError):
        raise HTTPException(422, "请检查分类、词表、规则及示例长度。", headers=_HEADERS) from None
    except Exception:
        raise HTTPException(503, "暂时无法使用此脱敏功能。", headers=_HEADERS) from None


@router.get("/history")
def history_page(request: Request):
    return _handle("history", request.query_params)


@router.get("/settings")
def magpie_settings():
    return _handle("settings")


@router.put("/settings")
async def save_settings(request: Request):
    return await run_in_threadpool(_handle, "save", await _body(request))


@router.post("/try")
async def try_draft(request: Request):
    return await run_in_threadpool(_handle, "trial", await _body(request))
