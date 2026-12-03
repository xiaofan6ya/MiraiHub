"""Tabbit platform management contract; unknown capabilities stay explicit."""
import json

from admin.models import Account, UsageLog
from admin.platform.tabbit.core import client
from admin.platform.tabbit.services import accounts


def unsupported(message):
    return {"supported": False, "message": message}


class TabbitAccountOps:
    def list(self, db):
        return [accounts.public_view(row) for row in accounts.accounts_for(db)]

    def scan(self):
        return unsupported("Tabbit 凭证需主动导入，不扫描浏览器登录态")

    def import_local(self, db):
        return self.scan()

    def import_record(self, db, record):
        return accounts.import_record(db, record)

    def refresh(self, db, account_id, *, force=False):
        return accounts.refresh(db, account_id)

    def keepalive(self, db):
        return unsupported("Tabbit 未提供已验证的令牌续期接口，过期后请重新导入")

    def checkin(self, db):
        return unsupported("Tabbit 未提供已验证的签到接口")

    def checkin_account(self, db, account):
        return self.checkin(db)

    def credits(self, db):
        return unsupported("Tabbit 未提供已验证的余额查询接口")

    def usage(self, db, **filters):
        rows = db.query(UsageLog).filter(UsageLog.platform == "tabbit").order_by(UsageLog.id.desc()).limit(50).all()
        return {"platform": "tabbit", "recent": [{"id": row.id, "model": row.model,
                "prompt_tokens": row.prompt_tokens, "completion_tokens": row.completion_tokens,
                "error_kind": row.error_kind} for row in rows]}

    def health(self, db, account_id):
        account = db.query(Account).filter(Account.platform == "tabbit", Account.id == account_id).first()
        if account is None:
            return {"ok": False, "error": "Tabbit 账号不存在"}
        try:
            creds = accounts.credentials_of(account)
            models = client.fetch_models(creds)
            return {"ok": True, "steps": {"token": {"ok": True},
                    "models": {"ok": True, "count": len(models)},
                    "chat": unsupported("健康检查不消耗模型额度；尚未执行真实对话"),
                    "quota": self.credits(db)}}
        except (ValueError, client.UpstreamError) as exc:
            return {"ok": False, "steps": {"token": {"ok": False, "error": str(exc)}}}

    def inject(self, db, account_id):
        return unsupported("Tabbit 不支持向浏览器写回登录态")

    def export(self, db, ids=None):
        wanted = set(ids) if ids else None
        items = [{"platform": "tabbit", "item": {"platform": "tabbit", "name": row.name,
                   **json.loads(row.auth_json)}} for row in accounts.accounts_for(db)
                 if wanted is None or row.id in wanted]
        return {"platform": "tabbit", "items": items}


class TabbitClientProbe:
    def dirs(self): return []
    def probe(self): return unsupported("Tabbit 网页登录态由浏览器维护，请主动导入凭证")
    def schema(self): return []
    def read(self, key): return unsupported("Tabbit 不支持读取浏览器配置")
    def write(self, key, value): return unsupported("Tabbit 不支持修改浏览器配置")


class TabbitGateway:
    platform_id = "tabbit"
    def __init__(self, realm="cn"): self.realm = realm
    def account_ops(self): return TabbitAccountOps()
    def task_runners(self): return {}
    def client_probe(self): return TabbitClientProbe()
    def overview_cards(self, db):
        try:
            rows = accounts.accounts_for(db)
            return [{"key": "accounts", "label": "账号总数", "value": len(rows),
                     "sub": "启用 %d" % sum(row.status == "active" for row in rows)},
                    {"key": "quota", "label": "额度", "value": "未知", "sub": "上游未提供已验证的余额接口"}]
        except Exception:
            return [{"key": "accounts", "label": "账号总数", "value": "—", "note": "暂时无法读取账号"}]
    async def chat_completions(self, request, body):
        from .gateway import forward
        return await forward(request, body)
    async def messages(self, request, body):
        from .gateway import forward
        return await forward(request, body, mode="anthropic")
    async def responses(self, request, body):
        from .gateway import forward
        return await forward(request, body, mode="responses")
    async def count_tokens(self, request, body):
        from .gateway import dispatch
        return await dispatch(request, "/v1/messages/count_tokens")
    async def list_models(self, request):
        from .gateway import dispatch
        return await dispatch(request, "/v1/models")
    async def balance(self, request):
        from .gateway import dispatch
        return await dispatch(request, "/v1/balance")
