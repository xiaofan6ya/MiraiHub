"""上游协议能力协商 —— 复刻客户端 44.9.3 的行为。

## 客户端怎么做的

客户端在 `sendRequest` 里，拿到**任意一个**来自 api/auth origin 的响应后，
检查两个响应头：

```js
if(!response.redirected && (origin2===apiOrigin || origin2===authOrigin)){
    const resumeProtocol = response.headers?.get?.("x-freecode-resume-protocol");
    const requestEncoding = response.headers?.get?.("x-freecode-request-encoding");
    if(resumeProtocol==="2"){ serverSupportsResumeV2=true; serverSupportsRequestGzip=true }
    else if(requestEncoding?.split(",").some(v=>v.trim().toLowerCase()==="gzip")){
        serverSupportsRequestGzip=true
    }
}
```

两个标志都是**进程级**的（`let` 声明在 auth client 的闭包里），一旦置位
就不再回退。

## 上游实际在哪里声明（2026-12-28 实测）

`GET /api/auth/get-session` 的响应头：

```
x-freecode-request-encoding: gzip
x-freecode-resume-protocol: 2
```

**注意**：推理请求的响应里**没有**这两个头。它们只出现在 get-session 上。
所以客户端是「先做一次 get-session（设备登记 / 会话查询），拿到能力声明，
之后推理请求才可能用 gzip / resume v2」。

云端也必须这样：**先协商，后使用**。这正是旧实现缺的一环 ——
旧实现无条件压缩请求体（`GZIP_THRESHOLD_BYTES` 一到就压），而客户端在
**没协商到** gzip 支持时是**不压**的。

## 为什么这很重要

1. **协议正确性**：没协商就压，等于赌上游支持。
2. **被动指纹**：真实客户端在协商到之前**不压**、**不发** resume 头。
   云端无条件压 + 无条件带 resume 头，形态与客户端不同。
"""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger("admin.platform.freecode.client")

#: 上游声明「支持 resume 协议 v2」时的取值
RESUME_PROTOCOL_V2 = "2"

#: 上游声明「支持 gzip 请求体」的响应头名
REQUEST_ENCODING_HEADER = "x-freecode-request-encoding"

#: 上游声明「支持 resume 协议」的响应头名
RESUME_PROTOCOL_HEADER = "x-freecode-resume-protocol"

#: 准入协议的内容类型（排队 / 断点续传的响应）
PROGRESS_CONTENT_TYPE = "application/vnd.freecode.inference-progress"


class Capabilities:
    """上游能力标志（进程级，与客户端一致）。

    客户端用两个闭包变量，本类用**类属性** —— 效果一样：
    进程内任一处协商成功，后续所有请求都受益。
    """

    #: 上游是否支持 gzip 请求体
    supports_request_gzip: bool = False
    #: 上游是否支持 resume 协议 v2
    supports_resume_v2: bool = False
    #: 已经协商过至少一次（哪怕什么都没声明）
    negotiated: bool = False

    _lock = threading.Lock()

    @classmethod
    def observe(cls, headers) -> bool:
        """从响应头里读取能力声明。返回是否有变化。"""
        if not headers:
            return False
        values = {}
        try:
            items = headers.items()
        except AttributeError:
            items = []
        for key, value in items:
            values[str(key).lower()] = str(value)
        resume_protocol = values.get(RESUME_PROTOCOL_HEADER, "").strip()
        encoding = values.get(REQUEST_ENCODING_HEADER, "").strip()

        supports_gzip = False
        supports_resume = False
        if resume_protocol == RESUME_PROTOCOL_V2:
            # 客户端的判定：resume v2 蕴含 gzip 支持
            supports_resume = True
            supports_gzip = True
        elif encoding:
            for part in encoding.split(","):
                if part.strip().lower() == "gzip":
                    supports_gzip = True
                    break

        with cls._lock:
            changed = (cls.supports_request_gzip != supports_gzip
                       or cls.supports_resume_v2 != supports_resume)
            if supports_gzip:
                cls.supports_request_gzip = True
            if supports_resume:
                cls.supports_resume_v2 = True
            cls.negotiated = True
        if changed:
            logger.info("FreeCode 上游能力协商：gzip=%s resume_v2=%s",
                        cls.supports_request_gzip, cls.supports_resume_v2)
        return changed

    @classmethod
    def request_gzip(cls) -> bool:
        return cls.supports_request_gzip

    @classmethod
    def resume_v2(cls) -> bool:
        return cls.supports_resume_v2

    @classmethod
    def reset(cls) -> None:
        """清空标志（测试用）。"""
        with cls._lock:
            cls.supports_request_gzip = False
            cls.supports_resume_v2 = False
            cls.negotiated = False

    @classmethod
    def snapshot(cls) -> dict:
        return {"gzip": cls.supports_request_gzip,
                "resume_v2": cls.supports_resume_v2,
                "negotiated": cls.negotiated}
