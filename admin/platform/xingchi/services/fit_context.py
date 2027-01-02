"""把发往星驰的请求**按 token 预算裁剪**，避免上游用 `context_length_exceeded` 打回。

## 为什么需要（2026-12-09 事故）

上游 `gpt-6.1-sol` 公布 `context_window=500000`、`effective_context_window_percent=95`，
也就是**约 47.5 万 token** 的硬上限。（该模型已在 2026-12-13 下线，接替它的
`gpt-6.3-astra` 只有 `context_window=272000` —— 所以预算必须**按模型**算，
写死 46 万会让 Astra 的请求稳定超出窗口。）
超过窗口时上游回：

    response.failed / code=context_length_exceeded
    "prompt is too long: 对话内容太长了，请新开对话或删减内容后重试。"

在此之前网关侧只有「对话轮次」预算（`compaction.py`，默认 90 轮 / 上限 100），
它管的是**条数**，不是**体积**：一次 183 条、5.7 MB 的 Codex 请求折到 137 条
依然远超 token 上限。表现就是「发出去半天，然后失败」——用户没法自己判断
是上游挂了还是自己上下文太长。

## 取舍：为什么可以丢历史

`compaction` 的立场是「无损归档、不裁剪正文」。那条规则解决的是**轮次预算**
（丢一条用户消息会改变语义）。这里解决的是**体积预算**：上游物理上装不下，
除了丢更早的历史没有第二条路 —— 客户端（Codex）自己也是这么做的。
所以这里的裁剪遵循三条：

  1. 优先省略完整旧轮，保留控制项、当前任务和最新一组工具回执；
  2. 丢掉一条 `function_call` 就同时丢掉它的 `*_output`，不留悬空配对；
  3. 被丢的部分用**一条显式的 developer 消息**说明省略了多少条 —— 让模型
     知道「之前的东西不在上下文里」，而不是假装那些历史从未存在。

当前任务自身过大时，折叠工具开关允许时可节选早期工具文本，保留原始配对与首尾片段。
不伪造执行结果，不改写最近一组并行结果、工具参数、用户输入、图片或原始历史。

## 开关

    XINGCHI_FIT_CONTEXT=0           关闭（回到「超了就让上游打回」的旧行为）
    XINGCHI_FIT_CONTEXT=reject      不裁剪，只做**发送前快速拒绝**（省一次 20s 往返）
    XINGCHI_CONTEXT_TOKENS=470000   模型上下文预算（token）
    XINGCHI_CONTEXT_CHARS_PER_TOKEN=2.5  估算比例（保守值，宁多算不少算）
    XINGCHI_MAX_PROMPT_BYTES=0      额外的字节硬上限（0 = 不限，只按 token 算）

估算为什么要保守：中英混排在不同分词器上的 token 密度差距明显。用 3.0
字符/token 意味着「估算值 ≥ 真实值」，宁可多裁一点也不会把上游喂爆。
内联图片的 base64 长度只代表文件编码体积，较大的内联图片按视觉预算封顶。
"""
from __future__ import annotations

import json
import logging
import os

from admin.platform.xingchi import compaction, turn_guard

logger = logging.getLogger("admin.platform.xingchi.fit_context")

#: 估算比例：字符数 / 这个数 = 估算 token 数。越小越保守。
#:
#: 3.0 是实测口径：英文散文约 4 字符/token，代码 / JSON / 中英混排接近 2.5~3。
#: 取 3.0 意味着一份「真实 Codex 会话」会被估得偏保守（宁可多裁一点），
#: 这样一次 trim 就能落进上游窗口，而不是反复 20 秒往返试错。
CHARS_PER_TOKEN_ENV = "XINGCHI_CONTEXT_CHARS_PER_TOKEN"
CHARS_PER_TOKEN_DEFAULT = 3.0

#: 上下文预算（token）。gpt-6.1-sol 公布 500k × 95% = 475k，留 3% 余量。
BUDGET_ENV = "XINGCHI_CONTEXT_TOKENS"
BUDGET_DEFAULT = 460_000

#: 各模型公布的 `context_window`（token）。站点换模型时**必须**一起更新，
#: 否则按旧窗口裁出来的请求会超新模型的窗口，上游直接 `context_length_exceeded`。
#:
#: 实测来源（2026-12-13，`GET /v1/models?client_version=…` 的 Codex 目录）：
#:   gpt-6.3-astra  context_window=272000  max_context_window=872000
#:   gpt-6.1-sol    context_window=500000（已下线，保留以兼容历史配置）
MODEL_CONTEXT_WINDOWS = {
    "gpt-6.3-astra": 272_000,
    "gpt-6.1-sol": 500_000,
}

