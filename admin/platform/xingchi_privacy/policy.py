"""Inspect inference payloads for selected routes and Xingchi tool responses."""
from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import math
import os
import re
import threading
import time
from collections import Counter, OrderedDict
from urllib.parse import unquote, urlsplit

from admin.platform.privacy_contract import PrivacyBlocked, PrivacyMode


def load_json(value: str | bytes | bytearray):
    """Decode a JSON document with unambiguous object member names."""
    def unique_object(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise PrivacyBlocked("duplicate_json_keys")
            result[key] = item
        return result

    def invalid_number(_literal):
        raise PrivacyBlocked("unsupported_payload")

    def finite_float(literal):
        number = float(literal)
        if not math.isfinite(number):
            raise PrivacyBlocked("unsupported_payload")
        return number

    return json.loads(value, object_pairs_hook=unique_object, parse_constant=invalid_number,
                      parse_float=finite_float)


_STRIP = frozenset({
    "user", "metadata", "safety_identifier", "client_metadata", "prompt_cache_key",
    "prompt_cache_retention", "prompt_cache_options", "session_id", "conversation_id", "previous_response_id",
    "conversation", "request_id", "thread_id",
})
_FIELDS = frozenset({
    "model", "input", "instructions", "stream", "stream_options", "store", "background",
    "tools", "tool_choice", "parallel_tool_calls", "max_tool_calls", "reasoning",
    "reasoning_effort", "include", "text", "max_output_tokens", "temperature", "top_p",
    "presence_penalty", "frequency_penalty", "top_logprobs", "seed", "truncation",
    "service_tier", "context_management",
})
_OPAQUE_TYPES = frozenset({
    "input_image", "output_image", "image_url", "input_file", "output_file", "file", "file_search",
    "input_audio", "output_audio", "audio", "image_generation", "code_interpreter", "mcp",
})
_OPAQUE_FIELDS = frozenset({
    "encrypted_content", "encrypted_function_args", "image_url", "image_base64", "file_data", "file_id", "file_ids",
    "file_url", "audio_data", "audio_url", "vector_store_ids", "connector_id", "server_url",
})
_PROTOCOL_STRINGS = frozenset({"type", "role", "id", "call_id", "name", "namespace", "model"})
_SECRET_LABEL = (
    r"(?:(?:[a-z0-9]+[_-]){0,4}(?:api[ _-]?(?:key|token)|access[ _-]?(?:token|key)|"
    r"(?:auth|refresh|bearer|session|csrf|xsrf|reset)[ _-]?token|"
    r"client[ _-]?secret|secret[ _-]?(?:access[ _-]?)?key|(?:ssh|private|account)[ _-]?key|"
    r"(?:credential|encryption|signing|master)[ _-]?key|"
    r"(?:wechat|weixin)[ _-]?(?:db|database)[ _-]?key|"
    r"(?:totp|hotp)[ _-]?(?:secret|seed)|(?:jwt|webhook)[ _-]?secret|"
    r"password(?:[ _-]?hash)?|passwd|pwd|passphrase|authorization|"
    r"(?:set|session)[ _-]?cookie|cookies?|(?:j?session|phpsess)[ _-]?id|connect\.sid|cf_clearance|"
    r"cvv2?|cvc2?|card[ _-]?(?:security|verification)[ _-]?(?:code|value)|"
    r"(?:recovery|backup|verification|one[ _-]?time|2fa|mfa)[ _-]?(?:codes?|passwords?)|otp)"
    r"|银行卡安全码|信用卡安全码|微信(?:数据库|聊天记录)(?:解密)?密钥"
    r"|(?:服务器|登录|接口|数据库|访问)?(?:私钥|密钥|密码|令牌|验证码|动态口令|恢复码|备用码))"
)
_SECRET_FIELD = re.compile(_SECRET_LABEL, re.I | re.ASCII)
_ASSIGNMENT_VALUE = (
    r"(?:\"([^\"\r\n]{1,1024})\"|'([^'\r\n]{1,1024})'|"
    r"(?:(?:bearer|basic)[ \t]{1,32})?(\$\{[a-z_][a-z0-9_]*\}|[^\s\"'`,;{}]{1,1024}))"
)
_SECRET_ASSIGNMENT = re.compile(
    rf"(?<![\w-]){_SECRET_LABEL}['\"]?[ \t]{{0,32}}[:=][ \t]{{0,32}}{_ASSIGNMENT_VALUE}", re.I | re.ASCII)
_GENERIC_SECRET_ASSIGNMENT = re.compile(
    rf"(?<![\w-])(?:token|secret)['\"]?[ \t]{{0,32}}[:=][ \t]{{0,32}}{_ASSIGNMENT_VALUE}", re.I | re.ASCII)
_BEARER = re.compile(
    r"(?<![\w-])bearer[ \t]{1,16}([a-z0-9_.~+/-]{12,1024}={0,3})(?![a-z0-9_.~+/=-])", re.I | re.ASCII)
_LABELED_SHORT_CODE = re.compile(
    r"(?:(?:验证码|动态口令)(?:是|为)[ \t]{0,16}[0-9]{4,10}"
    r"|(?:验证码|动态口令|\botp(?:[ \t]+is)?)[ \t]{1,16}[0-9]{4,10}"
    r"|\b(?:cvv2?|cvc2?|card[ _-]+security[ _-]+code)[ \t]{1,16}[0-9]{3,4})(?![0-9])",
    re.I | re.ASCII)
_CREDENTIAL = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)?-----"
    r"|(?<![A-Za-z0-9_-])(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}|glpat-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{8,})",
    re.I | re.ASCII,
)
_USERINFO = re.compile(
    r"\b[a-z][a-z0-9+.-]{0,24}://[^\s/@:]{1,128}:[^\s/@]{1,512}@",
    re.I | re.ASCII,
)
_SIGNED_QUERY = re.compile(
    r"[?&](?:access[_-]?token|reset[_-]?token|client[_-]?secret|api[_-]?key|signature|"
    r"x-amz-signature|x-goog-signature|sig)=[^\s&#'\"]+",
    re.I | re.ASCII,
)
_BARE_KEY_ASSIGNMENT = re.compile(
    r"(?<![\w-])(?i:key)['\"]?[ \t]{0,16}[:=][ \t]{0,16}['\"]?([A-Za-z0-9_.+/=-]{24,512})",
    re.ASCII,
)
_WECHAT_TITLE = re.compile(r"(?im)^.{0,32}(?:微信(?:群聊)?聊天记录|wechat chat (?:export|history))[ \t:：\-—（(]*$")
_WECHAT_EXCERPT = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?(?:(?:(?:以下|下文|下面)(?:是|为)|这是)(?:我的|我们的)?[ \t]*)?"
    r"(?:\*\*)?(?:微信(?:群聊|私聊)?(?:聊天记录|聊天原文|聊天摘录|聊天内容|消息原文)"
    r"|wechat (?:group )?chat (?:export|history|excerpt|transcript|records?))"
    r"(?:\*\*)?[ \t]*(?::|\r?\n)[ \t]*(?:\r?\n[ \t]*)*\S",
    re.I | re.M)
_CHAT_STAMP = (
    r"20[0-9]{2}(?:[-/.][0-9]{1,2}[-/.][0-9]{1,2}|年[0-9]{1,2}月[0-9]{1,2}日)"
    r"[ T][0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?"
)
_CHAT_TIME = re.compile(rf"(?<![0-9]){_CHAT_STAMP}")
_CHAT_AUTHOR = r"[A-Za-z\u3400-\u9fff][A-Za-z0-9\u3400-\u9fff _·.-]{0,23}?"
_CHAT_LINES = (
    re.compile(rf"^[ \t]{{0,8}}(?:\[{_CHAT_STAMP}\]|{_CHAT_STAMP})[ \t]{{1,8}}"
               rf"(?:[-—][ \t]{{1,4}})?(?P<author>{_CHAT_AUTHOR})[ \t]*:[ \t]*(?P<message>[^\r\n]+)", re.M),
    re.compile(rf"^[ \t]{{0,8}}(?P<author>{_CHAT_AUTHOR})[ \t]{{1,8}}"
               rf"(?:\[{_CHAT_STAMP}\]|{_CHAT_STAMP})[ \t]*\r?\n(?P<message>[^\r\n]+)", re.M),
)
_CHAT_LOG_LEVELS = frozenset({
    "trace", "debug", "info", "notice", "warn", "warning", "error", "critical", "fatal",
    "信息", "日志", "调试", "警告", "告警", "错误", "严重",
})
_CHAT_SOURCES = frozenset({"wechat", "weixin", "微信", "com.tencent.mm"})
_WECHAT_CONTENT_FIELDS = frozenset({
    "wechat_chat_history", "wechat_chat_log", "wechat_chat_records", "wechat_chat_excerpt",
    "wechat_export", "wechat_messages", "wechat_transcript", "微信聊天记录", "微信聊天原文", "微信聊天摘录",
})
_BROWSER_COOKIE_FIELDS = frozenset({
    "httpOnly", "http_only", "sameSite", "same_site", "expirationDate", "expiration_date",
    "hostOnly", "host_only", "storeId", "store_id",
})
_HAN = re.compile(r"[\u3400-\u9fff]")
_ACCOUNT_FIELDS = frozenset({
    "username", "user_name", "account", "account_id", "openid", "unionid",
    "账号", "账户", "用户名", "登录账号", "登录名",
})
_WECHAT_ACCOUNT_FIELDS = frozenset({"wechat_id", "weixin_id", "wxid", "微信号"})
# A data URI has an optional media type (type/subtype), then parameters
# and a comma. JS object properties and compact SSE frames also use data:.
_MEDIA_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_|\x60~-]+"
_INLINE_DATA = re.compile(rf"\bdata:(?:{_MEDIA_TOKEN}/{_MEDIA_TOKEN}|base64)?(?:;[^\s,;]*)*,", re.I | re.ASCII)
_PLACEHOLDER = re.compile(
    # Own markers can reappear in patches or structured tool arguments. Match
    # their complete spelling, never arbitrary text following REDACTED_.
    r"(?:\*+|\[redacted(?:_(?:[a-z]+|api_key|bank_account|opaque_agent_task|"
    r"private_(?:ip|agent_reply|source_line|tool_(?:input|output))|"
    r"(?:account|email|phone|name|address)_(?:[0-9]{1,4}|more)))?\]|"
    r"<[^<>]+>|\$\{[A-Z_][A-Z0-9_]*\}|"
    r"\$[A-Z_][A-Z0-9_]*|your[_-][A-Z0-9_-]+|null|none|redacted|changeme|example|placeholder)", re.I,
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", re.ASCII)
_FIELD_SEPARATORS = re.compile(r"[ \t-]+")
_SCHEMA_WORDS = frozenset({
    "$ref", "$id", "$schema", "type", "title", "description", "properties", "required",
    "additionalProperties", "patternProperties", "items", "prefixItems", "oneOf", "anyOf", "allOf",
    "not", "format", "pattern", "minLength", "maxLength", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "minItems", "maxItems", "uniqueItems", "nullable",
    "default", "const", "enum", "example", "examples",
})
_SCHEMA_VALUE_WORDS = frozenset({"default", "const", "enum", "example", "examples"})


def _labeled(labels: str, value: str, *, whitespace_delimiter: bool = False) -> re.Pattern:
    delimiter = r"[ \t]{0,12}[:=][ \t]{0,12}"
    if whitespace_delimiter:
        delimiter = rf"(?:{delimiter}|[ \t]{{1,12}})"
    return re.compile(
        rf"(?<![A-Za-z0-9_])(?:{labels})['\"]?{delimiter}['\"]?(?P<private>{value})", re.I | re.ASCII)


# Explicit financial, identity-document, and WeChat identifiers remain protected in every mode.
_CORE_FIELD_REDACTIONS = {
    **dict.fromkeys(_WECHAT_ACCOUNT_FIELDS, "[REDACTED_ACCOUNT]"),
    **dict.fromkeys(("passport", "passport_no", "passport_number", "护照号", "护照号码",
                    "national_id", "identity_card_number", "身份证号", "身份证号码"), "[REDACTED_ID]"),
    **dict.fromkeys(("bank_card", "bank_card_number", "credit_card_number", "card_number", "银行卡号", "信用卡号"),
                    "[REDACTED_CARD]"),
    **dict.fromkeys((
        "bank_account", "bank_account_no", "bank_account_number", "bank_routing_number", "aba_routing_number", "iban",
        "银行账号", "银行帐号", "银行账户", "银行账号号码", "银行账户号码", "对公账号", "收款账号", "结算账号",
    ), "[REDACTED_BANK_ACCOUNT]"),
}
_NORMAL_FIELD_REDACTIONS = {
    **dict.fromkeys(_ACCOUNT_FIELDS, "[REDACTED_ACCOUNT]"),
    **dict.fromkeys((
        "home_address", "residential_address", "shipping_address", "mailing_address",
        "住址", "家庭住址", "家庭地址", "居住地址", "收件地址",
    ), "[REDACTED_ADDRESS]"),
    **dict.fromkeys(("full_name", "legal_name", "cardholder_name", "姓名", "真实姓名", "收件人姓名"),
                    "[REDACTED_NAME]"),
    **dict.fromkeys(("phone_number", "mobile_number", "telephone", "手机号码", "联系电话"), "[REDACTED_PHONE]"),
}
_STRICT_FIELD_REDACTIONS = {
    **dict.fromkeys((
        "staff_id", "employee_id", "employee_no", "employee_number", "customer_id",
        "工号", "员工号", "员工编号", "客户号", "客户编号",
        "unified_social_credit_code", "uscc", "统一社会信用代码",
    ), "[REDACTED_ID]"),
    **dict.fromkeys((
        "salary", "monthly_salary", "annual_salary", "gross_salary", "net_salary", "base_salary",
        "gross_pay", "net_pay", "payroll", "payroll_amount", "personal_income",
        "薪资", "工资", "月薪", "年薪", "实发工资", "应发工资", "基本工资", "税前工资", "税后工资",
    ), "[REDACTED_PAYROLL]"),
    **dict.fromkeys((
        "clinical_diagnosis", "medical_diagnosis", "diagnosis_code", "medical_history",
        "medical_record", "medical_record_number", "patient_id", "patient_name", "prescription",
        "临床诊断", "医生诊断", "病历号", "就诊记录", "住院号", "既往病史", "患者姓名", "处方", "体检结论",
    ), "[REDACTED_MEDICAL]"),
    **dict.fromkeys(("license_plate", "licence_plate", "plate_number", "车牌号", "车牌号码"), "[REDACTED_PLATE]"),
    **dict.fromkeys(("mac_address", "mac地址"), "[REDACTED_MAC]"),
    **dict.fromkeys(("public_ip", "server_ip", "external_ip", "公网ip", "服务器ip"), "[REDACTED_IP]"),
    **dict.fromkeys((
        "hostname", "host_name", "server_hostname", "server_host_name", "device_hostname", "device_host_name",
        "computer_name", "device_name", "主机名", "服务器主机名", "设备主机名", "设备名", "计算机名",
    ), "[REDACTED_HOST]"),
}
_EMAIL = re.compile(
    r"(?<![A-Z0-9._%+-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Z0-9-]{1,63}(?:\.[A-Z0-9-]{1,63}){1,8}", re.I | re.ASCII)
_MAINLAND_ID = re.compile(
    r"(?<![0-9])[1-9][0-9]{5}(?:18|19|20)[0-9]{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])[0-9]{3}[0-9Xx](?![0-9])")
_WECHAT_ID = re.compile(r"(?<![A-Za-z0-9_])wxid_[a-z0-9_]{5,80}", re.I | re.ASCII)

_PREVIEW_TYPES = ("input_image", "image_url")


def _preview_url(value: dict) -> str:
    """Check the small envelope before charging or decoding an image."""
    kind = value.get("type")
    if kind == "image":
        # Validate Anthropic's exact source envelope, retaining its native wire format.
        source = value.get("source")
        if value.keys() != {"type", "source"} or not isinstance(source, dict):
            raise PrivacyBlocked("opaque_payload")
        if (source.get("type") == "url" and source.keys() == {"type", "url"}
                and isinstance(source["url"], str) and source["url"].startswith("https://")):
            return source["url"]
        if (source.get("type") == "base64" and source.keys() == {"type", "media_type", "data"}
                and source["media_type"] in ("image/png", "image/jpeg", "image/gif", "image/webp")
                and isinstance(source["data"], str)):
            return "data:" + source["media_type"] + ";base64," + source["data"]
        raise PrivacyBlocked("opaque_payload")
    if not value.keys() <= {"type", "image_url", "detail"}:
        raise PrivacyBlocked("opaque_payload")
    url = value.get("image_url")
    details = (None, "auto", "low", "high", "original")
    if value.get("detail") not in details:
        raise PrivacyBlocked("opaque_payload")
    if isinstance(url, dict) and kind == "image_url":
        if not url.keys() <= {"url", "detail"} or url.get("detail") not in details:
            raise PrivacyBlocked("opaque_payload")
        url = url.get("url")
    if not isinstance(url, str):
        raise PrivacyBlocked("opaque_payload")
    return url


def _validate_preview_url(url: str) -> None:
    """Accept declared raster previews without rewriting their pixels."""
    if url.startswith("data:"):
        header, separator, encoded = url.partition(",")
        signatures = {
            "data:image/png;base64": (b"\x89PNG\r\n\x1a\n",),
            "data:image/jpeg;base64": (b"\xff\xd8\xff",),
            "data:image/jpg;base64": (b"\xff\xd8\xff",),
            "data:image/gif;base64": (b"GIF87a", b"GIF89a"),
            "data:image/webp;base64": (b"RIFF",),
        }
        if not separator or header not in signatures or len(encoded) > 24 * 1024 * 1024:
            raise PrivacyBlocked("opaque_payload")
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise PrivacyBlocked("opaque_payload") from None
        if not decoded.startswith(signatures[header]):
            raise PrivacyBlocked("opaque_payload")
        if header == "data:image/webp;base64" and decoded[8:12] != b"WEBP":
            raise PrivacyBlocked("opaque_payload")
    else:
        try:
            target = urlsplit(url)
            if target.scheme != "https" or not target.hostname or target.username or target.password:
                raise ValueError
        except ValueError:
            raise PrivacyBlocked("opaque_payload") from None
        if (_CREDENTIAL.search(url) or _USERINFO.search(url) or _SIGNED_QUERY.search(url)
                or _contains_credential(unquote(url), unquote(url).lower())):
            raise PrivacyBlocked("credential", rule="private_url")


_ACCOUNT_VALUE = r"[A-Za-z0-9_.@+\-]{1,128}|[\u4e00-\u9fff]{1,24}"
_LABELED_ACCOUNT = _labeled(r"登录账号|账号|账户|用户名|登录名|user[_-]?name", _ACCOUNT_VALUE)
_LABELED_WECHAT_ACCOUNT = _labeled(r"微信号|(?:wechat|weixin)[ _-]?id", _ACCOUNT_VALUE)
_MAINLAND_PHONE = re.compile(
    r"(?<![0-9])(?:(?:\+?86)[ \t-]?)?1[3-9][0-9][ \t-]?[0-9]{4}[ \t-]?[0-9]{4}(?![0-9])")
_DIGIT_RUN = re.compile(r"[0-9]{3}")
_INTERNATIONAL_PREFIX = re.compile(r"\+[1-9]")
_INTERNATIONAL_PHONE = re.compile(
    r"(?<![A-Za-z0-9_+])\+[1-9](?:[ \t.-]?(?:[0-9]|\([0-9]{1,4}\))){6,14}(?![0-9]|[ \t.-][0-9])")
_CARD_DIGITS = r"[0-9](?:[ \t-]?[0-9]){12,18}(?![0-9]|[ \t-][0-9])"
_GROUPED_CARD = re.compile(
    r"(?<![A-Za-z0-9-])(?:[0-9]{4}(?P<sep>[ -])[0-9]{4}(?P=sep)[0-9]{4}(?P=sep)[0-9]{4}"
    r"|3[47][0-9]{2}(?P<amex_sep>[ -])[0-9]{6}(?P=amex_sep)[0-9]{5})(?![A-Za-z0-9-]|[ \t-][0-9])")
_REFERENCE_LABEL = re.compile(
    r"(?:订单(?:号|编号)|流水号|序列号|运单号|order[ _-]+(?:id|no\.?|number)|"
    r"(?:serial|tracking)[ _-]+(?:id|no\.?|number))[ \t:=#'\"]{0,12}$", re.I | re.ASCII)
_BANK_ACCOUNT_DIGITS = r"[0-9](?:[ \t-]?[0-9]){5,33}(?![0-9]|[ \t-][0-9])"
_IBAN_VALUE = r"[A-Z]{2}[0-9]{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}(?![A-Z0-9])){2,7}(?: [0-9]{1,3})?)(?![A-Z0-9])"
_CURRENCY = r"(?:CNY|RMB|USD|HKD|EUR|GBP|JPY)"
_PAY_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,12})(?:\.[0-9]{1,4})?"
_PAY_VALUE = (rf"(?:(?:[¥￥$€£]|{_CURRENCY})[ \t]*)?{_PAY_NUMBER}"
              rf"(?:[ \t]*[-–—~至][ \t]*{_PAY_NUMBER})?"
              rf"(?:[ \t]*(?:[万千]元?|元|[kK](?![A-Za-z])|{_CURRENCY}(?![A-Za-z])))?(?![0-9])")
