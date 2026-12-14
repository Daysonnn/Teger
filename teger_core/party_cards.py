"""One Telegram card per party. No DB lock is held during Bot API calls."""

import asyncio
import html
import logging
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import database as db
from cleaner import _safe_delete_message
from .access import display_name, is_group_admin
from .formatting import format_user_mention

log = logging.getLogger(__name__)
# Serialize edits to the same Telegram message, not unrelated groups.
_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def card_lock(party_id: int) -> asyncio.Lock:
    return _locks.setdefault(party_id, asyncio.Lock())


def format_party_message(party: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    """Форматирует динамически обновляемое сообщение сбора пати."""
    title = html.escape(party["title"])
    creator_name = html.escape(party["creator_name"])
    max_slots = party["max_slots"]
    status = party["status"]
    members = party["members"]
    joined_count = len(members)

    if status == "cancelled":
        text = (
            f"🚫 <b>Сбор группы отменён</b>\n\n"
            f"<blockquote>🎯 <b>Цель:</b> {title}\n"
            f"👑 <b>Организатор:</b> {creator_name}</blockquote>"
        )
        return text, None

    if status == "completed":
        mentions_all = " ".join([format_user_mention(m["user_id"], m["username"]) for m in members])
        roster_lines = "\n".join([f"{i+1}. {format_user_mention(m['user_id'], m['username'])}" for i, m in enumerate(members)])
        text = (
            f"🎉 <b>Группа «{title}» собрана!</b> ({joined_count}/{max_slots})\n\n"
            f"<blockquote>🎯 <b>Цель:</b> {title}\n"
            f"👑 <b>Организатор:</b> {creator_name}</blockquote>\n\n"
            f"📋 <b>Состав:</b>\n"
            f"<blockquote>{roster_lines}</blockquote>\n\n"
            f"🔔 <b>Сбор:</b> {mentions_all}"
        )
        return text, None

    slots_list = []
    for i in range(max_slots):
        if i < joined_count:
            m = members[i]
            user_label = format_user_mention(m["user_id"], m["username"])
            is_creator = (m["user_id"] == party["creator_id"])
            role_tag = " <i>(орг)</i>" if is_creator else ""
            slots_list.append(f"{i+1}. {user_label}{role_tag}")
        else:
            slots_list.append(f"{i+1}. <i>свободный слот</i>")

    slots_str = "\n".join(slots_list)
    text = (
        f"🎮 <b>Сбор группы: {title}</b> ({joined_count}/{max_slots})\n\n"
        f"<blockquote>👑 <b>Организатор:</b> {creator_name}</blockquote>\n\n"
        f"📋 <b>Состав:</b>\n"
        f"<blockquote>{slots_str}</blockquote>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="➕ Вступить", callback_data=f"pty:join:{party['id']}"),
            InlineKeyboardButton(text="🚪 Выйти", callback_data=f"pty:leave:{party['id']}")
        ],
        [
            InlineKeyboardButton(text="⚙️ Настройки", callback_data=f"pty:settings:{party['id']}"),
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"pty:cancel:{party['id']}")
        ]
    ])
    return text, kb

def _get_party_settings_kb(party_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="➕ 1 слот", callback_data=f"pty:inc_slots:{party_id}"),
            InlineKeyboardButton(text="➖ 1 слот", callback_data=f"pty:dec_slots:{party_id}")
        ],
        [
            InlineKeyboardButton(text="✏️ Изменить название", callback_data=f"pty:title_menu:{party_id}")
        ],
        [
            InlineKeyboardButton(text="👤 Исключить участника", callback_data=f"pty:kick_menu:{party_id}")
        ],
        [
            InlineKeyboardButton(text="◀️ Назад к сбору", callback_data=f"pty:refresh:{party_id}")
        ]
    ])


def _back_button(party_id):
    return [InlineKeyboardButton(text="◀️ Назад", callback_data=f"pty:settings:{party_id}")]


def _settings(party):
    text = (
        f"<b>⚙️ Настройки сбора: {html.escape(party['title'])}</b>\n"
        f"Число мест: <b>{party['max_slots']}</b> (занято: {len(party['members'])})"
    )
    return text, _get_party_settings_kb(party["id"])


def _kick_menu(party):
    pid = party["id"]
    buttons = [
        [InlineKeyboardButton(
            text=f"Исключить {m['username']}", callback_data=f"pty:kick:{pid}:{m['user_id']}"
        )]
        for m in party["members"] if m["user_id"] != party["creator_id"]
    ]
    buttons.append(_back_button(pid))
    return "<b>Кого исключить из сбора?</b>", InlineKeyboardMarkup(inline_keyboard=buttons)


