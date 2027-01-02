"""上游响应信号 —— 客户端读哪些头、云端应该怎么处理。

## 客户端实际读了哪些响应头（runtime.mjs 44.9.3 全量扫描）

| 响应头 | 客户端用途 | 云端应对 |
|---|---|---|
| `x-freecode-request-id` | 错误详情 `details.requestId`；relay 透传给下游 | **透传给下游** |
| `x-freecode-trace-id` | relay 透传给下游 | **透传给下游** |
| `x-should-retry` | relay 透传给下游 | **透传给下游** |
| `x-freecode-funded-model` | `acceptedModelRequest` 回调用的实际计费模型 | 记录（发日志） |
| `x-freecode-model-tier` | 上游给的实际档位（实测 `free`） | 记录 |
| `x-freecode-resume-id` | 断点续传的会话 id | 记录，供 resume 用 |
| `x-freecode-resume-offset` | 断点续传的字节偏移 | 记录，供 resume 用 |
| `x-freecode-resume-protocol` | 能力声明（=2） | **能力协商** |
| `x-freecode-request-encoding` | 能力声明（含 gzip） | **能力协商** |
| `x-freecode-resume-state` | `unknown` → 该 resume id 不存在 | 记录 |
| `x-freecode-neon-step-retry` | 504 时的重试授权 | 重试流程 |
| `x-freecode-model-fallback` | ember 回退原因 | 回退流程 |
| `x-freecode-server-time` | DPoP 时钟校准 | **时钟校准** |
| `x-freecode-slot-limits-v2` | 槽位口径 | 记录 |

## 客户端 relay 段怎么透传（@1759074）

```js
const replyHeaders = {"content-type": ..., "cache-control":"no-store"};
for(const name of ["x-freecode-trace-id","x-freecode-request-id","x-should-retry"]){
    const value = response.headers.get(name);
    if(value) replyHeaders[name] = value;
}
outgoing.writeHead(response.status, replyHeaders);
```

**只有这三个头被原样透传给下游**。其余的都是客户端内部用的。

云端网关的 `/v1/messages` 是**自建协议**（不是客户端的 relay），所以
透传策略可以更宽 —— 但要**保持与客户端一致的那三个**，因为下游
（Anthropic SDK / opencode）可能依赖它们做重试判断。
"""
from __future__ import annotations

#: 客户端 relay 透传给下游的三个头（@1759074）
PASSTHROUGH_HEADERS = (
    "x-freecode-trace-id",
    "x-freecode-request-id",
    "x-should-retry",
)

#: 上游能力声明头
CAPABILITY_HEADERS = (
    "x-freecode-resume-protocol",
    "x-freecode-request-encoding",
)

#: 上游实际计费 / 档位信号
MODEL_SIGNAL_HEADERS = (
    "x-freecode-funded-model",
    "x-freecode-model-tier",
)

#: 断点续传相关
RESUME_HEADERS = (
    "x-freecode-resume-id",
    "x-freecode-resume-offset",
    "x-freecode-resume-state",
    "x-freecode-resume-protocol",
)


def extract(headers) -> dict:
    """从上游响应头里挑出云端关心的信号。

    返回形如：

        {"request_id": "...", "trace_id": "...", "should_retry": "false",
         "funded_model": "free", "model_tier": "free",
         "resume_id": "...", "resume_offset": "0", "resume_state": "unknown"}

    缺失的键**不出现**（不是 None），方便调用方直接判断。
    """
    values = {}
    try:
        items = list(headers.items())
    except AttributeError:
        items = []
    for key, value in items:
        values[str(key).lower()] = str(value)

    out = {}
    if "x-freecode-request-id" in values:
        out["request_id"] = values["x-freecode-request-id"]
    if "x-freecode-trace-id" in values:
        out["trace_id"] = values["x-freecode-trace-id"]
    if "x-should-retry" in values:
        out["should_retry"] = values["x-should-retry"]
    if "x-freecode-funded-model" in values:
        out["funded_model"] = values["x-freecode-funded-model"]
    if "x-freecode-model-tier" in values:
        out["model_tier"] = values["x-freecode-model-tier"]
    if "x-freecode-resume-id" in values:
        out["resume_id"] = values["x-freecode-resume-id"]
    if "x-freecode-resume-offset" in values:
        out["resume_offset"] = values["x-freecode-resume-offset"]
    if "x-freecode-resume-state" in values:
        out["resume_state"] = values["x-freecode-resume-state"]
    if "x-freecode-model-fallback" in values:
        out["model_fallback"] = values["x-freecode-model-fallback"]
    if "x-freecode-neon-step-retry" in values:
        out["neon_step_retry"] = values["x-freecode-neon-step-retry"]
    return out


def passthrough(headers) -> dict:
    """挑出客户端 relay 会透传给下游的那三个头。

    同时接受两种输入：

      * **原始响应头**（`dict` of `{"x-freecode-request-id": "..."}`）
      * **`extract()` 的输出**（`{"request_id": "...", "trace_id": "...",
        "should_retry": "..."}`）

    两种都能得到同一份透传头。
    """
    values = {}
    try:
        items = list(headers.items())
    except AttributeError:
        items = []
    for key, value in items:
        values[str(key).lower()] = str(value)

    out = {}
    # 原始头形态
    for name in PASSTHROUGH_HEADERS:
        if name in values:
            out[name] = values[name]
    if out:
        return out
    # extract() 输出形态
    mapping = {"request_id": "x-freecode-request-id",
               "trace_id": "x-freecode-trace-id",
               "should_retry": "x-should-retry"}
    for key, header in mapping.items():
        if key in values:
            out[header] = values[key]
    return out