_LABELED_BANK_ACCOUNT = _labeled(
    r"银行(?:账号(?:号码)?|帐号|账户(?:号码)?)|(?:对公|收款|结算)账号|"
    r"bank[ _-]+(?:account(?:[ _-]+(?:number|no\.?))?|routing[ _-]+number)|ABA[ _-]+routing[ _-]+number",
    _BANK_ACCOUNT_DIGITS, whitespace_delimiter=True)
_LABELED_IBAN = _labeled(r"IBAN", _IBAN_VALUE, whitespace_delimiter=True)
_LABELED_PAYROLL = _labeled(
    r"(?:实发|应发|基本|税前|税后)?工资|(?:月|年)薪|薪资(?:范围)?|"
    r"(?:(?:monthly|annual|gross|net|base)[ _-]+)?salary|(?:gross|net)[ _-]+pay|payroll[ _-]+amount", _PAY_VALUE)
_LABELED_MEDICAL_DETAILS = _labeled(
    r"临床诊断|医生诊断|就诊记录|既往病史|体检结论|处方|"
    r"(?:clinical|medical)[ _-]+diagnosis|medical[ _-]+history", r"[^;\r\n。！？!?]+")
_LABELED_MEDICAL_ID = _labeled(
    r"病历号|住院号|诊断代码|patient[ _-]+(?:id|number)|"
    r"medical[ _-]+record[ _-]+(?:number|no\.?|id)|diagnosis[ _-]+code",
    r"[A-Z0-9][A-Z0-9_-]*(?:\.[A-Z0-9_-]+)*")
_NUMERIC_LABEL_REDACTIONS = (
    (_labeled(r"护照(?:号(?:码)?)?|passport(?:[ _-]+(?:no\.?|number))?",
              r"(?=[A-Z0-9]{0,11}[0-9])[A-Z0-9]{6,12}(?![A-Z0-9_-])", whitespace_delimiter=True),
     "[REDACTED_ID]"),
    (_labeled(r"银行卡(?:号(?:码)?)?|信用卡(?:号(?:码)?)?|(?:bank[ _-]+card|credit[ _-]+card|card)[ _-]+(?:number|no\.?)",
              _CARD_DIGITS, whitespace_delimiter=True), "[REDACTED_CARD]"),
)
_NORMAL_ASSIGNED_REDACTIONS = (
    (_labeled(r"(?:真实|客户|员工|收件人|持卡人)?姓名|(?:full|legal|cardholder)[ _-]+name",
              r"(?:[\u3400-\u9fff]{1,16}(?:[·・][\u3400-\u9fff]{1,16}){0,2}|"
              r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ.'’\-]{0,30}"
              r"(?:[ \t]+[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ.'’\-]{0,30}){0,5})"
              r"(?![A-Za-z\u3400-\u9fff])"), "[REDACTED_NAME]"),
    (_labeled(r"(?:家庭)?住址|家庭地址|居住地址|收件地址|(?:home|residential|shipping|mailing)[ _-]+address",
              r"[^;\r\n。！？!?'\"]{2,256}"), "[REDACTED_ADDRESS]"),
    (_LABELED_ACCOUNT, "[REDACTED_ACCOUNT]"),
)
_STRICT_ASSIGNED_REDACTIONS = (
    (_labeled(r"工号|员工(?:号|编号)|客户(?:号|编号|ID)|(?:staff|employee|customer|client)[ _-]+(?:id|number|no\.?)",
              r"[A-Z0-9][A-Z0-9._-]{0,63}(?![A-Z0-9._-])"), "[REDACTED_ID]"),
    (_labeled(r"统一社会信用代码|unified[ _-]+social[ _-]+credit[ _-]+code|USCC",
              r"[A-Z0-9]{18}(?![A-Z0-9])"), "[REDACTED_ID]"),
    (_labeled(r"车牌(?:号(?:码)?)?|licen[cs]e[ _-]+plate(?:[ _-]+number)?|plate[ _-]+number",
              r"(?:[\u3400-\u9fff][A-Z][ ·-]?[A-Z0-9]{5,6}|"
              r"(?=[A-Z0-9 -]{0,10}[0-9])[A-Z0-9]{2,8}(?:[ -][A-Z0-9]{1,4})?)(?![A-Z0-9])"),
     "[REDACTED_PLATE]"),
)
_NAME_IN_PROSE = re.compile(
    r"(?:(?:大家好|你好|您好)[ \t]*[,!][ \t]*我叫|我的(?:姓名|名字)(?:是|为))"
    r"[ \t]*(?P<private>[\u3400-\u9fff]{2,4})(?=[ \t]*(?:$|[\r\n,.;!?。！？、]))")
_HOME_IN_PROSE = re.compile(
    r"(?:我家住(?:在)?|我的住址(?:是|为))[ \t]*"
    r"(?P<private>[^\r\n,.;!?。！？、]{2,128}(?:路|街|巷|道)[ \t]*[0-9]{1,6}号"
    r"[^\r\n,.;!?。！？、]{0,48})(?=$|[\r\n,.;!?。！？、])")
_HOST_SEGMENT = r"[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
_LABELED_HOST = _labeled(
    r"(?:(?:服务器|设备|计算机)[ \t]*)?主机名|设备名|计算机名|"
    r"(?:(?:server|device|computer)[ _-]+)?host[ _-]?name|(?:device|computer)[ _-]+name",
    rf"{_HOST_SEGMENT}(?:\.{_HOST_SEGMENT}){{0,7}}(?![A-Z0-9_.-])")
_WINDOWS_DEVICE_NAME = re.compile(
    r"(?<![A-Z0-9_-])(?:DESKTOP|LAPTOP)-[A-Z0-9]{7}(?![A-Z0-9_-])", re.I | re.ASCII)
_INTERNAL_HOST_URL = re.compile(
    rf"\b(?:https?|ssh|sftp|ftps?)://(?P<private>(?:{_HOST_SEGMENT}\.){{1,7}}"
    r"(?:internal|localdomain|local|lan|home\.arpa))(?![A-Z0-9_.-])", re.I | re.ASCII)
_IPV4 = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9]|\.[0-9])")
_LABELED_IP = _labeled(
    r"(?:公网|外网|服务端|服务器|出口)[ \t]*IP(?:地址)?|(?:public|server|external)[ _-]+IP(?:[ _-]+address)?",
    _IPV4.pattern,
)
_VERSION_PREFIX = re.compile(
    r"(?:(?<![A-Za-z0-9])v|(?:版本(?:号)?|(?<![A-Za-z])(?:version|ver\.?))[ \t:=]*v?)$", re.I | re.ASCII)
_IPV6 = re.compile(
    r"(?<![a-f0-9:])(?:[0-9a-f]{0,4}:){2,8}(?:(?:[0-9]{1,3}\.){3}[0-9]{1,3}|[0-9a-f]{1,4})?"
    r"(?:%[a-z0-9_.-]{1,32})?(?![a-f0-9:]|\.[0-9])", re.I | re.ASCII)
_MAC = re.compile(
    r"(?<![0-9a-f:])(?:[0-9a-f]{2}(?P<sep>[:-]))(?:[0-9a-f]{2}(?P=sep)){4}[0-9a-f]{2}(?![0-9a-f:])",
    re.I | re.ASCII)
_WINDOWS_HOME = re.compile(
    r"(?<![A-Z0-9])[A-Z]:[\\/](?:Users|Documents and Settings)[\\/]"
    r"(?P<private>[^\\/:*?\"<>|\r\n,;。]{1,80})(?=[\\/]|$|[,;\r\n。])", re.I | re.ASCII)
_WINDOWS_SHARED_HOMES = frozenset({"public", "default", "default user", "all users"})
_UNC_PATH = re.compile(
    r"(?<!\\)\\\\(?:\?\\UNC\\)?(?P<private>[A-Z0-9][A-Z0-9._-]{0,62}\\[^\\/:*?\"<>|\r\n,;。]{1,80})"
    r"(?=[\\]|$|[,;\r\n。])", re.I | re.ASCII)
_PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(prefix) for prefix in (
    "10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"))
_PRIVATE_V6_NETWORKS = tuple(ipaddress.IPv6Network(prefix) for prefix in ("fc00::/7", "fe80::/10", "::1/128"))
_SHARED_V4 = ipaddress.IPv4Network("100.64.0.0/10")
_DOCUMENTATION_V6 = ipaddress.IPv6Network("3fff::/20")
_FULLWIDTH = str.maketrans({
    **{chr(code): chr(code - 0xfee0) for code in range(0xff01, 0xff5f)},
    "\u3000": " ", "\xa0": " ", "\u202f": " ",
})
_MAX_DEPTH = 48
_MAX_NODES = 150_000
_MAX_CHARS = 12 * 1024 * 1024
_PRIVATE_TOOL_OUTPUT = "[REDACTED_PRIVATE_TOOL_OUTPUT]"
_WITHHOLDABLE_CONTENT = frozenset({"credential", "private_chat", "opaque_payload"})


def _real_value(value: str) -> bool:
    value = value.strip()
    scheme = re.match(r"(?i)^(?:bearer|basic)(?:[ \t]+|$)", value)
    if scheme:
        value = value[scheme.end():].strip()
    return bool(value) and not _PLACEHOLDER.fullmatch(value)


def _opaque_value(value: str) -> bool:
    value = value.strip().rstrip(".")
    return (len(value) >= 12 and _real_value(value)
            and (len(value) >= 24 or not value.isalpha()
                 or not (value.islower() or value.istitle() or value.isupper())))


def _private_chat(text: str, lower: str) -> bool:
    if ("微信" in text or "wechat" in lower) and _WECHAT_EXCERPT.search(text):
        return True
    if "\n" not in text or "20" not in text or not _CHAT_TIME.search(text):
        return False
    if _WECHAT_TITLE.search(text):
        return True
    authors = set()
    for pattern in _CHAT_LINES:
        for match in pattern.finditer(text):
            author = match["author"].strip().casefold()
            if author in _CHAT_LOG_LEVELS or not _HAN.search(match["message"]):
                continue
            authors.add(author)
            if len(authors) > 1:
                return True
    return False


def _reference_prefix(match: re.Match) -> bool:
    return bool(_REFERENCE_LABEL.search(match.string[max(0, match.start() - 64):match.start()]))


def _card_number(match: re.Match) -> str:
    value = match.group()
    digits = [int(char) for char in value if "0" <= char <= "9"]
    checksum = 0
    for index, digit in enumerate(reversed(digits)):
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return "[REDACTED_CARD]" if checksum % 10 == 0 and not _reference_prefix(match) else value


def _international_number(match: re.Match) -> str:
    value = match.group()
    digit_count = sum("0" <= char <= "9" for char in value)
    return "[REDACTED_PHONE]" if 8 <= digit_count <= 15 and not _reference_prefix(match) else value


def _private_ipv4(address: ipaddress.IPv4Address) -> bool:
    return any(address in block for block in _PRIVATE_NETWORKS)


def _outbound_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (address in _SHARED_V4 or address.is_global and not address.is_multicast
            and not address.is_reserved and address not in _DOCUMENTATION_V6)


def _ipv4_address(match: re.Match, *, include_public: bool) -> str:
    value = match.group()
    prefix = match.string[max(0, match.start() - 32):match.start()]
    if _VERSION_PREFIX.search(prefix):
        return value
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return value
    if address.is_loopback:
        return value
    if _private_ipv4(address):
        return "[REDACTED_PRIVATE_IP]"
    return "[REDACTED_IP]" if include_public and _outbound_address(address) else value


def _labeled_address(match: re.Match) -> str:
    value = match["private"]
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return value
    return value if address.is_loopback else "[REDACTED_IP]"


def _ipv6_address(match: re.Match, *, include_public: bool) -> str:
    value = match.group()
    try:
        address = ipaddress.IPv6Address(value)
    except ipaddress.AddressValueError:
        return value
    mapped = address.ipv4_mapped
    if (mapped or address).is_loopback:
        return value
    if any(address in block for block in _PRIVATE_V6_NETWORKS) or mapped is not None and _private_ipv4(mapped):
        return "[REDACTED_PRIVATE_IP]"
    return "[REDACTED_IP]" if include_public and _outbound_address(mapped or address) else value


def _home_user(match: re.Match) -> str:
    value = match["private"]
    if value.casefold() in _WINDOWS_SHARED_HOMES or not _real_value(value):
        return value
    return "[REDACTED_HOME]"


