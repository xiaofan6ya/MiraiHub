# 星驰上下文压缩与容量配置

升级时可以保留现有配置。未设置任何开关时，网关沿用加权轮次、`fold` 模式和 90 轮软目标，普通请求的硬限为 100。工具预留空间、按轮生成摘要、停滞后允许客户端再试一次均默认关闭。网关不会自动改写配置文件。

## 如何选用

| 目标 | 设置 |
| --- | --- |
| 保持原有折叠行为 | 无需新增配置 |
| 保留完整的原生工具调用和结果，禁止工具转录与节选 | `XINGCHI_FOLD_TOOLS=0`。体积超限时若也禁止省略整轮，请同时设 `XINGCHI_FIT_CONTEXT=reject` |
| 仅按工具调用计数 | `XINGCHI_STRICT_BUDGET=0`。普通折叠优先保留硬限内的原生历史，用户消息与代理消息不占工具额度 |
| 提前给下一批工具留余量 | 在仅计工具模式下设 `XINGCHI_FOLD_HEADROOM=5`，开启工具折叠并使用 `fold` |
| 允许按模型回复段生成有损摘要 | 在仅计工具模式下设 `XINGCHI_TURN_GUARD=checkpoint`，开启工具折叠并使用 `fold` |
| 不做按轮折叠、摘要或拒绝后的收窄 | `XINGCHI_COMPACT_MODE=off` 或 `shadow`。仍校验原生结构和硬限，体积策略独立生效 |

例如，以下配置启用工具计数、5 个调用的预留空间和按轮摘要，同时保留体积适配。启用前请确认能接受对早期记录的节选。

```dotenv
XINGCHI_COMPACT_MODE=fold
XINGCHI_STRICT_BUDGET=0
XINGCHI_FOLD_TOOLS=1
XINGCHI_FOLD_HEADROOM=5
XINGCHI_TURN_GUARD=checkpoint
XINGCHI_FIT_CONTEXT=trim
```

回到原有加权折叠时，移除上述新增设置，或设 `XINGCHI_STRICT_BUDGET=1` 并移除 `XINGCHI_TURN_GUARD`、`XINGCHI_FOLD_HEADROOM` 和 `XINGCHI_SHRINK_TAIL`。更改环境变量后重启相应进程。已生成的摘要无法还原被节选的文字，需要原始历史时由客户端重新提交。

## 轮次与优先级

- `XINGCHI_COMPACT_MODE_FILE` 可包含模式名或 JSON 对象。有效的 `mode`、1 到 100 的整数 `turns` 和非负整数 `tail_users` 分别优先于对应环境变量。布尔值不作整数。文件缺失、过大、无效或字段缺失时，逐项回退。
- `XINGCHI_COMPACT_MODE` 可选 `fold`、`flatten_all`、`off` 和 `shadow`。`flatten_all` 尝试对所有可安全转换的事件做完整转录，可能包含最新的工具结果。显式关闭工具折叠仍优先。
- 未明确指定模式时，`XINGCHI_COMPACT_TURNS` 空白或未设使用 `fold`，正整数设定软目标，最多 100。非正或无效数值沿用关闭行为。显式开启折叠时，无效目标回退为 90。
- 默认加权预算将每条用户消息、每个 `agent_message` 和每次原生工具调用分别计一轮。字符串输入先规范为一条用户消息。旧 `XINGCHI_COMPACT_COUNT_MODE` 不改变网关预算。上游模型可能使用不同的计算方法。
- 原有无损转录保存事件对象和位置。默认步长 25，通常保留最近 65 个工具调用、首条用户消息和最近 4 条用户消息。可通过 `XINGCHI_COMPACT_STEP_TURNS`、`XINGCHI_COMPACT_TAIL_CALLS`、`XINGCHI_COMPACT_TAIL_USERS` 调整。原有加权模式在模型连续回复过多时仍会尝试降低工具保留数，包括显式配置的保留数。设置 `XINGCHI_SHRINK_TAIL=0` 可禁止这一步缩短工具保留范围。`XINGCHI_SHRINK_TAIL=1` 允许常规转录超硬限时额外尝试缩小工具保留范围，额外尝试至少保留 16 个调用。
- `XINGCHI_COMPACT_LINE_CHARS` 与 `XINGCHI_COMPACT_DIGEST_CHARS` 限制单条记录与转录总字符数。配置正数上限后也会停用按轮摘要。开启预留空间时，已完成的旧工具记录以 `past_tool_records` 数组保存在数据消息中。开发者提示只包含固定说明。用户粘贴同样的 JSON 仍是一条用户消息。
- `XINGCHI_FOLD_HEADROOM` 仅接受 1 到 10，其他值关闭。普通预留方案至少保留 65 个工具调用或更大的显式保留值。预留失败时仍可发送原本合规的请求。若已开启按轮摘要，按其独立的保留范围处理。

## 摘要和体积策略

