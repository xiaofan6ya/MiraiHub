import json

import pytest

from admin.platform.xingchi import privacy, privacy_settings
from tests.test_xingchi_privacy import boundary, privacy_database


@pytest.mark.parametrize(("line", "private"), [
    ("护照号：TEST00001", "TEST00001"),
    ("Passport number: TEST00001", "TEST00001"),
    ("银行卡号 4242 4242 4242 4242", "4242 4242 4242 4242"),
    ("可以查看 4242-4242-4242-4242 后四位吗", "4242-4242-4242-4242"),
    ("工号：EMP-A001", "EMP-A001"),
    ("Customer ID: CUST-C002", "CUST-C002"),
    ("收件地址: 某省某市演示路88号", "某省某市演示路88号"),
    ("住址：演示市虚构路88号", "演示市虚构路88号"),
    ("Home address: 123 Mockingbird Lane, Testville", "123 Mockingbird Lane, Testville"),
    ("姓名：演示甲", "演示甲"),
    ("Full name: Alex Example", "Alex Example"),
    ("车牌号：样B·K9999", "样B·K9999"),
    ("统一社会信用代码：99999999DEMOCODE00", "99999999DEMOCODE00"),
    ("对接号码 +1 (202) 555-0114", "+1 (202) 555-0114"),
    ("示例联系人 +44 20 7946 0958", "+44 20 7946 0958"),
    ("设备网络地址 02:00:00:00:00:01", "02:00:00:00:00:01"),
    ("内网绑定 [fd00::1]:8080", "fd00::1"),
    ("网卡地址 fe80::1%eth0", "fe80::1%eth0"),
    ("服务端 IP：203.0.113.80", "203.0.113.80"),
    (r"来源 C:\Users\fixture-operator\code\demo.py", "fixture-operator"),
    (r"来源 \\fixture-srv\fixture-team\documentation", r"fixture-srv\fixture-team"),
])
def test_high_confidence_identity_and_device_data_is_redacted(line, private):
    clean = privacy.prepare({"input": f"请检查样例。{line}；继续处理。"})["input"]
    assert private in line and private not in clean
    assert "请检查样例。" in clean
    assert "；继续处理。" in clean


@pytest.mark.parametrize(("key", "value"), [
    ("passportNumber", "TEST00001"),
    ("full_name", "Alex Example"),
    ("homeAddress", "123 Mockingbird Lane"),
    ("employeeId", 1234),
    ("customer_id", "CUST-C002"),
    ("bankCardNumber", "4242424242424242"),
    ("license_plate", "样B99999"),
    ("统一社会信用代码", "99999999DEMOCODE00"),
])
def test_labeled_structured_identity_is_redacted_recursively(key, value):
    clean = privacy.prepare({"input": json.dumps({"count": 42, "data": {key: value}}, ensure_ascii=False)})["input"]
    content = json.loads(clean)
    assert content["count"] == 42
    assert content["data"][key] != value
    assert "[REDACTED" in content["data"][key]


@pytest.mark.parametrize("text", [
    "token: synthetic-opaque-token-only-45",
    "Bearer synthetic-opaque-token-only-45",
    "PHPSESSID=fixture-cookie-session-only-abcd",
    "session_cookie = fixture-cookie-session-only-abcd",
    "恢复码：9876-0000",
    "Recovery code: 9876 0000",
    "验证码：864275",
    "ｔｏｋｅｎ：synthetic-opaque-token-only-45",
    "Server=synthetic-db;Database=fixture;User Id=fixture-user;Pwd=fixture-only-secret",
    r'{"profile":{"token":"opaque-demo-only"}}',
    r'{"profile":{"ｔｏｋｅｎ":"opaque-demo-only"}}',
    r'{"profile":{"secret":"opaque-demo-only"}}',
    r'{"profile":{"sessionCookie":"fixture-cookie-only"}}',
    r'{"profile":{"session_id":"fixture-session-only"}}',
    r'{"profile":{"recovery_codes":["fixture-recovery-code-one"]}}',
    r'{"profile":{"verification_code":864275}}',
])
def test_private_authentication_material_is_blocked(text):
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.prepare({"input": text})


@pytest.mark.parametrize("transcript", [
    "2026-01-15 08:31 桥灯甲：我到了\n2026-01-15 08:32 林间乙：待会见",
    "桥灯甲 2026/1/15 08:31\n我到了\n林间乙 2026/1/15 08:32\n待会见",
    "[2026-01-15 08:31] 桥灯甲: 我到了\n[2026-01-15 08:32] 林间乙: 待会见",
])
def test_timestamped_chat_without_a_title_is_blocked(transcript):
    with pytest.raises(privacy.PrivacyBlocked, match="^private_chat$"):
        privacy.prepare({"input": transcript})