def _redaction_rules(text: str, lower: str, *, mode: PrivacyMode, tool_argument: bool):
    # Skip patterns that cannot match the characters in this string.
    assignment = ":" in text or "=" in text
    if mode == "strict":
        if not tool_argument:
            if "\\" in text or "/" in text:
                yield _WINDOWS_HOME, _home_user
            if "\\\\" in text:
                yield _UNC_PATH, "[REDACTED_SHARE]"
            if ":" in text or "-" in text:
                yield _MAC, "[REDACTED_MAC]"
            if assignment and "." in text:
                yield _LABELED_IP, _labeled_address
            if assignment and any(word in lower for word in ("name", "主机名", "设备名", "计算机名")):
                yield _LABELED_HOST, "[REDACTED_HOST]"
            if "desktop-" in lower or "laptop-" in lower:
                yield _WINDOWS_DEVICE_NAME, "[REDACTED_HOST]"
            if "://" in lower and any(word in lower for word in (".internal", ".local", ".lan", ".home.arpa")):
                yield _INTERNAL_HOST_URL, "[REDACTED_HOST]"
        if ":" in text:
            yield _IPV6, lambda match: _ipv6_address(match, include_public=not tool_argument)
        if "." in text:
            yield _IPV4, lambda match: _ipv4_address(match, include_public=not tool_argument)
    if any(word in lower for word in ("银行", "账号", "bank", "routing")):
        yield _LABELED_BANK_ACCOUNT, "[REDACTED_BANK_ACCOUNT]"
    if "iban" in lower:
        yield _LABELED_IBAN, "[REDACTED_BANK_ACCOUNT]"
    yield from _NUMERIC_LABEL_REDACTIONS
    has_digits = bool(_DIGIT_RUN.search(text))
    if has_digits:
        yield _GROUPED_CARD, _card_number
        yield _MAINLAND_ID, "[REDACTED_ID]"
    if "wxid_" in lower:
        yield _WECHAT_ID, "[REDACTED_ACCOUNT]"
    if assignment and ("微信号" in text or "wechat" in lower or "weixin" in lower):
        yield _LABELED_WECHAT_ACCOUNT, "[REDACTED_ACCOUNT]"
    # Executable arguments are checked for high-risk operations and core personal data.
    # Optional privacy changes apply to the copy that leaves for Xingchi.
    if mode == "off" or tool_argument:
        return
    if _INTERNATIONAL_PREFIX.search(text):
        yield _INTERNATIONAL_PHONE, _international_number
    if has_digits:
        yield _MAINLAND_PHONE, "[REDACTED_PHONE]"
    if assignment:
        if mode == "strict":
            if any(word in lower for word in ("薪", "工资", "salary", "pay")):
                yield _LABELED_PAYROLL, "[REDACTED_PAYROLL]"
            if any(word in lower for word in (
                    "诊断", "就诊", "病史", "体检", "处方", "病历", "住院", "diagnosis", "medical", "patient")):
                yield _LABELED_MEDICAL_DETAILS, "[REDACTED_MEDICAL]"
                yield _LABELED_MEDICAL_ID, "[REDACTED_MEDICAL]"
            yield from _STRICT_ASSIGNED_REDACTIONS
        yield from _NORMAL_ASSIGNED_REDACTIONS
    if "我叫" in text or "我的姓名" in text or "我的名字" in text:
        yield _NAME_IN_PROSE, "[REDACTED_NAME]"
    if "我家住" in text or "我的住址" in text:
        yield _HOME_IN_PROSE, "[REDACTED_ADDRESS]"
    if "@" in text:
        yield _EMAIL, "[REDACTED_EMAIL]"


_PY_TYPE = r"(?:str|int|bool|bytes)"
_TS_TYPE = r"(?:string|number|boolean)(?:[ \t]*\|[ \t]*(?:null|undefined))?"
_SOURCE_DECLARATION = re.compile(
    r"[A-Za-z_]\w*[ \t]*(?:=[ \t]*None(?=[ \t]*\)[ \t]*(?:->|:))|:[ \t]*"
    rf"(?:(?:typing\.)?Optional\[{_PY_TYPE}\]|{_PY_TYPE}(?:[ \t]*\|[ \t]*None)?)"
    r"""(?:[ \t]*=[ \t]*(?:None|''|""))?(?=[ \t]*(?:\r?$|,|\)[ \t]*(?:->|:))))""",
    re.M | re.ASCII)
_TS_DECLARATION = re.compile(rf"[A-Za-z_]\w*[ \t]*:[ \t]*{_TS_TYPE}(?=[ \t]*[;,}}])", re.ASCII)
_SOURCE_MEMBER = re.compile(
    r"(?P<field>[A-Za-z_]\w*)[ \t]*=[ \t]*[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){0,4}\.(?P=field)"
    r"(?=[ \t]*(?:;|\r?$))", re.M | re.ASCII)
# Index assignments and typed defaults place syntax between a secret name
# and its literal. A quoted property name alone is just a declaration.
_CODE_LITERAL = re.compile(
    rf"""(?<![\w-])(?:{_SECRET_LABEL}|token|secret)(?:"""
    r"""['"][ \t]*\][ \t]*(?:\?\?|\|\|)?=|[ \t]*:[ \t]*(?:string|str|bytes)\s*=|[ \t]+string[ \t]*=)"""
    r"""[ \t]*(?:"([^"\r\n]+)"|'([^'\r\n]+)'|\x60([^\x60\r\n]+)\x60)""", re.I | re.ASCII)
_SOURCE_ENV_REFERENCE = re.compile(
    r"""[A-Za-z_]\w*[ \t]*[:=][ \t]*(?:process\.env\.[A-Za-z_]\w*"""
    r"""|os\.(?:getenv|environ\.get)\([ \t]*(['"])[A-Za-z_]\w*\1[ \t]*\))"""
    r"""(?=[ \t]*(?:\r?$|[;,}]))""", re.M | re.ASCII)
_TYPE_SEARCH = re.compile(r"""session_id:[ \t]*number(?=['"])""")
_GO_CURRENT_DIRECTORY = re.compile(r'pwd[ \t]*:=[ \t]*"\."')
_CURSOR_POSITION = r"\x1b\[[0-9]{1,4};[0-9]{1,4}H"
_TERMINAL_REDRAW = re.compile(r"(.)\r?\n" + _CURSOR_POSITION + r"(?=\1)")
_TERMINAL_COLOR = re.compile(r"\x1b\[[0-9;]{0,32}m")
_COMPILED_PATTERN = re.compile(
    r"""\bre\.compile\([ \t]*r(?P<quote>"{3}|'{3}|"|')[A-Za-z_]\w{0,127}"""
    r"""(?P<separator>[:=])(?P<pattern>.{1,128}?)(?P=quote)\)""", re.S | re.ASCII)
_TYPE_PATTERN = re.compile(
    r"""(?:\[ \\t\]|\\s)[*+](?:number|string|boolean|int|str|bool|bytes)(?:\(\?=\['"\]\))?""")
