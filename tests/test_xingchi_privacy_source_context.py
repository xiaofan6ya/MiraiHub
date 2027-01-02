"""Passive source references, project searches, and actual private operations."""
from copy import deepcopy
import json

import pytest

from admin.platform.xingchi import privacy, privacy_settings
from admin.platform.xingchi.core import client
from tests.test_xingchi_privacy import MODES, boundary, message, native, result, tool_call
from tests.test_xingchi_response_privacy import events, item_event, projection, terminal, wire


CATALOG = [{"type": "namespace", "name": "functions", "tools": [
    {"type": "custom", "name": "exec", "description": "Run fixture code."}
]}]


def tool_stream(name, code, *, commentary=False):
    action = tool_call(code, name)
    if not commentary:
        return wire(item_event(action), terminal([action]))
    note = {"type": "message", "id": "msg_fixture", "role": "assistant", "phase": "commentary",
            "status": "completed", "content": [{"type": "output_text", "text": "Checking the sample."}]}
    return wire(
        item_event({**note, "status": "in_progress", "content": []}, done=False),
        {"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
         "item_id": note["id"], "delta": note["content"][0]["text"]},
        item_event(note), item_event(action, index=1), terminal([note, action]),
    )


SOURCE = [
    "def connect(password: Optional[str] = None, api_key: str = '') -> bool:",
    'async def connect(\n    session_id: int,\n    password: str | None = None,\n    api_key: str = "",\n):',
    "class Options:\n    password: typing.Optional[str] = None\n    token: Optional[str] = None\n",
    "export interface Options { session_id: number; password: string | null; api_key: string }",
    "type Options = { password: string, session_id: number, token: string | undefined }",
    "const password = options.password;",
    "const token = response.body.token;",
    "let session_id = result.session_id;",
]
QUERIES = [
    "rg -n 'session_id: number|password: string' src",
    "git grep -n 'session_id: number;' -- src",
    'rg -n "api_key|process.env|.env|auth.json" src',
    "rg -n -F '.env' admin/platform",
    "rg --line-number 'workbuddy_admin.db|.env' admin/platform",
    "rg -n 'os.environ|process.env' src",
    "rg --files --hidden -g '!.env*' -g '!.git' src",
    "rg --files -g '!**/.env' -g '!*.pem' ./tests",
    "git grep -n -F 'auth.json' -- src tests",
    "rg -n 'password:|api_key:|session_id' src",
    'rg -n "access_token:|refresh_token:|password:" src',
    "git grep -n 'api_key=|password=|session_id=' -- src tests",
    "rg -n 'session_id: number|password:|refresh_token=' src",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("code", SOURCE)
def test_declarations_and_explicit_references_are_distinct_from_literals(code, mode):
    assert privacy.prepare({"input": code}, mode=mode)["input"] == code
    patch = "*** Begin Patch\n*** Update File: src/config.py\n@@\n+" + code.replace("\n", "\n+") + "\n*** End Patch"
    action = dict(type="custom_tool_call", name="apply_patch", call_id="edit", input=patch)
    assert privacy.inspect_tool(action, mode=mode) == patch
    assert privacy.prepare({"input": [action]}, mode=mode)["input"] == [action]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("cmd", QUERIES)
def test_passive_search_preserves_commands_at_both_boundaries(cmd, mode):
    code = "text(await tools.exec_command({cmd:" + json.dumps(cmd) + "}))"
    a = native("exec_command", cmd=cmd)
    b = tool_call(code, "search")
    assert privacy.inspect_tool(a, mode=mode) == {"cmd": cmd}
    assert privacy.inspect_tool(b, mode=mode) == code
    items = [a, result(a, "20 matches"), b, result(b, "4 matches"), message("Continue")]
    assert privacy.prepare({"input": items}, mode=mode)["input"] == items
    assert privacy.prepare({"input": cmd}, mode=mode)["input"] == cmd


@pytest.mark.parametrize("cmd", [
    "rg -n 'auth.json' .env", "rg -n '.env' src/.ssh", "rg -n '.env' ./.env.prod",
    "rg -n 'os.environ' tests/../.ssh", "rg -n 'auth.json' src; cat .env",
    "rg -n '.env' src && cat .ssh/id_ed25519", "rg -n '.env' src | cat .env",
    "rg -n '.env' src\ncat .env", 'rg -n "$(cat .env)" src',
    "git grep -n 'api_key' -- .ssh/id_ed25519", "rg -n 'password=private-fixture' src",
    "rg -n 'password: string-actual' src", "rg --files -g '.env' src",
    "rg --files --hidden -g '!.env*' -g '!.git' .ssh", "rg --pre 'cat .env' search src",
    "rg -n -f '.env' src", "git grep -f .env -- src", "Get-Content -LiteralPath .env",
    "rg -n 'session_id: number|password: private-fixture' src", "rg -n '.env' --files-with-matches .ssh",
    "rg 'process.env' src; printenv", "python -c \"print(open('auth.json').read())\"",
    "rg -n 'api_key=|password=fixture-only' src", "git grep -n 'password:fixture-only|session_id:' -- src",
    'rg -n "password:|api_key:fixture-only" src', "rg -n 'password: string|api_key: fixture-only' src",
    "rg -n 'api_key=|password=' .env", "git grep -n 'session_id:|password:' -- .ssh",
    "rg -n 'api_key=|password=' src; cat .env",
])
def test_project_search_does_not_allow_reading_private_operands(cmd):
    for item in [native("exec_command", cmd=cmd),
                 tool_call("text(await tools.exec_command({cmd:" + json.dumps(cmd) + "}))", "bad")]:
        with pytest.raises(privacy.PrivacyBlocked):
            privacy.inspect_tool(item, mode="off")
        with pytest.raises(privacy.PrivacyBlocked):
            privacy.prepare({"input": [item]}, mode="off")


@pytest.mark.parametrize("text", [
    "password: string;", "  password: str\n", "session_id=123456", 'token: "fake-secret-only-323"',
    'class Config:\n    password: Optional[str] = "fake-secret-only"',
    'def fn(\n    api_key: str = "fake-secret-only",\n):',
    'const password = "fake-secret-only";', 'const password = options.password || "fake-secret-only";',
    'config["password"] = "fake-secret-only"', "config['api_key'] = 'fake-secret-only'",
    "settings['session_id'] = 'fake-secret-only'", 'var password string = "fake-secret-only"',
    'const token: string = "fake-secret-only-182";', "const session_id = 41829;",
    'options["password"] ??= "fake-secret-only";', 'config["api_key"] = "fake-secret-only";',
    "password: Optional[str] = None", 'const password = options.password;\napi_key="fake-secret-only"',
    'const token = response.body.token + "fake-secret-only";',
])
def test_literal_values_and_context_free_labels_are_not_declarations(text):
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.prepare({"input": text}, mode="off")
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.inspect_tool(dict(type="custom_tool_call", name="apply_patch", input=text), mode="off")


@pytest.mark.parametrize("mode", MODES)
def test_search_and_nonempty_commentary_do_not_interrupt_the_active_session(boundary, monkeypatch, mode):
    local, _ = boundary
    monkeypatch.setattr(privacy_settings, "request_mode", lambda: mode)
    sent = []
    cmd = "rg -n 'session_id: number|password:|refresh_token=' src"
    code = "text(await tools.exec_command({cmd:" + json.dumps(cmd) + "}))"
    from io import BytesIO
    class Segments(BytesIO):
        def read1(self, n):
            return self.read(min(23, n))

    def open_stream(path, body, _key, **kw):
        sent.append(deepcopy(body))
        return Segments(tool_stream("search", code, commentary=True))

    monkeypatch.setattr(client, "open_stream", open_stream)
    reply = local.post("/v1/responses", json={"stream": True, "input": [message("Inspect the module")], "tools": CATALOG})
    data = events(reply.content)
    assert len(sent) == 1 and data[-1]["type"] == "response.completed"
    assert data[-1]["response"]["output"][-1]["input"] == code
    assert sum(e.get("item", {}).get("type") == "custom_tool_call" and e["type"].endswith(".done") for e in data) == 1


def test_session_field_reference_only_for_a_bound_empty_poll():
    start = 'const job = await tools.exec_command({cmd:"pytest", yield_time_ms:1000});\n'
    call = 'if (job.session_id) text(await tools.write_stdin({session_id:job.session_id,chars:""}));'
    code = start + call
    action = tool_call(code, "poll")
    assert privacy.inspect_tool(action, mode="off") == code
    assert privacy.prepare({"input": [action]}, mode="off")["input"] == [action]
    for invalid in [call, start + call.replace(":job.", ":other."), start + call.replace('""', '"pwd"'),
                    start + call.replace(":job.", ":client."), start + call.replace("write_stdin", "fixture"),
                    start.replace("exec_command", "other") + call, start + call + "session_id=123456",
                    start.replace("pytest", "cat .env") + call, start + call.replace('""', '"cat .env"')]:
        with pytest.raises(privacy.PrivacyBlocked):
            privacy.inspect_tool(tool_call(invalid, "invalid"), mode="off")


@pytest.mark.parametrize("args", [
    'session_id:job.session_id, chars:"", yield_time_ms:1_000, max_output_tokens:2400',
    "chars:'', max_output_tokens:128, session_id:job.session_id",
    'yield_time_ms:250, "session_id":job.session_id, chars:"",',
])
def test_bound_poll_keeps_optional_numeric_limits(args):
    code = ('const job = await tools.exec_command({cmd:"pytest", yield_time_ms:1000});\n'
            'if (job.session_id) text(await tools.write_stdin({' + args + '}));')
    action = tool_call(code, "poll")
    assert privacy.inspect_tool(action) == code
    assert privacy.prepare({"input": [action]})["input"] == [action]


@pytest.mark.parametrize("args", [
    "session_id:job.session_id, chars:'pwd', yield_time_ms:500",
    "session_id:other.session_id, chars:'', yield_time_ms:500",
    "session_id:job.session_id, chars:'', max_output_tokens:other",
    "session_id:job.session_id, chars:'', yield_time_ms:500, yield_time_ms:700",
    "session_id:job.session_id, chars:'', extra:true",
])
def test_bound_poll_never_accepts_unknown_references_fields_or_actions(args):
    code = ('const job = await tools.exec_command({cmd:"pytest", yield_time_ms:1000});\n'
            'if (job.session_id) text(await tools.write_stdin({' + args + '}));')
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.inspect_tool(tool_call(code, "poll"), mode="off")


@pytest.mark.parametrize("value", ["password: string;", "api_key: string;", "session_id: number;", "token: string | null;"])
def test_declaration_only_in_function_description(value):
    tool = dict(type="function", name="search", description="Arguments\n  " + value)
    assert privacy.prepare({"input": "Check", "tools": [tool]})["tools"] == [tool]
    bad = dict(tool, description=tool["description"] + ' // password="private-fixture"')
    with pytest.raises(privacy.PrivacyBlocked):
        privacy.prepare({"input": "Check", "tools": [bad]})


@pytest.mark.parametrize("marker", [
    "[REDACTED_ACCOUNT_2]", "[REDACTED_EMAIL_22]", "[REDACTED_ADDRESS_MORE]",
    "[REDACTED_API_KEY]", "[REDACTED_PRIVATE_TOOL_OUTPUT]", "[REDACTED_PRIVATE_SOURCE_LINE]",
])
def test_complete_redaction_markers_are_preserved_in_commands_and_history(marker):
    action = native("fixture", password=marker)
    assert privacy.inspect_tool(action) == {"password": marker}
    assert privacy.prepare({"input": [action]})["input"] == [action]
    patch = '+password = "' + marker + '"'
    assert privacy.inspect_tool({"type": "custom_tool_call", "name": "apply_patch", "input": patch}) == patch


@pytest.mark.parametrize("bad", [
    "[REDACTED_EMAIL_2]extra", "prefix[REDACTED_PRIVATE_TOOL_OUTPUT]", "[REDACTED_API_fixture_123]",
    "[REDACTED_PHONE_1234567890]", "[REDACTED_PRIVATE_TOOL_OUTPUT]\nfixture-only",
])
def test_markers_never_exempt_other_values(bad):
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.inspect_tool(native("fixture", password=bad), mode="off")


def patch_action(ext, text):
    patch = "*** Begin Patch\n*** Add File: src/fixture." + ext + "\n+" + text.replace("\n", "\n+") + "\n*** End Patch"
    return {"type": "custom_tool_call", "name": "apply_patch", "input": patch, "call_id": "patch"}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("ext", "code"), [
    ("go", "password := getPassword()"),
    ("go", "secretKey:=base64Encode(raw)"),
    ("js", "const password = getPassword();"),
    ("py", "password = options.password"),
    ("py", "self.password = config.password"),
    ("py", "connect(password=settings.password, api_key=options.api_key)"),
    ("py", "login(password=password)"),
    ("py", "if password == expected:"),
    ("ts", "if (password === expected) return true;"),
    ("ts", "function login(password: string, session_id: number) {}"),
    ("ts", "const params = { api_key: config.api_key };"),
    ("py", r'pattern = re.compile(r"password:\s*str")'),
])
def test_source_patch_has_references_but_no_literal_password(ext, code, mode):
    action = patch_action(ext, code)
    assert privacy.inspect_tool(action, mode=mode) == action["input"]
    assert privacy.prepare({"input": [action]}, mode=mode)["input"] == [action]


