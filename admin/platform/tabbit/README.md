# Tabbit 平台接入

MiraiHub 的 Tabbit 平台模块，直连 https://web.tabbit.com 的网页 v1 文本协议。
协议参考 [hoinata/tabbit2api](https://github.com/hoinata/tabbit2api)，不依赖其服务。

## 导入账号

在控制台选择 Tabbit，使用「手动添加」或「导入」粘贴自己的登录凭证。
支持裸 token、每行一条的三段凭证、JSON、JSON 数组及 JSONL：

~~~text
token|next_auth|device_id
~~~

~~~json
{"token":"<Tabbit JWT>","next_auth":"<可选的 next-auth.session-token>","device_id":"<可选设备 ID>","name":"我的账号"}
~~~

未提供设备 ID 时按账号派生稳定值；不会为每个请求随机生成设备身份。
导入前请求上游模型目录验证凭证，成功后按平台和用户 ID 幂等写入，并同步模型快照。
失败不会覆盖已保存的凭证；刷新模型保留管理员配置的禁用状态与倍率。
控制台备份可再次导入。账号列表不返回 token 或设备 ID；备份导出包含凭证。

## 调用

按 MiraiHub 的方式创建 API Key，并选择 Tabbit（例如设置 X-Platform: tabbit）。
模型名取自 GET /v1/models，不能使用未启用或绑定账号不支持的模型。

~~~bash
curl http://127.0.0.1:8790/v1/chat/completions \
  -H 'Authorization: Bearer <MiraiHub Key>' \
  -H 'X-Platform: tabbit' \
  -H 'Content-Type: application/json' \
  -d '{"model":"<目录返回的模型 ID>","messages":[{"role":"user","content":"你好"}],"stream":true,"conversation_id":"example-conversation"}'
~~~

支持 OpenAI Chat Completions、Anthropic Messages 和 OpenAI Responses 的文本流式及非流式转换。
工具调用通过提示词模拟，校验工具名称、参数 JSON 与 tool_choice，支持工具结果回传。
有工具声明时先缓冲文本并校验完整调用，再转换为标准 tool_calls；它不是原生工具协议。
上游缺少用量时不估算或伪造 token 消耗，调用记录标记 usage_unavailable。

真实房间键按 API Key、账号、模型与会话隔离，并复用框架的 stable_session_id。
首次建房发送完整历史，复用房间发送最新一轮及工具结果，成功后绑定账号亲和。
显式传 conversation_id 最可靠；未提供时按框架会话标识或首条用户内容派生。
同一 conversation_id 应对应同一段连续历史；修改或分叉已有历史时请更换 ID。
房间缓存在进程内，有容量和过期限制；重启或过期后自动新建并重放完整历史。

## 能力边界

| 能力 | 状态 |
| --- | --- |
| v1 文本模型 | 按导入/刷新时的账号模型快照提供 |
| 三种客户端协议 | 流式及非流式转换 |
| 工具调用 | 提示词模拟，非原生调用 |
| Premium v3 / Kimi-K3 | 未接入，不在目录中宣传 |
| 图片、音频、视频输入 | 明确拒绝 |
| 余额、签到、自动续期 | supported: false；不把未知余额当零写回 |
| 本机扫描、浏览器登录态注入 | supported: false |
| 精确 token 计数 | 501，不伪造计数 |

模型目录和账号列表读取本地快照，不在列表热路径同步请求上游。
凭证过期需重新登录并导入；「刷新」仅验证凭证并更新模型，不表示余额已验证。

## 验证

在仓库根目录执行：

~~~powershell
python -m unittest discover -s tests -p 'test_tabbit*.py' -v
python -m compileall -q admin/platform/tabbit
python admin/platform/skill/scripts/verify_platform.py --platform tabbit
~~~

回归使用合成凭证、内存 SQLite 与 HTTPX MockTransport，覆盖实际 HTTP 请求入口、
Key/账号隔离、三协议转换、工具两轮、会话复用、错误/截断及资源释放。
未使用真实 Tabbit 账号进行联网对话，未将模拟测试等同于真实上游可用性验证。