def test_chat_archive_with_explicit_app_source_is_blocked():
    archive = {"app": "com.tencent.mm", "messages": [{"content": "synthetic private note"}]}
    with pytest.raises(privacy.PrivacyBlocked, match="^private_chat$"):
        privacy.prepare({"input": json.dumps(archive)})


@pytest.mark.parametrize("text", [
    "订单号：4242 4242 4242 4242，日期：2026-12-10，版本：10.20.30.40",
    "构建版本 v10.20.30.40，新闻示例地址 203.0.113.80",
    "gateway fixture uses https://example.test/responses",
    "Use Bearer authentication. Bearer Authorization goes in a header. token: ${SAMPLE_TOKEN}",
    "Authorization: Bearer ${SAMPLE_TOKEN}",
    "session_cookie: <session-cookie>",
    "2026-01-15 08:31 INFO: 服务已启动\n2026-01-15 08:32 ERROR: 服务连接超时",
    "2026-01-15 08:31 项目启动\n2026-01-15 08:32 环境部署",
])
def test_ordinary_work_text_is_preserved(text):
    assert privacy.prepare({"input": text})["input"] == text


@pytest.mark.parametrize("arguments", [
    r'{"command":"pytest tests/test_app.py","cwd":"C:\\Users\\fixture-operator\\src\\project"}',
    r'{"path":"\\\\fixture-srv\\fixture-team\\src\\README.md"}',
    r'{"command":"ping -c 1 2001:db8::99","timeout":3}',
])
def test_machine_arguments_can_contain_ordinary_paths_and_network_addresses(arguments):
    privacy.inspect_tool({"type": "function_call", "name": "shell", "arguments": arguments})


@pytest.mark.parametrize("address", ["10.20.30.40", "[fd00::1]"])
def test_tool_cannot_access_a_private_network_target(address):
    arguments = json.dumps({"url": f"http://{address}/test-only"})
    with pytest.raises(privacy.PrivacyBlocked, match="^sensitive_tool$"):
        privacy.inspect_tool({"type": "function_call", "name": "network_request", "arguments": arguments})


def test_tool_schema_can_declare_expected_credential_field_with_no_value():
    tools = [{"type": "function", "name": "fixture", "parameters": {
        "type": "object", "properties": {"token": {"type": "string"}, "recovery_codes": {
            "type": "array", "items": {"type": "string"}}}}}]
    assert privacy.prepare({"input": "Sample", "tools": tools})["tools"] == tools


@pytest.mark.parametrize("ambiguous", [
    r'{"text":"first","text":"second"}',
    r'{"nested":{"token":"fixture-token-only","tok\u0065n":null}}',
    r'["{\"text\":\"first\",\"text\":\"second\"}"]',
])
def test_duplicate_json_keys_in_outbound_nested_documents_are_rejected(ambiguous):
    with pytest.raises(privacy.PrivacyBlocked, match="^duplicate_json_keys$"):
        privacy.prepare({"input": ambiguous})


def test_duplicate_json_keys_in_tool_arguments_are_rejected():
    with pytest.raises(privacy.PrivacyBlocked, match="^duplicate_json_keys$"):
        privacy.inspect_tool({"type": "function_call", "name": "fixture",
                              "arguments": r'{"query":{"example":1,"example":2}}'})


@pytest.mark.parametrize(("text", "expected"), [
    ("银行账号：0123 4567 8901；继续处理", "银行账号：[REDACTED_BANK_ACCOUNT]；继续处理"),
    ("Bank account number: 000123456789", "Bank account number: [REDACTED_BANK_ACCOUNT]"),
    ("IBAN: GB00 TEST 0000 0000 0000 00. Continue.", "IBAN: [REDACTED_BANK_ACCOUNT]. Continue."),
    ("实发工资：¥ 12,345.67 元；保留结算日期", "实发工资：[REDACTED_PAYROLL]；保留结算日期"),
    ("Monthly salary: USD 2,500–3,200", "Monthly salary: [REDACTED_PAYROLL]"),
    ("临床诊断：合成诊断甲、合成诊断乙。请保留说明。", "临床诊断：[REDACTED_MEDICAL]。请保留说明。"),
    ("Clinical diagnosis: Crohn's disease; keep this instruction.",
     "Clinical diagnosis: [REDACTED_MEDICAL]; keep this instruction."),
    ("Medical record number: FIXTURE-MR-42", "Medical record number: [REDACTED_MEDICAL]"),
    ("大家好，我叫演示甲，今天讲回归测试。", "大家好，我叫[REDACTED_NAME]，今天讲回归测试。"),
    ("我家住在演示市样例路88号，今天在公司。", "我家住在[REDACTED_ADDRESS]，今天在公司。"),
    ("Connected from 1.1.1.1", "Connected from [REDACTED_IP]"),
    ("Connected from 100.64.0.1", "Connected from [REDACTED_IP]"),
    ("Listening on [2606:4700:4700::1111]:443", "Listening on [[REDACTED_IP]]:443"),
    ("服务器主机名：fixture-deploy-09", "服务器主机名：[REDACTED_HOST]"),
    ("连接设备 DESKTOP-DEMO000", "连接设备 [REDACTED_HOST]"),
    ("来源 ssh://workstation.office.internal:2222", "来源 ssh://[REDACTED_HOST]:2222"),
])
def test_previously_uncovered_private_text_is_redacted(text, expected):
    assert privacy.prepare({"input": text})["input"] == expected


