"""Tabbit normalized gateway response contract tests."""
import unittest
from admin.platform.tabbit.gateway import chat_event_chunks, completion_from_events, session_scope
from admin import pool


class TabbitGatewayTests(unittest.TestCase):
    def test_chat_chunks_keep_usage_and_explicit_finish(self):
        events = [
            {"event":"message_chunk","data":{"content":"Hello"}},
            {"event":"usage","data":{"prompt_tokens":8,"completion_tokens":1,"total_tokens":9}},
            {"event":"finish","data":{"finish_reason":"stop"}},
        ]
        chunks = list(chat_event_chunks(events, completion_id="cmpl-1", model="tabbit/model", include_usage=True))
        self.assertEqual(chunks[1]["choices"][0]["delta"]["content"], "Hello")
        self.assertEqual(chunks[-2]["usage"], {"prompt_tokens":8,"completion_tokens":1,"total_tokens":9})
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")

    def test_tool_call_finish_reason_is_preserved_in_chat_response(self):
        call = {"id":"call-1","type":"function","function":{"name":"calculator","arguments":"{\"x\": 1}"}}
        event = {"event":"tool_calls","data":{"tool_calls":[call]}}
        response = completion_from_events([event,{"event":"finish","data":{"finish_reason":"tool_calls"}}],
                                          completion_id="cmpl-2", model="tabbit/model")
        self.assertEqual(response["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(response["choices"][0]["message"]["tool_calls"], [call])
        self.assertNotIn("usage", response)

    def test_nonstream_text_uses_actual_upstream_usage_only(self):
        response = completion_from_events([
            {"event":"message_chunk","data":{"content":"answer"}},
            {"event":"usage","data":{"input_tokens":5,"output_tokens":2}},
            {"event":"finish","data":{"finish_reason":"stop"}},
        ], completion_id="cmpl-3", model="tabbit/model")
        self.assertEqual(response["choices"][0]["message"]["content"], "answer")
        self.assertEqual(response["usage"], {"prompt_tokens":5,"completion_tokens":2,"total_tokens":7})

    def test_chunked_tool_arguments_are_not_lost(self):
        call={"id":"call-9","type":"function","function":{"name":"calc","arguments":"{\"x\":1}"}}
        chunks=list(chat_event_chunks([{"event":"tool_calls","data":{"tool_calls":[call]}},
            {"event":"finish","data":{"finish_reason":"tool_calls"}}],completion_id="cmpl-4",model="m"))
        deltas=[c["choices"][0]["delta"] for c in chunks if c.get("choices") and c["choices"][0]["delta"].get("tool_calls")]
        self.assertEqual(deltas[0]["tool_calls"][0]["function"]["arguments"],"{\"x\":1}")


    def test_session_scope_cannot_be_overridden_by_metadata_and_is_key_isolated(self):
        body={"metadata":{"conversation_id":"shared-conversation"},"conversation_id":"shared-conversation",
              "messages":[{"role":"user","content":"same prompt"}]}
        first=pool.stable_session_id("tabbit",1,session_scope({"id":101},body),size=32)
        second=pool.stable_session_id("tabbit",1,session_scope({"id":202},body),size=32)
        self.assertNotEqual(first,second)
        self.assertNotIn("metadata",session_scope({"id":101},body))
        self.assertEqual(first,pool.stable_session_id("tabbit",1,session_scope({"id":101},body),size=32))

    def test_session_scope_fallback_separates_coarse_user_conversations(self):
        first={"metadata":{"user_id":"coarse-review-user"},"messages":[{"role":"user","content":"first conversation"}]}
        second={"metadata":{"user_id":"coarse-review-user"},"messages":[{"role":"user","content":"second conversation"}]}
        one=pool.stable_session_id("tabbit",1,session_scope({"id":7},first),size=32)
        two=pool.stable_session_id("tabbit",1,session_scope({"id":7},second),size=32)
        self.assertNotEqual(one,two)
        self.assertNotEqual(one,pool.stable_session_id("tabbit",1,session_scope({"id":7},first),size=32)[::-1])

if __name__ == "__main__":
    unittest.main()