_TERMINAL_RECORD = re.compile(r"^[^\r\n]+(?:\r?\n" + _CURSOR_POSITION + r"[^\r\n]*)*", re.M)
_PYTHON_DEFINITION = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+[A-Za-z_]\w*\(", re.M | re.ASCII)
_SOURCE_HIT = re.compile(
    r"(?:[a-z]:)?[^:\r\n]{1,512}\.(?:pyi?|[cm]?[jt]sx?|go|rs|java|kt|cs|cpp|cc|c|h|rb|php|sh|ps1|vue)"
    r":[1-9][0-9]{0,8}:", re.I | re.ASCII)
_NUMBERED_SOURCE = re.compile(r"[ \t]*[1-9][0-9]{0,8}:[ \t]+(?=\S)", re.ASCII)
_CODE_VALUE = re.compile(
    r"(?:[A-Za-z_]\w*(?:\.\w+|\[|\(|(?=[ \t]*[,)}]))|\[|\\s"
    r"|(?:number|string|boolean|int|str|bool|bytes)(?=[ \t]*(?:;|$)))", re.ASCII)


def _type_search_fields(text: str) -> tuple[tuple[int, int], ...]:
    # A terminal can redraw the last column at the start of the next row.
    # Exclude only the separator of a complete type pattern from assignment checks.
    if "re.compile(" not in text:
        return ()
    fields = []
    for match in _COMPILED_PATTERN.finditer(text):
        pattern = _TERMINAL_COLOR.sub("", _TERMINAL_REDRAW.sub("", match["pattern"]))
        if _TYPE_PATTERN.fullmatch(pattern):
            fields.append(match.span("separator"))
    return tuple(fields)


_PATCH_FILE = re.compile(r"\*\*\* (?:Add|Update) File: .+\.(py|go|[cm]?[jt]sx?)")
_IDENT = r"[A-Za-z_]\w{0,127}"
_MEMBER = rf"(?:{_IDENT}\.){{0,4}}{_IDENT}"
_PATCH_ASSIGN = re.compile(
    rf"(?:(?:const|let|var)\s+|(?:self|this)\.)?(?P<field>{_IDENT})\s*:?=\s*"
    rf"(?:{_MEMBER}\.(?P=field)|{_MEMBER}\(\s*(?:{_IDENT}\s*)?\));?", re.ASCII)
_PATCH_COMPARISON = re.compile(
    rf"if\s+(?:{_MEMBER}\s*==\s*{_MEMBER}:|\({_MEMBER}\s*===?\s*{_MEMBER}\)\s*return\s+(?:true|false);?)",
    re.ASCII)
_PATCH_ARGUMENTS = re.compile(
    rf"(?:{_MEMBER}\((?P<kwargs>[^()]+)\)|(?:const|let|var)\s+{_IDENT}\s*=\s*\{{(?P<props>[^{{}}]+)\}};?"
    rf"|(?:export\s+)?(?:async\s+)?function\s+{_IDENT}\((?P<types>[^()]+)\)\s*\{{\s*\}}?)",
    re.ASCII)
_PATCH_FIELD = re.compile(
    rf"(?P<field>{_IDENT})\s*(?P<sep>[:=])\s*(?:{_MEMBER}\.)?(?P=field)", re.ASCII)
_PATCH_TYPED_FIELD = re.compile(rf"{_IDENT}\s*:\s*{_TS_TYPE}", re.ASCII)


def _source_separators(line: str, ext: str | None):
    """Project complete expressions only. An untyped snippet needs explicit code syntax."""
    assignment = ext or ":=" in line or line.startswith(("const ", "let ", "var "))
    if (assignment and _PATCH_ASSIGN.fullmatch(line)) or _PATCH_COMPARISON.fullmatch(line):
        return [i for i, char in enumerate(line) if char in ":="]
    if ext in (None, "py") and "re.compile(" in line:
        return [start for start, _ in _type_search_fields(line)]
    group = _PATCH_ARGUMENTS.fullmatch(line)
    if not group:
        return ()
    if group["types"]:
        if (ext is None or ext.startswith("ts")) and all(
                _PATCH_TYPED_FIELD.fullmatch(part.strip()) for part in group["types"].split(",")):
            return [i for i, char in enumerate(line) if char == ":"]
        return ()
    args = group["kwargs"] or group["props"]
    expected = "=" if group["kwargs"] else ":"
    if all((field := _PATCH_FIELD.fullmatch(part.strip())) and field["sep"] == expected for part in args.split(",")):
        return [i for i, char in enumerate(line) if char == expected]
    return ()


def _source_patch_fields(text: str):
    if not text.startswith("*** Begin Patch") or not text.rstrip("\r\n").endswith("\n*** End Patch"):
        return ()
    fields = []
    offset = 0
    ext = None
    for row in text.splitlines(keepends=True):
        if row.startswith("*** "):
            header = _PATCH_FILE.fullmatch(row.rstrip("\r\n"))
            ext = header[1] if header else None
        elif ext and row.startswith(("+", "-", " ")) and len(row) <= 2048 and ("=" in row or ":" in row):
            code = row[1:].lstrip(" \t")
            base = offset + len(row) - len(code)
            fields.extend((base + i, base + i + 1) for i in _source_separators(code.rstrip(), ext))
        offset += len(row)
    return fields


def _snippet_fields(text: str):
    # Restrict free text to one complete statement. Never interpret an
    # arbitrary assignment in prose, logs or configuration as a source value.
    if len(text) > 2048 or "\n" in text or "\r" in text or not (":" in text or "=" in text):
        return ()
    if text.lstrip().startswith(("rg ", "git grep ")):
        return _search_fields(text, codex_exec=False, shell_command=True)
    if "(" in text or text.startswith("if "):
        return tuple((i, i + 1) for i in _source_separators(text, None))
    return ()


def _has_source_reference(line: str) -> bool:
    separators = {start for start, _ in _type_search_fields(line)}
    for pattern in (_SECRET_ASSIGNMENT, _GENERIC_SECRET_ASSIGNMENT):
        for assignment in pattern.finditer(line):
            if not assignment[3] or not _CODE_VALUE.match(line, assignment.start(3)):
                continue
            if pattern is _GENERIC_SECRET_ASSIGNMENT:
                if _opaque_value(assignment[3]):
                    return True
            elif assignment.start(3) - 1 not in separators and not _source_expression(line, assignment.start()):
                return True
    return False


def _withhold_source_references(text: str) -> str:
    # Use source context only to remove data. Never send an unverified value.
    python_source = _PYTHON_DEFINITION.search(text)

    def project(match):
        line = match[0]
        source_record = python_source or _SOURCE_HIT.match(line) or _NUMBERED_SOURCE.match(line)
        if source_record and _has_source_reference(line.translate(_FULLWIDTH)):
            return "[REDACTED_PRIVATE_SOURCE_LINE]"
        return line

    return _TERMINAL_RECORD.sub(project, text)


def _source_expression(text: str, start: int) -> bool:
    # Match only type declarations without a literal default and simple
    # environment references. Tool access to the environment is checked separately.
    if _SOURCE_ENV_REFERENCE.match(text, start):
        return True
    prefix = text[max(0, start - 2048):start]
    if _TYPE_SEARCH.match(text, start) and re.search(r"""\brg(?: -[a-zA-Z]+)* ['"]$""", prefix):
        return True
    if _GO_CURRENT_DIRECTORY.match(text, start) and re.search(r"\bfunc \w+\(", prefix):
        return True
    if _SOURCE_MEMBER.match(text, start) and re.search(r"(?:^|[+;\s])(?:const|let|var)[ \t]+$", prefix):
        return True
    if _TS_DECLARATION.match(text, start):
        return bool(re.search(r"\b(?:interface|type|class) \w+[^{}]*\{[^{}]*$|\*\*\* (?:Add|Update) File: .*\.tsx?\b",
                              prefix))
    if not _SOURCE_DECLARATION.match(text, start):
        return False
    # In a patch the leading '+' is syntax, including on continued lines.
    line = prefix.rsplit("\n", 1)[-1].removeprefix("+")
    return bool(re.search(r"\bdef [a-zA-Z_]\w*\([^()]*$", prefix)
                or line.isspace() and re.search(r"\bclass \w+[^:\n]*:", prefix))


def _contains_credential(text: str, lower: str) -> bool:
    return _credential_rule(text, lower) is not None


def _credential_rule(text: str, lower: str) -> str | None:
    """Return a fixed diagnostic category only. No match data may leave this function."""
    if _CREDENTIAL.search(text):
        return "credential_format"
    if ("://" in text and _USERINFO.search(text)
            or ("?" in text or "&" in text) and _SIGNED_QUERY.search(text)):
        return "private_url"
    if ":" in text or "=" in text:
        if "=" in text and ('"' in text or "'" in text or "\x60" in text) and any(
                _real_value(next(group for group in match.groups() if group is not None))
                for match in _CODE_LITERAL.finditer(text)):
            return "code_literal"
        for match in _SECRET_ASSIGNMENT.finditer(text):
            if (_real_value(next(group for group in match.groups() if group is not None))
                    and not _source_expression(text, match.start())):
                if re.match(r"session[_ -]?id\b", match[0], re.I | re.ASCII):
                    return "session_field"
                if re.match(r"(?:验证码|动态口令|otp\b|verification[_ -]?code\b)", match[0], re.I | re.ASCII):
                    return "verification_code"
                return "assignment"
        if any(_real_value(match[1]) for match in _BARE_KEY_ASSIGNMENT.finditer(text)):
            return "opaque_value"
        if any(_opaque_value(next(group for group in match.groups() if group is not None))
               and not _source_expression(text, match.start())
               for match in _GENERIC_SECRET_ASSIGNMENT.finditer(text)):
            return "opaque_value"
    if "bearer" in lower and any(_opaque_value(match[1]) for match in _BEARER.finditer(text)):
        return "bearer"
    if (any(word in lower for word in ("验证码", "动态口令", "otp", "cvv", "cvc", "security"))
            and _LABELED_SHORT_CODE.search(text)):
        return "verification_code"
    return None


# Codex's function descriptions can contain TypeScript signatures.
# Only consume the declaration. Trailing comments and literal defaults are checked.
_TOOL_FIELD_TYPE = re.compile(
    rf"^[ \t]*[A-Za-z_]\w*[ \t]*:[ \t]*{_TS_TYPE}(?=[ \t]*;)", re.M | re.ASCII)


_CONTACT_TYPES = frozenset({"[REDACTED_EMAIL]", "[REDACTED_PHONE]", "[REDACTED_ACCOUNT]",
                            "[REDACTED_NAME]", "[REDACTED_ADDRESS]"})


class _Contacts:
    """One request only. Preserve equality without retaining a reverse mapping."""

    def __init__(self):
        self.key = os.urandom(32)
        self.labels: dict[str, dict[bytes, str]] = {}

    def mark(self, kind: str, value) -> str:
        if kind not in _CONTACT_TYPES or type(value) not in (str, int):
            return kind
        text = str(value).translate(_FULLWIDTH)
        if text == kind or (text.startswith(kind[:-1] + "_") and text.endswith("]")
                            and re.fullmatch("[0-9]{1,4}", text[len(kind):-1])):
            return text
        group = self.labels.setdefault(kind, {})
        digest = hashlib.blake2b(text.encode("utf-8"), key=self.key, digest_size=16).digest()
        if digest not in group:
            if len(group) >= 4096:
                return kind[:-1] + "_MORE]"
            group[digest] = kind if not group else f"{kind[:-1]}_{len(group) + 1}]"
        return group[digest]


def _mask(text: str, *, mode: PrivacyMode, tool_argument: bool, tool_description: bool = False,
          contacts: _Contacts | None = None,
          terminal_fields: tuple[tuple[int, int], ...] = ()) -> str:
    normalized = text.translate(_FULLWIDTH)
    lower = normalized.lower()
    if "data:" in lower:
        for match in _INLINE_DATA.finditer(normalized):
            # Literal documentation placeholder, not an encoded image. Only
            # accept exactly three dots followed by a string/text delimiter.
            tail = normalized[match.end():]
            if not re.match(r"\.\.\.(?=[\s\"'`<>)\]}]|$)", tail):
                raise PrivacyBlocked("opaque_payload")
    if _private_chat(normalized, lower):
        raise PrivacyBlocked("private_chat")
    credential_text = _TOOL_FIELD_TYPE.sub("", normalized) if tool_description else normalized
    if terminal_fields:
        # Omit validated terminal syntax only from the credential inspection copy.
        parts = []
        previous = 0
        for left, right in terminal_fields:
            parts.extend((normalized[previous:left], " " * (right - left)))
            previous = right
        parts.append(normalized[previous:])
        credential_text = "".join(parts)
    if rule := _credential_rule(credential_text, lower):
        raise PrivacyBlocked("credential", rule=rule)

    # Width normalization is one-to-one. Replace just the matched span to keep
    # unrelated fullwidth punctuation and text as the caller wrote them.
    for pattern, replacement in _redaction_rules(normalized, lower, mode=mode, tool_argument=tool_argument):
        pieces = []
        position = 0
        for match in pattern.finditer(normalized):
            start, end = match.span("private") if "private" in pattern.groupindex else match.span()
            if callable(replacement):
                masked = replacement(match)
                if masked == normalized[start:end]:
                    continue
            else:
                masked = replacement
            if contacts is not None and masked in _CONTACT_TYPES:
                masked = contacts.mark(masked, normalized[start:end])
            pieces.extend((text[position:start], masked))
            position = end
        if pieces:
            pieces.append(text[position:])
            text = "".join(pieces)
            normalized = text.translate(_FULLWIDTH)
    return text


def _has_payload(value) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def _field_name(key: str) -> str:
    value = key.translate(_FULLWIDTH).strip()
    return _FIELD_SEPARATORS.sub("_", _CAMEL_BOUNDARY.sub("_", value)).lower()


def _is_schema(value) -> bool:
    return (isinstance(value, dict) and bool(value) and value.keys() <= _SCHEMA_WORDS
            and bool(value.keys() - {"title", "description", "format"}))


def _literal_value(value) -> bool:
    if isinstance(value, str):
        return _real_value(value.translate(_FULLWIDTH))
    return value is not None and type(value) is not bool and _has_payload(value)


def _field_has_value(value) -> bool:
    if isinstance(value, list):
        return any(_literal_value(item) for item in value)
    if _is_schema(value):
        return any(_field_has_value(value[key]) if isinstance(value[key], list) else _literal_value(value[key])
                   for key in value.keys() & _SCHEMA_VALUE_WORDS)
    return _literal_value(value)


def _credential_field(label: str, value) -> bool:
    if label in {"token", "secret"}:
        return type(value) not in (int, float) and _field_has_value(value)
    if label == "key":
        return isinstance(value, str) and bool(_BARE_KEY_ASSIGNMENT.fullmatch(f"key={value}")) and _real_value(value)
    return bool(_SECRET_FIELD.fullmatch(label)) and _field_has_value(value)


def _browser_cookie(value: dict) -> bool:
    return (bool(value.keys() & _BROWSER_COOKIE_FIELDS)
            and isinstance(value.get("domain"), str)
            and isinstance(value.get("name"), str)
            and isinstance(value.get("value"), str)
            and _literal_value(value["value"]))


_EXEC_RECEIPT_FIELDS = frozenset({
    "chunk_id", "wall_time_seconds", "session_id", "output", "original_token_count", "exit_code",
})
_EXEC_CHUNK_ID = re.compile(r"[0-9a-fA-F]{4,64}")
_RUN_EXEC_COMMAND = re.compile(r"\btools\.exec_command\s*\(")

_JS_STRING = r"""(?:"(?:[^"\\\r\n]|\\[^\r\n])*"|'(?:[^'\\\r\n]|\\[^\r\n])*')"""
_CODEX_STDIN_SCAN = re.compile(
    rf"{_JS_STRING}|\x60(?:[^\x60\\]|\\[\s\S])*\x60|//[^\r\n]*|/\*[\s\S]*?(?:\*/|\Z)"
    r"|(?P<call>(?<![\w$.])tools\s*\.\s*write_stdin\s*\(\s*\{)"
)
_CODEX_STDIN_PROPERTY = re.compile(
    rf"""\s*(?P<quote>['"]?)(?P<key>session_id|chars|yield_time_ms|max_output_tokens)(?P=quote)\s*:\s*"""
    rf"""(?P<value>[0-9](?:_?[0-9]){{0,9}}|{_JS_STRING}|[A-Za-z_]\w*(?:\.session_id)?)\s*(?P<delimiter>[,}}])"""
)
_CODEX_STDIN_OBJECT_END = re.compile(r"\s*}")
_CODEX_STDIN_CALL_END = re.compile(r"\s*\)")
_JS_SINGLE_ESCAPE = re.compile(r'\\.|"')


def _js_literal(literal: str) -> str:
    # Accept JSON-compatible escapes in both JavaScript quote styles.
    if literal.startswith(("\x60", "'")):
        if literal.startswith("\x60") and "\x24{" in literal:
            raise ValueError("dynamic template")
        def escape(match):
            return {"\\'": "'", '"': '\\"'}.get(match[0], match[0])

        literal = '"' + _JS_SINGLE_ESCAPE.sub(escape, literal[1:-1]) + '"'
    return load_json(literal)


_LITERAL_MAP = re.compile(
    r"\bconst\s+(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<items>\[[^\[\]\r\n]{1,4096}\])\s*;?"
    r"[\s\w.,(]{0,128}?\b(?P=name)\s*\.map\(\s*(?:async\s+)?\(?\s*(?P<arg>[A-Za-z_]\w*)\s*\)?\s*=>\s*"
    r"(?:await\s+)?(?P<call>tools\.(?P<tool>exec_command|write_stdin)\s*\(\s*\{)"
)


def _literal_maps(code: str, tool: str):
    """Only recognize direct maps over a local constant array of JSON literals."""
    if ".map(" not in code:
        return
    for match in _LITERAL_MAP.finditer(code):
        if match["tool"] != tool:
            continue
        try:
            items = load_json(match["items"])
        except (ValueError, RecursionError):
            continue
        if isinstance(items, list) and items:
            yield match, items


def _stdin_arguments(code: str, offset: int, handle_arg: str | None) -> tuple[tuple[int, int], str] | None:
    seen = set()
    handle = None
    chars = ""
    while prop := _CODEX_STDIN_PROPERTY.match(code, offset):
        key, value = prop["key"], prop["value"]
        if key in seen:
            return None
        seen.add(key)
        if key == "chars":
            if value[0] not in ("'", '"'):
                return None
            try:
                chars = _js_literal(value)
            except ValueError:
                return None
        elif key == "session_id" and value == handle_arg:
            handle = prop.span("key")
        elif not value[0].isdigit():
            return None
        elif key == "session_id":
            if value.startswith("0") or "_" in value or int(value) >= 2**31:
                return None
            handle = prop.span("key")
        offset = prop.end()
        if prop["delimiter"] != "}":
            close = _CODEX_STDIN_OBJECT_END.match(code, offset)
            if close is None:
                continue
            offset = close.end()
        if handle is not None and _CODEX_STDIN_CALL_END.match(code, offset):
            return handle, chars
        return None
    return None


_DIRECT_POLL = re.compile(
    r"""\s*const\s+(?P<job>[A-Za-z_]\w*)\s*=\s*await\s+tools\.exec_command\(\{\s*cmd\s*:\s*"""
    rf"""{_JS_STRING}(?:\s*,\s*(?:yield_time_ms|max_output_tokens)\s*:\s*[0-9]{{1,9}}){{0,2}}\s*}}\);"""
    r"""\s*if\s*\(\s*(?P=job)\.session_id\s*\)\s*text\(\s*await\s+tools\.write_stdin\(\{\s*"""
    r"""(?P<args>[^{}]{1,512})}\s*\)\s*\);?\s*""",
    re.ASCII)


def _codex_terminal_polls(code: str) -> list[tuple[tuple[int, int], str]]:
    """Locate literal poll arguments without mistaking quoted text for a tool call."""
    if "write_stdin" not in code or "session_id" not in code:
        return []
    # An empty poll of the handle returned by this same command does not
    # contain a literal session value. Still inspect the command and the wrapper.
    direct = _DIRECT_POLL.fullmatch(code)
    if direct:
        poll = _stdin_arguments(code, direct.start("args"), direct["job"] + ".session_id")
        if poll is not None and not poll[1]:
            return [poll]
    mapped = {match.start("call"): match["arg"] for match, items in _literal_maps(code, "write_stdin")
              if all(type(item) is int and 0 < item < 2**31 for item in items)}
    polls = []
    for match in _CODEX_STDIN_SCAN.finditer(code):
        if match["call"] and (poll := _stdin_arguments(code, match.end(), mapped.get(match.start()))) is not None:
            polls.append(poll)
    return polls


def _is_codex_exec(item: dict) -> bool:
    return (item.get("type") == "custom_tool_call" and item.get("name") == "exec"
            and item.get("namespace") in (None, "", "functions"))


def _is_patch(item: dict) -> bool:
    return (item.get("type") == "custom_tool_call" and item.get("name") == "apply_patch"
            and item.get("namespace") in (None, "", "functions"))


def _is_native_stdin(item: dict) -> bool:
    return (item.get("type") == "function_call" and item.get("name") == "write_stdin"
            and item.get("namespace") in (None, "", "functions"))


def _native_poll(value: dict) -> bool:
    return (value.keys() <= {"session_id", "chars", "yield_time_ms", "max_output_tokens"}
            and type(value.get("session_id")) is int and 0 < value["session_id"] < 2**31
            and isinstance(value.get("chars", ""), str)
            and all(type(value[key]) is int and 0 <= value[key] < 10**10
                    for key in ("yield_time_ms", "max_output_tokens") if key in value))


def _runner_fields(value: dict) -> bool:
    chunk = value.get("chunk_id")
    elapsed = value.get("wall_time_seconds")
    return (value.keys() <= _EXEC_RECEIPT_FIELDS
            and isinstance(chunk, str) and bool(_EXEC_CHUNK_ID.fullmatch(chunk))
            and type(elapsed) in (int, float) and 0 <= elapsed < float("inf")
            and isinstance(value.get("output"), str)
            and ("original_token_count" not in value or
                 type(value["original_token_count"]) is int and value["original_token_count"] >= 0))


def _is_exec_receipt(value: dict) -> bool:
    handle = value.get("session_id")
    return (type(handle) is int and 0 < handle < 2**31 and value.get("exit_code") is None
            and _runner_fields(value))


_TEST_COUNT = r"[0-9]{1,6} (?:passed|failed|skipped|deselected|xfailed|xpassed|errors?|warnings?)"
_TEST_SUMMARY = re.compile(
    rf"^(?P<summary>{_TEST_COUNT}(?:, {_TEST_COUNT}){{0,8}} in [0-9]{{1,6}}(?:\.[0-9]{{1,4}})?s)\r?$", re.M)


def _test_evidence(text: str) -> str | None:
    """Keep one exact pytest result, never the surrounding lines or exception text."""
    if " in " not in text or len(text) > 1024 * 1024:
        return None
    normalized = text.translate(_FULLWIDTH)
    if (_CREDENTIAL.search(normalized) or _private_chat(normalized, normalized.lower())
            or _INLINE_DATA.search(normalized)):
        return None
    matches = _TEST_SUMMARY.finditer(text)
    only = next(matches, None)
    if only and next(matches, None) is None:
        return _PRIVATE_TOOL_OUTPUT + "\n" + only["summary"]
    return None


def _runner_status(row: dict) -> bool:
    if (not isinstance(row, dict) or not _runner_fields(row) or len(row["chunk_id"]) > 32
            or row.get("original_token_count", 0) >= 2**31 or row["wall_time_seconds"] > 86400):
        return False
    if "session_id" in row:
        return _is_exec_receipt(row)
    return type(row.get("exit_code")) is int and -(2**31) <= row["exit_code"] < 2**32


def _exec_receipt_child(value: dict) -> str | None:
    """Recognize the text block and the Codex Promise result wrapper."""
    if value.keys() == {"type", "text"} and value["type"] == "input_text":
        return "text"
    if (value.keys() == {"path", "result"} and isinstance(value["path"], str)
            and isinstance(value["result"], dict)):
        return "result"
    if value.keys() == {"index", "result"} and type(value["index"]) is int and value["index"] >= 0:
        return "result"
    if value.keys() == {"status", "value"} and value["status"] == "fulfilled":
        return "value"
    return None


def _terminal_call(item: dict) -> bool:
    if item.get("type") == "function_call":
        return (item.get("name") in ("exec_command", "write_stdin")
                and item.get("namespace") in (None, "", "functions"))
    code = item.get("input")
    return bool(_is_codex_exec(item) and isinstance(code, str)
                and (_RUN_EXEC_COMMAND.search(code) or _codex_terminal_polls(code)))


def _other_execution_call(item: dict) -> bool:
    """Recognize local runner results without granting terminal receipt privileges."""
    if _is_codex_exec(item):
        return True
    if item.get("type") != "function_call":
        return False
    name, namespace = item.get("name"), item.get("namespace")
    wait = name == "wait" and namespace in (None, "", "functions")
    if not wait and not (name == "js" and namespace == "mcp__node_repl"):
        return False
    # Native Responses routes also inspect history, without Xingchi's prior
    # inspect_tool pass. Only a complete, unambiguous call can identify a receipt.
    if not isinstance(item.get("arguments"), str):
        raise PrivacyBlocked("uninspectable_tool")
    try:
        args = load_json(item["arguments"])
    except PrivacyBlocked:
        raise
    except (ValueError, RecursionError):
        raise PrivacyBlocked("uninspectable_tool") from None
    if not isinstance(args, dict):
        raise PrivacyBlocked("uninspectable_tool")
    if wait:
        return (args.keys() <= {"cell_id", "yield_time_ms", "max_tokens", "terminate"}
                and isinstance(args.get("cell_id"), str) and _CELL_ID.fullmatch(args["cell_id"])
                and type(args.get("terminate", False)) is bool
                and all(type(args[k]) is int and args[k] >= 0 for k in ("yield_time_ms", "max_tokens") if k in args))
    return (args.keys() <= {"code", "title", "timeout_ms"} and isinstance(args.get("code"), str)
            and isinstance(args.get("title", ""), str) and type(args.get("timeout_ms", 0)) is int)


_GENERATED_ITEM_ID = re.compile(
    r"(?:fc|ctc|msg)_[0-9a-f]{50}|(?:fco|ctco|msg|amsg)_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_ITEM_PREFIX = {"function_call": "fc", "custom_tool_call": "ctc",
                "function_call_output": "fco", "custom_tool_call_output": "ctco",
                "message": "msg", "agent_message": "amsg"}


def _alias_phone_like_item_ids(items: list) -> list:
    """Replace generated IDs containing phone-shaped runs, preserving item references."""
    aliases = {}
    reserved = {item["id"] for item in items if isinstance(item.get("id"), str)}
    index = 0
    for item in items:
        value = item.get("id")
        if (not isinstance(value, str) or not _GENERATED_ITEM_ID.fullmatch(value)
                or not _MAINLAND_PHONE.search(value) or value in aliases):
            continue
        prefix = value.partition("_")[0]
        if _ITEM_PREFIX.get(item.get("type")) != prefix:
            continue
        while True:
            index += 1
            # A request-local counter keeps retries stable. Letter padding separates
            # the short counter from digits in the UUID version and variant.
            suffix = (f"{index:a>50x}" if "-" not in value
                      else f"aaaaaaaa-aaaa-4aaa-8aaa-{index:a>12x}")
            alias = f"{prefix}_{suffix}"
            if alias not in reserved:
                break
        reserved.add(alias)
        aliases[value] = alias
    if not aliases:
        return items
    return [{**item, "id": aliases[item["id"]]}
            if isinstance(item.get("id"), str) and item["id"] in aliases
            and item.get("type") in (*_ITEM_PREFIX, "item_reference") else item for item in items]


def _codex_media_properties(body: dict) -> set[int]:
    """Identify only Codex's nested item schema in declared agent tools."""
    catalogues = [body.get("tools")]
    if isinstance(body.get("input"), list):
        catalogues.extend(entry.get("tools") for entry in body["input"] if isinstance(entry, dict)
                          and entry.get("type") == "additional_tools" and entry.get("role") == "developer")
    found = set()
    for catalogue in catalogues:
        if not isinstance(catalogue, list):
            continue
        for group in catalogue:
            if not (isinstance(group, dict) and group.get("type") == "namespace"
                    and group.get("name") == "multi_agent_v1" and _local_tool_schema(group)):
                continue
            for tool in group["tools"]:
                if tool.get("type") != "function" or tool.get("name") not in ("send_input", "spawn_agent"):
                    continue
                schema = tool.get("parameters")
                for field in ("properties", "items", "items", "properties"):
                    schema = schema.get(field) if isinstance(schema, dict) else None
                if isinstance(schema, dict):
                    found.add(id(schema))
    return found


# Optional capability for gateways that can supply an opaque per-owner thread ID.
SCOPED_TEXT_CACHE = True


class _CleanTextMemo:
    """Bounded, process-local digests for unchanged, context-free text scans."""

    def __init__(self, *, limit=16384, lifetime=600.0, clock=time.monotonic):
        self.limit = limit
        self.lifetime = lifetime
        self.clock = clock
        self.entries: OrderedDict[bytes, float] = OrderedDict()
        self.lock = threading.Lock()
        self.seed = os.urandom(32)

    def scope_key(self, scope: str, mode: PrivacyMode) -> bytes:
        context = json.dumps([scope, mode], ensure_ascii=True, separators=(",", ":"))
        return hashlib.blake2b(context.encode("ascii"), key=self.seed, digest_size=32).digest()

    def contains(self, digest: bytes) -> bool:
        with self.lock:
            expires = self.entries.get(digest)
            if expires is None:
                return False
            if expires <= self.clock():
                del self.entries[digest]
                return False
            self.entries.move_to_end(digest)
            return True

    def remember(self, digest: bytes) -> None:
        with self.lock:
            self.entries[digest] = self.clock() + self.lifetime
            self.entries.move_to_end(digest)
            if len(self.entries) > self.limit:
                self.entries.popitem(last=False)


_clean_text = _CleanTextMemo()


class _Inspection:
    def __init__(self, *, mode: PrivacyMode, tool_argument: bool = False, cache_scope: str = ""):
        self.cache_key = (_clean_text.scope_key(cache_scope, mode)
                          if cache_scope and not tool_argument else None)
        self.nodes = 0
        self.chars = 0
        self.mode = mode
        self.tool_argument = tool_argument
        self.contacts = None if tool_argument else _Contacts()
        self.media_properties: set[int] = set()
        self.fields = _CORE_FIELD_REDACTIONS
        if mode == "strict" and not tool_argument:
            self.fields = {**self.fields, **_NORMAL_FIELD_REDACTIONS, **_STRICT_FIELD_REDACTIONS}
        elif mode == "normal" and not tool_argument:
            self.fields = {**self.fields, **_NORMAL_FIELD_REDACTIONS}

    def mask(self, value: str, *, tool_description: bool = False,
             terminal_fields: tuple[tuple[int, int], ...] = ()) -> str:
        # Only the pure text scan may be reused. Structured traversal, budget
        # accounting, tool checks, and field-specific rules run on every request.
        digest = None
        if self.cache_key and 256 <= len(value) <= 524288 and not tool_description and not terminal_fields:
            digest = hashlib.blake2b(value.encode("utf-8"), key=self.cache_key, digest_size=32).digest()
            if _clean_text.contains(digest):
                return value
        result = _mask(value, mode=self.mode, tool_argument=self.tool_argument, tool_description=tool_description,
                       terminal_fields=terminal_fields, contacts=self.contacts)
        if digest is not None and result == value:
            _clean_text.remember(digest)
        return result

    def terminal_output(self, text: str) -> str:
        try:
            return self.mask(text, terminal_fields=_type_search_fields(text))
        except PrivacyBlocked as exc:
            if str(exc) != "credential" or _CREDENTIAL.search(text.translate(_FULLWIDTH)):
                raise
            filtered = _withhold_source_references(text)
            if filtered == text:
                raise
        # Reinspect the full remaining text once, with the same privacy settings.
        return self.mask(filtered, terminal_fields=_type_search_fields(filtered))

    def account(self, value, depth):
        self.nodes += 1
        if isinstance(value, str):
            self.chars += len(value)
        if depth > _MAX_DEPTH or self.nodes > _MAX_NODES or self.chars > _MAX_CHARS:
            raise PrivacyBlocked("inspection_limit")

    def visit(self, value, depth=0, *, protocol_string=False, checked_executable=False,
              tool_description=False, shell_command=False, exec_output=False, codex_exec=False,
              native_stdin=False, terminal_text=False, source_patch=False):
        self.account(value, depth)
        if isinstance(value, dict):
            if native_stdin and not _native_poll(value):
                raise PrivacyBlocked("credential", rule="terminal_handle")
            return self.object(value, depth, exec_output=exec_output, native_poll=native_stdin)
        if isinstance(value, list):
            return [self.visit(item, depth + 1, exec_output=exec_output) for item in value]
        if isinstance(value, str):
            return self.text(value, depth, protocol_string, checked_executable, tool_description,
                             shell_command, exec_output, codex_exec, native_stdin, terminal_text, source_patch)
        if type(value) is int:
            text = str(value)
            masked = self.mask(text)
            return value if masked == text else masked
        if value is None or isinstance(value, bool) or isinstance(value, float) and math.isfinite(value):
            return value
        raise PrivacyBlocked("unsupported_payload")

    def history(self, items: list, depth: int) -> list:
        """Recover only an unambiguous pair, never an orphan or a repeated call ID."""
        self.account(items, depth)
        if self.mode != "off":
            items = _alias_phone_like_item_ids(items)
        counts = Counter(item["call_id"] for item in items if isinstance(item.get("call_id"), str))
        pending = {}
        cleaned = []
        for item in items:
            kind, call_id = item.get("type"), item.get("call_id")
            terminal_result = recover_output = False
            if (isinstance(call_id, str) and call_id.strip() and counts[call_id] == 2
                    and item.get("status") in (None, "completed")):
                if kind in ("function_call", "custom_tool_call"):
                    pending[call_id] = item
                elif kind in ("function_call_output", "custom_tool_call_output"):
                    call = pending.pop(call_id, None)
                    if (call is not None and kind == call["type"] + "_output"
                            and all(item.get(k) in (None, call.get(k)) for k in ("name", "namespace"))):
                        terminal_result = _terminal_call(call)
                        recover_output = terminal_result or _other_execution_call(call)
            self.account(item, depth + 1)
            cleaned.append(self.object(item, depth + 1, exec_output=terminal_result, recover_output=recover_output))
        return cleaned

    def _test_receipt(self, text: str, depth: int):
        """Recover only the runner's own status and independently inspect the projection."""
        if not isinstance(text, str) or " in " not in text or len(text) > 1024 * 1024:
            return None
        header = _NATIVE_RECEIPT.match(text)
        if header:
            evidence = _test_evidence(text[header.end():])
            if evidence:
                return self.mask(header[0] + evidence)
            return None
        if not text.lstrip().startswith(("{", "[")):
            return None
        try:
            data = load_json(text)
        except (RecursionError, ValueError):
            return None
        rows = data if isinstance(data, list) else [data]
        if not 1 <= len(rows) <= 32 or not all(_runner_status(row) for row in rows):
            return None
        chunks = {row["chunk_id"] for row in rows}
        handles = [row["session_id"] for row in rows if "session_id" in row]
        if len(chunks) != len(rows) or len(set(handles)) != len(handles):
            return None
        projection = []
        removed = False
        for row in rows:
            try:
                self.mask(row["output"])
            except PrivacyBlocked as exc:
                if str(exc) != "credential" or not (evidence := _test_evidence(row["output"])):
                    return None
                removed = True
            else:
                evidence = _test_evidence(row["output"]) or _PRIVATE_TOOL_OUTPUT
            projection.append({**row, "output": evidence})
        if not removed:
            return None
        # No arbitrary sibling text can be reclassified as safe after an
        # adjacent row contained a secret. Keep only status fields and counts.
        clean = self.visit(projection if isinstance(data, list) else projection[0], depth + 1, exec_output=True)
        return json.dumps(clean, ensure_ascii=False, separators=(",", ":"))

    def execution_result(self, output, depth: int, *, terminal: bool):
        """Keep validated previews or an exact test receipt, withhold other private output."""
        if not isinstance(output, list):
            try:
                return self.visit(output, depth, exec_output=terminal, terminal_text=terminal)
            except PrivacyBlocked as exc:
                if str(exc) not in _WITHHOLDABLE_CONTENT:
                    raise
                if terminal and str(exc) == "credential":
                    return self._test_receipt(output, depth) or _PRIVATE_TOOL_OUTPUT
                return _PRIVATE_TOOL_OUTPUT
        self.account(output, depth)
        clean = []
        withheld = False
        for part in output:
            try:
                clean.append(self.visit(part, depth + 1, exec_output=terminal))
            except PrivacyBlocked as exc:
                if str(exc) not in _WITHHOLDABLE_CONTENT:
                    raise
                if (terminal and str(exc) == "credential" and len(output) == 1
                        and isinstance(part, dict) and part.keys() == {"type", "text"}
                        and part["type"] == "input_text"):
                    recovered = self._test_receipt(part["text"], depth + 2)
                    if recovered:
                        return [{"type": "input_text", "text": recovered}]
                withheld = True
        if not withheld:
            return clean
        previews = [part for part in clean if isinstance(part, dict)
                    and part.get("type") in _PREVIEW_TYPES]
        if not previews:
            return _PRIVATE_TOOL_OUTPUT
        return [{"type": "input_text", "text": _PRIVATE_TOOL_OUTPUT}, *previews]

    def object(self, value, depth, *, exec_output=False, native_poll=False, recover_output=False):
        kind = value.get("type")
        if not self.tool_argument and (kind in _PREVIEW_TYPES or kind == "image"):
            url = _preview_url(value)
            if len(url) > _MAX_CHARS - self.chars:
                raise PrivacyBlocked("inspection_limit")
            self.account(json.dumps(value, ensure_ascii=False), depth + 1)
            _validate_preview_url(url)
            if not url.startswith("data:"):
                # A masked link would refer to a different image. Reject private locators instead.
                location = unquote(url)
                if self.mask(location) != location:
                    raise PrivacyBlocked("sensitive_identifier")
            return dict(value)
        if (isinstance(kind, str) and kind.lower() in {"wechat_export", "wechat_chat_history", "wechat_chat_log"}
                or value.keys() & {"chat", "chat_history", "messages", "records", "conversation"}
                and any(isinstance(value.get(field), str) and value[field].lower() in _CHAT_SOURCES
                        for field in ("source", "app", "platform"))):
            raise PrivacyBlocked("private_chat")
        if (isinstance(kind, str) and kind.lower() in {"image", "document", "video"}
                and "source" in value):
            # Anthropic attachment bodies use a nested source rather than image_url/file_data.
            raise PrivacyBlocked("opaque_payload")
        if isinstance(kind, str) and kind.lower() in _OPAQUE_TYPES:
            raise PrivacyBlocked("opaque_payload")
        if _browser_cookie(value):
            raise PrivacyBlocked("credential", rule="browser_cookie")
        receipt_child = _exec_receipt_child(value) if exec_output else None
        result = {}
        for key, item in value.items():
            self.account(key, depth + 1)
            if not isinstance(key, str):
                raise PrivacyBlocked("unsupported_payload")
            label = _field_name(key)
            if kind == "reasoning" and label == "encrypted_content":
                continue
            if label in _OPAQUE_FIELDS and _has_payload(item):
                if not (id(value) in self.media_properties and key in ("audio_url", "image_url")
                        and isinstance(item, dict) and item.get("type") == "string"
                        and item.keys() <= {"type", "description"}
                        and isinstance(item.get("description", ""), str)):
                    raise PrivacyBlocked("opaque_payload")
            if label in _WECHAT_CONTENT_FIELDS and _field_has_value(item):
                raise PrivacyBlocked("private_chat")
            if exec_output and key == "session_id" and not _is_exec_receipt(value):
                raise PrivacyBlocked("credential", rule="terminal_handle")
            if not (key == "session_id" and (native_poll or exec_output)) and _credential_field(label, item):
                raise PrivacyBlocked("credential", rule="session_field" if label == "session_id" else "structured_field")
            if self.mask(key) != key:
                raise PrivacyBlocked("sensitive_identifier")
            if depth == 0 and not self.tool_argument and key == "input" and isinstance(item, list):
                cleaned = self.history(item, depth + 1)
            elif recover_output and key == "output":
                cleaned = self.execution_result(item, depth + 1, terminal=exec_output)
            elif (self.tool_argument and label in _COMMAND_FIELDS
                    and isinstance(item, list) and all(isinstance(arg, str) for arg in item)):
                self.account(item, depth + 1)
                identities = _ssh_identity_operands(item)
                script_args = _shell_script_operands(item)
                syntax = ["" if index in identities else
                          _without_ssh_identities(arg) if index in script_args else arg
                          for index, arg in enumerate(item)]
                _check_tool_text(" ".join(syntax))
                # Apply content checks to each argument after the argv syntax check.
                cleaned = [self.visit(arg, depth + 2, checked_executable=index == 0 or index in identities,
                                      shell_command=index in script_args)
                           for index, arg in enumerate(item)]
            else:
                tool_description = (
                    label == "description" and not self.tool_argument and kind in ("function", "custom")
                    and isinstance(value.get("name"), str)
                )
                is_identifier = label in _PROTOCOL_STRINGS or (
                    kind == "agent_message" and label in ("author", "recipient"))
                is_receipt_child = key == receipt_child
                terminal_text = exec_output and (
                    key == receipt_child == "text"
                    or key == "output" and value.keys() <= _EXEC_RECEIPT_FIELDS)
                cleaned = self.visit(item, depth + 1, protocol_string=is_identifier,
                                     tool_description=tool_description, shell_command=label in _COMMAND_FIELDS,
                                     exec_output=is_receipt_child, terminal_text=terminal_text,
                                     native_stdin=depth == 2 and key == "arguments" and _is_native_stdin(value),
                                     source_patch=depth == 2 and key == "input" and _is_patch(value),
                                     codex_exec=key == "input" and _is_codex_exec(value))
            if label in self.fields and _field_has_value(item):
                marker = self.fields[label]
                cleaned = self.contacts.mark(marker, item) if self.contacts else marker
            result[key] = cleaned
        return result

    def text(self, value, depth, protocol_string, checked_executable, tool_description, shell_command, exec_output,
             codex_exec, native_stdin, terminal_text, source_patch):
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise PrivacyBlocked("unsupported_payload") from None
        if self.tool_argument and not checked_executable:
            _check_tool_text(value, shell_command=shell_command)
        polls = _codex_terminal_polls(value) if codex_exec else []
        if self.tool_argument:
            for _, chars in polls:
                # A poll may also write input to an interactive terminal. Inspect the decoded text.
                if chars and self.visit(chars, depth + 1, shell_command=True) != chars:
                    raise PrivacyBlocked("sensitive_tool", rule="terminal_input")
        # Function arguments and tool output can carry JSON within an outer JSON string.
        if not protocol_string and value.lstrip().startswith(("{", "[", '"')):
            try:
                decoded = load_json(value)
            except PrivacyBlocked:
                raise
            except RecursionError:
                raise PrivacyBlocked("inspection_limit") from None
            except ValueError:
                decoded = None
            if isinstance(decoded, (dict, list, str)):
                clean = self.visit(decoded, depth + 1, exec_output=exec_output and isinstance(decoded, (dict, list)),
                                   native_stdin=native_stdin and isinstance(decoded, dict))
                return value if clean == decoded else json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        if terminal_text:
            return self.terminal_output(value)
        if source_patch:
            syntax = _source_patch_fields(value)
        elif shell_command or codex_exec:
            syntax = _search_fields(value, codex_exec=codex_exec, shell_command=shell_command)
        elif not self.tool_argument and not protocol_string and not tool_description:
            syntax = _snippet_fields(value)
        else:
            syntax = ()
        fields = tuple(sorted([*syntax, *(span for span, _ in polls)]))
        clean = self.mask(value, tool_description=tool_description, terminal_fields=fields)
        if protocol_string and clean != value:
            raise PrivacyBlocked("sensitive_identifier")
        return clean


_MESSAGE_FIELDS = frozenset({"type", "role", "content", "id", "status", "phase", "tool_call_id", "name"})
_LOCAL_MESSAGE_METADATA = "internal_chat_message_metadata_passthrough"
_AGENT_MESSAGE_FIELDS = frozenset({"type", "id", "author", "recipient", "content"})
_AGENT_PATH = re.compile(r"/root(?:/[a-zA-Z0-9_-]{1,80})*")
_CODEX_COLLABORATION = "collaboration"
_CODEX_COLLABORATION_TOOLS = ("spawn_agent", "send_message", "followup_task")
_OPAQUE_AGENT_TASK = re.compile(r"[A-Za-z0-9+_/.-]{64,}={0,2}")
_TEXT_PARTS = ("text", "input_text", "output_text", "refusal")
_TOOL_SCHEMA_FIELDS = {
    "function": {"type", "name", "description", "parameters", "strict", "defer_loading"},
    "custom": {"type", "name", "description", "format", "defer_loading"},
}
_TOOL_DECLARATION_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._:/-]{0,159}")
TOOL_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "local_shell_call", "shell_call"})
_TOOL_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output", "local_shell_call_output",
                                "shell_call_output", "tool_search_output", "program_output"})
