import json
import unittest
from unittest.mock import patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from admin.db import Base
from admin.models import Account, ApiKey, ModelConfig
from admin.platform.tabbit.core import client
from admin.platform.tabbit.services import accounts
from admin.platform.tabbit.platform_gateway import TabbitGateway
from admin.platform.gateway import Gateway, AccountOps, ClientProbe
import base64
import time


def token(uid="user-1", expiry=None):
    payload = {"id": uid, "exp": expiry or int(time.time()) + 3600}
    part = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return "header." + part + ".signature"

MODELS=[{"id":"deepseek-v4-flash","name":"DeepSeek-V4-Flash","upstream_id":"DeepSeek-V4-Flash"}]

class TabbitAccountTests(unittest.TestCase):
    def setUp(self):
        self.engine=create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db=sessionmaker(bind=self.engine,expire_on_commit=False)()
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)

    def test_import_verifies_before_updating_and_is_idempotent(self):
        with patch.object(client,"fetch_models",return_value=MODELS):
            first,created=accounts.import_record(self.db,{"token":token(),"name":"Demo"})
            self.assertTrue(created)
            again,created=accounts.import_record(self.db,{"token":token(),"name":"Demo 2"})
            self.assertFalse(created)
            self.assertEqual(first.id,again.id)
        saved=first.auth_json
        with patch.object(client,"fetch_models",side_effect=client.UpstreamError("auth","bad",401)):
            with self.assertRaises(client.UpstreamError):
                accounts.import_record(self.db,{"token":token()+"|bad"})
        self.assertEqual(first.auth_json,saved)
        self.assertEqual(self.db.query(Account).count(),1)

    def test_list_does_not_disclose_secrets_and_catalog_preserves_disabled(self):
        with patch.object(client,"fetch_models",return_value=MODELS):
            account,_=accounts.import_record(self.db,{"token":token()+"|secret-cookie|device"})
            row=self.db.query(ModelConfig).filter_by(platform="tabbit").one()
            row.enabled=0
            row.credit_multiplier=3
            self.db.commit()
            accounts.import_record(self.db,{"token":token()+"|secret-cookie|device"})
        with patch.object(client,"fetch_models",side_effect=AssertionError("list must not call network")):
            serialized=json.dumps(TabbitGateway().account_ops().list(self.db))
        self.assertNotIn("secret-cookie",serialized)
        self.assertNotIn(token(),serialized)
        self.assertNotIn("auth_json",serialized)
        self.assertEqual(accounts.catalog(self.db),[])
        self.assertEqual(float(row.credit_multiplier),3)

    def test_export_round_trip_and_foreign_account_isolation(self):
        with patch.object(client,"fetch_models",return_value=MODELS):
            account,_=accounts.import_record(self.db,{"token":token()})
            foreign=Account(platform="foreign",uid="foreign",auth_json="{}")
            self.db.add(foreign);self.db.commit()
            exported=TabbitGateway().account_ops().export(self.db)
            account2,created=accounts.import_record(self.db,exported["items"][0])
        self.assertFalse(created)
        self.assertEqual(account.id,account2.id)
        result=TabbitGateway().account_ops().refresh(self.db,foreign.id)
        self.assertFalse(result["ok"])
        self.assertEqual(json.loads(foreign.auth_json),{})

    def test_gateway_contract_and_unknown_capabilities_are_explicit(self):
        gateway=TabbitGateway()
        self.assertIsInstance(gateway,Gateway)
        self.assertIsInstance(gateway.account_ops(),AccountOps)
        self.assertIsInstance(gateway.client_probe(),ClientProbe)
        for result in (gateway.account_ops().scan(),gateway.account_ops().checkin(self.db),
                       gateway.account_ops().keepalive(self.db),gateway.account_ops().credits(self.db)):
            self.assertFalse(result["supported"])
            self.assertTrue(result.get("message"))


    def test_catalog_and_eligibility_follow_key_bound_account(self):
        other_models=[{"id":"glm-5-2","name":"GLM-5.2","upstream_id":"GLM-5.2"}]
        with patch.object(client,"fetch_models",side_effect=[MODELS,other_models]):
            first,_=accounts.import_record(self.db,{"token":token("first")})
            second,_=accounts.import_record(self.db,{"token":token("second")})
        key1=ApiKey(name="one",key_hash="hash-one",account_id=first.id,status="active")
        key2=ApiKey(name="two",key_hash="hash-two",account_id=second.id,status="active")
        self.db.add_all([key1,key2]);self.db.commit()
        self.assertEqual([m["id"] for m in accounts.catalog(self.db,key=key1)],["deepseek-v4-flash"])
        self.assertEqual([m["id"] for m in accounts.catalog(self.db,key=key2)],["glm-5-2"])
        self.assertEqual(accounts.eligible_account_ids(self.db,key1,"deepseek-v4-flash"),{first.id})
        self.assertEqual(accounts.eligible_account_ids(self.db,key1,"glm-5-2"),set())
        self.assertIsNone(accounts.upstream_model_for(second,"deepseek-v4-flash"))
        self.assertEqual(accounts.upstream_model_for(second,"glm-5-2"),"GLM-5.2")


    def test_manual_add_dispatches_platform_declared_importer(self):
        from starlette.requests import Request
        from admin.routers.accounts import AccountIn, add_account
        request=Request({"type":"http","method":"POST","path":"/api/accounts",
                         "headers":[(b"x-platform",b"tabbit")],"query_string":b""})
        with patch.object(client,"fetch_models",return_value=MODELS):
            result=add_account(AccountIn(name="Manual",auth_json=token("manual")),request,True,self.db)
        self.assertTrue(result["ok"])
        self.assertEqual(result["name"],"Manual")
        self.assertEqual(self.db.query(Account).filter_by(platform="tabbit").count(),1)


    def test_manual_json_preserves_optional_cookie(self):
        from starlette.requests import Request
        from admin.routers.accounts import AccountIn, add_account
        request = Request({"type": "http", "method": "POST", "path": "/api/accounts",
                           "headers": [(b"x-platform", b"tabbit")], "query_string": b""})
        raw = json.dumps({"token": token("json-manual"), "next_auth": "kept-cookie"})
        with patch.object(client, "fetch_models", return_value=MODELS):
            result = add_account(AccountIn(name="JSON", auth_json=raw), request, True, self.db)
        saved = self.db.get(Account, result["id"])
        self.assertEqual(json.loads(saved.auth_json)["next_auth"], "kept-cookie")
        self.assertEqual(saved.name, "JSON")

    def test_jsonl_and_single_export_envelope_round_trip(self):
        records = [{"token": token("jsonl-one")}, {"token": token("jsonl-two")}]
        text = "\n".join(json.dumps(item) for item in records)
        with patch.object(client, "fetch_models", return_value=MODELS):
            result = accounts.import_batch(self.db, text)
            self.assertEqual((result["total"], result["added"], result["failed"]), (2, 2, 0))
            envelope = {"platform": "tabbit", "item": json.dumps(records[0])}
            again = accounts.import_batch(self.db, json.dumps(envelope))
        self.assertEqual((again["updated"], again["failed"]), (1, 0))

    def test_control_panel_async_import_uses_registered_importer(self):
        from admin import jobrunner
        from admin.routers import accounts as routes
        from types import SimpleNamespace
        from starlette.requests import Request
        text = "\n".join(json.dumps({"token": token(uid)}) for uid in ("async-one", "async-two"))
        result = {}
        job = SimpleNamespace(set_phase=lambda *a: None, set_done=lambda *a: None,
                              snapshot=lambda: result)
        def start(key, total, worker, **kwargs):
            result.update(worker(job))
            return job
        request = Request({"type": "http", "method": "POST", "path": "/api/accounts/import-async",
                           "headers": [(b"x-platform", b"tabbit")], "query_string": b""})
        with patch.object(client, "fetch_models", return_value=MODELS), \
             patch.object(routes, "SessionLocal", return_value=self.db), \
             patch.object(jobrunner.RUNNER, "get", return_value=None), \
             patch.object(jobrunner.RUNNER, "start", side_effect=start), \
             patch("admin.scheduler.ensure_platform_schedules"):
            outcome = routes.import_accounts_async(routes.ImportAsyncIn(storage="tabbit", text=text), request, True)
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual((outcome["added"], outcome["failed"], outcome["total"]), (2, 0, 2))

if __name__=="__main__": unittest.main()
