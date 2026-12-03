"""HTTP regression: real auth/DB/selection/bridges with only Tabbit HTTP mocked."""
import base64
import json
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from admin import pool
from admin.db import Base
from admin.models import Account, ApiKey, ModelConfig, UsageLog
from admin.security import hash_key
from admin.platform.tabbit import gateway
from admin.platform.tabbit.core import client


class TabbitHTTPTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", poolclass=StaticPool,
                                    connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.calls, self.rooms, self.mode = [], [], "ok"
        self.uid = "http-" + self._testMethodName
        claims = base64.urlsafe_b64encode(json.dumps({
            "id": self.uid, "exp": int(time.time()) + 3600,
        }).encode()).decode().rstrip("=")
        creds = client.parse_credentials("header." + claims + ".synthetic")
        self.model = {"id": "model-a", "name": "Model A", "upstream_id": "Model A"}
        other = {"id": "model-b", "name": "Model B", "upstream_id": "Model B"}
        self.key = "sk-tabbit-test-" + self._testMethodName
        with self.sessions() as db:
            first = Account(platform="tabbit", domain="cn", uid=self.uid,
                            auth_json=json.dumps({**creds, "models": [self.model]}))
            second = Account(platform="tabbit", domain="cn", uid="other-" + self.uid,
                             auth_json=json.dumps({**creds, "models": [other]}))
            db.add_all([first, second])
            db.flush()
            key = ApiKey(key_hash=hash_key(self.key), status="active", unlimited=1,
                         account_id=first.id, platform="tabbit")
            db.add(key)
            for model in (self.model, other):
                db.add(ModelConfig(platform="tabbit", model_id=model["id"], enabled=1,
                                   level="system", credit_multiplier=0,
                                   upstream_metadata=json.dumps(model)))
            db.commit()
            self.account_id, self.key_id = first.id, key.id
        self.addCleanup(self.engine.dispose)
        self.db_patch = patch.object(gateway, "SessionLocal", self.sessions)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.http_patch = patch.object(client, "_http_client", side_effect=lambda:
            httpx.Client(transport=httpx.MockTransport(self.serve)))
        self.http_patch.start()
        self.addCleanup(self.http_patch.stop)
        app = FastAPI()
        @app.api_route("/v1/{path:path}", methods=["GET", "POST"])
        async def route(request: Request, path: str):
            return await gateway.dispatch(request, "/v1/" + path)
        self.http = TestClient(app)
        self.addCleanup(self.http.close)
        self.headers = {"Authorization": "Bearer " + self.key}

    def serve(self, request):
        self.calls.append(request.url.path)
        if request.url.path == "/panel/session":
            sid = "room-" + str(len(self.rooms))
            self.rooms.append(sid)
            return httpx.Response(200, json={"chat_session_id": sid})
        if request.url.path.startswith("/session/"):
            return httpx.Response(200, text="ok")
        if request.url.path == "/api/v1/chat/completion":
            if self.mode == "auth_error":
                return httpx.Response(401, text="private upstream body")
            text = 'event: message_chunk\ndata: {"content":"Hello"}\n\n'
            if self.mode != "truncated":
                text += 'event: finish\ndata: {}\n\n'
            return httpx.Response(200, text=text)
        raise AssertionError("Unexpected upstream request: " + request.url.path)

    def test_models_requires_key_and_filters_bound_account_without_upstream(self):
        missing = self.http.get("/v1/models")
        self.assertEqual(missing.status_code, 401)
        result = self.http.get("/v1/models", headers=self.headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([m["id"] for m in result.json()["data"]], ["model-a"])
        self.assertEqual(self.calls, [])

    def test_three_protocols_complete_and_release_account(self):
        requests = [
            ("/v1/chat/completions", {"messages": [{"role": "user", "content": "Hi"}]}),
            ("/v1/messages", {"messages": [{"role": "user", "content": "Hi"}], "max_tokens": 30}),
            ("/v1/responses", {"input": "Hi"}),
        ]
        for path, body in requests:
            with self.subTest(path=path):
                response = self.http.post(path, headers=self.headers,
                    json={"model": "model-a", "stream": False, **body})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("Hello", response.text)
                self.assertEqual(pool.POOL.inflight.count(self.uid), 0)
        with self.sessions() as db:
            logs = db.query(UsageLog).filter_by(platform="tabbit").all()
            self.assertEqual(len(logs), 3)
            self.assertTrue(all(row.account_id == self.account_id for row in logs))
        sticky = gateway.session_scope({"id": self.key_id},
            {"messages": [{"role": "user", "content": "Hi"}]})["conversation_id"]
        self.assertEqual(pool.POOL.sticky.resolve(sticky, {self.uid}), self.uid)
        self.assertEqual(len(self.rooms), 1)

    def test_bound_key_cannot_chat_with_other_accounts_model(self):
        response = self.http.post("/v1/chat/completions", headers=self.headers,
            json={"model": "model-b", "messages": [{"role": "user", "content": "Hi"}]})
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(self.calls, [])

    def test_stream_truncation_emits_error_and_releases_account(self):
        self.mode = "truncated"
        response = self.http.post("/v1/chat/completions", headers=self.headers,
            json={"model": "model-a", "stream": True,
                  "messages": [{"role": "user", "content": "Hi"}]})
        self.assertIn("truncated_stream", response.text)
        self.assertNotIn("[DONE]", response.text)
        self.assertEqual(pool.POOL.inflight.count(self.uid), 0)

    def test_upstream_auth_error_is_reported_without_private_body(self):
        self.mode = "auth_error"
        response = self.http.post("/v1/chat/completions", headers=self.headers,
            json={"model": "model-a", "messages": [{"role": "user", "content": "Hi"}]})
        self.assertEqual(response.status_code, 401, response.text)
        self.assertNotIn("private upstream body", response.text)
        self.assertEqual(pool.POOL.inflight.count(self.uid), 0)


if __name__ == "__main__":
    unittest.main()