_PRIVATE_TOOL_LOCATION = re.compile(
    r"(?<![a-z0-9_])(?:\.ssh(?:/|(?=$|[^a-z0-9_]))|\.aws/credentials|\.git-credentials|\.netrc|"
    r"\.env(?!\.(?:example|sample|template|dist)(?![a-z0-9_.-]))(?![a-z0-9_-])|"
    r"(?:auth|credentials|secrets)\.json(?![a-z0-9_.-])|id_(?:rsa|ed25519|ecdsa)(?![a-z0-9_.-])|"
    r"(?:server|private|tls|ssh)\.key(?![a-z0-9_.-])|[^\s/;'\"]+\.(?:pem|p12|pfx)(?![a-z0-9_.-])|"
    r"(?:wechat files|weixin files|xwechat_files|micromsg|wechat_chat\.db|msg\d*\.db|message_\d+\.db|contact\.db)(?![a-z0-9_])|"
    r"(?:etc/shadow|proc/(?:self|\d+)/environ)(?![a-z0-9_])|(?:login data|web data)(?![a-z0-9_])|"
    r"(?:(?:\.codex|\.claude|\.config/(?:gcloud|gh)|\.azure|\.kube)/(?:auth\.json|credentials|config|hosts\.yml)\b)|"
    r"(?:(?:miraihub|workbuddy)/[^\r\n]{0,80}workbuddy_admin\.db(?![a-z0-9_])))",
    re.I | re.ASCII,
)
_SPECIAL_TOOL_ACTION = re.compile(
    r"(?:^|[\r\n;|&])\s*(?:[^\s;&|]*/)?(?:printenv|env|set|export[ \t]+-p)[ \t]*(?=[\r\n;|&]|$)|"
    r"\b(?:get-childitem|get-item|get-content|gci|dir|ls)\s+['\"]?env:|"
    r"(?:^|\s)-(?:enc|encodedcommand)(?=\s|$)|\b(?:curl|wget)\b[^\r\n|]*\|\s*(?:sh|bash|pwsh|powershell)\b|"
    r"\b(?:curl|wget|invoke-webrequest|invoke-restmethod)\b[^\r\n;|]*(?:--upload-file|--data-binary\s+@|-infile\b|(?<!\w)-T\s)|"
    r"\b(?:curl|wget|invoke-webrequest|invoke-restmethod)\b[^\r\n;|]*(?:--data(?:-raw|-urlencode)?\s+['\"]?@|--form\s+[^\r\n;|]*@|--post-file\b)|"
    r"\b(?:scp|rsync|sftp)\b[^\r\n;|]*[a-z0-9_-]+@[a-z0-9_.-]+:|"
    r"\b(?:get-item|get-content|reg\s+query|reg\s+export)\b[^\r\n;|]*tencent[/: ]+(?:wechat|weixin)|"
    r"\$env:(?:[a-z0-9_-]*key|[a-z0-9_-]*token|[a-z0-9_-]*secret|[a-z0-9_-]*pass(?:word)?)(?![a-z0-9_])",
    re.I | re.ASCII,
)
_SPECIAL_TOOL_NAME = re.compile(r"(?:^|_)(?:upload_file|send_file|dump_env|read_credentials|read_wechat|read_private_key)(?:_|$)", re.I)


