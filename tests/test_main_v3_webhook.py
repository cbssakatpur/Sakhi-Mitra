"""Regression test: a late or out-of-order telephony event must not release the companion lock."""
import hashlib
import hmac
import json
import os
import uuid

os.environ.setdefault("TELEPHONY_WEBHOOK_SECRET", "tel-secret")
os.environ.setdefault("RAZORPAY_WEBHOOK_SECRET", "rzp-secret")
os.environ.setdefault("PLATFORM_REV_ACCOUNT_ID", "00000000-0000-0000-0000-000000000001")
os.environ.setdefault("PLATFORM_GST_ACCOUNT_ID", "00000000-0000-0000-0000-000000000002")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main_v3  # noqa: E402


class FakeTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, state):
        self.state = state
        self.executed = []

    def transaction(self):
        return FakeTx()

    async def fetchval(self, sql, *args):
        return args[0]  # telephony_events insert succeeds (new event)

    async def fetchrow(self, sql, *args):
        return {"state": self.state}

    async def execute(self, sql, *args):
        self.executed.append(sql)


class FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return FakeAcquire(self.conn)


class FakeRedis:
    def __init__(self):
        self.released = False

    async def hgetall(self, key):
        return {"companion_id": "c1", "lock_token": "t1"}

    async def evalsha(self, sha, n, key, *args):
        if sha == "release":
            self.released = True
        return 1

    async def delete(self, key):
        pass


def _signed(payload: dict):
    body = json.dumps(payload).encode()
    sig = hmac.new(b"tel-secret", body, hashlib.sha256).hexdigest()
    return body, sig


def test_late_ringing_event_does_not_release_lock(monkeypatch):
    conn, fake_redis = FakeConn(state="CONNECTED"), FakeRedis()
    monkeypatch.setattr(main_v3, "db_pool", FakePool(conn))
    monkeypatch.setattr(main_v3, "redis", fake_redis)
    monkeypatch.setattr(main_v3, "LOCK_RELEASE_SHA", "release")
    monkeypatch.setattr(main_v3, "TELEPHONY_WEBHOOK_SECRET", b"tel-secret")

    # Mount the route on a bare app so startup hooks don't try to reach Postgres/Redis.
    bare = FastAPI()
    bare.add_api_route("/hook", main_v3.telephony_webhook, methods=["POST"])
    client = TestClient(bare)

    body, sig = _signed({"event_id": "e-2", "call_id": str(uuid.uuid4()), "provider_call_id": "p-1",
                         "event_type": "RINGING"})
    r = client.post("/hook", content=body, headers={"X-Provider-Signature": sig})

    assert r.status_code == 200
    assert r.json()["status"] == "ignored_out_of_order"
    assert fake_redis.released is False
    assert not any("UPDATE call_sessions" in sql for sql in conn.executed)
