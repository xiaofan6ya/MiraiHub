"""Keep upstream evidence separate from gateway decisions and client UI text."""
from __future__ import annotations

import json
from pathlib import Path
import re


#: 本模块已从 `admin/` 根目录迁进 `admin/networking/`，但资源仍在 `admin/data/`：
#: `parents[1]` = admin 包根。用它而不是 `with_name('data')`，否则会去找
#: `admin/networking/data/`（不存在，import 期直接 FileNotFoundError）。
_ADMIN_ROOT = Path(__file__).resolve().parents[1]

_MESSAGES = json.loads((_ADMIN_ROOT / 'data' / 'upstream_error_messages.json').read_text(encoding='utf-8'))


class UpstreamError(RuntimeError):
    def __init__(self, context: str, status: int, body: str):
        self.http_status = status
        self.raw_body = body
        self.upstream = error_info(body, status)
        super().__init__(f'{context}: HTTP {status} / {body}')


def error_info(body: str, status: int = 0) -> dict:
    raw = body or ''
    text = raw
    for prefix in ('[estimated] ', '[upstream] '):
        text = text.removeprefix(prefix)
    candidates = [text] + [line[5:].strip() for line in text.splitlines() if line.startswith('data:')]
    # Backend exceptions prefix the actual JSON response with method/path/HTTP.
    if not text.lstrip().startswith(('{', '[')) and not text.startswith(('data:', 'event:')):
        start = text.find('{')
        if start >= 0:
            candidates.append(text[start:])

    def visit(obj, depth=0):
        if not isinstance(obj, dict) or depth > 5 or 'choices' in obj:
            return None
        code = obj.get('code')
        if code is not None and not isinstance(code, bool) and str(code) not in ('', '0', '200'):
            return obj
        for key in ('error', 'data'):
            found = visit(obj.get(key), depth + 1)
            if found:
                return found
        if any(isinstance(obj.get(k), str) for k in ('msg', 'message', 'detail', 'details')):
            return obj
        return None

    obj = None
    parsed_body = None
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        found = visit(parsed)
        if parsed_body is None and isinstance(parsed, (dict, list)):
            parsed_body = parsed
        if found:
            obj = found
            if isinstance(parsed, (dict, list)):
                parsed_body = parsed
            break
    code = str(obj['code']) if obj and obj.get('code') is not None else None
    if code is None and text.lstrip().startswith('{') and '"choices"' not in text:
        # Legacy cooldown reasons were limited to 255 characters and may end
        # inside a JSON string. Recover only their explicit envelope code.
        codes = re.findall(r'"code"\s*:\s*"?(-?\d+)"?', text)
        code = next((c for c in codes if c not in ('0', '200')), None)
    message = next((obj[k] for k in ('msg', 'message', 'detail', 'details')
                    if isinstance(obj.get(k), str)), None) if obj else None
    if not message:
        # 边缘网关（APISIX / openresty）的 401/403 HTML 页没有 JSON msg，真正原因
        # 在 `WWW-Authenticate`（已被转成 `[www-authenticate: ...]` 前缀）里。
        # 把它提到 message，后台 `upstream.message` 与错误提示才不会只剩空值。
        challenge = re.search(r'\[www-authenticate:\s*([^\]]+)\]', raw, re.I)
        if challenge:
            message = f"网关鉴权拒绝：{challenge.group(1).strip()}"[:300]
        else:
            title = re.search(r'<title>([^<]{3,120})</title>', raw, re.I)
            if title:
                message = f"上游边缘拦截：{title.group(1).strip()}"[:300]
    display = obj.get('displayMsg') if obj else None
    client = _MESSAGES.get(code or str(status or http_status(raw)), {})
    return {'http_status': status or http_status(raw) or None, 'code': code,
            'message': message, 'display_message': display, 'raw': raw,
            # 完整的上游响应信封：管理员排障时需要看到除 code/msg 外的
            # requestId / data / displayMsg 等原始参数。
            'body': parsed_body,
            'client_message': client.get('message'), 'client_description': client.get('description')}


def http_status(message: str) -> int:
    # Never mistake a port, retry duration or a business code for HTTP status.
    match = re.search(r'\bHTTP(?:/\d(?:\.\d)?)?\s+(\d{3})\b', message or '', re.I)
    return int(match[1]) if match else 0


def stored_info(value: str, fallback: str = '') -> dict:
    try:
        result = json.loads(value or '')
        if isinstance(result, dict):
            return result
    except (ValueError, TypeError):
        pass
    return error_info(fallback)