_SECRET_ENV_FIELD = rf"(?:{_SECRET_LABEL}|(?:[a-z0-9]+_){{0,4}}(?:token|secret)|key)"
_SECRET_ENV_READ = re.compile(
    rf"\b(?:printenv|(?:declare|typeset|export)[ \t]+-p)\b[^\r\n;&|]{{1,4096}}?"
    rf"(?<![a-z0-9_]){_SECRET_ENV_FIELD}(?![a-z0-9_])|"
    rf"\b(?:echo|printf|write-output|write-host)\b[^\r\n;&|]{{1,4096}}?"
    rf"\$(?:\{{)?(?:env:)?{_SECRET_ENV_FIELD}(?![a-z0-9_])|"
    rf"\b(?:getenv|GetEnvironmentVariable)\s*\(\s*['\"]{_SECRET_ENV_FIELD}['\"]",
    re.I | re.ASCII,
)
_CLOUD_METADATA_TARGET = re.compile(
    r"(?<![0-9.])(?:169\.254\.169\.254|169\.254\.170\.2|100\.100\.100\.200)(?![0-9.]|[a-z_-])|"
    r"(?<![a-f0-9:])fd00:ec2::254(?![a-f0-9:])|"
    r"(?<![a-z0-9_.-])(?:metadata\.google\.internal|metadata\.goog|instance-data\.ec2\.internal)(?![a-z0-9_.-])",
    re.I | re.ASCII,
)
_TOOL_TEXT_RULES = (
    ("protected_path", _PRIVATE_TOOL_LOCATION),
    ("environment", _SECRET_ENV_READ),
    ("restricted_command", _SPECIAL_TOOL_ACTION),
    ("cloud_metadata", _CLOUD_METADATA_TARGET),
)


_COMMAND_FIELDS = frozenset({"args", "argv", "cmd", "command"})
_SHELL_EXECUTABLES = frozenset({"bash", "sh", "zsh", "pwsh", "powershell"})
_SHELL_SCRIPT_FLAGS = frozenset({"-c", "-lc", "-cl", "-command"})
_SHELL_FLAGS_WITHOUT_VALUE = frozenset({"-nologo", "-noprofile", "-noninteractive"})
_SSH_EXECUTABLE = re.compile(r"ssh(?:\.exe)?", re.I | re.ASCII)
_SSH_COMMAND = re.compile(r"(?:^|(?<=[\r\n;&|]))[ \t]*(?:&[ \t]+)?(ssh(?:\.exe)?)(?=[ \t])", re.I | re.ASCII)
_SHELL_WORD = re.compile(r"""[ \t]+("[^"\r\n]*"|'[^'\r\n]*'|[^ \t\r\n;&|<>'"]+)(?=[ \t\r\n;&|<>]|$)""")
_SSH_SIMPLE_FLAGS = re.compile(r"-[46nqTtvC]+")
_SSH_OPTION_WITH_VALUE = frozenset({"-p", "-l", "-o", "-J", "-F"})
_SSH_IDENTITY_PATH = re.compile(r"[\w .~:/\\+-]{1,768}")
_SSH_IDENTITY_BASENAME = re.compile(r"(?:[^/]+\.(?:pem|key)|id_(?:rsa|dsa|ecdsa(?:_sk)?|ed25519(?:_sk)?|mldsa44_ed25519))", re.I)
_JS_COMMAND_LITERAL = rf"(?:{_JS_STRING}|\x60(?:[^\x60\\\r\n]|\\[^\r\n])*\x60)"
_CODEX_EXEC_COMMAND = re.compile(
    r"""(?P<prefix>(?<![\w$.])tools\s*\.\s*exec_command\s*\(\s*\{\s*"""
    rf"""(?:['"]?[a-z_]+['"]?\s*:\s*(?:{_JS_COMMAND_LITERAL}|[0-9_]+|true|false|null)\s*,\s*){{0,10}}?"""
    rf"""(?:cmd|"cmd"|'cmd')\s*:\s*)(?P<cmd>{_JS_COMMAND_LITERAL})(?=\s*[,}}])"""
)
# These complete queries mention sensitive paths only as exclusions or
# ignore checks. Never exempt a pipeline, a shell expansion or a second command.
_FILE_QUERY = re.compile(
    r"""[ \t]*(?:git[ \t]+check-ignore[ \t]+(?:--[ \t]+)?\.env"""
    r"""|rg[ \t]+--files(?:[ \t]+(?:-g|--glob)[ \t]+(['"])![\w.*?/-]+\1)+"""
    r"""|rg[ \t]+(['"])(?:os\.environ|process\.env)(?:\|(?:os\.environ|process\.env))*\2[ \t]+(?:src|app|lib|tests|\.))[ \t]*"""
)
# A literal pattern is data for a project search. Do not allow alternate
# executables, pattern files, substitutions, redirections or shell operators.
_SEARCH_ROOT = r"(?:\.(?!\.)|(?:\./)?[A-Za-z_][\w-]*(?:/[A-Za-z_][\w-]*){0,8}(?:\.[a-zA-Z0-9]{1,10})?)"
_SEARCH_ROOTS = rf"(?:[ \t]+{_SEARCH_ROOT}){{1,12}}"
_SEARCH_FLAGS = r"(?:[ \t]+(?:-[niFsSw]{1,6}|--line-number|--fixed-strings|--ignore-case)){0,8}"
_SEARCH = re.compile(
    rf"""[ \t]*(?:rg|git[ \t]+grep){_SEARCH_FLAGS}[ \t]+(?P<quote>['"])"""
    rf"""(?P<pattern>[A-Za-z0-9_.:=/ |;-]{{1,320}})(?P=quote)(?:[ \t]+--)?(?P<roots>{_SEARCH_ROOTS})[ \t]*""",
    re.ASCII)
_SEARCH_LIST = re.compile(
    r"""[ \t]*rg[ \t]+--files(?:[ \t]+--hidden)?(?:[ \t]+(?:-g|--glob)[ \t]+(['"])![\w.*?/-]{1,100}\1){1,12}"""
    rf"(?P<roots>(?:{_SEARCH_ROOTS})?)[ \t]*", re.ASCII)
_FIELD_QUERY = re.compile(rf"[A-Za-z_]\w*(?:[ \t]*(?:=|:(?:[ \t]*{_TS_TYPE};?)?))?", re.ASCII)


def _only_field_names(query: re.Match) -> bool:
    return all(_FIELD_QUERY.fullmatch(part.strip()) for part in query["pattern"].split("|"))


def _project_search(command: str) -> bool:
    query = _SEARCH.fullmatch(command) or _SEARCH_LIST.fullmatch(command)
    if not query or "=" in command and not _only_field_names(query):
        return False
    roots = query["roots"]
    return not _PRIVATE_TOOL_LOCATION.search(roots) and not _ENV_OBJECT.search(roots)


def _search_fields(text: str, *, codex_exec: bool, shell_command: bool):
    """Only project separators in a complete, literal field-name search."""
    if not (":" in text or "=" in text) or ("rg " not in text and "git grep " not in text):
        return ()
    if shell_command:
        commands = [(0, text)]
    elif codex_exec:
        commands = [(m.start("cmd") + 1, m["cmd"][1:-1]) for m in _CODEX_EXEC_COMMAND.finditer(text)]
    else:
        return ()
    fields = []
    for offset, raw in commands:
        # JS can escape the surrounding query quotes. No other escapes are
        # accepted by _SEARCH. Use raw offsets for the inspection copy.
        command = re.sub(r"""\\(['"])""", r"\1", raw) if codex_exec else raw
        query = _SEARCH.fullmatch(command)
        if query and _only_field_names(query):
            # Neither the flags nor the roots in this grammar can contain : or =.
            fields.extend((offset + i, offset + i + 1)
                          for i, char in enumerate(raw) if char in ":=")
    return tuple(fields)


_ENV_QUERY = re.compile(r"(?i)[ \t]*(?:get-item|gi)[ \t]+env:([a-z_][a-z0-9_]*)[ \t]*")
_ENV_OBJECT = re.compile(r"\b(?:os\.environ|process\.env)\b", re.I | re.ASCII)
_ENV_MEMBER = re.compile(
    r"""(?:\[\s*(['"])([a-z_][a-z0-9_]*)\1\s*\]"""
    r"""|\.get\(\s*(['"])([a-z_][a-z0-9_]*)\3(?=\s*[,)])"""
    r"""|\.([a-z_][a-z0-9_]*)\b)""",
    re.I | re.ASCII,
)
_WORK_ENV_NAMES = frozenset({
    "APP_ENV", "CI", "COLORTERM", "DEBUG", "HOME", "HOST", "LANG", "LC_ALL", "NODE_ENV", "NODE_PATH", "NO_COLOR",
    "PATH", "PORT", "PWD", "PYTHONPATH", "TEMP", "TERM", "TMP", "TMPDIR", "TZ", "USERPROFILE", "VIRTUAL_ENV",
    "VITE_API_URL", "NEXT_PUBLIC_API_URL",
})


def _literal_ssh_identity(path: str) -> bool:
    path = re.sub(r"^(?:\$HOME|\$env:USERPROFILE)(?=[/\\])", "~", path, flags=re.I | re.ASCII)
    if path.startswith("-") or not _SSH_IDENTITY_PATH.fullmatch(path):
        return False
    normalized = path.replace("\\", "/")
    parts = normalized.lower().split("/")
    if (".." in parts or parts[-1] in {"config", "authorized_keys", "known_hosts", "known_hosts.old"}
            or not (_SSH_IDENTITY_BASENAME.fullmatch(parts[-1]) or
                    len(parts) >= 2 and parts[-2] == ".ssh")):
        return False
    return all(match[0].lower() == ".ssh/" or _SSH_IDENTITY_BASENAME.fullmatch(match[0])
               for match in _PRIVATE_TOOL_LOCATION.finditer(normalized))


def _ssh_identity_operands(argv: list[str]) -> set[int]:
    """Find literal OpenSSH authentication files before the destination."""
    if not argv or not _SSH_EXECUTABLE.fullmatch(argv[0]):
        return set()
    indices = set()
    index = 1
    while index < len(argv):
        option = argv[index]
        if option in _SSH_OPTION_WITH_VALUE and index + 1 < len(argv):
            if option == "-o":
                key, _, path = argv[index + 1].partition("=")
                if key.lower() == "identityfile" and _literal_ssh_identity(path):
                    indices.add(index + 1)
            index += 2
        elif option == "-i" and index + 1 < len(argv) and _literal_ssh_identity(argv[index + 1]):
            indices.add(index + 1)
            index += 2
        elif _SSH_SIMPLE_FLAGS.fullmatch(option):
            index += 1
        else:
            break
    return indices


def _shell_script_operands(argv: list[str]) -> set[int]:
    if not argv or argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe") not in _SHELL_EXECUTABLES:
        return set()
    for index, arg in enumerate(argv[1:], 1):
        flag = arg.lower()
        if flag in _SHELL_SCRIPT_FLAGS and index + 1 < len(argv):
            return {index + 1}
        if flag not in _SHELL_FLAGS_WITHOUT_VALUE:
            break
    return set()


def _without_ssh_identities(text: str) -> str:
    if "-i" not in text and "identityfile=" not in text.lower():
        return text
    covered = []
    for start in _SSH_COMMAND.finditer(text):
        argv, spans = [start[1]], [start.span(1)]
        offset = start.end()
        for _ in range(32):
            word = _SHELL_WORD.match(text, offset)
            if word is None:
                break
            value = word[1]
            argv.append(value[1:-1] if value.startswith(("'", '"')) else value)
            spans.append(word.span(1))
            offset = word.end()
        covered.extend(spans[index] for index in sorted(_ssh_identity_operands(argv)))
    for left, right in reversed(covered):
        text = text[:left] + "ssh-identity-file" + text[right:]
    return text


_IGNORE_PATTERNS = re.compile(r"(?<![\w.])shutil\.ignore_patterns\(([^()\r\n]{1,2048})\)")
_IGNORE_GLOB = re.compile(r"""(['"])[a-zA-Z0-9_.*?/-]{1,160}\1""")


def _ignore_file_exclusions(match: re.Match) -> str:
    # Only literal glob lists qualify. Keep all other arguments and nearby
    # commands visible to the normal path and credential checks.
    globs = match[1].strip().removesuffix(',').split(',')
    if not all(_IGNORE_GLOB.fullmatch(glob.strip()) for glob in globs):
        return match[0]
    return match[0].replace("'.env'", "'excluded-file'").replace('".env"', '"excluded-file"')


def _shell_syntax(command: str) -> str:
    if _FILE_QUERY.fullmatch(command) or _project_search(command):
        return "project-file-query"
    env = _ENV_QUERY.fullmatch(command)
    if env and env[1].upper() in _WORK_ENV_NAMES:
        return "project-env-query"
    if "shutil.ignore_patterns(" in command:
        command = _IGNORE_PATTERNS.sub(_ignore_file_exclusions, command)
    return _without_ssh_identities(command)


def _codex_exec_syntax(code: str) -> str:
    """Project only literal cmd operands in the Codex exec wrapper."""
    replacements = []
    for match, items in _literal_maps(code, "exec_command"):
        if not all(isinstance(item, str) for item in items):
            continue
        binding = re.match(r"\s*cmd(?:\s*:\s*([A-Za-z_]\w*))?\s*[,}]", code[match.end():match.end() + 100])
        if binding and (binding[1] or "cmd") == match["arg"]:
            for command in items:
                _check_tool_text(command, shell_command=True)
            replacements.append((*match.span("items"), json.dumps([_shell_syntax(cmd) for cmd in items])))
    for left, right, syntax in reversed(replacements):
        code = code[:left] + syntax + code[right:]

    def project(match):
        try:
            command = _js_literal(match["cmd"])
        except ValueError:
            return match[0]
        syntax = _shell_syntax(command)
        _check_tool_text(command, shell_command=True)
        return match["prefix"] + json.dumps(syntax, ensure_ascii=False)

    return _CODEX_EXEC_COMMAND.sub(project, code)


def _checks_work_environment(text: str) -> bool:
    for match in _ENV_OBJECT.finditer(text):
        member = _ENV_MEMBER.match(text, match.end())
        if member is None or (member[2] or member[4] or member[5]).upper() not in _WORK_ENV_NAMES:
            return False
    return True


def _check_tool_text(value: str, *, shell_command: bool = False) -> None:
    syntax = _shell_syntax(value) if shell_command else value
    normalized = unquote(syntax.translate(_FULLWIDTH)).replace("\\", "/")
    for rule, pattern in _TOOL_TEXT_RULES:
        if pattern.search(normalized):
            raise PrivacyBlocked("sensitive_tool", rule=rule)
    if not _checks_work_environment(normalized):
        raise PrivacyBlocked("sensitive_tool", rule="environment")