#: 上游公布的 `effective_context_window_percent`（95%），再留 3% 给分词器误差。
EFFECTIVE_WINDOW_PERCENT = 0.95
SAFETY_MARGIN = 0.97

#: 开关：`1` 裁剪（默认）、`0` 关闭、`reject` 只快速拒绝。
MODE_ENV = "XINGCHI_FIT_CONTEXT"

#: 额外字节上限（可选）。0 = 不按字节判，只按 token。
MAX_BYTES_ENV = "XINGCHI_MAX_PROMPT_BYTES"

#: 裁剪后至少保留原体积的这个比例，否则判 over（把对话删空没有意义）。
MIN_RETAIN_RATIO = 0.10

#: 「超预算但差距不大」时**照发**，让上游自己判定。
#:
#: 为什么要有（2026-12-09 现场）：一条 482k（估算）的请求被我们 413 挡在门外，
#: 而估算用的是保守的 3 字符/token —— 真实 token 很可能远低于 48 万，上游本来是
#: 收得下的。估算错误不该变成硬拒绝：差距在该倍数以内就放行，真超了上游会用自己的
#: `context_length_exceeded` 快速回绝（十几秒），比我们猜错更靠谱。
FORCE_SEND_RATIO = 1.4


def force_send_ratio() -> float:
    return _env_float("XINGCHI_FIT_FORCE_RATIO", FORCE_SEND_RATIO, 1.0, 4.0)


def should_send_anyway(stats: dict) -> bool:
    """`action=over` 时判断：差距不大就照发。"""
    if mode() == "reject" or stats.get("byte_limit_exceeded"):
        return False
    before = int(stats.get("before_tokens") or 0)
    budget = int(stats.get("budget") or 0)
    if not before or not budget:
        return False
    return before <= budget * force_send_ratio()


_TRIM_NOTE = ("[网关裁剪] 为适配上游上下文窗口，已省略更早的 %d 条历史"
              "（约 %d token）。被省略的内容不在本次上下文里；"
              "如需完整历史请新开会话或缩短对话。")


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def chars_per_token() -> float:
    return _env_float(CHARS_PER_TOKEN_ENV, CHARS_PER_TOKEN_DEFAULT, 1.0, 8.0)


def model_budget(model: str) -> int:
    """按模型公布的窗口算预算；不认识的模型退回全局默认。"""
    window = MODEL_CONTEXT_WINDOWS.get(str(model or "").strip().lower())
    if not window:
        return BUDGET_DEFAULT
    return int(window * EFFECTIVE_WINDOW_PERCENT * SAFETY_MARGIN)


def budget_tokens(model: str = "") -> int:
    """上下文预算（token）。

    显式配置的 `XINGCHI_CONTEXT_TOKENS` **永远优先** —— 那是操作者的明确意图，
    不该被模型表覆盖。没配时按 `model` 查表，查不到才用 `BUDGET_DEFAULT`。
    """
    raw = (os.environ.get(BUDGET_ENV) or "").strip()
    if raw:
        # 下限放到 1000：允许在测试 / 小模型上把预算调得很小来验证裁剪路径。
        return int(_env_float(BUDGET_ENV, float(BUDGET_DEFAULT), 1_000.0, 2_000_000.0))
    return model_budget(model)


def max_bytes() -> int:
    return int(_env_float(MAX_BYTES_ENV, 0.0, 0.0, 64_000_000.0))


def mode() -> str:
    raw = (os.environ.get(MODE_ENV) or "").strip().lower()
    if raw in {"0", "false", "off", "no", "none"}:
        return "off"
    if raw in {"reject", "strict", "guard"}:
        return "reject"
    return "trim"


def enabled() -> bool:
    return mode() != "off"


# ---------------------------------------------------------------------------
# 估算
# ---------------------------------------------------------------------------
#: 每张内联图片预留的视觉 token。上游按图片切分块，不按 base64 字符数计费；
#: 不知道具体切图算法时用固定保守预算，避免一张 1 MB 图片被虚估成几十万文本 token。
INLINE_IMAGE_TOKEN_BUDGET = 4096