async def _edit(bot: Bot, party: dict, view: tuple) -> bool:
    text, keyboard = view
    try:
        await bot.edit_message_text(
            chat_id=party["chat_id"], message_id=party["message_id"],
            text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard,
        )
        return True
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return True
        log.warning("Telegram rejected party card edit")
    except Exception as exc:
        log.warning("Party card unavailable (%s)", type(exc).__name__)
    return False


async def render_card(bot: Bot, party: dict) -> bool:
    view = format_party_message(party)
    if party["status"] == "completed":
        try:
            await bot.send_message(
                chat_id=party["chat_id"], text=view[0], parse_mode=ParseMode.HTML
            )
        except Exception as exc:
            # Don't resend an ambiguous Telegram response. Update the original.
            log.warning("Completion notice unavailable (%s)", type(exc).__name__)
        else:
            if await _safe_delete_message(bot, party["chat_id"], party["message_id"]):
                return True
    elif party["status"] == "cancelled":
        if await _safe_delete_message(bot, party["chat_id"], party["message_id"]):
            return True
    return await _edit(bot, party, view)


_MANAGEMENT = {"settings", "title_menu", "kick_menu", "kick", "inc_slots", "dec_slots", "cancel"}
_PUBLIC = {"join", "leave", "refresh"}
_ERROR = {
    "already_in": "Вы уже в группе.",
    "full": "Все места заняты.",
    "not_in": "Участника уже нет в группе.",
    "forbidden": "Только для организатора и администраторов.",
}


async def handle_party_callback(callback: CallbackQuery, bot: Bot) -> None:
    try:
        _, action, raw_id, *args = callback.data.split(":")
        pid = int(raw_id)
        if not 0 < pid < 2**63 or action not in _MANAGEMENT | _PUBLIC:
            raise ValueError
        if len(args) != (1 if action == "kick" else 0):
            raise ValueError
        target_id = int(args[0]) if args else None
        if target_id is not None and not 0 < target_id < 2**53:
            raise ValueError
    except (ValueError, AttributeError):
        await callback.answer("Эта кнопка устарела.", show_alert=True)
        return
    async with card_lock(pid):
        await _handle_locked(callback, bot, pid, action, target_id)


async def _handle_locked(callback, bot, pid, action, target_id):
    party = await db.get_party(pid)
    msg, user = callback.message, callback.from_user
    if (
        not party or not msg or party["status"] != "active"
        or party["message_id"] != msg.message_id or party["chat_id"] != msg.chat.id
    ):
        await callback.answer("Сбор закрыт или карточка устарела.", show_alert=True)
        return

    # The message was sent by the bot. The operator is the callback sender.
    admin = False
    if action in _MANAGEMENT and user.id != party["creator_id"]:
        admin = await is_group_admin(bot, msg.chat.id, user.id)
        if not admin:
            await callback.answer(_ERROR["forbidden"], show_alert=True)
            return

    result, notice, view = "success", None, None
    if action == "join":
        result, party = await db.join_party(pid, user.id, display_name(user))
        notice = "Вы вступили в группу."
    elif action in {"leave", "kick"}:
        if action == "kick" and target_id == party["creator_id"]:
            await callback.answer("Организатора исключить нельзя.", show_alert=True)
            return
        result, party = await db.leave_party(pid, target_id if action == "kick" else user.id)
        notice = "Участник исключён." if action == "kick" else "Вы вышли из группы."
    elif action == "cancel":
        result, party = await db.cancel_party(pid, user.id, is_admin=admin)
        notice = "Сбор отменён."
    elif action == "settings":
        view = _settings(party)
    elif action == "title_menu":
        text = "<b>Изменить название</b>\nОтветьте на эту карточку: <code>/party_title Новое название</code>"
        view = text, InlineKeyboardMarkup(inline_keyboard=[_back_button(pid)])
    elif action in {"inc_slots", "dec_slots"}:
        change = 1 if action == "inc_slots" else -1
        party = await db.adjust_party_slots(pid, change)
        if not party:
            await callback.answer("Нужно от 2 до 10 мест и не меньше числа участников.", show_alert=True)
            return
        notice = "Место добавлено." if change > 0 else "Место убрано."
        if party["status"] == "active":
            view = _settings(party)
    elif action == "kick_menu":
        if not any(m["user_id"] != party["creator_id"] for m in party["members"]):
            await callback.answer("В сборе нет других участников.", show_alert=True)
            return
        view = _kick_menu(party)
    if result != "success":
        await callback.answer(_ERROR.get(result, "Сбор уже завершён."), show_alert=True)
        return

    try:
        await callback.answer(text=notice)
    except Exception as exc:
        # Even if Telegram has timed out the button, the committed roster changed.
        log.info("Party callback acknowledgement unavailable (%s)", type(exc).__name__)
    if view is None:
        await render_card(bot, party)
    else:
        await _edit(bot, party, view)
    if action == "join":
        await db.unlock_achievement(msg.chat.id, user.id, "party_hero")