#: refresh 失败的「死法」。两类处置**正好相反**，而上游用一个 `12153` 信封
#: 把两者糊在一起，所以必须靠原文再分一层：
#:
#:   revoked / invalid_grant  → 平台主动吊销，RT 真死，只能重新登录
#:   gateway401               → 边缘（APISIX / openresty）直接回 HTML，
#:                              RT 可能还活着，过一阵也可能自己好，重登未必需要
#:   expired / 12153          → 到期或应用层抖动，先重试一轮再判
#:
#: 顺序有意义：`revoked` 最优先——上游 APISIX 返回 `Session has been revoked` 时，
#: body 里也同时带 `openresty` / `401 authorization required` 字样，若先匹配
#: `gateway401` 就会把**明确吊销**误判成「网关临时拦截」，号永远留在 active。
_DEAD_KINDS = (
    ("revoked", ("refresh token revoked", "token revoked",
                 "has been revoked", "已被吊销", "please login again",
                 'error="invalid_token"', '"error":"invalid_token"', "invalid_token")),
    ("gateway401", ("401 authorization required", "apisix", "openresty",
                    "403 forbidden")),
    ("expired", ("invalid_grant: expired", "refresh token expired",
                 "token expired")),
    ("invalid_grant", ("invalid_grant", "offline user session",
                       "session not found", "invalid session")),
    ("12153", ("12153",)),
)


def refresh_dead_kind(message: str) -> str:
    """把「refresh 失败」的原文归到一种死法上，返回 `unknown` 表示认不出。

    **只做分类，不做判定**：该不该禁用、要不要重登，仍由调用方的状态机决定。
    这里回答的只是「这次失败长什么样」，好让日志与面板能区分
    「只能重登」和「可能自愈」这两件完全不同的事。
    """
    text = str(message or '').lower()
    if not text:
        return 'unknown'
    for kind, markers in _DEAD_KINDS:
        if any(marker in text for marker in markers):
            return kind
    return 'unknown'


#: 「凭证 / 鉴权」类失败的判据。
#:
#: 这类失败是**可预期的状态**（用户还没导入 key、登录态过期、站点吊销），
#: 不是程序故障。后台每次重试都打一条 ERROR + 堆栈，只会把真正的异常淹掉 ——
#: 线上就是这样：几十条 `UpstreamError: 账户缺少 API Key` 的 traceback
#: 盖住了「某个平台真的挂了」那一行。
_CREDENTIAL_KINDS = frozenset({
    'auth', 'auth_required', 'unauthorized', 'forbidden', 'session_dead',
    'invalid_credential', 'credential', 'token_invalid', 'login_required',
})
_CREDENTIAL_STATUSES = (401, 403)
_CREDENTIAL_MARKERS = (
    'api key', 'api_key', 'apikey', '缺少 api', '凭证', '重新登录', '请登录',
    '未授权', 'token_invalid', 'invalid_token', 'invalid_grant',
    'unauthorized', '登录态失效', '登录已失效', 'credential',
)


def credential_failure_text(exc, message: str | None = None) -> str:
    """这次失败是不是「凭证 / 鉴权」类；是就返回一句可读原因，否则空串。

    ## 为什么不按异常类型判

    各平台错误类不统一：本模块的 `UpstreamError` 只有 `http_status`；
    QuWork / Xingchi 等平台自带 `status` + `kind`；还有的只给一句话。
    按属性 + 文案判定，调用方就不用逐个 `except` 各平台自己的类，
    新平台接入也不会漏掉这条降噪路径。
    """
    text = str(message or '').strip()
    if not text:
        for attr in ('message', 'msg', 'detail'):
            value = getattr(exc, attr, None)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
        if not text:
            text = str(exc or '').strip()
    kind = str(getattr(exc, 'kind', '') or '').strip().lower()
    if kind in _CREDENTIAL_KINDS:
        return text or '凭证已失效，请重新登录'
    status = getattr(exc, 'status', None)
    if not status:
        status = getattr(exc, 'http_status', None)
    try:
        if int(status or 0) in _CREDENTIAL_STATUSES:
            return text or '上游拒绝鉴权，请重新登录'
    except (TypeError, ValueError):
        pass
    lowered = text.lower()
    if any(marker in lowered for marker in _CREDENTIAL_MARKERS):
        return text or '凭证已失效，请重新登录'
    # 12153 这类信封会带上 `HTTP 401` / `: 403` 字样但没走上面的 kind / 属性
    # 分支（例如 FastAPI 把上游 401 包成 502 再抛出来）。只认独立的 401/403
    # 数字词，`1401` 这种不会被误伤。
    if re.search(r'\b(401|403)\b', text):
        return text or '上游拒绝鉴权，请重新登录'
    return ''