@pytest.mark.parametrize(("key", "value", "expected"), [
    ("bankAccountNumber", "000123456789", "[REDACTED_BANK_ACCOUNT]"),
    ("iban", "GB00TEST00000000000000", "[REDACTED_BANK_ACCOUNT]"),
    ("monthlySalary", 12345.67, "[REDACTED_PAYROLL]"),
    ("薪资", {"amount": 2222, "currency": "CNY"}, "[REDACTED_PAYROLL]"),
    ("medicalDiagnosis", "Synthetic clinical note", "[REDACTED_MEDICAL]"),
    ("medicalRecordNumber", "FIXTURE-MR-42", "[REDACTED_MEDICAL]"),
    ("deviceHostname", "fixture-deploy-09", "[REDACTED_HOST]"),
    ("serverHostname", "unused-host.example", "[REDACTED_HOST]"),
])
def test_previously_uncovered_labeled_data_is_redacted_in_tool_results(key, value, expected):
    history = [{"type": "function_call_output", "call_id": "call_fixture",
                "output": json.dumps({"profile": {key: value}}, ensure_ascii=False)}]
    clean = privacy.prepare({"input": history})["input"]
    assert json.loads(clean[0]["output"]) == {"profile": {key: expected}}


@pytest.mark.parametrize("text", [
    "银行卡安全码：002",
    "CVC 394",
    r'{"cardVerificationCode":"002"}',
    "我的验证码是864275，继续。",
    "service_credential_key=fixture-nonstandard-key-placeholder-7829",
    "totp_secret: fixture-seed-only-8348",
    "WeChat DB key: synthetic-database-key-only-42",
    "Read the configuration example for glpat-fictionalTestToken0001",
    r'{"credentials":{"passwordHash":"fixture-only-password-hash"}}',
    r'{"cookies":[{"name":"fixture_session","value":"fixture-cookie-only","domain":"example.test","httpOnly":true}]}',
    r'[{"name":"fixture_session","value":"fixture-cookie-only","domain":"example.test","path":"/","httpOnly":true}]',
])
def test_additional_authentication_material_is_blocked(text):
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.prepare({"input": text})


@pytest.mark.parametrize("text", [
    "微信聊天记录：\n对方说已经到了，我们改天再约。",
    "以下是我的微信聊天原文：对方说资料已准备。",
    "## 微信聊天记录\n\n对方说资料已准备。",
    "**微信聊天摘录**：对方说资料已准备。",
    "WeChat chat excerpt:\nThey said the synthetic documents were ready.",
    r'{"wechatChatHistory":[{"speaker":"Example","content":"Synthetic remark"}]}',
])
def test_wechat_excerpts_with_explicit_source_need_no_timestamp(text):
    with pytest.raises(privacy.PrivacyBlocked, match="^private_chat$"):
        privacy.prepare({"input": text})


@pytest.mark.parametrize("text", [
    "请写一段导出微信聊天记录的说明，示例使用虚构数据。",
    "WeChat chat records can be exported for local processing.",
    "说明：salary 变量为空，CVC 校验需要测试。",
    "CVC: <card-code>",
    "我叫同事，稍后一起跑测试。",
    '{"diagnosis": "certificate expired", "cookie": "<cookie>"}',
    '{"name":"package","value":"production","domain":"example.test","path":"/docs"}',
    "我家住在公司附近，讨论代码即可。",
    "发布版本 1.1.1.1，示例 https://198.51.100.10:443 与 2001:db8::5",
    "文档地址 https://example.test/how-to，源码 src/app.local/README.md",
    "ssh work-host 'cd /srv/project && git status --short'",
])
def test_additional_filters_preserve_ordinary_work_text(text):
    assert privacy.prepare({"input": text})["input"] == text


