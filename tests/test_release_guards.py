from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

import api
import database as db


@pytest.mark.asyncio
async def test_api_headers_and_per_actor_limits(monkeypatch):
    actor = {"id": 101}
    clock = [1000.0]
    monkeypatch.setattr(api, "get_authenticated_user", lambda request: dict(actor))
    monkeypatch.setattr(api, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")))
    async with TestClient(TestServer(api.create_web_app(bot))) as client:
        for _ in range(30):
            r = await client.get("/api/roles", params={"chat_id": -100})
            assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
        r = await client.get("/api/roles", params={"chat_id": -100})
        assert r.status == 429 and r.headers["Retry-After"] == "2"
        assert bot.get_chat_member.await_count == 30
        actor["id"] = 102
        assert (await client.get("/api/roles", params={"chat_id": -100})).status == 200
        actor["id"] = 101
        clock[0] += 2
        assert (await client.get("/api/roles", params={"chat_id": -100})).status == 200


@pytest.mark.asyncio
async def test_audit_window_preserves_prior_records():
    async with db.get_db() as conn:
        await conn.execute(
            "INSERT INTO audit_logs (chat_id, action, created_at) VALUES (?, ?, datetime('now', '-91 days'))",
            (-100, "Archived"),
        )
        await conn.commit()
    await db.add_audit_log(-100, 1, "Tester", "Recent")
    assert [r["action"] for r in await db.get_audit_logs(-100)] == ["Recent"]
    async with db.get_db() as conn:
        rows = await conn.execute_fetchall("SELECT action FROM audit_logs WHERE chat_id = ?", (-100,))
    assert ("Archived",) in rows