按轮阈值与步长参考 [xingchi-turn-guard 1.3.10](https://github.com/q80480305/xingchi-turn-guard/blob/3e0ef06b1a0fd37e2d9aed12f34b6f6343fac80f/turn-guard.middleware.js#L1109-L1144)（MIT 许可证）。[turn_guard.py](turn_guard.py) 保留了许可声明。

按轮摘要先从全量历史重算模型连续回复段。相邻的助手消息、推理和并行调用属于同一段，用户消息、工具回执和控制项会分段。超过 85 段时按 55 段为步长生成摘要，通常保留最近 30 段。工具数或体积触限可以提前触发。停滞恢复时通常保留最近 12 段。显式设置的工具保留数单独检查。摘要最多 18,000 字符，保留用户原话、控制项和近期工具结果。摘要中的文字、命令和链接只作为历史数据。没有额外模型调用。

`XINGCHI_FIT_CONTEXT` 独立控制请求体积。

| 设置 | 行为 |
| --- | --- |
| `trim` 或默认 | 优先保护本轮和控制项。允许按完整旧轮省略历史，必要时节选已完成的早期工具文本结果，保留首尾并标注省略。启用摘要时优先尝试保留全部用户轮次 |
| `reject` | 不进行体积裁剪，超过预算立即拒绝 |
| `0` 或 `off` | 关闭本地体积检查和裁剪，轮次与依赖检查仍然生效 |

`XINGCHI_CONTEXT_TOKENS` 可覆盖模型预算，默认按模型窗口的 95% 再留 3% 余量，未知模型使用 460,000。`XINGCHI_CONTEXT_CHARS_PER_TOKEN` 默认 3。图片采用有上限的视觉估算。估算值不等于实际分词结果。`trim` 无法安全缩小时，估算值在 `XINGCHI_FIT_FORCE_RATIO` 范围内可交由上游判定，默认值为 1.4。严格拒绝、停滞恢复和字节超限均不使用此容差。

`XINGCHI_MAX_PROMPT_BYTES` 默认 0，正数按最终 JSON 的 UTF-8 字节数限制请求，包含指令和工具定义。每次折叠、归档或收窄重试后都重新检查实际发送内容。

## 原生依赖和失败处理

系统消息、开发者消息和工具定义保留原生角色。跨用户更正的调用与回执、跨轮引用合并为不可拆分的区间。`item_reference` 必须指向唯一的原生字符串 `id`。只有 `call_id` 或转录文本中的标识不能作为引用目标。文本安全的缺失或重复工具记录可以完整转录并标明执行状态未知，绝不补造执行成功的结果。

`compaction_trigger` 沿用原生控制行为，跳过普通轮次折叠和轮次硬限，仍校验结构、引用与体积。`compaction_trigger_v2` 不享受轮次豁免。带 `previous_response_id`、`conversation` 或 `conversation_id` 的请求先按所属调用方还原本地历史，未命中时拒绝处理。有限的富媒体转录仅支持可验证还原的内联 PNG、JPEG 和静态 GIF。无法安全归档的内容保留原生或返回错误。

| 返回结果 | 客户端处理 |
| --- | --- |
| 成功 | `X-Xingchi-Compaction` 记录实际发送与原始预算之比，格式为 `after/before`。关闭折叠且未设正目标时不增加此头 |
| HTTP 413 `context_length_exceeded` | 本地容量检查未通过。返回 `x-should-retry: false`。缩小输入、工具输出或定义后再发 |
| HTTP 422 `compaction_unsupported` | 历史不完整、引用或工具依赖无效，或无法满足轮次限制。核对历史并重新提交 |
| HTTP 409 `upstream_reasoning_stalled` 或 `request_timeout` | 同轮请求处在重复发送保护期。返回 `x-should-retry: false`。先核对执行结果，再发新消息继续 |

普通开流前只有明确的轮次上限 HTTP 400 可触发同一上游连接配置下的收窄。数值上限最多收窄两次，`session_turn_limit_exceeded` 最多触发一次。每次都要求实际负载下降。关闭折叠、原生控制或停滞恢复时均不叠加这类重试。

流式 Responses 收到连续超过 256 个完整推理项且缺乏有效进展时结束流，返回一次 `response.failed`。网关不会自行重发。针对具备调用方、会话及轮次标识的请求，进程内保存至多 1,024 个短时摘要标记，保护期 15 秒。进程重启或跨工作进程时没有共享保护。

只有明确启用工具预留、全程只有推理事件、工具均由客户端执行、用户任务及工具定义保留、实际原生调用数下降并且仍在时限内，才允许同一客户端重试一次。`XINGCHI_RETRY_BUDGET_SECONDS` 默认 8 秒。恢复请求不切换到额外尝试，已发出的恢复请求通过 `X-Xingchi-Stall-Recovery: folded` 标识。已出现可见输出、工具动作、未知事件或网关超时的重复请求不能走此恢复路径。
