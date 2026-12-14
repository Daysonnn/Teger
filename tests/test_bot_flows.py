"""Exercise Telegram handlers with local SQLite and synthetic users only."""

import asyncio
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

import database as db
import handlers
from teger_core.party_cards import handle_party_callback

pytestmark = pytest.mark.asyncio


def query(data, *, actor=2, chat=-100):
    bot = Obj(
        edit_message_text=AsyncMock(), send_message=AsyncMock(), delete_message=AsyncMock(),
        get_chat_member=AsyncMock(return_value=Obj(status="member")),
    )
    return Obj(
        bot=bot, from_user=Obj(id=actor, username=None, first_name="Ира & Лена", is_bot=False),
        message=Obj(chat=Obj(id=chat, type="private" if chat > 0 else "group"),
                    message_id=15, text="Заголовок", from_user=Obj(id=1001, is_bot=True)),
        answer=AsyncMock(), data=data,
    )


async def new_party(slots=3):
    pid = await db.create_party(-100, 1, "Host", "CS2", slots)
    await db.set_party_message_id(pid, 15)
    return pid


async def test_settings_checks_operator_and_edits_current_card():
    pid = await new_party()
    q = query(f"pty:inc_slots:{pid}")
    q.bot.get_chat_member.return_value = Obj(status="administrator")
    await handle_party_callback(q, q.bot)
    q.bot.get_chat_member.assert_awaited_once_with(chat_id=-100, user_id=2)
    assert (await db.get_party(pid))["max_slots"] == 4
    assert q.bot.edit_message_text.await_args.kwargs["message_id"] == 15


async def test_party_join_updates_card_if_ack_expires():
    pid = await new_party()
    q = query(f"pty:join:{pid}")
    q.answer.side_effect = TimeoutError
    await handle_party_callback(q, q.bot)
    q.bot.get_chat_member.assert_not_awaited()
    assert "Ира &amp; Лена" in q.bot.edit_message_text.await_args.kwargs["text"]
    assert len((await db.get_party(pid))["members"]) == 2


async def test_two_simultaneous_clicks_emit_one_completion():
    pid = await new_party(slots=2)
    a, b = [query(f"pty:join:{pid}", actor=uid) for uid in (2, 3)]
    await asyncio.gather(handle_party_callback(a, a.bot), handle_party_callback(b, b.bot))
    assert a.bot.send_message.await_count + b.bot.send_message.await_count == 1
    assert len((await db.get_party(pid))["members"]) == 2


async def test_first_checkin_belongs_to_the_callback():
    q = query("cb:checkin:-100")
    await handlers.UserRecorderMiddleware()(
        lambda event, data: handlers.cb_checkin(event.callback_query),
        Obj(callback_query=q), {"event_chat": q.message.chat, "event_from_user": q.from_user},
    )
    assert "внесены" in q.answer.await_args.kwargs["text"]
    assert await db.get_chat_users_count(-100) == 1


async def test_private_role_menu_resolves_group_but_edits_dm():
    await db.create_role(-100, "Учёба")
    q = query("cb:list:-100:2", chat=2)
    await handlers.cb_list(q)
    edit = q.bot.edit_message_text.await_args.kwargs
    assert edit["chat_id"] == 2 and edit["message_id"] == 15 and "Учёба" in edit["text"]


async def test_stable_role_link_handles_unicode_underscores():
    await db.create_role(-100, "Игры_вместе")
    rid = (await db.get_roles_with_members(-100))[0]["id"]
    q = query("", chat=2)
    message = Obj(bot=q.bot, chat=q.message.chat, from_user=q.from_user, reply=AsyncMock())
    await handlers.start_cmd(message, Obj(args=f"role_{rid}_-100"))
    q.bot.get_chat_member.assert_awaited_once_with(chat_id=-100, user_id=2)
    assert await db.get_role_members(-100, "Игры_вместе") == [(2, "Ира & Лена")]


@pytest.mark.parametrize("batch", [True, False])
async def test_legacy_pending_membership_promotes_even_without_directory_entry(batch):
    await db.create_role(-100, "dev")
    async with db.get_db() as conn:
        await conn.execute(
            "INSERT INTO members(role_id,user_id,username) SELECT id,?,? FROM roles",
            (db.get_user_id_from_username("@pending"), "@pending"),
        )
        await conn.commit()
    if batch:
        await db.record_chat_users_batch([(-100, 15, "@Pending")])
    else:
        await db.record_chat_user(-100, 15, "@Pending")
    assert await db.get_role_members(-100, "dev") == [(15, "@Pending")]
    assert await db.get_chat_users_count(-100) == 1
