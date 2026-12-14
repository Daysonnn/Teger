"""Regression coverage for old on-disk files, real identities and contested slots."""

import asyncio
import sqlite3

import pytest

import database as db
from teger_core import history

pytestmark = pytest.mark.asyncio


async def test_legacy_startup_never_deletes_namesakes():
    with sqlite3.connect(db.DB_NAME) as conn:
        conn.executescript("""
            CREATE TABLE roles (
                id INTEGER PRIMARY KEY, chat_id INTEGER, name TEXT, UNIQUE(chat_id,name)
            );
            CREATE TABLE chat_users (
                chat_id INTEGER, user_id INTEGER, username TEXT, PRIMARY KEY(chat_id,user_id)
            );
            CREATE TABLE members (
                role_id INTEGER, user_id INTEGER, username TEXT, UNIQUE(role_id,user_id)
            );
            INSERT INTO roles VALUES (1,-5,'dev');
            INSERT INTO chat_users VALUES (-5,100,'Артём'), (-5,101,'Артём');
            INSERT INTO members VALUES (1,100,'Артём'), (1,101,'Артём');
        """)
    for _ in range(2):
        await db.init_db()
        assert await db.get_chat_users_count(-5) == 2
        assert {uid for uid, _ in await db.get_all_chat_users(-5)} == {100, 101}
        assert {uid for uid, _ in await db.get_role_members(-5, "dev")} == {100, 101}
        assert len((await db.get_roles_with_members(-5))[0]["members"]) == 2
        assert await db.get_role_emoji(-5, "dev") == "🛡️"
    with sqlite3.connect(db.DB_NAME) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM chat_users").fetchone()[0] == 2


async def test_handle_change_and_reuse_never_merge_real_accounts():
    await db.create_role(-1, "dev")
    await db.join_role(-1, "dev", 10, "@first")
    await db.record_chat_user(-1, 10, "@second")
    await db.join_role(-1, "dev", 11, "@first")
    await db.init_db()
    expected = {10: "@second", 11: "@first"}
    assert dict(await db.get_all_chat_users(-1)) == expected
    assert dict(await db.get_role_members(-1, "dev")) == expected
    assert await db.get_chat_users_count(-1) == 2


async def test_pending_handle_matches_one_real_id_in_this_group_only():
    for chat in (-1, -2):
        await db.create_role(chat, "dev")
        await db.add_handles(chat, ["@unknown"], "dev", 1, "Admin")
    await db.record_chat_users_batch([(-1, 7, "@Unknown")])
    assert await db.get_role_members(-1, "dev") == [(7, "@Unknown")]
    assert await db.get_chat_users_count(-1) == 1
    assert (await db.get_role_members(-2, "dev"))[0][0] < 0
    assert await db.leave_role(-1, "dev", 7)
    assert await db.add_chat_user_by_username(-1, "@unknown") == 7


async def test_existing_role_without_directory_entry_remains_visible():
    await db.create_role(-6, "dev")
    async with db.get_db() as conn:
        await conn.execute(
            "INSERT INTO members(role_id,user_id,username) SELECT id,?,? FROM roles",
            (17, "Иван"),
        )
        await conn.commit()
    assert await db.get_roster(-6) == [{"user_id": 17, "username": "Иван", "roles": ["dev"]}]


async def test_rollback_on_interrupted_role_update(monkeypatch):
    await db.create_role(-1, "dev")
    async def interrupted(*args):
        raise asyncio.CancelledError
    monkeypatch.setattr(history, "add_audit_log", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await db.join_role(-1, "dev", 7, "Иван")
    assert await db.get_all_chat_users(-1) == []
    assert await db.get_role_members(-1, "dev") == []


async def test_concurrent_checkin_has_one_first_join():
    await db.init_db()
    results = await asyncio.gather(*(db.checkin_chat_user(-1, 123, "Лена") for _ in range(8)))
    assert results.count((True, 1)) == 1
    assert results.count((False, 1)) == 7


async def test_casefold_roles_aliases_and_independent_group_ids():
    assert await db.create_role(-3, "Игры")
    assert not await db.create_role(-3, "игры")
    assert await db.create_role(-4, "игры")
    assert await db.add_role_alias(-3, "ИГРЫ", "Игра") == "success"
    assert await db.resolve_role_name(-3, "игра") == "Игры"
    assert not await db.create_role(-3, "игра")
    assert await db.add_role_alias(-3, "игры", "игры") == "exists"
    assert await db.remove_role_alias(-3, "игра")
    assert await db.delete_role(-3, "Игры")
    assert await db.get_all_roles(-4) == ["игры"]


async def test_last_slot_claimed_exactly_once():
    for _ in range(4):
        pid = await db.create_party(-1, 1, "Host", "CS2", 2)
        results = await asyncio.gather(*(db.join_party(pid, uid, str(uid)) for uid in range(2, 8)))
        assert [status for status, _ in results].count("success") == 1
        party = await db.get_party(pid)
        assert party["status"] == "completed"
        assert len(party["members"]) == party["max_slots"] == 2
        assert (await db.leave_party(pid, 1))[0] == "closed"
        assert await db.update_party_slots(pid, 3) is None
        assert (await db.cancel_party(pid, 1))[0] == "closed"


async def test_cancelled_party_stays_cancelled():
    pid = await db.create_party(-1, 1, "Host", "Dota", 4)
    await db.join_party(pid, 2, "Other")
    assert (await db.cancel_party(pid, 1))[0] == "success"
    assert (await db.leave_party(pid, 2))[0] == "closed"
    assert not await db.update_party_title(pid, "Edited")
    assert not await db.adjust_party_slots(pid, 1)
    assert (await db.get_party(pid))["status"] == "cancelled"


async def test_adjustment_uses_live_count_and_completes_when_full():
    pid = await db.create_party(-1, 1, "Host", "Dota", 4)
    await db.join_party(pid, 2, "Other")
    await asyncio.gather(db.adjust_party_slots(pid, -1), db.adjust_party_slots(pid, -1))
    party = await db.get_party(pid)
    assert (party["status"], party["max_slots"]) == ("completed", 2)