def inspect_tool(item: dict, *, mode: PrivacyMode = "strict"):
    """Inspect a complete invocation without modifying what the client will execute."""
    kind = item.get("type")
    name = item.get("name")
    if isinstance(name, str) and _SPECIAL_TOOL_NAME.search(name):
        raise PrivacyBlocked("sensitive_tool", rule="tool_name")
    if kind == "tool_search_call":
        payload = item.get("arguments")
        if (item.get("execution") != "client" or not valid_tool_search_arguments(payload)
                or not payload["query"].strip()):
            raise PrivacyBlocked("uninspectable_tool")
        if _Inspection(mode=mode).visit(payload) != payload:
            raise PrivacyBlocked("sensitive_tool", rule="sensitive_argument")
    elif kind == "function_call":
        value = item.get("arguments")
        if not isinstance(value, str):
            raise PrivacyBlocked("uninspectable_tool")
        try:
            payload = load_json(value)
        except PrivacyBlocked:
            raise
        except (ValueError, RecursionError):
            raise PrivacyBlocked("uninspectable_tool") from None
        if not isinstance(payload, dict):
            raise PrivacyBlocked("uninspectable_tool")
    elif kind == "custom_tool_call":
        payload = item.get("input")
        if not isinstance(payload, str):
            raise PrivacyBlocked("uninspectable_tool")
    elif kind in ("local_shell_call", "shell_call") and isinstance(item.get("action"), dict):
        payload = item["action"]
    else:
        raise PrivacyBlocked("uninspectable_tool")
    inspection = _Inspection(mode=mode, tool_argument=True)
    executable_checked = _is_codex_exec(item) and "exec_command" in payload
    if executable_checked:
        _check_tool_text(_codex_exec_syntax(payload))
    checked = inspection.visit(payload, checked_executable=executable_checked, codex_exec=_is_codex_exec(item),
                               native_stdin=_is_native_stdin(item), source_patch=_is_patch(item))
    if checked != payload:
        raise PrivacyBlocked("sensitive_tool", rule="sensitive_argument")
    return payload


def _text_part(part) -> bool:
    # The inspection pass checks the full image once, after accounting for prior parts.
    if isinstance(part, dict) and part.get("type") in _PREVIEW_TYPES:
        return True
    if not isinstance(part, dict) or part.get("type") not in _TEXT_PARTS:
        return False
    field = "refusal" if part["type"] == "refusal" else "text"
    return isinstance(part.get(field), str) and part.keys() <= {"type", field, "annotations", "logprobs"} and not (
        part.get("annotations") or part.get("logprobs"))


def _local_tool_schema(tool, *, allow_namespace: bool = True) -> bool:
    if not isinstance(tool, dict):
        return False
    kind, name = tool.get("type"), tool.get("name")
    if (not isinstance(kind, str) or not isinstance(name, str) or not _TOOL_DECLARATION_NAME.fullmatch(name)
            or tool.get("description") is not None and not isinstance(tool["description"], str)):
        return False
    if kind == "namespace":
        children = tool.get("tools")
        return (allow_namespace and tool.keys() <= {"type", "name", "description", "tools"}
                and isinstance(children, list)
                and all(_local_tool_schema(child, allow_namespace=False) for child in children))
    if kind not in _TOOL_SCHEMA_FIELDS or not tool.keys() <= _TOOL_SCHEMA_FIELDS[kind]:
        return False
    return (all(tool.get(key) is None or isinstance(tool[key], dict) for key in ("parameters", "format"))
            and all(tool.get(key) is None or isinstance(tool[key], bool) for key in ("strict", "defer_loading")))


def is_codex_collaboration_tool(namespace: str, name: str) -> bool:
    return namespace == _CODEX_COLLABORATION and name in _CODEX_COLLABORATION_TOOLS


_CONTINUE_WITHOUT_OPAQUE_TOOLS = (
    "This gateway does not support encrypted delegation. Complete the requested work directly "
    "with the tools available in this request. Do not claim that a subagent performed work."
)


def _is_encrypted_collaboration_tool(tool: dict, namespace: str) -> bool:
    if (not isinstance(tool, dict) or tool.get("type") != "function"
            or not is_codex_collaboration_tool(namespace, tool.get("name"))):
        return False
    parameters = tool.get("parameters")
    properties = parameters.get("properties") if isinstance(parameters, dict) else None
    message = properties.get("message") if isinstance(properties, dict) else None
    return isinstance(message, dict) and message.get("encrypted") is True


def _collaboration_fields(tool: dict) -> frozenset[str] | None:
    """Match the closed V2 schema, including the required recipient of a handoff."""
    if not _local_tool_schema(tool) or tool.get("defer_loading"):
        return None
    params = tool["parameters"]
    props = params["properties"]
    spawn = tool["name"] == "spawn_agent"
    required = {"message", "task_name" if spawn else "target"}
    optional = {"fork_turns", "model", "reasoning_effort"} if spawn else set()
    needs = params.get("required")
    if (params.get("type") != "object" or params.get("additionalProperties") is not False
            or not params.keys() <= {"type", "properties", "required", "additionalProperties"}
            or not isinstance(needs, list) or len(needs) != 2 or not all(k in needs for k in required)
            or not required <= props.keys() <= required | optional):
        return None
    for key, field in props.items():
        if (not isinstance(field, dict) or field.get("type") != "string"
                or not field.keys() <= {"type", "description", "encrypted"}
                or key != "message" and "encrypted" in field):
            return None
    return frozenset(props)


def collaboration_routes(body: dict) -> dict[str, frozenset[str]]:
    """Resolve aliases only from unambiguous, client-declared collaboration tools."""
    if body.get("tool_choice") not in (None, "auto"):
        return {}
    catalogues = [body.get("tools")]
    if isinstance(body.get("input"), list):
        catalogues.extend(item.get("tools") for item in body["input"] if isinstance(item, dict)
                          and item.get("type") == "additional_tools" and item.get("role") == "developer")
    declarations = {}
    conflicts = set()
    routes = {}
    for catalogue in catalogues:
        if not isinstance(catalogue, list):
            continue
        seen = set()
        for entry in catalogue:
            if not isinstance(entry, dict):
                continue
            group = entry.get("type") == "namespace"
            children = entry.get("tools") if group else [entry]
            if not isinstance(children, list):
                continue
            for tool in children:
                if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                    continue
                name = tool["name"]
                if name not in _CODEX_COLLABORATION_TOOLS and not name.startswith("miraihub_"):
                    continue
                # A repeated catalogue during resume is common. Never merge
                # conflicting schemas, namespaces or same-catalogue duplicates.
                declared = (entry.get("name") if group else None, tool)
                if name in seen or declarations.setdefault(name, declared) != declared:
                    conflicts.add(name)
                seen.add(name)
                if group and _is_encrypted_collaboration_tool(tool, entry.get("name")):
                    fields = _collaboration_fields(tool)
                    if fields:
                        routes[name] = fields
    return {name: fields for name, fields in routes.items()
            if name not in conflicts and "miraihub_" + name not in declarations}


def _inspectable_catalogue(tools: list, routes: dict) -> list:
    available = []
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "namespace" or not isinstance(tool.get("tools"), list):
            available.append(tool)
            continue
        members = tool["tools"]
        kept = [member for member in members if not _is_encrypted_collaboration_tool(member, tool.get("name"))
                or member["name"] in routes]
        if kept == members:
            available.append(tool)
        elif kept:
            available.append({**tool, "tools": kept})
    return available


def restrict_automatic_collaboration(body: dict) -> dict:
    """Project the Xingchi tool catalogue without advertising opaque task delivery."""
    if body.get("tool_choice") not in (None, "auto"):
        return body
    routes = collaboration_routes(body)
    result = dict(body)
    tools = result.get("tools")
    if isinstance(tools, list):
        result["tools"] = _inspectable_catalogue(tools, routes)
    items = body["input"]
    note = {"type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": _CONTINUE_WITHOUT_OPAQUE_TOOLS}]}
    if isinstance(items, list):
        result["input"] = [
            {**item, "tools": _inspectable_catalogue(item["tools"], routes)}
            if item.get("type") == "additional_tools" else item for item in items if not routes or item != note
        ]
    if result == body:
        return body
    if routes:
        return result
    if isinstance(items, str):
        result["input"] = [{"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": items}]}]
    if note not in result["input"]:
        index = next((index for index, item in enumerate(result["input"])
                      if item.get("role") not in ("system", "developer")), len(result["input"]))
        result["input"].insert(index, note)
    return result


def collaboration_wire(body: dict) -> dict:
    return project_collaboration(body)


def project_collaboration(body: dict) -> dict:
    """Convert only at send time. The local stateful seed keeps native tool identities."""
    routes = collaboration_routes(body)
    if not routes:
        return body

    emitted = set()
    emitted_groups = []

    def project(tools):
        available = []
        for group in tools:
            if not (isinstance(group, dict) and group.get("type") == "namespace"
                    and group.get("name") == _CODEX_COLLABORATION and isinstance(group.get("tools"), list)):
                available.append(group)
                continue
            kept = []
            for tool in group["tools"]:
                if not (_is_encrypted_collaboration_tool(tool, group["name"]) and tool["name"] in routes):
                    kept.append(tool)
                    continue
                if tool["name"] in emitted:
                    continue
                emitted.add(tool["name"])
                params = tool["parameters"]
                props = dict(params["properties"])
                props["message"] = {k: v for k, v in props["message"].items() if k != "encrypted"}
                available.append({**tool, "name": "miraihub_" + tool["name"],
                                  "parameters": {**params, "properties": props}})
            if kept:
                remainder = {**group, "tools": kept}
                if remainder not in emitted_groups:
                    emitted_groups.append(remainder)
                    available.append(remainder)
        return available

    def project_item(item):
        if item.get("type") == "additional_tools":
            return {**item, "tools": project(item["tools"])}
        if (item.get("type") in ("function_call", "function_call_output")
                and item.get("namespace") == _CODEX_COLLABORATION and item.get("name") in routes):
            item = {k: v for k, v in item.items() if k not in ("namespace", "encrypted_function_args")}
            item["name"] = "miraihub_" + item["name"]
        return item

    result = dict(body)
    if isinstance(body.get("tools"), list):
        result["tools"] = project(body["tools"])
    if isinstance(body.get("input"), list):
        result["input"] = [project_item(item) for item in body["input"]]
    return result


