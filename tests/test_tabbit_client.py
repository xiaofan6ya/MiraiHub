"""Tabbit upstream contract tests; no account or external network required."""
import base64
import json
import time
import unittest
from unittest.mock import patch

import httpx

from admin.platform.tabbit.core import client


def token(uid="user-1", expiry=None):
    payload = {"id": uid, "exp": expiry or int(time.time()) + 3600}
    part = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return "header." + part + ".signature"


class TabbitClientTests(unittest.TestCase):
    def test_credentials_preserve_session_cookie_and_stable_device(self):
        raw = token()
        first = client.parse_credentials(raw + "|session-secret|device-1")
        self.assertEqual((first["user_id"], first["next_auth"], first["device_id"]),
                         ("user-1", "session-secret", "device-1"))
        self.assertEqual(client.parse_credentials(raw)["device_id"],
                         client.parse_credentials(raw)["device_id"])
        with self.assertRaises(ValueError):
            client.parse_credentials("not-a-jwt")
        with self.assertRaises(ValueError):
            client.parse_credentials(token(expiry=1))

    def test_models_use_account_credentials_and_filter_unavailable(self):
        credential = client.parse_credentials(token() + "|next-secret|device-1")
        def serve(req):
            self.assertEqual(req.url.path, "/proxy/v1/model_config/models")
            self.assertIn("next-auth.session-token=next-secret", req.headers["cookie"])
            self.assertIn("device_id=device-1", req.headers["x-chrome-id-consistency-request"])
            return httpx.Response(200, json={"models": [
                {"display_name": "DeepSeek-V4-Flash"},
                {"display_name": "Locked", "enabled": False},
                {"display_name": "Kimi-K3", "is_pro": True},
            ]})
        with patch.object(client, "_http_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(serve))):
            models = client.fetch_models(credential)
        self.assertEqual([m["id"] for m in models], ["deepseek-v4-flash"])
        self.assertEqual(models[0]["upstream_id"], "DeepSeek-V4-Flash")

    def test_invalid_models_response_is_not_an_empty_success(self):
        for response in [httpx.Response(401, text="login required"), httpx.Response(200, json={"error": "denied"})]:
            with self.subTest(status=response.status_code):
                with patch.object(client, "_http_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(lambda req: response))):
                    with self.assertRaises(client.UpstreamError):
                        client.fetch_models(client.parse_credentials(token()))

    def test_stream_reuses_same_session_and_isolates_conversation_and_account(self):
        sessions, chats = [], []
        def serve(req):
            if req.url.path == "/panel/session":
                sid = "session-" + str(len(sessions) + 1)
                sessions.append(sid)
                return httpx.Response(200, json={"chat_session_id": sid})
            if req.url.path.startswith("/session/"):
                return httpx.Response(200, text="rsc")
            if req.url.path == "/api/v1/chat/completion":
                payload = json.loads(req.content)
                chats.append(payload)
                self.assertFalse(payload["agent_mode"])
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=
                    'event: message_chunk\ndata: {"reasoning_content":"think"}\n\n'
                    'event: message_chunk\ndata: {"content":"Hello"}\n\n'
                    'event: finish\ndata: {"usage":{"prompt_tokens":12,"completion_tokens":2}}\n\n')
            raise AssertionError(str(req.url))
        with patch.object(client, "_http_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(serve))):
            first = client.parse_credentials(token("stream-user"))
            for creds, key in [(first,"conversation-1"), (first,"conversation-1"),
                               (first,"conversation-2"), (client.parse_credentials(token("other-user")),"conversation-1")]:
                events = list(client.iter_chat(creds, model="DeepSeek-V4-Flash", content="hi", session_key=key))
                self.assertEqual(events[-1]["event"], "finish")
                self.assertEqual(events[0]["data"]["reasoning_content"], "think")
                self.assertEqual(events[1]["data"]["content"], "Hello")
        self.assertEqual(len(sessions), 3)
        self.assertEqual(chats[0]["chat_session_id"], chats[1]["chat_session_id"])
        self.assertNotEqual(chats[0]["chat_session_id"], chats[2]["chat_session_id"])
        self.assertNotEqual(chats[0]["chat_session_id"], chats[3]["chat_session_id"])

    def test_error_or_truncated_sse_does_not_finish_successfully(self):
        for suffix in ['event: error\ndata: {"code":401,"message":"expired"}\n\n', '']:
            with self.subTest(suffix=suffix):
                def serve(req):
                    if req.url.path == "/panel/session":
                        return httpx.Response(200, json={"chat_session_id":"error-session"})
                    if req.url.path.startswith("/session/"):
                        return httpx.Response(200, text="ok")
                    return httpx.Response(200, text='event: message_chunk\ndata: {"content":"partial"}\n\n' + suffix)
                with patch.object(client, "_http_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(serve))):
                    with self.assertRaises(client.UpstreamError):
                        list(client.iter_chat(client.parse_credentials(token()), model="m", content="hi", session_key="error-"+suffix))


    def test_protocol_consumption_keeps_completed_room_for_next_request(self):
        from admin.platform.tabbit.core.protocol import translate_events
        created=[]
        def serve(req):
            if req.url.path=="/panel/session":
                created.append("x")
                return httpx.Response(200,json={"chat_session_id":"complete-room"})
            if req.url.path.startswith("/session/"):
                return httpx.Response(200,text="ok")
            return httpx.Response(200,text='event: message_chunk\ndata: {"content":"ok"}\n\nevent: finish\ndata: {}\n\n')
        with patch.object(client,"_http_client",side_effect=lambda:httpx.Client(transport=httpx.MockTransport(serve))):
            for _ in range(2):
                list(translate_events(client.iter_chat(client.parse_credentials(token("completed-room-user")),
                    model="m",content="hello",session_key="same")))
        self.assertEqual(len(created),1)

    def test_cancellation_closes_response_and_releases_room(self):
        closed=[]
        class Stream(httpx.SyncByteStream):
            def __iter__(self):
                yield b'event: message_chunk\ndata: {"content":"part"}\n\n'
                yield b'event: finish\ndata: {}\n\n'
            def close(self): closed.append(True)
        def serve(req):
            if req.url.path=="/panel/session": return httpx.Response(200,json={"chat_session_id":"cancel-room"})
            if req.url.path.startswith("/session/"): return httpx.Response(200,text="ok")
            return httpx.Response(200,stream=Stream())
        with patch.object(client,"_http_client",side_effect=lambda:httpx.Client(transport=httpx.MockTransport(serve))):
            source=client.iter_chat(client.parse_credentials(token("cancel-user")),model="m",content="hi",session_key="cancel")
            next(source);source.close()
            self.assertTrue(closed)
            events=list(client.iter_chat(client.parse_credentials(token("cancel-user")),model="m",content="hi",session_key="cancel"))
            self.assertEqual(events[-1]["event"],"finish")


    def test_new_room_gets_full_history_then_existing_gets_delta(self):
        sent=[]
        def serve(req):
            if req.url.path=="/panel/session": return httpx.Response(200,json={"chat_session_id":"delta-room"})
            if req.url.path.startswith("/session/"): return httpx.Response(200,text="ok")
            sent.append(json.loads(req.content)["content"])
            return httpx.Response(200,text='event: message_chunk\ndata: {"content":"ok"}\n\nevent: finish\ndata: {}\n\n')
        with patch.object(client,"_http_client",side_effect=lambda:httpx.Client(transport=httpx.MockTransport(serve))):
            creds=client.parse_credentials(token("delta-user"))
            list(client.iter_chat(creds,model="m",content="FULL HISTORY",session_key="delta",content_if_existing="ONLY NEW TURN"))
            list(client.iter_chat(creds,model="m",content="FULL HISTORY",session_key="delta",content_if_existing="ONLY NEW TURN"))
        self.assertEqual(sent,["FULL HISTORY","ONLY NEW TURN"])

if __name__ == "__main__":
    unittest.main()