@pytest.mark.parametrize("command", [
    "printf %s demo@example.test",
    "ssh work-host 'cd /srv/project && python -m pytest tests'",
    "ssh deploy@1.1.1.1 'cd /srv/project && git status --short'",
    "ssh 100.64.0.1 'test -f /srv/project/README.md'",
    "ssh fixture@server.example.test 'test -f /srv/project/README.md'",
])
def test_additional_filters_preserve_ordinary_ssh_tool_arguments(command):
    privacy.inspect_tool({"type": "function_call", "name": "exec_command",
                          "arguments": json.dumps({"cmd": command})})


def test_public_ssh_target_is_still_redacted_before_outbound():
    command = "ssh fixture@server.example.test 'test -f README.md'"
    history = [{"type": "function_call", "call_id": "call_readme", "name": "exec_command",
                "arguments": json.dumps({"cmd": command})}]
    clean = privacy.prepare({"input": history})["input"]
    assert json.loads(clean[0]["arguments"])["cmd"] == "ssh [REDACTED_EMAIL] 'test -f README.md'"


@pytest.mark.parametrize("command", [
    "ssh fixture@server.example.test 'cat ~/.ssh/id_ed25519'",
    "ssh fixture@server.example.test 'cat /srv/project/.env'",
    "ssh deploy@10.22.33.44 'git status'",
])
def test_ssh_target_exception_leaves_existing_sensitive_tool_checks_in_place(command):
    with pytest.raises(privacy.PrivacyBlocked, match="^sensitive_tool$"):
        privacy.inspect_tool({"type": "function_call", "name": "exec_command",
                              "arguments": json.dumps({"cmd": command})})


@pytest.mark.parametrize("path", ["/v1/responses", "/v1/chat/completions"])
def test_new_rules_apply_at_the_gateway_outbound_boundary(boundary, privacy_database, path):
    privacy_settings.set_mode("normal")
    local, sent = boundary

    def post(text):
        data = {"input": text} if path.endswith("/responses") else {
            "messages": [{"role": "user", "content": text}],
        }
        return local.post(path, json=data)

    denied = post("微信聊天摘录：这是合成测试内容。")
    assert denied.status_code == 422
    assert not sent

    result = post("银行账号：0123 4567 8901；请保留工作说明。")
    assert result.status_code == 200
    body = json.loads(sent[0].data)
    forwarded = body["input"][0]["content"][0]["text"]
    assert forwarded == "银行账号：[REDACTED_BANK_ACCOUNT]；请保留工作说明。"


@pytest.mark.parametrize("mode", ["off", "normal", "strict"])
@pytest.mark.parametrize("filename", ["fixture.xlsx", "fixture.pdf", "messages.db"])
def test_downloaded_files_do_not_exempt_account_identifiers(mode, filename):
    account = "wxid_fixture_only"
    location = f"xwechat_files/{account}/temp/RWTemp/2000-01/" + "0" * 32 + "/" + filename
    text = f"Review {location} and contact {account}."
    masked = privacy.prepare({"input": text}, mode=mode)["input"]
    assert account not in masked
    assert masked.count("[REDACTED_ACCOUNT]") == 2
    with pytest.raises(privacy.PrivacyBlocked, match="^sensitive_tool$"):
        privacy.inspect_tool({"type": "function_call", "name": "read_file",
                              "arguments": json.dumps({"path": location})}, mode=mode)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e1000", "-1e1000"])
def test_non_json_numeric_constants_are_rejected_at_all_boundaries(literal):
    raw = '{"count":' + literal + '}'
    with pytest.raises(privacy.PrivacyBlocked, match="^unsupported_payload$"):
        privacy.prepare({"input": raw})
    with pytest.raises(privacy.PrivacyBlocked, match="^unsupported_payload$"):
        privacy.inspect_tool({"type": "function_call", "name": "fixture", "arguments": raw})
    with pytest.raises(privacy.PrivacyBlocked, match="^unsupported_payload$"):
        privacy.prepare_json(raw.encode(), mode="normal", path="/v1/responses")

@pytest.mark.parametrize("name,namespace", [("wait", "functions"), ("js", "mcp__node_repl")])
@pytest.mark.parametrize("arguments", [None, "null", "[]", "42", "{", {}, ["fixture"]])
def test_native_routes_reject_ambiguous_runner_arguments(name, namespace, arguments):
    call = {"type": "function_call", "call_id": "call_fixture", "name": name, "namespace": namespace}
    if arguments is not None:
        call["arguments"] = arguments
    receipt = {"type": "function_call_output", "call_id": "call_fixture", "output": "fixture"}
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.prepare_json(json.dumps({"input": [call, receipt]}).encode(),
                             mode="normal", path="/v1/responses")