@pytest.mark.parametrize(("ext", "text"), [
    ("go", 'password := "fixture-only"'),
    ("go", 'password := getPassword("fixture-only")'),
    ("py", 'password = options.password or "fixture-only"'),
    ("py", 'connect(password=settings.password, api_key="fixture-only")'),
    ("py", 'login(password=privateValue)'),
    ("py", 'if password == "fixture-only":'),
    ("ts", 'const password = getPassword() || "fixture-only";'),
    ("ts", 'if (password === "fixture-only") return true;'),
    ("ts", 'function login(password: string = "fixture-only") {}'),
    ("py", 'pattern = re.compile(r"password:fixture-only")'),
    ("py", 'password = options.password\napi_key = "fixture-only"'),
    ("py", "access_token = seeminglyOrdinaryValue"),
    ("md", "password = options.password"),
    ("yaml", "password: string"),
])
def test_literal_or_ambiguous_source_in_patch_stays_blocked(ext, text):
    action = patch_action(ext, text)
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.inspect_tool(action, mode="off")
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.prepare({"input": [action]}, mode="off")


@pytest.mark.parametrize("snippet", [
    "connect(password=settings.password, api_key=options.api_key)",
    "login(password=password)",
    "if password == expected:",
    "if (password === expected) return true;",
    "const password = getPassword();",
    "password := getPassword()",
    "secretKey:=base64Encode(raw)",
    "function login(password: string, session_id: number) {}",
    r'pattern = re.compile(r"password:\s*str")',
])
def test_complete_inert_source_snippet_in_a_user_message(snippet):
    assert privacy.prepare({"input": snippet})["input"] == snippet
    history = [message(snippet)]
    assert privacy.prepare({"input": history})["input"] == history