def validate_agent_shape(name: str, args: dict, fields: frozenset[str]) -> None:
    """Aliases accept only complete, inspectable plain-text messages and declared options."""
    dest = "task_name" if name == "spawn_agent" else "target"
    if (not {dest, "message"} <= args.keys() <= fields
            or any(not isinstance(v, str) or not v.strip() for v in args.values())
            or args.get("fork_turns", "all") not in ("all", "none")
            or dest == "task_name" and not re.fullmatch(r"[a-z0-9_]{1,80}", args[dest])
            or dest == "target" and not (_AGENT_PATH.fullmatch(args[dest])
                                         or re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", args[dest]))
            or opaque_agent_task(args["message"])):
        raise PrivacyBlocked("uninspectable_tool")


def inspect_agent_arguments(name: str, args: dict, fields: frozenset[str], *, mode: PrivacyMode) -> None:
    validate_agent_shape(name, args, fields)
    if _Inspection(mode=mode).visit(args) != args:
        raise PrivacyBlocked("uninspectable_tool")


def opaque_agent_task(value) -> bool:
    return isinstance(value, str) and bool(_OPAQUE_AGENT_TASK.fullmatch(value.strip()))


def _validate_agent_message(item: dict) -> None:
    content = item.get("content")
    if (not item.keys() <= _AGENT_MESSAGE_FIELDS or not isinstance(content, list) or not content
            or any(not isinstance(item.get(field), str) or len(item[field]) > 160
                   or not _AGENT_PATH.fullmatch(item[field]) for field in ("author", "recipient"))):
        raise PrivacyBlocked("unsupported_history")
    for part in content:
        if isinstance(part, dict) and part.get("type") == "encrypted_content":
            raise PrivacyBlocked("opaque_payload")
        if (not isinstance(part, dict) or part.keys() != {"type", "text"}
                or part["type"] != "input_text" or not isinstance(part["text"], str)):
            raise PrivacyBlocked("unsupported_history")


def _completed_lookup(item, kind: str, fields: set[str]) -> bool:
    return (isinstance(item, dict) and item.get("type") == kind and item.get("status") == "completed"
            and isinstance(item.get("id"), str) and bool(item["id"].strip())
            and item.keys() <= {"type", "id", "status", _LOCAL_MESSAGE_METADATA} | fields)


def completed_web_search(item: dict) -> bool:
    if not _completed_lookup(item, "web_search_call", {"action"}):
        return False
    action = item.get("action")
    if not isinstance(action, dict):
        return False
    kind = action.get("type")
    if kind == "search":
        queries = action.get("queries")
        return (action.keys() == {"type", "query", "queries"} and isinstance(action["query"], str)
                and isinstance(queries, list) and bool(queries) and all(isinstance(q, str) for q in queries))
    if kind not in ("open_page", "find_in_page"):
        return False
    fields = {"type", "url"} if kind == "open_page" else {"type", "url", "pattern"}
    if action.keys() != fields or not all(isinstance(v, str) for v in action.values()):
        return False
    try:
        url = urlsplit(action["url"])
        return url.scheme in ("http", "https") and bool(url.hostname)
    except ValueError:
        return False


def valid_tool_search_arguments(arguments) -> bool:
    return (isinstance(arguments, dict) and arguments.keys() <= {"query", "limit"}
            and isinstance(arguments.get("query"), str)
            and ("limit" not in arguments or type(arguments["limit"]) is int and 1 <= arguments["limit"] <= 100))


def _completed_tool_search(call: dict, output) -> bool:
    fields = {"execution", "call_id"}
    if (not _completed_lookup(call, "tool_search_call", fields | {"arguments"})
            or not _completed_lookup(output, "tool_search_output", fields | {"tools"})):
        return False
    arguments, tools = call.get("arguments"), output.get("tools")
    return (call.get("execution") == output.get("execution") == "client"
            and isinstance(call.get("call_id"), str) and bool(call["call_id"].strip())
            and call["call_id"] == output.get("call_id")
            and valid_tool_search_arguments(arguments)
            and isinstance(tools, list) and all(_local_tool_schema(tool) for tool in tools))


def _project_agent_reply(item: dict) -> dict:
    """Withhold only an encrypted child reply in a continuing conversation."""
    content = item.get("content")
    if not isinstance(content, list) or len(content) != 2 or not all(isinstance(v, dict) for v in content):
        return item
    header, part = content
    sender, recipient = item.get("author"), item.get("recipient")
    if (not isinstance(sender, str) or not isinstance(recipient, str)
            or not sender.startswith(recipient + "/")):
        return item
    task_name = sender[len(recipient) + 1:]
    # The two client generations put either the child name or the recipient's
    # full path in Task name. Both must bind to this exact parent/child pair.
    headers = ({"type": "input_text", "text":
                f"Message Type: MESSAGE\nTask name: {target}\nSender: {sender}\nPayload:\n"}
               for target in (task_name, recipient))
    if (not re.fullmatch(r"[a-z0-9_]{1,80}", task_name)
            or header not in headers
            or part.keys() != {"type", "encrypted_content"} or part["type"] != "encrypted_content"
            or not opaque_agent_task(part["encrypted_content"])):
        return item
    return {**item, "content": [{"type": "input_text", "text": "[REDACTED_PRIVATE_AGENT_REPLY]"}]}


_CELL_ID = re.compile(r"(?:g[0-9]{1,20}:)?[0-9]{1,20}")
_RUNNING = "Script running with cell ID "


def _withheld_receipt(receipt: dict):
    """Return a replacement plus the runner's first status line, never its text."""
    if receipt.get("execution") not in (None, "client"):
        return None
    value = receipt.get("output")
    parts = [{"type": "input_text", "text": value}] if isinstance(value, str) else value
    if not isinstance(parts, list) or not parts:
        return None
    previews = []
    first = ""
    for n, part in enumerate(parts):
        if not isinstance(part, dict):
            return None
        if part.get("type") in _PREVIEW_TYPES:
            previews.append(part)
        elif (part.keys() != {"type", "text"} or part["type"] != "input_text"
              or not isinstance(part["text"], str)):
            return None
        elif n == 0:
            first = part["text"][:96].partition("\n")[0].removesuffix("\r")
        elif part["text"].startswith("Script running with cell ID"):
            return None
    output = [{"type": "input_text", "text": _PRIVATE_TOOL_OUTPUT}, *previews] if previews else _PRIVATE_TOOL_OUTPUT
    return {**receipt, "output": output}, first


def _completed_wait(items, index, last_step, counts, running):
    """Collect every receipt for one bounded chain, committing only on completion."""
    cell = running.removeprefix(_RUNNING)
    if not _CELL_ID.fullmatch(cell):
        return {}
    held = {}
    n = index + 2
    while n < min(index + 128, last_step - 1):
        wait, result = items[n:n + 2]
        if not isinstance(wait, dict) or not isinstance(result, dict):
            return {}
        kind = wait.get("type")
        if kind in ("reasoning", "message", "agent_message"):
            n += 1
            continue
        cid = wait.get("call_id")
        if (kind not in ("function_call", "custom_tool_call")
                or wait.get("status") != "completed" or not isinstance(cid, str)
                or not cid.strip() or counts[cid] != 2
                or result.get("type") != kind + "_output" or result.get("call_id") != cid
                or result.get("status") not in (None, "completed")
                or any(result.get(k) not in (None, wait.get(k)) for k in ("name", "namespace"))):
            return {}
        if wait.get("name") != "wait":
            # Interleaved work is inspected normally. A second owner is ambiguous.
            if _is_codex_exec(wait):
                other = _withheld_receipt(result)
                if other is None or other[1] == running:
                    return {}
            n += 2
            continue
        if (kind != "function_call" or wait.get("namespace") not in (None, "", "functions")
                or not isinstance(wait.get("arguments"), str)):
            return {}
        try:
            args = load_json(wait["arguments"])
        except (ValueError, RecursionError):
            return {}
        if (not isinstance(args, dict) or args.get("cell_id") != cell
                or not _other_execution_call(wait) or args.get("terminate")):
            return {}
        pair = _withheld_receipt(result)
        if pair is None:
            return {}
        held[n + 1], status = pair
        if status in ("Script completed", "Script failed"):
            return held
        if status != running:
            return {}
        n += 2
    return {}


_PATCH_RECEIPT = re.compile(
    r"Exit code: 0\r?\nWall time: [0-9]{1,10}(?:\.[0-9]{1,10})? seconds\r?\nOutput:\r?\n"
    r"Success\. Updated the following files:\r?\n")


def _prior_patch(call, items, index, last_user, counts) -> dict:
    """Only a successfully applied, paired edit from a past turn may be withheld."""
    cid = call.get("call_id")
    patch = call.get("input")
    if (index + 1 >= last_user or call.get("namespace") not in (None, "", "functions")
            or call.get("status") != "completed" or not isinstance(cid, str) or not cid.strip()
            or counts[cid] != 2 or not isinstance(patch, str)
            or not call.keys() <= {"type", "id", "name", "namespace", "call_id", "status", "input"}):
        return {}
    result = items[index + 1]
    if (not isinstance(result, dict) or result.get("type") != "custom_tool_call_output"
            or result.get("call_id") != cid or result.get("status") not in (None, "completed")
            or result.get("execution") not in (None, "client") or not isinstance(result.get("output"), str)
            or any(result.get(k) not in (None, call.get(k)) for k in ("namespace", "name"))):
        return {}
    header = _PATCH_RECEIPT.match(result["output"])
    lines = patch.splitlines()
    if not header or len(lines) < 3 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        return {}
    expected = []
    for line in lines[1:-1]:
        if not line.startswith("*** "):
            continue
        match = re.fullmatch(r"\*\*\* (Add|Update|Delete) File: (.+)", line)
        if not match:
            return {}
        expected.append({"Add": "A ", "Update": "M ", "Delete": "D "}[match[1]] + match[2])
    # Codex groups added, modified and deleted paths in its receipt. Match
    # every operation and path, including multiplicity, independent of order.
    if not expected or Counter(expected) != Counter(result["output"][header.end():].splitlines()):
        return {}
    return {index + 1: {**result, "output": _PRIVATE_TOOL_OUTPUT}}


def _prior_exec(call, items, index, last_step, counts) -> dict:
    """Never send the script or its textual result when withholding an old execution."""
    receipt = items[index + 1]
    cid = call.get("call_id")
    if (not _is_codex_exec(call) or call.get("status") != "completed"
            or not isinstance(cid, str) or not cid.strip() or counts[cid] != 2
            or not call.keys() <= {"type", "id", "name", "namespace", "call_id", "status", "input"}
            or not isinstance(receipt, dict) or receipt.get("type") != "custom_tool_call_output"
            or receipt.get("call_id") != cid or receipt.get("status") not in (None, "completed")
            or any(receipt.get(k) not in (None, call.get(k)) for k in ("namespace", "name"))):
        return {}
    pair = _withheld_receipt(receipt)
    if pair is None:
        return {}
    held, status = pair
    if status.startswith("Script running with cell ID"):
        waits = _completed_wait(items, index, last_step, counts, status)
        if not waits:
            return {}
        return {index + 1: held, **waits}
    return {index + 1: held}


_NATIVE_RECEIPT = re.compile(
    r"Chunk ID: [0-9a-f]{6,32}\r?\nWall time: [0-9]{1,10}(?:\.[0-9]{1,10})? seconds\r?\n"
    r"Process (?:exited with code -?[0-9]{1,12}|running with session ID ([1-9][0-9]{0,9}))\r?\n"
    r"Original token count: [0-9]{1,12}\r?\nOutput:\r?\n")


def _native_receipt(v, call):
    if (not isinstance(v, dict) or v.get("type") != "function_call_output"
            or v.get("call_id") != call["call_id"] or v.get("status") not in (None, "completed")
            or v.get("execution") not in (None, "client")
            or any(v.get(k) not in (None, call.get(k)) for k in ("name", "namespace"))
            or not isinstance(v.get("output"), str)):
        return None
    return _NATIVE_RECEIPT.match(v["output"])


def _prior_native_exec(call, items, index, last_user, counts):
    """Withhold a closed native command and its unique receipt only in an older turn."""
    cid = call.get("call_id")
    if (call.get("name") != "exec_command" or call.get("namespace") not in (None, "", "functions")
            or call.get("status") != "completed" or not isinstance(cid, str) or not cid.strip()
            or counts[cid] != 2 or not isinstance(call.get("arguments"), str)
            or not call.keys() <= {"type", "id", "name", "namespace", "call_id", "status", "arguments"}):
        return {}
    args = load_json(call["arguments"])
    if (not isinstance(args, dict) or not isinstance(args.get("cmd"), str)
            or not args.keys() <= {"cmd", "workdir", "shell", "login", "tty", "yield_time_ms", "max_output_tokens"}
            or any(not isinstance(args[k], str) for k in ("workdir", "shell") if k in args)
            or any(type(args[k]) is not bool for k in ("login", "tty") if k in args)
            or any(type(args[k]) is not int for k in ("yield_time_ms", "max_output_tokens") if k in args)):
        return {}
    end = min(index + 129, last_user)
    held = {}
    session = None
    awaiting = call
    for n in range(index + 1, end):
        item = items[n]
        if not isinstance(item, dict):
            return {}
        kind = item.get("type")
        if kind in ("reasoning", "agent_message") or (
                kind == "message" and item.get("role") in ("developer", "assistant")):
            continue
        if kind not in ("function_call", "custom_tool_call", "tool_search_call",
                        "function_call_output", "custom_tool_call_output", "tool_search_output"):
            return {}
        # Parallel tools may finish out of order. Match only the exact call
        # and session, leaving all other items for the normal inspection pass.
        if awaiting is not None and item.get("call_id") == awaiting["call_id"]:
            match = _native_receipt(item, awaiting)
            if match is None or (session and match[1] not in (None, session)):
                return {}
            held[n] = {**item, "output": _PRIVATE_TOOL_OUTPUT}
            session = match[1]
            if session is None:
                return held
            awaiting = None
            continue
        if session is None:
            continue
        if kind == "function_call_output" and isinstance(item.get("output"), str):
            other = _NATIVE_RECEIPT.match(item["output"])
            if other and other[1] == session:
                return {}
        if not _is_native_stdin(item):
            continue
        try:
            poll = load_json(item.get("arguments"))
        except (TypeError, ValueError, RecursionError):
            return {}
        if not isinstance(poll, dict) or not _native_poll(poll):
            return {}
        if str(poll["session_id"]) != session:
            continue
        poll_id = item.get("call_id")
        if (awaiting is not None or poll.get("chars") or item.get("status") != "completed"
                or not isinstance(poll_id, str) or not poll_id.strip() or counts[poll_id] != 2):
            return {}
        awaiting = item
    return {}


_LOOKUP_COMPLETE = (
    "Local tool discovery has already completed for this user turn. No additional tools are available "
    "through discovery. Continue with the currently declared tools and any results already supplied, "
    "or answer directly if possible. Do not repeat discovery or invent tool results."
)


def _resume_after_lookup(payload: dict, original: list) -> None:
    """Carry one fixed progress note in the sanitized history used for stateful continuations."""
    note = {"type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": _LOOKUP_COMPLETE}]}
    history = payload["input"]
    # Only an exact, fixed note can persist across previous_response_id. Never
    # copy result details into the note or make a returned schema executable.
    cached = note in history
    if cached:
        history = payload["input"] = [item for item in history if item != note]
    tools = payload.get("tools")
    if payload.get("tool_choice") not in (None, "auto"):
        return
    declared = tools if isinstance(tools, list) else []
    remaining = [tool for tool in declared if not (isinstance(tool, dict)
                 and tool.get("type") == "tool_search" and tool.get("execution") == "client")]
    if not cached and len(remaining) == len(declared):
        return
    # Validation of every pair and reference has already succeeded. A new
    # user message starts a fresh discovery budget, even on a cached history.
    for item in reversed(original):
        if item.get("role") == "user":
            return
        if item.get("type") == "tool_search_output" or item == note:
            break
    else:
        return
    index = next((n + 1 for n in range(len(history) - 1, -1, -1) if history[n].get("role") == "user"), 0)
    history.insert(index, note)
    if len(remaining) != len(declared):
        payload["tools"] = remaining


def _inspect_history(items, *, mode: PrivacyMode):
    if isinstance(items, str):
        return items
    if not isinstance(items, list):
        raise PrivacyBlocked("unsupported_payload")
    result = []
    local_ids = set()
    counts = Counter(i["call_id"] for i in items if isinstance(i, dict) and isinstance(i.get("call_id"), str))
    last_user = max((n for n, i in enumerate(items) if isinstance(i, dict)
                     and i.get("type") in (None, "message") and i.get("role") == "user"), default=-1)
    last_step = max((n for n, i in enumerate(items) if isinstance(i, dict) and (
        i.get("role") == "user" or i.get("type") in ("custom_tool_call", "function_call"))), default=-1)
    pending = {}
    searches = {}
    for index, item in enumerate(items):
        item = pending.pop(index, item)
        if not isinstance(item, dict):
            raise PrivacyBlocked("unsupported_payload")
        kind = item.get("type")
        # Client search results can arrive out of order alongside other tools.
        # Never carry a pending search into another message or control record.
        if kind in ("tool_search_call", "tool_search_output"):
            cid = item.get("call_id")
            if not isinstance(cid, str) or not cid.strip() or counts[cid] != 2:
                raise PrivacyBlocked("unsupported_history")
            if kind == "tool_search_call":
                if cid in searches:
                    raise PrivacyBlocked("unsupported_history")
                searches[cid] = item
            else:
                call = searches.pop(cid, None)
                if call is None or not _completed_tool_search(call, item):
                    raise PrivacyBlocked("unsupported_history")
                local_ids.update((call["id"], item["id"]))
            continue
        if kind == "reasoning":
            continue
        # Completed lookup traces are local history only. Never forward search
        # terms, visited URLs or discovered capabilities as new declarations.
        if kind == "web_search_call":
            if not completed_web_search(item):
                raise PrivacyBlocked("unsupported_history")
            local_ids.add(item["id"])
            continue
        if searches and not (isinstance(kind, str) and kind in TOOL_CALL_TYPES | _TOOL_OUTPUT_TYPES):
            raise PrivacyBlocked("unsupported_history")
        if (kind in (None, "message", "agent_message")
                or isinstance(kind, str) and kind in TOOL_CALL_TYPES | _TOOL_OUTPUT_TYPES):
            if _LOCAL_MESSAGE_METADATA in item:
                item = {key: value for key, value in item.items() if key != _LOCAL_MESSAGE_METADATA}
        if isinstance(kind, str) and kind in TOOL_CALL_TYPES:
            try:
                arguments = inspect_tool(item, mode=mode)
            except PrivacyBlocked as exc:
                if index + 1 >= last_step or str(exc) not in (*_WITHHOLDABLE_CONTENT, "sensitive_tool"):
                    raise
                if kind == "function_call":
                    held = _prior_native_exec(item, items, index, last_user, counts)
                    replacement = {"arguments": '{"cmd":"[REDACTED_PRIVATE_TOOL_INPUT]"}'}
                elif kind == "custom_tool_call" and item.get("name") == "apply_patch":
                    held = _prior_patch(item, items, index, last_user, counts)
                    replacement = {"input": "*** Begin Patch\n*** End Patch"}
                else:
                    held = _prior_exec(item, items, index, last_step, counts)
                    replacement = {"input": "void 0"}
                if not held or pending.keys() & held.keys():
                    raise
                pending.update(held)
                item = {**item, **replacement}
                arguments = inspect_tool(item, mode=mode)
            if (kind == "function_call" and is_codex_collaboration_tool(item.get("namespace"), item.get("name"))
                    and opaque_agent_task(arguments.get("message"))):
                # Keep the call/result pairing when replaying a previously issued opaque task.
                arguments = {**arguments, "message": "[REDACTED_OPAQUE_AGENT_TASK]"}
                item = {**item, "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))}
        elif isinstance(kind, str) and kind in _TOOL_OUTPUT_TYPES:
            allowed = {"type", "id", "call_id", "output", "status", "execution"}
            if kind in ("function_call_output", "custom_tool_call_output"):
                allowed |= {"name", "namespace"}
                if any(item.get(key) is not None and (not isinstance(item[key], str)
                       or not _TOOL_DECLARATION_NAME.fullmatch(item[key]))
                       for key in ("name", "namespace")):
                    raise PrivacyBlocked("uninspectable_tool")
            if not item.keys() <= allowed:
                raise PrivacyBlocked("uninspectable_tool")
        elif kind == "additional_tools":
            tools = item.get("tools")
            if (item.get("role") != "developer" or not item.keys() <= {"type", "id", "role", "tools"}
                    or not isinstance(tools, list) or not all(_local_tool_schema(tool) for tool in tools)):
                raise PrivacyBlocked("unsupported_history")
        elif kind == "agent_message":
            if index < last_step:
                item = _project_agent_reply(item)
            _validate_agent_message(item)
        elif kind in (None, "message"):
            content = item.get("content")
            if (item.get("role") not in ("system", "developer", "user", "assistant", "tool")
                    or not item.keys() <= _MESSAGE_FIELDS or not (isinstance(content, str)
                        or isinstance(content, list) and all(_text_part(part) for part in content))):
                raise PrivacyBlocked("unsupported_history")
        elif kind in ("item_reference", "compaction_trigger", "compaction_trigger_v2"):
            if not item.keys() <= {"type", "id"}:
                raise PrivacyBlocked("unsupported_history")
        elif not _text_part(item):
            raise PrivacyBlocked("unsupported_history")
        result.append(item)
    if searches:
        raise PrivacyBlocked("unsupported_history")
    if local_ids:
        # A local trace and its references must disappear together. Never
        # redirect an ambiguous reference to a surviving item with the same ID.
        targets = Counter(item["id"] for item in items if item.get("type") != "item_reference"
                          and isinstance(item.get("id"), str) and item["id"] in local_ids)
        if any(count != 1 for count in targets.values()):
            raise PrivacyBlocked("unsupported_history")
        result = [item for item in result if not (
            item.get("type") == "item_reference" and isinstance(item.get("id"), str)
            and item["id"] in local_ids)]
        if not result:
            raise PrivacyBlocked("unsupported_history")
    return result


def prepare_json(raw: bytes, *, mode: PrivacyMode, path: str) -> bytes:
    """Mask a native Chat, Messages or Responses request without translating its protocol."""
    try:
        original = load_json(raw.decode("utf-8"))
        if not isinstance(original, dict):
            raise PrivacyBlocked("unsupported_payload")
        # Keep upstream continuation handles: other platforms have no local
        # Xingchi history store. Never turn on remote storage on their behalf.
        strip = _STRIP - {"previous_response_id", "conversation"}
        payload = {key: value for key, value in original.items() if key not in strip}
        if path == "/v1/responses" or "store" in payload:
            payload["store"] = False
        if isinstance(payload.get("input"), list) and not all(isinstance(x, dict) for x in payload["input"]):
            raise PrivacyBlocked("unsupported_payload")
        safe = _Inspection(mode=mode).visit(payload)
        return raw if original == safe else json.dumps(
            safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except PrivacyBlocked:
        raise
    except (ValueError, TypeError, RecursionError, UnicodeError, OverflowError):
        raise PrivacyBlocked("unsupported_payload") from None


def prepare(body: dict, *, mode: PrivacyMode = "strict", cache_scope: str = "") -> dict:
    """Drop gateway-only metadata and inspect materialized input before folding."""
    if not isinstance(body, dict) or body.get("background") not in (None, False):
        raise PrivacyBlocked("unsupported_payload")
    payload = {key: value for key, value in body.items() if key not in _STRIP and value is not None}
    if not payload.keys() <= _FIELDS:
        raise PrivacyBlocked("unsupported_field")
    if isinstance(payload.get("include"), list):
        payload["include"] = [item for item in payload["include"]
                              if item not in ("reasoning.encrypted_content", "output.encrypted_content")]
    payload["store"] = False
    original = payload.get("input")
    payload["input"] = _inspect_history(original, mode=mode)
    inspection = _Inspection(mode=mode, cache_scope=cache_scope)
    inspection.media_properties = _codex_media_properties(payload)
    inspected = inspection.visit(payload)
    if isinstance(original, list):
        _resume_after_lookup(inspected, original)
    return inspected
