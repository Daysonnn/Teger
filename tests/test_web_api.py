"""Exercise the actual Mini App routes against a local Bot API stand-in."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

import api
import database as db
from teger_core import access

pytestmark = pytest.mark.asyncio

OWNER = 30
ADMIN = 10
MEMBER = 20
CHAT = -1001
ROLE = "players"


def profile(uid, status="member"):
    user = SimpleNamespace(id=uid, first_name="Артём", username=None, is_bot=False)
    return SimpleNamespace(user=user, status=status)


@pytest_asyncio.fixture
async def web_client(monkeypatch):
    profiles = {ADMIN: profile(ADMIN, "administrator"), MEMBER: profile(MEMBER), OWNER: profile(OWNER)}
    actor = SimpleNamespace(user=profiles[ADMIN].user, auth_date=datetime.now(timezone.utc))

    async def lookup(chat_id, user_id):
        assert chat_id == CHAT
        return profiles[user_id]

    bot = SimpleNamespace(token="offline", get_chat_member=AsyncMock(side_effect=lookup))
    monkeypatch.setenv("OWNER_ID", str(OWNER))
    monkeypatch.setattr(access, "safe_parse_webapp_init_data", lambda token, raw: actor)
    await db.create_role(CHAT, ROLE)
    await db.record_chat_users_batch([(CHAT, uid, m.user.first_name) for uid, m in profiles.items()])
    async with TestClient(TestServer(api.create_web_app(bot))) as client:
        client.session.headers["X-Telegram-Init-Data"] = "mock-init"
        yield client, actor, profiles


async def test_admin_edits_selected_person_not_self(web_client):
    client, _, profiles = web_client
    data = {"chat_id": CHAT, "role_name": ROLE, "user_id": MEMBER, "action": "add"}
    response = await client.post("/api/roles/member", json=data)
    assert response.status == 200 and (await response.json())["status"] == "success"
    assert await db.get_role_members(CHAT, ROLE) == [(MEMBER, "Артём")]
    roles = await (await client.get(f"/api/roles?chat_id={CHAT}")).json()
    assert roles["can_manage"] and roles["roles"][0]["members"][0]["user_id"] == MEMBER
    roster = await (await client.get(f"/api/chat_members?chat_id={CHAT}")).json()
    assert [m["user_id"] for m in roster["members"] if m["roles"]] == [MEMBER]
    data["action"] = "remove"
    response = await client.post("/api/roles/member", json=data)
    assert (await response.json())["status"] == "success"
    assert await db.get_role_members(CHAT, ROLE) == []
    assert len(await db.get_audit_logs(CHAT)) == 2


async def test_manual_role_assignment_reconciles_real_member(web_client):
    client, _, _ = web_client
    data = {"chat_id": CHAT, "role_name": ROLE, "username": "@nickname"}
    response = await client.post("/api/chat_members/add", json=data)
    assert (await response.json())["count"] == 1
    assert (await db.get_role_members(CHAT, ROLE))[0][0] < 0
    await db.record_chat_user(CHAT, MEMBER, "@nickname")
    assert await db.get_role_members(CHAT, ROLE) == [(MEMBER, "@nickname")]
    response = await client.post("/api/chat_members/add", json=data)
    assert (await response.json())["count"] == 0


async def test_member_self_service_and_admin_capabilities_are_separate(web_client, monkeypatch):
    client, actor, profiles = web_client
    actor.user = profiles[MEMBER].user
    monkeypatch.setattr("handlers.process_join_achievements", AsyncMock())
    data = {"chat_id": CHAT, "role_name": ROLE}
    assert (await client.post("/api/join", json=data)).status == 200
    assert await db.get_role_members(CHAT, ROLE) == [(MEMBER, "Артём")]
    roles = await (await client.get(f"/api/roles?chat_id={CHAT}")).json()
    assert not roles["can_manage"]
    assert (await client.post("/api/leave", json=data)).status == 200
    assert await db.get_role_members(CHAT, ROLE) == []
    assert (await client.post("/api/roles/member", json={**data, "user_id": ADMIN, "action": "add"})).status == 403
    assert await db.get_role_members(CHAT, ROLE) == []


async def test_expired_session_requests_reopen_no_store(web_client):
    client, actor, _ = web_client
    actor.auth_date -= timedelta(hours=2)
    response = await client.get(f"/api/roles?chat_id={CHAT}")
    assert response.status == 401
    assert "заново" in (await response.json())["error"]
    assert response.headers["Cache-Control"] == "no-store"


async def test_telegram_signed_header_required(web_client):
    client, _, _ = web_client
    client.session.headers.pop("X-Telegram-Init-Data")
    response = await client.get(f"/api/roles?chat_id={CHAT}")
    assert response.status == 401


async def test_owner_panel_and_chat_admin_are_distinct(web_client):
    client, actor, profiles = web_client
    assert (await client.get("/api/admin/stats")).status == 403
    actor.user = profiles[OWNER].user
    assert (await client.get("/api/admin/stats")).status == 200
    response = await client.get(f"/api/roles?chat_id={CHAT}")
    assert not (await response.json())["can_manage"]


async def test_temporary_membership_failure_keeps_directory(web_client):
    client, _, profiles = web_client
    profiles[ADMIN].status = "restricted"
    profiles[ADMIN].is_member = False
    assert (await client.get(f"/api/chat_members?chat_id={CHAT}")).status == 403
    profiles[ADMIN].is_member = True
    assert (await client.get(f"/api/chat_members?chat_id={CHAT}")).status == 200
    assert len(await db.get_all_chat_users(CHAT)) == 3


async def test_invalid_operation_leaves_no_partial_manual_additions(web_client):
    client, _, _ = web_client
    response = await client.post("/api/chat_members/add", json={
        "chat_id": CHAT, "role_name": "missing", "username": "@new_member",
    })
    assert response.status == 404
    assert len(await db.get_all_chat_users(CHAT)) == 3


async def test_regular_display_name_cannot_be_confused_with_a_handle():
    person = profile(123).user
    person.first_name = "@literal"
    assert not access.display_name(person).startswith("@")
    person.username = "actual_handle"
    assert access.display_name(person) == "@actual_handle"