@pytest.mark.parametrize("snippet", [
    "secretKey=plainReference",
    "api_key = settings.api_key",
    'login(password=privateValue)',
    'if password == "fixture-only":',
    'rg -n "password:|api_key:fixture-only" src',
    'const password = getPassword() || "fixture-only";',
    'connect(password=settings.password, api_key="fixture-only")',
    'const password = getPassword();\npassword = "fixture-only"',
])
def test_possible_literal_or_unrelated_assignment_in_a_user_message(snippet):
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$"):
        privacy.prepare({"input": snippet}, mode="off")


@pytest.mark.parametrize(("action", "rule"), [
    (native("fixture", password="fixture-only"), "structured_field"),
    (native("write_stdin", session_id="fixture-only"), "terminal_handle"),
    (native("fixture", row=dict(name="test", domain="example.test", value="fixture-only", httpOnly=True)),
     "browser_cookie"),
    (tool_call("password = 'fixture-only'", "bad"), "assignment"),
    (tool_call("session_id = 'fixture-only'", "bad"), "session_field"),
    (tool_call("config['password'] = 'fixture-only'", "bad"), "code_literal"),
    (tool_call("token=fixture-only-012345", "bad"), "opaque_value"),
    (tool_call("Authorization: Bearer fixture-only-012345", "bad"), "assignment"),
    (tool_call("Bearer fixture-only-012345", "bad"), "bearer"),
    (tool_call("https://example.test/image?sig=fixture-only", "bad"), "private_url"),
    (tool_call("验证码: 123456", "bad"), "verification_code"),
    (tool_call("-----BEGIN PRIVATE KEY-----", "bad"), "credential_format"),
])
def test_credential_denial_exposes_only_a_safe_rule(action, rule):
    with pytest.raises(privacy.PrivacyBlocked, match="^credential$") as exc:
        privacy.inspect_tool(action, mode="off")
    assert exc.value.rule == rule


def test_rule_survives_response_projection_without_argument_or_secret(caplog):
    content = "private_fixture_name: api_key = 'private_fixture_value'"
    output = projection(tool_stream("rejected", content), {"tools": CATALOG}, responses_stream=True)
    assert output[-1]["type"] == "response.failed"
    message = output[-1]["response"]["error"]["message"]
    assert "credential / assignment" in message
    assert "reason=credential rule=assignment" in caplog.text
    assert "private_fixture" not in caplog.text + json.dumps(output)