def _is_inline_base64_image(value) -> bool:
    """只识别内联图片 data URL；普通文本和远程 URL 仍按原字符数估算。"""
    if not isinstance(value, str) or value[:11].lower() != "data:image/":
        return False
    header_end = value.find(",", 0, 256)
    return header_end > 0 and value[:header_end].lower().endswith(";base64")


def _image_estimate_url(value: str) -> str:
    """Use the visual cap only when an encoded image exceeds that estimate."""
    cap = int(INLINE_IMAGE_TOKEN_BUDGET * chars_per_token())
    return "i" * cap if len(value) > cap else value


def _visual_estimate_value(value):
    """把内联图片数据替换成视觉预算标记，保留其余 JSON 结构及文本。"""
    if isinstance(value, list):
        return [_visual_estimate_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    estimated = {}
    for key, item in value.items():
        if (value.get("type") in ("image_url", "input_image", "output_image")
                and key == "image_url" and _is_inline_base64_image(item)):
            estimated[key] = _image_estimate_url(item)
        elif (value.get("type") == "image_url" and key == "image_url" and isinstance(item, dict)
              and _is_inline_base64_image(item.get("url"))):
            # Chat Completions 形态：image_url={"url": "data:image/...", ...}
            estimated[key] = dict(item, url=_image_estimate_url(item["url"]))
        else:
            estimated[key] = _visual_estimate_value(item)
    return estimated


def _item_chars(item) -> int:
    """一条 input 条目的估算字符量；内联图片使用视觉预算而非 base64 长度。"""
    if isinstance(item, str):
        return len(item)
    try:
        return len(json.dumps(_visual_estimate_value(item), ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(item))


def body_chars(body: dict) -> int:
    """整个请求的字符量：`input` 逐条 + `instructions` + `tools`。"""
    total = 0
    items = body.get("input")
    if isinstance(items, list):
        total += sum(_item_chars(item) for item in items)
    elif isinstance(items, str):
        total += len(items)
    for key in ("instructions", "prompt", "system"):
        value = body.get(key)
        if isinstance(value, str):
            total += len(value)
    tools = body.get("tools")
    if isinstance(tools, list):
        total += sum(_item_chars(tool) for tool in tools)
    return total


def estimate_tokens(body: dict) -> int:
    return int(body_chars(body) / chars_per_token()) + 1


def body_bytes(body) -> int:
    """UTF-8 wire size, including envelope, tools and instructions."""
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


_TEXT_RECEIPTS = {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}


def _older_outputs(items: list) -> list[int]:
    """Only complete, unreferenced receipts before the latest tool batch."""
    if not compaction.fold_tools_enabled() or compaction.validate(items):
        return []
    batches = turn_guard.tool_batches(items)
    protected = turn_guard.protected_indices(items)
    return [out for batch in batches[:-1] for call, out in batch
            if call not in protected and out not in protected
            and compaction._type_of(items[out]) in _TEXT_RECEIPTS]


def _excerpt(text: str, edge: int) -> str:
    if not isinstance(text, str) or len(text) <= edge * 2 + 128:
        return text
    omitted = len(text) - edge * 2
    return (text[:edge] + f"\n[网关节选] 早期工具回显中间省略了 {omitted} 个字符，"
            "如需细节请重新读取原始资料。\n" + text[-edge:])


def _shorten(item: dict, edge: int) -> dict:
    value = item.get("output")
    if isinstance(value, str):
        new = _excerpt(value, edge)
    elif isinstance(value, list):
        new = [dict(part, text=_excerpt(part["text"], edge))
               if isinstance(part, dict) and set(part) == {"type", "text"}
               and part["type"] in ("input_text", "text", "output_text")
               and isinstance(part["text"], str) else part for part in value]
    else:
        return item
    return item if new == value else dict(item, output=new)


def fit_tool_archive(original: dict, packed: dict, *, stalled=False) -> tuple[dict, int]:
    """Only excerpt newly archived outputs with a provably completed pair.

    Quoting old results can push a fold over the budget. A stalled request
    must also shrink compared to both the initial and the folded request.
    """
    if (mode() != "trim" or not compaction.fold_tools_enabled()
            or not isinstance(original.get("input"), list) or not isinstance(packed.get("input"), list)):
        return packed, 0
    budget = budget_tokens(packed.get("model") or "")
    limit = max_bytes()
    before = estimate_tokens(packed)
    if not stalled and before <= budget and (not limit or body_bytes(packed) <= limit):
        return packed, 0
    source = original["input"]
    eligible = set(_older_outputs(source))
    originals = {id(item) for item in source}
    archives = []
    for pos, item in enumerate(packed["input"]):
        if id(item) in originals or not isinstance(item, compaction.ToolHistoryMessage):
            continue
        rows = json.loads(item["content"][0]["text"])["past_tool_records"]
        selected = [i for i, row in enumerate(rows) if len(row) == 2 and row[0] in eligible
                    and row[1] == source[row[0]]]
        if selected:
            archives.append((pos, rows, selected))
    if not archives:
        return packed, 0
    if stalled:
        budget = min(budget, before - 1, estimate_tokens(original) - 1)
    for edge in (1536, 384, 96):
        items = list(packed["input"])
        shortened = 0
        for pos, rows, selected in archives:
            revised = list(rows)
            for i in selected:
                index, event = rows[i]
                new = _shorten(event, edge)
                if new is not event:
                    revised[i] = [index, new]
                    shortened += 1
            if revised != rows:
                text = compaction._j({"past_tool_records": revised})
                items[pos] = compaction.ToolHistoryMessage(
                    items[pos], content=[{"type": "input_text", "text": text}])
        if not shortened:
            continue
        candidate = dict(packed, input=items)
        if (estimate_tokens(candidate) <= budget and (not limit or body_bytes(candidate) <= limit)
                and not compaction.validate(items)):
            return candidate, shortened
    return packed, 0


def _fit_receipts(body, stats, segments, costs, ratio, byte_limit, *, whole=False):
    """Excerpt older complete text receipts before sacrificing any user instructions."""
    items = body["input"]
    cut = 0 if whole else segments[-1][0]
    prefix = [x for x in items[:cut] if compaction.is_archive_control(x)]
    dropped = cut - len(prefix)
    if dropped:
        omitted = sum(costs[i] for segment in segments[:-1] for i in segment)
        prefix.append(_trim_note(dropped, int(omitted / ratio)))
    active = items[cut:]
    eligible = _older_outputs(active)
    if not eligible:
        return body, stats
    candidate = dict(body, input=prefix + active)
    chars = body_chars(candidate)
    wire = body_bytes(candidate) if byte_limit else 0
    budget = stats["budget"]
    # Prefer stable excerpts of the oldest receipts. Leave room for the next
    # tool response, but a fit at the exact configured ceiling is also valid.
    target = budget - min(8192, budget // 20)
    shortened = set()
    for edge in (1536, 384, 96):
        for i in eligible:
            index = len(prefix) + i
            old = candidate["input"][index]
            new = _shorten(active[i], edge)
            if new is active[i]:
                continue
            chars -= _item_chars(old) - _item_chars(new)
            if byte_limit:
                wire -= body_bytes(old) - body_bytes(new)
            candidate["input"][index] = new
            shortened.add(i)
            if int(chars / ratio) + 1 <= target and wire <= byte_limit:
                break
        if int(chars / ratio) + 1 <= budget and wire <= byte_limit:
            break
    if not shortened:
        return body, stats
    retained = body_chars(candidate)
    after = int(retained / ratio) + 1
    # A receipt-only excerpt retains its original task. Dropping any whole
    # turns must also pass the normal retention floor after all excerpts.
    if ((dropped and retained < (body_chars(dict(body, input=None)) + sum(costs)) * MIN_RETAIN_RATIO)
            or after > budget or (byte_limit and body_bytes(candidate) > byte_limit)
            or compaction.validate(candidate["input"])):
        return body, stats
    return candidate, dict(stats, action="trimmed", dropped_items=dropped,
                           shortened_outputs=len(shortened), after_tokens=after,
                           byte_limit_exceeded=False)


def _trim_note(count: int, tokens: int) -> dict:
    return {"type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": _TRIM_NOTE % (count, tokens)}]}


def fit(body: dict) -> tuple[dict, dict]:
    """按预算裁剪请求体。返回 (新 body, 统计)。

    统计字段：`action`（kept / trimmed / over）、`before_tokens`、`after_tokens`、
    `dropped_items`、`budget`。`action=over` 表示裁到只剩尾部也装不下 —— 调用方
    应当调用 should_send_anyway 决定是否允许估算误差。
    """
    budget = budget_tokens(body.get("model") or "")
    items = body.get("input")
    ratio = chars_per_token()
    if isinstance(items, list):
        costs = [_item_chars(item) for item in items]
        chars = body_chars(dict(body, input=None)) + sum(costs)
    else:
        chars = body_chars(body)
    before = int(chars / ratio) + 1
    byte_limit = max_bytes()
    byte_over = bool(byte_limit and body_bytes(body) > byte_limit)
    stats = {"action": "kept", "budget": budget, "before_tokens": before,
             "after_tokens": before, "dropped_items": 0, "byte_limit_exceeded": byte_over}
    if before <= budget and not byte_over:
        return body, stats

    # All exits until a complete candidate is certified preserve the whole
    # original body. A retained receipt without its task is not useful context.
    stats["action"] = "over"
    if mode() != "trim" or not isinstance(items, list) or len(items) <= 1:
        return body, stats
    segments = compaction.history_segments(items)
    if not segments:
        return body, stats
    # Native compaction triggers and a local checkpoint must remain attached
    # to the task they describe, even after a live configuration change.
    protected = any(isinstance(item, compaction.CheckpointMessage)
                    or compaction._type_of(item) in compaction._SKIP_TYPES for item in items)
    if turn_guard.enabled() or protected:
        intact, result = _fit_receipts(body, stats, segments, costs, ratio, byte_limit, whole=True)
        if result["action"] == "trimmed":
            return intact, result
        if protected:
            return body, stats
    reserve = _trim_note(len(items), before)
    reserved_chars = _item_chars(reserve)
    # Count every control in place, even when it was injected between turns.
    # User turns contribute additive per-item costs and always move as a unit.
    used = chars - sum(costs[i] for segment in segments for i in segment)
    wire_used = 0
    if byte_limit:
        controls = [item for item in items if compaction.is_archive_control(item)]
        wire_used = body_bytes(dict(body, input=controls + [reserve]))
    cut = len(items)
    for segment in reversed(segments):
        extra = sum(costs[idx] for idx in segment)
        if int((used + reserved_chars + extra) / ratio) + 1 > budget:
            break
        if byte_limit:
            # The note ensures this JSON array already has at least one element.
            wire_used += sum(body_bytes(items[idx]) + 2 for idx in segment)
            if wire_used > byte_limit:
                break
        used += extra
        cut = segment[0]
    if cut == len(items):
        fitted, result = _fit_receipts(body, stats, segments, costs, ratio, byte_limit)
        if result["action"] == "trimmed" or turn_guard.enabled() or len(segments) == 1:
            return fitted, result
        # A single very large result can dwarf all other items. If dropping
        # turns would erase the conversation, try keeping every user message.
        return _fit_receipts(body, stats, segments, costs, ratio, byte_limit, whole=True)
    prefix = [item for item in items[:cut] if compaction.is_archive_control(item)]
    dropped = cut - len(prefix)
    if not dropped:
        return body, stats
    note = _trim_note(dropped, int((chars - used) / ratio))
    new_body = dict(body, input=prefix + [note] + items[cut:])
    after_chars = used + _item_chars(note)
    after_tokens = int(after_chars / ratio) + 1
    if (after_chars < chars * MIN_RETAIN_RATIO or after_tokens > budget
            or (byte_limit and body_bytes(new_body) > byte_limit)
            or compaction.validate(new_body["input"])):
        return body, stats
    stats.update(action="trimmed", after_tokens=after_tokens,
                 dropped_items=dropped, byte_limit_exceeded=False)
    return new_body, stats


def guard_message(stats: dict) -> str:
    """`action=over` 且确实差太远时给客户端看的说明：带上具体数字。"""
    if stats.get("byte_limit_exceeded"):
        return ("prompt UTF-8 请求体超过 XINGCHI_MAX_PROMPT_BYTES=%d 字节上限；"
                "请缩短输入、工具定义或历史。" % max_bytes())
    before = stats.get("before_tokens") or 0
    budget = stats.get("budget") or 0
    if mode() == "reject":
        return ("prompt 估算 %d token，超过严格预算 %d token；请缩短输入或调整 "
                "XINGCHI_CONTEXT_TOKENS。" % (before, budget))
    return ("prompt 估算 %d token，预算 %d token，超过估算放行上限 %d token。"
            "保留当前任务和最近一组工具结果后仍无法安全缩小请求。"
            "请缩小单次工具输出或输入，或交接至新会话。"
            % (before, budget, int(budget * force_send_ratio())))
