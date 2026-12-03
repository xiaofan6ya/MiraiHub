"""Protocol projection and soft tool-call contract tests."""
import json
import unittest

from admin.platform.tabbit.core.client import UpstreamError

from admin.platform.tabbit.core.protocol import (
    messages_to_delta_prompt, messages_to_prompt, parse_tool_calls, translate_events,
)


class TabbitProtocolTests(unittest.TestCase):
    def test_prompt_keeps_system_history_and_tool_results(self):
        messages = [
            {"role": "system", "content": "Answer in Chinese."},
            {"role": "user", "content": "Calculate 2+2"},
            {"role": "assistant", "content": "I will calculate."},
            {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function",
             "function": {"name": "calculator", "arguments": "{\"expression\":\"2+2\"}"}}]},
            {"role": "tool", "tool_call_id": "call-1", "content": "4"},
        ]
        prompt = messages_to_prompt(messages, tools=[{"type": "function", "function": {
            "name": "calculator", "description": "Evaluate", "parameters": {"type": "object"}}}])
        for expected in ("Answer in Chinese.", "Calculate 2+2", "I will calculate.",
                         "calculator", "Tool Result call-1", "4", "<tool_call>"):
            self.assertIn(expected, prompt)

    def test_soft_tool_call_is_validated_against_declared_tools(self):
        tools = [{"type": "function", "function": {"name": "calculator", "parameters": {
            "type": "object", "properties": {"expression": {"type": "string"}}}}}]
        calls = parse_tool_calls('Before\n<tool_call>{"name":"calculator","arguments":{"expression":"2+2"}}</tool_call>\nAfter', tools)
        self.assertEqual(calls, [{"id": calls[0]["id"], "type": "function", "function": {
            "name": "calculator", "arguments": "{\"expression\": \"2+2\"}"}}])
        for bad in ('<tool_call>{bad}</tool_call>',
                    '<tool_call>{"name":"missing","arguments":{}}</tool_call>',
                    '<tool_call>{"name":"calculator","arguments":[]}</tool_call>'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_tool_calls(bad, tools)

    def test_text_stream_is_forwarded_and_emits_explicit_finish_and_usage(self):
        source = [
            {"event":"message_chunk","data":{"content":"Hello"}},
            {"event":"usage","data":{"prompt_tokens":7,"completion_tokens":1}},
            {"event":"finish","data":{}},
        ]
        events = list(translate_events(source, tools=[]))
        self.assertEqual(events[0], {"event":"message_chunk","data":{"content":"Hello"}})
        self.assertEqual(events[1]["event"], "usage")
        self.assertEqual(events[-1], {"event":"finish","data":{"finish_reason":"stop"}})

    def test_tool_completion_is_buffered_and_returned_as_standard_calls(self):
        raw = '<tool_call>{"name":"calculator","arguments":{"expression":"2+2"}}</tool_call>'
        source = [{"event":"message_chunk","data":{"content":raw[:25]}},
                  {"event":"message_chunk","data":{"content":raw[25:]}},
                  {"event":"finish","data":{}}]
        events = list(translate_events(source, tools=[{"type":"function","function":{
            "name":"calculator","parameters":{"type":"object"}}}]))
        self.assertEqual(events, [{"event":"tool_calls","data":{"tool_calls":[{
            "id": events[0]["data"]["tool_calls"][0]["id"], "type":"function",
            "function":{"name":"calculator","arguments":"{\"expression\": \"2+2\"}"}}]}},
            {"event":"finish","data":{"finish_reason":"tool_calls"}}])

    def test_incomplete_soft_tool_call_is_an_error_not_successful_text(self):
        with self.assertRaises(UpstreamError):
            list(translate_events([{"event": "message_chunk", "data": {"content": "<tool_call>{"}},
                                   {"event": "finish", "data": {}}], tools=self.tools()))

    @staticmethod
    def tools():
        return [{"type": "function", "function": {"name": "calculator", "description": "Evaluate",
                "parameters": {"type": "object", "properties": {"expression": {"type": "string"}},
                               "required": ["expression"]}}}]

    def test_prompt_keeps_developer_text_parts_and_history_verbatim(self):
        long_text = "complete history " * 1000
        prompt = messages_to_prompt([
            {"role": "system", "content": "system rule"},
            {"role": "developer", "content": "developer rule"},
            {"role": "assistant", "content": long_text},
            {"role": "user", "content": [{"type": "text", "text": "part one"},
                                          {"type": "text", "text": "part two"}]},
        ])
        for text in ("system rule", "developer rule", long_text, "part one", "part two"):
            self.assertIn(text, prompt)

    def test_prompt_explicitly_rejects_images_and_non_text_parts(self):
        for role in ("user", "system", "developer", "assistant", "tool"):
            for part in ({"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}},
                         {"type": "input_image", "image_url": "data:image/png;base64,AA"},
                         {"type": "audio", "data": "AA"}):
                with self.subTest(role=role, part=part), self.assertRaises(ValueError):
                    messages_to_prompt([{"role": role, "content": [part]}])

    def test_tool_choice_is_explicit_and_invalid_choice_is_rejected(self):
        messages = [{"role": "user", "content": "calculate"}]
        for choice in ("auto", "required", "none", {"type": "function", "function": {"name": "calculator"}}):
            prompt = messages_to_prompt(messages, tools=self.tools(), tool_choice=choice)
            self.assertIn("emulated", prompt.lower())
            self.assertIn("calculator" if isinstance(choice, dict) else choice, prompt)
        for choice, tools in (("required", []), ("invalid", self.tools()),
                              ({"type": "function", "function": {"name": "missing"}}, self.tools())):
            with self.subTest(choice=choice), self.assertRaises(ValueError):
                messages_to_prompt(messages, tools=tools, tool_choice=choice)

    def test_invalid_tool_declarations_and_history_are_rejected(self):
        for tools in ([{"type": "custom", "name": "x"}], [{"type": "function", "function": {}}],
                      self.tools() + self.tools(), "calculator"):
            with self.subTest(tools=tools), self.assertRaises(ValueError):
                messages_to_prompt([{"role": "user", "content": "hi"}], tools=tools)
        for arguments in ("[]", "not json", {"expression": float("nan")}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                messages_to_prompt([{"role": "assistant", "tool_calls": [{"id": "x", "type": "function",
                    "function": {"name": "calculator", "arguments": arguments}}]}])

    def test_no_tools_leaves_tool_xml_as_ordinary_text(self):
        raw = "Discuss <tool_call>{ and </tool_call> literally."
        self.assertEqual(parse_tool_calls(raw, None), [])
        self.assertEqual(list(translate_events([
            {"event": "message_chunk", "data": {"content": raw}}, {"event": "finish", "data": {}}
        ])), [{"event": "message_chunk", "data": {"content": raw}},
              {"event": "finish", "data": {"finish_reason": "stop"}}])

    def test_parser_validates_every_parallel_call_and_tag(self):
        good = '<tool_call>{"name":"calculator","arguments":{"expression":"2+2"}}</tool_call>'
        calls = parse_tool_calls(good + "\n" + good, self.tools())
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0]["id"], calls[1]["id"])
        for raw in (good + "</tool_call>", "</tool_call>" + good, good + "<tool_call>",
                    "<tool_call>" + good + "</tool_call>",
                    good + '<tool_call>{"name":"missing","arguments":{}}</tool_call>',
                    good + '<tool_call>{"name":"calculator","arguments":null}</tool_call>',
                    good + '<tool_call>{"name":"calculator","arguments":"{}"}</tool_call>',
                    good + '<tool_call>{"name":"calculator","arguments":{"x":NaN}}</tool_call>',
                    good + '<tool_call>{"name":"calculator","arguments":{"x":1,"x":2}}</tool_call>',
                    '<tool_call attr="x">{"name":"calculator","arguments":{}}</tool_call>'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_tool_calls(raw, self.tools())

    def test_parser_handles_tag_text_inside_json_strings(self):
        expression = 'literal </tool_call> and <tool_call> with "quotes"'
        raw = "<tool_call>" + json.dumps({"name": "calculator", "arguments": {"expression": expression}}) + "</tool_call>"
        self.assertEqual(json.loads(parse_tool_calls(raw, self.tools())[0]["function"]["arguments"]),
                         {"expression": expression})

    def test_text_and_reasoning_are_streamed_without_eager_source_consumption(self):
        consumed = []
        def source():
            consumed.append("first")
            yield {"event": "message_chunk", "data": {"content": "A", "reasoning_content": "think"}}
            consumed.append("second")
            yield {"event": "finish", "data": {}}
        stream = translate_events(source())
        self.assertEqual(next(stream), {"event": "message_chunk", "data": {"content": "A", "reasoning_content": "think"}})
        self.assertEqual(consumed, ["first"])
        self.assertEqual(next(stream)["data"]["finish_reason"], "stop")

    def test_tool_text_waits_for_finish_but_reasoning_and_usage_do_not(self):
        consumed = []
        def source():
            yield {"event": "message_chunk", "data": {"content": "buffer me", "reasoning_content": "thinking"}}
            consumed.append("usage")
            yield {"event": "usage", "data": {"input_tokens": 9, "output_tokens": 2, "custom": {"cached": 3}}}
            consumed.append("finish")
            yield {"event": "finish", "data": {}}
        stream = translate_events(source(), tools=self.tools())
        self.assertEqual(next(stream), {"event": "message_chunk", "data": {"reasoning_content": "thinking"}})
        self.assertEqual(consumed, [])
        usage = next(stream)
        self.assertEqual(usage["data"], {"input_tokens": 9, "output_tokens": 2, "custom": {"cached": 3}})
        self.assertEqual(consumed, ["usage"])
        self.assertEqual(next(stream), {"event": "message_chunk", "data": {"content": "buffer me"}})
        self.assertEqual(consumed, ["usage", "finish"])
        self.assertEqual(next(stream)["data"]["finish_reason"], "stop")

    def test_mixed_tool_output_preserves_surrounding_prose(self):
        raw = 'Before\n<tool_call>{"name":"calculator","arguments":{"expression":"2+2"}}</tool_call>\nAfter'
        events = list(translate_events([{"event": "message_chunk", "data": {"content": raw}},
                                       {"event": "finish", "data": {}}], tools=self.tools()))
        self.assertEqual(events[0], {"event": "message_chunk", "data": {"content": "Before\n\nAfter"}})
        self.assertEqual(events[1]["event"], "tool_calls")
        self.assertEqual(events[-1]["data"]["finish_reason"], "tool_calls")

    def test_tool_choice_required_named_and_none_are_enforced(self):
        plain = [{"event": "message_chunk", "data": {"content": "not a call"}}, {"event": "finish", "data": {}}]
        with self.assertRaises(UpstreamError):
            list(translate_events(plain, tools=self.tools(), tool_choice="required"))
        other = {"type": "function", "function": {"name": "other", "parameters": {"type": "object"}}}
        raw = '<tool_call>{"name":"other","arguments":{}}</tool_call>'
        with self.assertRaises(UpstreamError):
            list(translate_events([{"event": "message_chunk", "data": {"content": raw}},
                                   {"event": "finish", "data": {}}], tools=self.tools() + [other],
                                  tool_choice={"type": "function", "function": {"name": "calculator"}}))
        events = list(translate_events(plain, tools=self.tools(), tool_choice="none"))
        self.assertEqual(events[-1]["data"]["finish_reason"], "stop")
        self.assertFalse(any(event["event"] == "tool_calls" for event in events))

    def test_truncation_invalid_events_and_upstream_errors_never_emit_success(self):
        for source in ([], [{"event": "message_chunk", "data": {"content": "partial"}}],
                       [{"event": "error", "data": {"message": "failure"}}],
                       [{"event": "message_chunk", "data": {"content": 123}}],
                       [{"event": "finish", "data": {"finish_reason": "length"}}],
                       [{"event": "finish", "data": {"error": "failure"}}],
                       [{"event": "unexpected", "data": {}}]):
            for tools in (None, self.tools()):
                events = []
                with self.subTest(source=source, tools=bool(tools)), self.assertRaises(UpstreamError):
                    for event in translate_events(source, tools=tools):
                        events.append(event)
                self.assertFalse(any(event["event"] == "finish" for event in events))

    def test_upstream_exception_and_cancellation_are_not_changed_to_success(self):
        failure = UpstreamError("test_failure", "fixture failure", 429, kind="rate_limit")
        def source():
            yield {"event": "message_chunk", "data": {"content": "partial"}}
            raise failure
        with self.assertRaises(UpstreamError) as caught:
            list(translate_events(source(), tools=self.tools()))
        self.assertIs(caught.exception, failure)
        def broken():
            yield {"event": "message_chunk", "data": {"content": "partial"}}
            raise OSError("transport failed")
        with self.assertRaises(UpstreamError):
            list(translate_events(broken()))
        def cancelled():
            raise GeneratorExit()
            yield
        with self.assertRaises(GeneratorExit):
            list(translate_events(cancelled()))

    def test_two_real_protocol_rounds_preserve_tool_call_and_result(self):
        messages = [{"role": "system", "content": "Answer after using calculator."},
                    {"role": "user", "content": "Calculate 2+2"}]
        first_prompt = messages_to_prompt(messages, tools=self.tools(), tool_choice="required")
        self.assertIn("Calculate 2+2", first_prompt)
        raw = '<tool_call>{"name":"calculator","arguments":{"expression":"2+2"}}</tool_call>'
        first = list(translate_events([{"event": "message_chunk", "data": {"content": raw[:20]}},
                                       {"event": "message_chunk", "data": {"content": raw[20:]}},
                                       {"event": "finish", "data": {}}], tools=self.tools(), tool_choice="required"))
        calls = first[0]["data"]["tool_calls"]
        arguments = json.loads(calls[0]["function"]["arguments"])
        self.assertEqual(arguments, {"expression": "2+2"})
        tool_result = str(sum(int(term) for term in arguments["expression"].split("+")))
        messages += [{"role": "assistant", "content": None, "tool_calls": calls},
                     {"role": "tool", "tool_call_id": calls[0]["id"], "content": tool_result}]
        second_prompt = messages_to_prompt(messages, tools=self.tools())
        for expected in ("Answer after using calculator.", "Calculate 2+2", calls[0]["id"],
                         "calculator", "2+2", "Tool Result " + calls[0]["id"], tool_result):
            self.assertIn(expected, second_prompt)
        second = list(translate_events([{"event": "message_chunk", "data": {"content": "The result is 4."}},
                                        {"event": "usage", "data": {"prompt_tokens": 20, "completion_tokens": 5}},
                                        {"event": "finish", "data": {}}], tools=self.tools()))
        self.assertEqual(second[-1]["data"]["finish_reason"], "stop")
        self.assertEqual(second[1]["data"]["content"], "The result is 4.")

    def test_invalid_parallel_call_does_not_leak_partial_calls_or_text(self):
        raw = ('prefix <tool_call>{"name":"calculator","arguments":{"expression":"2+2"}}</tool_call>'
               '<tool_call>{"name":"undeclared","arguments":{}}</tool_call>')
        emitted = []
        with self.assertRaises(UpstreamError):
            for event in translate_events([{"event": "message_chunk", "data": {"content": raw}},
                                           {"event": "finish", "data": {}}], tools=self.tools()):
                emitted.append(event)
        self.assertEqual(emitted, [])

    def test_no_usage_is_invented_when_upstream_omits_it(self):
        events = list(translate_events([{"event": "message_chunk", "data": {"content": "hi"}},
                                       {"event": "finish", "data": {}}]))
        self.assertEqual([event["event"] for event in events], ["message_chunk", "finish"])

    def test_source_is_closed_after_finish_and_consumer_cancellation(self):
        for cancel in (True, False):
            closed = []
            def source():
                try:
                    yield {"event": "message_chunk", "data": {"content": "first"}}
                    yield {"event": "finish", "data": {}}
                finally:
                    closed.append(True)
            stream = translate_events(source())
            self.assertEqual(next(stream)["data"]["content"], "first")
            if cancel:
                stream.close()
            else:
                list(stream)
            self.assertEqual(closed, [True])

    def test_named_tools_can_use_choice_keyword_names(self):
        for name in ("none", "auto", "required"):
            tools = [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}]
            choice = {"type": "function", "function": {"name": name}}
            raw = "<tool_call>" + json.dumps({"name": name, "arguments": {}}) + "</tool_call>"
            source = [{"event": "message_chunk", "data": {"content": raw}}, {"event": "finish", "data": {}}]
            with self.subTest(name=name):
                events = list(translate_events(source, tools=tools, tool_choice=choice))
                self.assertEqual(events[-1]["data"]["finish_reason"], "tool_calls")
                self.assertEqual(events[0]["data"]["tool_calls"][0]["function"]["name"], name)
                with self.assertRaises(UpstreamError):
                    list(translate_events([{"event": "finish", "data": {}}], tools=tools, tool_choice=choice))
                self.assertIn("You must call only " + name, messages_to_prompt(
                    [{"role": "user", "content": "call"}], tools=tools, tool_choice=choice))

    def test_malformed_message_roles_raise_request_validation_errors(self):
        for role in ([], {}, None, 123, "function"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                messages_to_prompt([{"role": role, "content": "hello"}])


    def test_delta_prompt_omits_old_turns_for_persistent_room(self):
        messages=[
            {"role":"system","content":"Stay concise."},
            {"role":"user","content":"old question"},
            {"role":"assistant","content":"old answer"},
            {"role":"user","content":"new question"},
        ]
        prompt=messages_to_delta_prompt(messages,tools=[])
        self.assertIn("Stay concise.",prompt)
        self.assertIn("new question",prompt)
        self.assertNotIn("old question",prompt)
        self.assertNotIn("old answer",prompt)

    def test_delta_prompt_keeps_tool_results_after_last_assistant(self):
        messages=[
            {"role":"user","content":"calculate"},
            {"role":"assistant","tool_calls":[{"id":"call-1","type":"function","function":{
                "name":"calc","arguments":"{}"}}]},
            {"role":"tool","tool_call_id":"call-1","content":"42"},
        ]
        prompt=messages_to_delta_prompt(messages,tools=[{"type":"function","function":{
            "name":"calc","parameters":{"type":"object"}}}])
        self.assertIn("Tool Result call-1",prompt)
        self.assertIn("42",prompt)
        self.assertNotIn("calculate",prompt)

    def test_delta_preserves_parallel_call_mapping_when_results_arrive_reversed(self):
        calls = [{"id": "call-" + name, "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": name})}}
            for name in ("alpha", "beta")]
        messages = [
            {"role": "user", "content": "old read request"},
            {"role": "assistant", "content": None, "tool_calls": calls},
            {"role": "tool", "tool_call_id": "call-beta", "content": "result B"},
            {"role": "tool", "tool_call_id": "call-alpha", "content": "result A"},
        ]
        prompt = messages_to_delta_prompt(messages, tools=[{"type": "function", "function": {
            "name": "read_file", "parameters": {"type": "object"}}}])
        self.assertIn("[Assistant Tool Call call-alpha]", prompt)
        self.assertIn("[Assistant Tool Call call-beta]", prompt)
        self.assertIn('"path": "alpha"', prompt)
        self.assertIn('"path": "beta"', prompt)
        self.assertIn("[Tool Result call-beta]", prompt)
        self.assertIn("[Tool Result call-alpha]", prompt)
        self.assertNotIn("old read request", prompt)


if __name__ == "__main__":
    unittest.main()
