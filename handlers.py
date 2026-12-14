import os
import html
import time
import asyncio
import logging
from typing import Any
from aiogram import Router, F, Bot, BaseMiddleware
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import CommandObject, Command, CommandStart
from aiogram.filters.chat_member_updated import ChatMemberUpdatedFilter, JOIN_TRANSITION
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo,
    InlineQuery, InlineQueryResultArticle, InputTextMessageContent, User, ChatMemberUpdated
)
from cachetools import TTLCache

import database as db
from cleaner import (
    reply_temp, _safe_delete_message, _track_task, menu_tracker, stop_background_tasks, schedule_delete,
    TIMEOUT_WARNING, TIMEOUT_USAGE, TIMEOUT_SUCCESS, TIMEOUT_SYNC, TIMEOUT_MENU
)

from aiogram.exceptions import TelegramBadRequest
from teger_core.access import check_is_owner, display_name, group_member, is_group_admin
from teger_core.formatting import format_roles_list, format_user_mention
from teger_core.party_cards import card_lock, format_party_message, handle_party_callback, render_card

# Ограничители частоты и лимиты массовых упоминаний
SEND_COOLDOWN_SECONDS = 30
ALL_COOLDOWN_SECONDS = 60
ROLE_CALL_COOLDOWN_SECONDS = 30
MAX_MENTIONS_LIMIT = 50
LARGE_ROLE_THRESHOLD = 10

_send_cooldowns = TTLCache(maxsize=8192, ttl=SEND_COOLDOWN_SECONDS)
_all_cooldowns = TTLCache(maxsize=8192, ttl=ALL_COOLDOWN_SECONDS)
_role_call_cooldowns = TTLCache(maxsize=8192, ttl=ROLE_CALL_COOLDOWN_SECONDS)

router = Router()

async def sync_chat_administrators(bot: Bot, chat_id: int) -> int:
    """Синхронизирует всех администраторов чата в таблицу chat_users."""
    try:
        admins = await bot.get_chat_administrators(chat_id)
        records = []
        for admin in admins:
            if not admin.user.is_bot:
                uname = display_name(admin.user)
                records.append((chat_id, admin.user.id, uname))
        if records:
            await db.record_chat_users_batch(records)
        return len(records)
    except Exception as e:
        logging.error(f"Error syncing chat administrators for {chat_id}: {e}")
        return 0

def build_checkin_message(chat_id: int, count: int, is_welcome: bool = False, bot_username: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Формирует интерактивное сообщение переклички чата со счетчиком и кнопкой."""
    if is_welcome:
        header = (
            "👋 <b>Teger успешно активирован в группе!</b>\n\n"
            "📢 <b>Перекличка чата!</b>\n"
            "Отметьтесь, чтобы бот мог тегать вас в общих сборах, пати и вызовах ролей."
        )
    else:
        header = (
            "📢 <b>Перекличка чата!</b>\n\n"
            "Отметьтесь, чтобы бот мог тегать вас в общих сборах, пати и вызовах ролей."
        )

    text = (
        f"{header}\n\n"
        f"<blockquote>👥 <b>Зарегистрировано:</b> <b>{count} чел.</b></blockquote>\n\n"
        "💡 <i>Нажмите «✅ Я в чате» ниже, чтобы записаться. Администратор может закрепить сообщение с уведомлением участников.</i>"
    )

    webapp_url = os.getenv("WEBAPP_URL", "").strip()
    username = bot_username or get_bot_username()
    kb_buttons = [
        [InlineKeyboardButton(text="✅ Я в чате", callback_data=f"cb:checkin:{chat_id}")]
    ]
    if webapp_url:
        # В группах Telegram WebApp открывается через ссылку t.me/<bot>?startapp=<chat_id>
        # Кнопка web_app=WebAppInfo(...) в группах запрещена Telegram Bot API (BUTTON_TYPE_INVALID)
        app_link = f"https://t.me/{username}?startapp={chat_id}"
        kb_buttons.append([InlineKeyboardButton(text="📱 Открыть Mini App", url=app_link)])

    kb_buttons.append([
        InlineKeyboardButton(text="📋 Список ролей", callback_data=f"cb:list:{chat_id}"),
        InlineKeyboardButton(text="ℹ️ Справка", callback_data=f"cb:help:{chat_id}")
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=kb_buttons)

@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION))
async def on_bot_added(event: ChatMemberUpdated, bot: Bot):
    """Срабатывает когда бота добавляют в группу или назначают админом."""
    chat_id = event.chat.id
    if event.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        # 1. Сразу подтягиваем всех админов
        await sync_chat_administrators(bot, chat_id)

        # 2. Запоминаем того, кто добавил бота
        if event.from_user and not event.from_user.is_bot:
            u = event.from_user
            uname = display_name(u)
            await db.record_chat_user(chat_id, u.id, uname)

        # 3. Отправляем онбординг-сообщение с перекличкой
        count = await db.get_chat_users_count(chat_id)
        welcome_text, keyboard = build_checkin_message(chat_id, count, is_welcome=True)
        try:
            await bot.send_message(chat_id, welcome_text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except Exception as e:
            logging.error(f"Failed to send welcome message in {chat_id}: {e}")

@router.message(Command("checkin", "check_in", "init", "чекин", "чекине", "чек", "перекличка", ignore_case=True, ignore_mention=True))
async def checkin_cmd(message: Message, bot: Bot = None):
    """Интерактивная перекличка чата для быстрого сбора базы участников."""
    bot = bot or message.bot

    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        help_pm = (
            "📢 <b>Перекличка чата (Check-in)</b>\n\n"
            "Команда <code>/checkin</code> предназначена для <b>групповых чатов</b>:\n\n"
            "1. Добавьте бота в вашу группу.\n"
            "2. Выдайте боту права администратора (чтобы он мог видеть реакции и собирать базу).\n"
            "3. Отправьте в группе команду <code>/checkin</code> (или <code>/чекин</code>).\n"
            "4. Закрепите отправленное сообщение с галочкой «Уведомить всех участников»!\n\n"
            "👥 Все участники группы, нажавшие кнопку <b>«✅ Я в чате»</b>, мгновенно попадают в базу бота для призывов <code>/all</code> и ролей."
        )
        await message.answer(help_pm, parse_mode=ParseMode.HTML)
        return

    chat_id = message.chat.id
    # Запускаем синхронизацию админов в фоне, чтобы не задерживать отправку сообщения
    if bot:
        _track_task(asyncio.create_task(sync_chat_administrators(bot, chat_id)))

    if message.from_user and not message.from_user.is_bot:
        u = message.from_user
        uname = display_name(u)
        await db.record_chat_user(chat_id, u.id, uname)

    count = await db.get_chat_users_count(chat_id)
    count = max(count, 1)
    text, kb = build_checkin_message(chat_id, count, is_welcome=False)
    try:
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception as e:
        logging.error(f"Failed to send checkin message in {chat_id}: {e}")

@router.callback_query(F.data.startswith("cb:checkin:"))
async def cb_checkin(query: CallbackQuery):
    """Обработка нажатия на кнопку 'Я в чате'."""
    try:
        chat_id = int(query.data.split(":")[2])
    except (AttributeError, ValueError, IndexError):
        chat_id = None

    if not chat_id or chat_id >= 0 or not query.message or query.message.chat.id != chat_id:
        await safe_answer(query, "❌ Ошибка чата")
        return

    user = query.from_user
    if not user:
        return

    uname = display_name(user)
    is_new, total_count = await db.checkin_chat_user(chat_id, user.id, uname)

    if is_new:
        await safe_answer(query, "✅ Отлично! Вы внесены в базу участников чата.")
    else:
        await safe_answer(query, "ℹ️ Вы уже есть в базе этого чата!")

    if query.message:
        try:
            msg_text = query.message.text or query.message.caption or ""
            is_welcome = "успешно активирован" in msg_text
            new_text, kb = build_checkin_message(chat_id, total_count, is_welcome=is_welcome)
            await edit_smart_message(query.bot, chat_id, query.message.message_id, new_text, reply_markup=kb)
        except Exception as e:
            logging.debug(f"Could not edit checkin message: {e}")

@router.chat_member(ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION))
async def on_user_joined(event: ChatMemberUpdated):
    """Срабатывает когда участник вступает в чат или его добавляют инвайтом."""
    if event.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        user = event.new_chat_member.user
        if user and not user.is_bot:
            uname = display_name(user)
            await db.record_chat_user(event.chat.id, user.id, uname)

@router.message(F.new_chat_members)
async def on_new_chat_members(message: Message):
    """Срабатывает на сервисное сообщение о добавлении пользователей."""
    if not message.new_chat_members:
        return
    for user in message.new_chat_members:
        if not user.is_bot:
            uname = display_name(user)
            await db.record_chat_user(message.chat.id, user.id, uname)

class UserRecorderMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: Any, data: dict):
        chat = data.get("event_chat")
        user = data.get("event_from_user")

        # Фоллбэк на случай прямой передачи Message / CallbackQuery в тестах
        if not chat:
            if hasattr(event, "chat"):
                chat = event.chat
            elif hasattr(event, "message") and hasattr(event.message, "chat"):
                chat = event.message.chat

        if not user:
            if hasattr(event, "from_user"):
                user = event.from_user
            elif hasattr(event, "user"):
                user = event.user

        # The check-in callback owns its registration; otherwise a first
        # button press would always be reported as a duplicate.
        callback = getattr(event, "callback_query", None) or event
        payload = getattr(callback, "data", None)
        checkin = isinstance(payload, str) and payload.startswith("cb:checkin:")
        if (not checkin and chat and chat.type in ("group", "supergroup")
                and user and not getattr(user, "is_bot", False)):
            try:
                await db.record_chat_user(chat.id, user.id, display_name(user))
            except Exception as exc:
                logging.warning("Directory registration unavailable (%s)", type(exc).__name__)

        return await handler(event, data)

# Эмодзи для ачивок
ACH_ICONS = {
    "first_join": "🛡️",
    "multiclass": "🎭",
    "party_starter": "🎉",
    "party_hero": "⚡",
    "sheriff": "👑",
    "night_shift": "🌙",
}

async def try_unlock_achievement(bot: Bot, chat_id: int, user_id: int, ach_id: str):
    """Выдаёт ачивку и тихо уведомляет пользователя в ЛС."""
    unlocked = await db.unlock_achievement(chat_id, user_id, ach_id)
    if not unlocked:
        return  # уже была
    ach = db.ACHIEVEMENTS_DEF.get(ach_id)
    if not ach:
        return
    icon = ACH_ICONS.get(ach_id, "🏆")
    text = (
        f"🏅 <b>Новое достижение!</b>\n\n"
        f"{icon} <b>{ach['title']}</b>\n"
        f"<i>{ach['desc']}</i>"
    )
    try:
        await bot.send_message(
            chat_id=user_id,
            text=text,
            parse_mode=ParseMode.HTML,
            disable_notification=True  # беззвучно
        )
    except Exception:
        pass  # пользователь не начал диалог — ничего страшного


BOT_USERNAME: str = "tegerrbot"

def set_bot_username(username: str | None):
    global BOT_USERNAME
    if username:
        BOT_USERNAME = username.lstrip("@")

def get_bot_username() -> str:
    return BOT_USERNAME

async def process_join_achievements(bot: Bot | None, chat_id: int, user_id: int):
    """Централизованная выдача ачивок при вступлении в роль."""
    if bot:
        await try_unlock_achievement(bot, chat_id, user_id, "first_join")
    else:
        await db.unlock_achievement(chat_id, user_id, "first_join")

    # Мультикласс: если пользователь состоит в 3+ ролях
    try:
        user_roles_count = await db.count_user_roles(chat_id, user_id)
        if user_roles_count >= 3:
            if bot:
                await try_unlock_achievement(bot, chat_id, user_id, "multiclass")
            else:
                await db.unlock_achievement(chat_id, user_id, "multiclass")
    except Exception as e:
        logging.debug(f"Error checking multiclass: {e}")

    # Ночная активность: 00:00–06:00 UTC
    try:
        from datetime import datetime, timezone
        if 0 <= datetime.now(timezone.utc).hour < 6:
            if bot:
                await try_unlock_achievement(bot, chat_id, user_id, "night_shift")
            else:
                await db.unlock_achievement(chat_id, user_id, "night_shift")
    except Exception as e:
        logging.debug(f"Error checking night_shift: {e}")

async def send_smart_message(
    bot: Bot,
    chat_id: int,
    html_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    reply_to_message_id: int | None = None,
    receiver_user_id: int | None = None
) -> Message:
    """
    Отправляет сообщение в чат. Если указан receiver_user_id, сначала пробует отправить
    нативное эфемерное сообщение (видимое только отправителю).
    """
    safe_text = html_text if (html_text and html_text.strip()) else "📋 <b>Информация</b>"

    # 1. Пробуем нативное эфемерное сообщение в группе (видно только receiver_user_id)
    if receiver_user_id:
        try:
            return await bot.send_message(
                chat_id=chat_id,
                text=safe_text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                receiver_user_id=receiver_user_id
            )
        except Exception as exc:
            # Fallback only for a definite unsupported feature. Do not retry
            # ambiguous network failures or turn personal content into a group post.
            if not isinstance(exc, TelegramBadRequest) and "unsupported parameter" not in str(exc).lower():
                raise
            chat_id = receiver_user_id

    return await bot.send_message(
        chat_id=chat_id,
        text=safe_text,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup
    )

async def edit_smart_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    html_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    receiver_user_id: int | None = None
) -> Message | bool:
    """Редактирует сообщение, поддерживая нативные эфемерные сообщения и стандартные сообщения."""
    safe_text = html_text if (html_text and html_text.strip()) else "📋 <b>Информация</b>"

    # 1. Если сообщение эфемерное (передан receiver_user_id), пробуем edit_ephemeral_message_text
    if receiver_user_id:
        try:
            return await bot.edit_ephemeral_message_text(
                chat_id=chat_id, receiver_user_id=receiver_user_id,
                ephemeral_message_id=message_id, text=safe_text,
                parse_mode=ParseMode.HTML, reply_markup=reply_markup,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return True
            raise

    try:
        return await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=safe_text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup
        )
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            return True
        raise

def get_main_menu_keyboard(chat_id: int, is_private: bool = False, owner_id: int | None = None, bot_username: str | None = None) -> InlineKeyboardMarkup:
    """Главное меню с кнопкой Mini App, защитой по owner_id и кнопкой закрытия."""
    webapp_url = os.getenv("WEBAPP_URL")
    username = bot_username or get_bot_username()
    buttons = []

    if webapp_url:
        if is_private:
            url = f"{webapp_url}?chat_id={chat_id}"
            btn = InlineKeyboardButton(text="📱 Открыть Mini App", web_app=WebAppInfo(url=url))
        else:
            tg_app_link = f"https://t.me/{username}?startapp={chat_id}"
            btn = InlineKeyboardButton(text="📱 Открыть Mini App", url=tg_app_link)
        buttons.append([btn])

    owner_suffix = f":{owner_id}" if owner_id is not None else ""

    # 2 РЯД: Список ролей + Обновить
    buttons.append([
        InlineKeyboardButton(text="📋 Список ролей", callback_data=f"cb:list:{chat_id}{owner_suffix}"),
        InlineKeyboardButton(text="🔄 Обновить", callback_data=f"cb:menu:{chat_id}{owner_suffix}")
    ])

    # 3 РЯД: Справка + (если группа) Открыть в ЛС
    row_3 = [
        InlineKeyboardButton(text="❓ Справка", callback_data=f"cb:help:{chat_id}{owner_suffix}")
    ]
    if not is_private:
        row_3.append(InlineKeyboardButton(text="📩 Меню в ЛС", url=f"https://t.me/{username}?start=menu_{chat_id}"))
    buttons.append(row_3)

    # 4 РЯД: Закрыть меню
    if not is_private:
        buttons.append([
            InlineKeyboardButton(text="❌ Закрыть меню", callback_data=f"cb:close:{chat_id}{owner_suffix}")
        ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_back_keyboard(chat_id: int, is_private: bool = False, owner_id: int | None = None, bot_username: str | None = None) -> InlineKeyboardMarkup:
    """Кнопка возврата в главное меню."""
    webapp_url = os.getenv("WEBAPP_URL")
    username = bot_username or get_bot_username()
    buttons = []
    if webapp_url:
        if is_private:
            url = f"{webapp_url}?chat_id={chat_id}"
            btn = InlineKeyboardButton(text="📱 Открыть Mini App", web_app=WebAppInfo(url=url))
        else:
            tg_app_link = f"https://t.me/{username}?startapp={chat_id}"
            btn = InlineKeyboardButton(text="📱 Открыть Mini App", url=tg_app_link)
        buttons.append([btn])

    owner_suffix = f":{owner_id}" if owner_id is not None else ""
    back_row = [
        InlineKeyboardButton(text="⬅️ Назад в меню", callback_data=f"cb:menu:{chat_id}{owner_suffix}")
    ]
    if not is_private:
        back_row.append(InlineKeyboardButton(text="❌ Закрыть", callback_data=f"cb:close:{chat_id}{owner_suffix}"))
    buttons.append(back_row)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def is_group(message: Message) -> bool:
    if message.chat.type == ChatType.PRIVATE:
        await reply_temp(message, "⚡ Эта команда работает только в <b>группах</b>!", delay=TIMEOUT_WARNING)
        return False
    return True

async def check_admin(bot: Bot, message: Message) -> bool:
    return bool(message.from_user and await is_group_admin(bot, message.chat.id, message.from_user.id))

async def build_menu_text(chat_id: int, target_user: User | None = None) -> str:
    roles = await db.get_all_roles(chat_id)
    unique_members = await db.get_chat_unique_users_count(chat_id)

    user_str = ""
    if target_user:
        uname = display_name(target_user)
        user_str = f" (для {format_user_mention(target_user.id, uname)})"

    return (
        f"🛡️ <b>Управление ролями</b>{user_str}\n\n"
        "<blockquote>📊 <b>Статистика группы:</b>\n"
        f"• Активных ролей: <b>{len(roles)}</b>\n"
        f"• Участников в базе: <b>{unique_members}</b></blockquote>\n\n"
        "<i>Используйте кнопки ниже или откройте Mini App:</i>"
    )

async def build_roles_list_html(chat_id: int) -> str:
    return format_roles_list(await db.get_roles_with_members(chat_id))

@router.message(CommandStart())
async def start_cmd(message: Message, command: CommandObject):
    chat_id = message.chat.id
    is_priv = (message.chat.type == ChatType.PRIVATE)

    args = command.args or ""
    if args.startswith(("menu_", "join_", "role_")):
        user = message.from_user
        try:
            prefix, payload = args.split("_", 1)
            if prefix == "menu":
                target_chat_id = int(payload)
            else:
                role_name, group_id = payload.rsplit("_", 1)
                target_chat_id = int(group_id)
        except ValueError:
            await message.reply("Ссылка устарела. Откройте меню из группы.")
            return
        if not is_priv or not user or not (-2**53 < target_chat_id < 0) or not await group_member(message.bot, target_chat_id, user.id):
            await message.reply("Не удалось подтвердить участие. Откройте бота из нужной группы.")
            return
        if prefix == "menu":
            text = await build_menu_text(target_chat_id, target_user=user)
            keyboard = get_main_menu_keyboard(target_chat_id, is_private=True, owner_id=user.id)
            await send_smart_message(message.bot, chat_id, text, reply_markup=keyboard)
            return
        if prefix == "role":
            if not role_name.isascii() or not role_name.isdigit() or len(role_name) > 18:
                await message.reply("Некорректная ссылка на роль.")
                return
            role_name = await db.get_role_name_by_id(target_chat_id, int(role_name))
            if not role_name:
                await message.reply("Эта роль больше не существует.")
                return
        res = await db.join_role(target_chat_id, role_name, user.id, display_name(user))
        safe_name = html.escape(role_name)
        if res == "success":
            await message.reply(f"🎉 Вы вступили в роль <b>{safe_name}</b>!", parse_mode=ParseMode.HTML)
            await process_join_achievements(message.bot, target_chat_id, user.id)
        elif res == "already_in":
            await message.reply(f"Вы уже состоите в роли <b>{safe_name}</b>.", parse_mode=ParseMode.HTML)
        else:
            await message.reply("Эта роль больше не существует.")
        return

    html_text = await build_menu_text(chat_id, target_user=message.from_user)
    keyboard = get_main_menu_keyboard(
        chat_id,
        is_private=is_priv,
        owner_id=message.from_user.id if message.from_user else None
    )

    if not is_priv:
        _track_task(asyncio.create_task(sync_chat_administrators(message.bot, chat_id)))

    sent_msg = await send_smart_message(
        message.bot,
        chat_id,
        html_text,
        reply_markup=keyboard,
        receiver_user_id=message.from_user.id if not is_priv and message.from_user else None
    )
    if not is_priv and message.from_user:
        await _track_menu(message.bot, chat_id, message.from_user.id, sent_msg)
        _track_task(asyncio.create_task(_safe_delete_message(message.bot, chat_id, message.message_id)))


@router.message(Command("help"))
@router.message(Command("menu"))
async def help_cmd(message: Message):
    chat_id = message.chat.id
    is_priv = (message.chat.type == ChatType.PRIVATE)
    user = message.from_user
    owner_id = user.id if user else None

    # Мгновенно удаляем команду пользователя из группы, чтобы не засорять чат
    if not is_priv and message.message_id:
        _track_task(asyncio.create_task(_safe_delete_message(message.bot, chat_id, message.message_id, receiver_user_id=owner_id)))

    if not is_priv:
        _track_task(asyncio.create_task(sync_chat_administrators(message.bot, chat_id)))

    html_text = await build_menu_text(chat_id, target_user=user)
    keyboard = get_main_menu_keyboard(
        chat_id,
        is_private=is_priv,
        owner_id=owner_id
    )

    sent_msg = await send_smart_message(
        message.bot,
        chat_id,
        html_text,
        reply_markup=keyboard,
        receiver_user_id=owner_id if not is_priv else None
    )
    if not is_priv and owner_id:
        await _track_menu(message.bot, chat_id, owner_id, sent_msg)

async def _track_menu(bot, chat_id, user_id, message):
    if not message or message.chat.id != chat_id:
        return
    eph = getattr(message, "ephemeral_message_id", None)
    if eph or message.message_id:
        await menu_tracker.register_menu(
            bot, chat_id, user_id, message.message_id, auto_close_delay=TIMEOUT_MENU,
            ephemeral_message_id=eph,
        )


async def safe_answer(query: CallbackQuery, text: str | None = None):
    try:
        await query.answer(text=text)
    except Exception:
        pass

async def _menu_context(query: CallbackQuery):
    msg, user = query.message, query.from_user
    try:
        _, _, raw_id, *suffix = query.data.split(":")
        chat_id = int(raw_id)
        owner = int(suffix[0]) if suffix else None
        if len(suffix) > 1 or not chat_id or not msg or not user:
            raise ValueError
    except (ValueError, AttributeError):
        await safe_answer(query, "Обновите меню командой /menu.")
        return None
    private = msg.chat.type == ChatType.PRIVATE
    if owner is not None and owner != user.id:
        await safe_answer(query, "Это чужое меню. Откройте своё: /menu.")
        return None
    if private:
        if msg.chat.id != user.id or (chat_id != user.id and not await group_member(query.bot, chat_id, user.id)):
            await safe_answer(query, "Откройте меню заново из группы.")
            return None
    elif chat_id != msg.chat.id:
        await safe_answer(query, "Откройте исходную карточку в группе.")
        return None
    return chat_id, private, owner


async def _show_menu(query, context, text, keyboard):
    chat_id, private, owner = context
    msg = query.message
    try:
        if not private and owner is None:
            # Shared welcome/check-in card stays intact for other participants.
            sent = await send_smart_message(
                query.bot, chat_id, text, reply_markup=keyboard, receiver_user_id=query.from_user.id
            )
            await _track_menu(query.bot, chat_id, query.from_user.id, sent)
        else:
            eph = getattr(msg, "ephemeral_message_id", None)
            await edit_smart_message(
                query.bot, msg.chat.id, eph or msg.message_id, text, reply_markup=keyboard,
                receiver_user_id=owner if eph else None,
            )
    except Exception as exc:
        logging.warning("Could not display menu (%s)", type(exc).__name__)
        await safe_answer(query, "Откройте личный чат с ботом и нажмите /start.")
        return
    await safe_answer(query)


@router.callback_query(F.data.startswith("cb:menu:"))
async def cb_menu(query: CallbackQuery):
    context = await _menu_context(query)
    if not context:
        return
    chat_id, private, _ = context
    text = await build_menu_text(chat_id, target_user=query.from_user)
    keyboard = get_main_menu_keyboard(chat_id, is_private=private, owner_id=query.from_user.id)
    await _show_menu(query, context, text, keyboard)


@router.callback_query(F.data.startswith("cb:list:"))
async def cb_list(query: CallbackQuery):
    context = await _menu_context(query)
    if not context:
        return
    chat_id, private, _ = context
    text = await build_roles_list_html(chat_id)
    keyboard = get_back_keyboard(chat_id, is_private=private, owner_id=query.from_user.id)
    await _show_menu(query, context, text, keyboard)


@router.callback_query(F.data.startswith("cb:help:"))
async def cb_help_unified(query: CallbackQuery):
    context = await _menu_context(query)
    if not context:
        return
    chat_id, is_priv, _ = context
    owner_id = query.from_user.id
    bot_user = html.escape(get_bot_username())

    help_text = (
        "❓ <b>Справка по командам</b>\n\n"
        "👑 <b>Для администраторов:</b>\n"
        "<blockquote>"
        "• <code>/create &lt;роль&gt;</code> — создать новую роль\n"
        "• <code>/delete &lt;роль&gt;</code> — удалить роль\n"
        "• <code>/add &lt;роль&gt; @user</code> — добавить участника\n"
        "• <code>/notify &lt;роль&gt; &lt;текст&gt;</code> — срочный призыв роли\n"
        "• <code>/sync</code> — обновить список админов чата"
        "</blockquote>\n\n"
        "👥 <b>Для участников:</b>\n"
        "<blockquote>"
        "• <code>/all</code> — позвать всех участников чата\n"
        "• <code>/checkin</code> — перекличка (записаться в базу)\n"
        "• <code>/&lt;роль&gt;</code> — позвать участников роли\n"
        "• <code>/join &lt;роль&gt;</code> / <code>/leave &lt;роль&gt;</code> — вступить или выйти\n"
        "• <code>/party [места] [цель]</code> — собрать группу / пати\n"
        "• <code>/list</code> — список всех ролей"
        "</blockquote>\n\n"
        f"⚡ <b>Быстрый вызов (Inline):</b> <code>@{bot_user} dev</code>"
    )
    keyboard = get_back_keyboard(chat_id, is_private=is_priv, owner_id=owner_id)
    await _show_menu(query, context, help_text, keyboard)

@router.callback_query(F.data.startswith("cb:close:"))
async def cb_close(query: CallbackQuery):
    await safe_answer(query)

    chat_id = query.message.chat.id if query.message else None
    msg_id = query.message.message_id if query.message else None
    user_id = query.from_user.id if query.from_user else 0
    eph_id = getattr(query.message, "ephemeral_message_id", None) if query.message else None

    if not chat_id:
        try:
            parts = query.data.split(":")
            if len(parts) > 2 and parts[2]:
                chat_id = int(parts[2])
        except Exception:
            pass

    if chat_id and (msg_id or eph_id):
        await menu_tracker.close_menu(query.bot, chat_id, user_id, msg_id, ephemeral_message_id=eph_id)



@router.inline_query()
async def inline_query_handler(query: InlineQuery):
    try:
        query_text = query.query.strip().lower()

        webapp_url = os.getenv("WEBAPP_URL")
        if webapp_url:
            default_thumb = f"{webapp_url.rstrip('/')}/assets/teger.png"
        else:
            default_thumb = "https://cdn-icons-png.flaticon.com/512/9402/9402126.png"

        results = []
        seen_ids = set()

        def add_result(article: InlineQueryResultArticle):
            if article.id not in seen_ids:
                seen_ids.add(article.id)
                results.append(article)

        # 1. Призыв всех участников /all
        if not query_text or "all".startswith(query_text) or "все".startswith(query_text):
            add_result(
                InlineQueryResultArticle(
                    id="inline_cmd_all",
                    title="👥 /all — Позвать ВСЕХ участников чата",
                    description="Призыв всех участников этой группы",
                    thumbnail_url=default_thumb,
                    input_message_content=InputTextMessageContent(
                        message_text="/all",
                        parse_mode=ParseMode.HTML
                    )
                )
            )

        # 2. Сбор группы /party
        if not query_text or query_text.startswith("party") or query_text.startswith("пати") or query_text.startswith("сбор"):
            p_args = query_text.split()[1:] if query_text else []
            p_slots = 5
            p_title_parts = []
            for a in p_args:
                if a.isdecimal() and len(a) <= 2 and 2 <= int(a) <= 10:
                    p_slots = int(a)
                else:
                    p_title_parts.append(a)
            p_title = " ".join(p_title_parts) if p_title_parts else "Группа"

            add_result(
                InlineQueryResultArticle(
                    id="inline_cmd_party",
                    title=f"🎮 /party — Собрать группу: {p_title} ({p_slots} чел.)",
                    description=f"Отправляет /party {p_slots} {p_title}",
                    thumbnail_url=default_thumb,
                    input_message_content=InputTextMessageContent(
                        message_text=f"/party {p_slots} {p_title}",
                        parse_mode=ParseMode.HTML
                    )
                )
            )

        # 3. Список ролей /list
        if not query_text or "list".startswith(query_text) or "роли".startswith(query_text) or "список".startswith(query_text):
            add_result(
                InlineQueryResultArticle(
                    id="inline_cmd_list",
                    title="📋 /list — Список ролей чата",
                    description="Просмотр списка ролей этой группы",
                    thumbnail_url=default_thumb,
                    input_message_content=InputTextMessageContent(
                        message_text="/list",
                        parse_mode=ParseMode.HTML
                    )
                )
            )

        # 4. Если введен конкретный текст (название роли, например @bot dev или @bot admin)
        if query_text and query_text not in ("all", "party", "list", "все", "пати", "сбор", "роли", "список"):
            clean_role = query_text.lstrip("/")
            add_result(
                InlineQueryResultArticle(
                    id=f"inline_cmd_role_{clean_role}",
                    title=f"🛡️ /{clean_role} — Позвать участников роли",
                    description=f"Призыв участников роли {clean_role} в этой группе",
                    thumbnail_url=default_thumb,
                    input_message_content=InputTextMessageContent(
                        message_text=f"/{clean_role}",
                        parse_mode=ParseMode.HTML
                    )
                )
            )

        await query.answer(results=results[:50], cache_time=1, is_personal=True)

    except Exception as e:
        print(f"Inline error: {e}")
        fallback = [
            InlineQueryResultArticle(
                id="prompt_fallback",
                title="📢 Призыв роли",
                description="Введите название роли (например: dev или all)",
                input_message_content=InputTextMessageContent(
                    message_text="💡 Введите название роли после <code>@tegerrbot</code> для призыва.",
                    parse_mode=ParseMode.HTML
                )
            )
        ]
        await query.answer(fallback, cache_time=0, is_personal=True)

@router.message(Command("alias"))
async def alias_role(message: Message, command: CommandObject, bot: Bot):
    if not await is_group(message): return
    if not await check_admin(bot, message):
        await reply_temp(message, "👑 Только для администраторов!", delay=TIMEOUT_WARNING)
        return

    if not command.args or len(command.args.split()) < 2:
        await reply_temp(message, "💡 Использование: <code>/alias &lt;роль&gt; &lt;алиас&gt;</code>\nНапример: <code>/alias minecraft майн</code>", delay=TIMEOUT_USAGE)
        return

    parts = command.args.split(maxsplit=1)
    role_name = parts[0]
    alias_name = parts[1]
    chat_id = message.chat.id

    res = await db.add_role_alias(chat_id, role_name, alias_name)
    if res == "success":
        await reply_temp(message, f"✅ Алиас <b>{html.escape(alias_name)}</b> успешно привязан к роли <b>{html.escape(role_name)}</b>.", delay=TIMEOUT_SUCCESS)
    elif res == "exists":
        await reply_temp(message, f"⚠️ Алиас <b>{html.escape(alias_name)}</b> уже существует в этом чате.", delay=TIMEOUT_WARNING)
    elif res == "not_found":
        await reply_temp(message, f"❌ Роли <b>{html.escape(role_name)}</b> не найдено.", delay=TIMEOUT_WARNING)

@router.message(Command("unalias"))
async def unalias_role(message: Message, command: CommandObject, bot: Bot):
    if not await is_group(message): return
    if not await check_admin(bot, message):
        await reply_temp(message, "👑 Только для администраторов!", delay=TIMEOUT_WARNING)
        return

    if not command.args:
        await reply_temp(message, "💡 Использование: <code>/unalias &lt;алиас&gt;</code>", delay=TIMEOUT_USAGE)
        return

    alias_name = command.args.split()[0]
    chat_id = message.chat.id

    if await db.remove_role_alias(chat_id, alias_name):
        await reply_temp(message, f"🗑 Алиас <b>{html.escape(alias_name)}</b> успешно удален.", delay=TIMEOUT_SUCCESS)
    else:
        await reply_temp(message, f"❓ Алиас <b>{html.escape(alias_name)}</b> не найден.", delay=TIMEOUT_WARNING)

@router.message(Command("create"))
async def create_role(message: Message, command: CommandObject, bot: Bot):
    if not await is_group(message): return
    if not await check_admin(bot, message):
        await reply_temp(message, "👑 Только для администраторов!", delay=TIMEOUT_WARNING)
        return

    if not command.args:
        await reply_temp(message, "💡 Использование: <code>/create &lt;название&gt;</code>", delay=TIMEOUT_USAGE)
        return

    role_name = command.args.split()[0]
    chat_id = message.chat.id

    if await db.create_role(chat_id, role_name):
        keyboard = get_main_menu_keyboard(
            chat_id,
            is_private=False,
            owner_id=message.from_user.id if message.from_user else None,
            bot_username=get_bot_username()
        )
        await reply_temp(
            message,
            f"✅ Роль 🛡️ <b>{html.escape(role_name)}</b> успешно создана!",
            delay=TIMEOUT_SUCCESS,
            reply_markup=keyboard
        )
        # Ачивка: создатель ролей
        await try_unlock_achievement(bot, chat_id, message.from_user.id, "sheriff")
    else:
        await reply_temp(message, f"⚠️ Роль <b>{html.escape(role_name)}</b> уже существует.", delay=TIMEOUT_WARNING)

@router.message(Command("delete"))
async def delete_role(message: Message, command: CommandObject, bot: Bot):
    if not await is_group(message): return
    if not await check_admin(bot, message):
        await reply_temp(message, "👑 Только для администраторов!", delay=TIMEOUT_WARNING)
        return

    if not command.args:
        await reply_temp(message, "💡 Использование: <code>/delete &lt;название&gt;</code>", delay=TIMEOUT_USAGE)
        return

    raw_name = command.args.split()[0]
    chat_id = message.chat.id
    role_name = await db.resolve_role_name(chat_id, raw_name)

    if await db.delete_role(chat_id, role_name):
        await reply_temp(message, f"🗑 Роль <b>{html.escape(role_name)}</b> удалена.", delay=TIMEOUT_SUCCESS)
    else:
        await reply_temp(message, f"❓ Роли <b>{html.escape(role_name)}</b> не найдено.", delay=TIMEOUT_WARNING)

@router.message(Command("join"))
async def join_role(message: Message, command: CommandObject):
    if not await is_group(message): return

    if not command.args:
        await reply_temp(message, "💡 Использование: <code>/join &lt;название&gt;</code>", delay=TIMEOUT_USAGE)
        return

    raw_name = command.args.split()[0]
    chat_id = message.chat.id
    role_name = await db.resolve_role_name(chat_id, raw_name)
    user = message.from_user
    username = display_name(user)

    result = await db.join_role(chat_id, role_name, user.id, username)

    if result == "success":
        await reply_temp(message, f"🎉 Вы вступили в роль 🛡️ <b>{html.escape(role_name)}</b>!", delay=TIMEOUT_SUCCESS)
        await process_join_achievements(message.bot, chat_id, user.id)
    elif result == "already_in":
        await reply_temp(message, f"ℹ️ Вы уже состоите в роли <b>{html.escape(role_name)}</b>.", delay=TIMEOUT_WARNING)
    elif result == "not_found":
        await reply_temp(message, f"❌ Роли <b>{html.escape(role_name)}</b> не найдено.", delay=TIMEOUT_WARNING)

@router.message(Command("leave"))
async def leave_role(message: Message, command: CommandObject):
    if not await is_group(message): return

    if not command.args:
        await reply_temp(message, "💡 Использование: <code>/leave &lt;название&gt;</code>", delay=TIMEOUT_USAGE)
        return

    raw_name = command.args.split()[0]
    chat_id = message.chat.id
    role_name = await db.resolve_role_name(chat_id, raw_name)

    if await db.leave_role(chat_id, role_name, message.from_user.id):
        await reply_temp(message, f"👋 Вы покинули роль <b>{html.escape(role_name)}</b>.", delay=TIMEOUT_SUCCESS)
    else:
        await reply_temp(message, f"ℹ️ Вы не состоите в роли <b>{html.escape(role_name)}</b>.", delay=TIMEOUT_WARNING)

@router.message(Command("list"))
async def list_roles(message: Message):
    if not await is_group(message): return

    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else None

    # Мгновенно удаляем команду пользователя
    if message.message_id:
        _track_task(asyncio.create_task(_safe_delete_message(message.bot, chat_id, message.message_id, receiver_user_id=user_id)))

    html_text = await build_roles_list_html(chat_id)
    keyboard = get_main_menu_keyboard(
        chat_id,
        is_private=False,
        owner_id=user_id
    )

    sent_msg = await send_smart_message(
        message.bot,
        chat_id,
        html_text,
        reply_markup=keyboard,
        receiver_user_id=user_id
    )
    if message.from_user:
        await _track_menu(message.bot, chat_id, message.from_user.id, sent_msg)


@router.message(Command("send"))
async def send_custom_msg(message: Message, command: CommandObject, bot: Bot):
    user_id = message.from_user.id if message.from_user else 0
    is_owner = check_is_owner(user_id)

    if not is_owner:
        if message.chat.type == ChatType.PRIVATE or not await check_admin(bot, message):
            await reply_temp(
                message,
                "⛔ У вас нет доступа к этой команде.",
                delay=TIMEOUT_WARNING
            )
            return

    if not command.args or len(command.args.split()) < 2:
        await reply_temp(message, "💡 Использование: <code>/send &lt;chat_id&gt; &lt;текст сообщения&gt;</code>", delay=TIMEOUT_USAGE)
        return

    parts = command.args.split(maxsplit=1)
    target_chat_id = parts[0].strip()
    msg_text = parts[1]

    # Безопасные цели: не-владельцам разрешено отправлять только в текущий чат или явно заданные цели
    if not is_owner:
        allowed_targets_env = os.getenv("ALLOWED_SEND_TARGETS", "")
        allowed_targets = {t.strip() for t in allowed_targets_env.split(",") if t.strip()}
        allowed_targets.add(str(message.chat.id))

        if target_chat_id not in allowed_targets:
            await reply_temp(
                message,
                "⛔ Отправка в сторонние чаты запрещена. Доступна только владельцу бота.",
                delay=TIMEOUT_WARNING
            )
            return

    # Ограничение частоты отправки (cooldown)
    now = time.monotonic()
    last_send = _send_cooldowns.get(user_id, 0.0)
    cooldown = 5 if is_owner else SEND_COOLDOWN_SECONDS
    if now - last_send < cooldown:
        rem = int(cooldown - (now - last_send)) + 1
        await reply_temp(
            message,
            f"⏳ Ограничение частоты: подождите {rem} сек. перед повторной отправкой.",
            delay=TIMEOUT_WARNING
        )
        return

    try:
        await bot.send_message(chat_id=target_chat_id, text=msg_text, parse_mode=ParseMode.HTML)
        _send_cooldowns[user_id] = now
        await reply_temp(message, f"✅ Сообщение успешно отправлено в <code>{target_chat_id}</code>!", delay=TIMEOUT_SUCCESS)
    except Exception as exc:
        logging.warning("Send failed (%s)", type(exc).__name__)
        await reply_temp(message, "Не удалось отправить сообщение.", delay=TIMEOUT_WARNING)

@router.message(Command("notify"))
async def notify_role(message: Message, command: CommandObject, bot: Bot):
    if not await is_group(message): return
    if not await check_admin(bot, message):
        await reply_temp(message, "👑 Только для администраторов!", delay=TIMEOUT_WARNING)
        return

    if not command.args or len(command.args.split()) < 2:
        await reply_temp(message, "💡 Использование: <code>/notify &lt;роль&gt; &lt;текст уведомления&gt;</code>", delay=TIMEOUT_USAGE)
        return

    parts = command.args.split(maxsplit=1)
    raw_name = parts[0]
    notice_text = parts[1]
    chat_id = message.chat.id
    role_name = await db.resolve_role_name(chat_id, raw_name)

    emoji = html.escape(await db.get_role_emoji(chat_id, role_name))
    members = await db.get_role_members(chat_id, role_name)

    if not members:
        await reply_temp(message, f"❌ В роли {emoji} <b>{html.escape(role_name)}</b> пока нет участников или она не существует.", delay=TIMEOUT_WARNING)
        return

    mentions_list = [format_user_mention(uid, uname) for uid, uname in members]
    mentions_str = ", ".join(f"👤 {m}" for m in mentions_list)

    text = (
        f"🚨 <b>УВЕДОМЛЕНИЕ ДЛЯ {emoji} {html.escape(role_name)}</b> ({len(members)} чел.)\n\n"
        f"<blockquote>📢 <i>«{html.escape(notice_text)}»</i></blockquote>\n"
        f"<blockquote>{mentions_str}</blockquote>"
    )
    await message.reply(text, parse_mode=ParseMode.HTML)

    sender_un = display_name(message.from_user)
    await db.add_audit_log(chat_id, message.from_user.id, sender_un, "Уведомление роли", f"Роль: {role_name}")

@router.message(Command("add"))
async def add_to_role(message: Message, command: CommandObject, bot: Bot):
    if not await is_group(message): return
    if not await check_admin(bot, message):
        await reply_temp(message, "👑 Только для администраторов!", delay=TIMEOUT_WARNING)
        return

    if not command.args:
        await reply_temp(
            message,
            "💡 <b>Способы добавления в роль:</b>\n"
            "• <code>/add &lt;роль&gt; @username</code> (можно несколько через пробел)\n"
            "• Ответом на сообщение человека: <code>/add &lt;роль&gt;</code>",
            delay=TIMEOUT_USAGE
        )
        return

    args_list = command.args.split()
    raw_name = args_list[0]
    chat_id = message.chat.id
    role_name = await db.resolve_role_name(chat_id, raw_name)
    sender_un = display_name(message.from_user)

    raw_usernames = args_list[1:]
    if raw_usernames:
        if len(raw_usernames) > 50:
            await reply_temp(message, "Добавляйте не больше 50 человек за раз.")
            return
        try:
            result = await db.add_handles(chat_id, raw_usernames, role_name, message.from_user.id, sender_un)
        except ValueError:
            await reply_temp(message, "Проверьте @username или ответьте на сообщение участника.")
            return
        if result["status"] == "not_found":
            await reply_temp(message, "Роль не найдена в этом чате.")
            return
        added = result["members"]
        already = result["existing"]

        msg_parts = []
        if added:
            msg_parts.append(f"✅ Добавлены в <b>{html.escape(role_name)}</b>: {', '.join(added)}")
        if already:
            msg_parts.append(f"ℹ️ Уже в роли: {', '.join(already)}")
        await reply_temp(message, "\n".join(msg_parts), delay=TIMEOUT_SUCCESS)
        return

    if message.reply_to_message:
        target_user = message.reply_to_message.from_user
        if not target_user or target_user.is_bot:
            await reply_temp(message, "Ответьте на сообщение участника группы.")
            return
        clean_username = display_name(target_user)
        result = await db.join_role(chat_id, role_name, target_user.id, clean_username)
        user_mention = format_user_mention(target_user.id, clean_username)

        if result == "success":
            await db.add_audit_log(chat_id, message.from_user.id, sender_un, "Добавление в роль", f"{clean_username} -> {role_name}")
            await reply_temp(message, f"✅ Пользователь {user_mention} добавлен в роль <b>{html.escape(role_name)}</b>!", delay=TIMEOUT_SUCCESS)
        elif result == "already_in":
            await reply_temp(message, f"ℹ️ Пользователь {user_mention} уже состоит в этой роли.", delay=TIMEOUT_WARNING)
        elif result == "not_found":
            await reply_temp(message, f"❌ Роли <b>{html.escape(role_name)}</b> не найдено.", delay=TIMEOUT_WARNING)
        return

    await reply_temp(
        message,
        "💡 Укажите юзернейм через @ или ответьте на сообщение:\n<code>/add &lt;роль&gt; @username</code>",
        delay=TIMEOUT_USAGE
    )

@router.message(Command("sync"))
async def cmd_sync(message: Message, bot: Bot):
    if not await is_group(message): return

    if message.message_id:
        _track_task(asyncio.create_task(_safe_delete_message(bot, message.chat.id, message.message_id, receiver_user_id=message.from_user.id if message.from_user else None)))

    if not await check_admin(bot, message):
        await reply_temp(message, "⛔ Эта команда доступна только <b>администраторам</b> группы.", delay=TIMEOUT_WARNING)
        return

    status_msg = await message.reply("🔄 Синхронизирую администраторов и участников группы...")
    synced = await sync_chat_administrators(bot, message.chat.id)
    all_users = await db.get_all_chat_users(message.chat.id)

    await status_msg.edit_text(
        f"✅ <b>Синхронизация завершена!</b>\n\n"
        f"• Синхронизировано администраторов: <b>{synced}</b>\n"
        f"• Всего зарегистрировано участников: <b>{len(all_users)}</b> чел.\n\n"
        f"💡 <i>Новые участники при входе или открытии Mini App добавляются автоматически.</i>",
        parse_mode=ParseMode.HTML
    )
    schedule_delete(bot, message.chat.id, status_msg.message_id, delay_seconds=TIMEOUT_SYNC)

@router.message(Command("all"))
@router.message(Command("everyone"))
async def call_all_members(message: Message, bot: Bot):
    if not await is_group(message): return
    chat_id = message.chat.id

    # Ограничение частоты для массовых упоминаний (/all, /everyone)
    now = time.monotonic()
    last_all = _all_cooldowns.get(chat_id, 0.0)
    if now - last_all < ALL_COOLDOWN_SECONDS:
        rem = int(ALL_COOLDOWN_SECONDS - (now - last_all)) + 1
        await reply_temp(
            message,
            f"⏳ Массовый призыв уже использовался недавно. Подождите {rem} сек.",
            delay=TIMEOUT_WARNING
        )
        return

    if message.from_user:
        user = message.from_user
        uname = display_name(user)
        await db.record_chat_user(chat_id, user.id, uname)

    members = await db.get_all_chat_users(chat_id)
    if not members:
        # Автоматически пытаемся синхронизировать админов, если база пустая
        await sync_chat_administrators(bot, chat_id)
        members = await db.get_all_chat_users(chat_id)

    if not members:
        await reply_temp(message, "👥 В группе пока нет зарегистрированных участников.\nИспользуйте /sync для подтягивания админов.", delay=TIMEOUT_WARNING)
        return

    # В больших группах массовый призыв разрешён только администраторам
    if len(members) >= LARGE_ROLE_THRESHOLD and not await check_admin(bot, message):
        await reply_temp(
            message,
            f"👑 Массовый призыв в больших группах ({len(members)} чел.) доступен только администраторам.",
            delay=TIMEOUT_WARNING
        )
        return

    _all_cooldowns[chat_id] = now

    # Лимит получателей для защиты от спама и блокировок Telegram
    total_count = len(members)
    if len(members) > MAX_MENTIONS_LIMIT:
        members = members[:MAX_MENTIONS_LIMIT]

    count_label = f"первые {MAX_MENTIONS_LIMIT} из {total_count}" if total_count > MAX_MENTIONS_LIMIT else f"{len(members)}"

    if len(members) <= 12:
        mentions_list = [format_user_mention(uid, uname) for uid, uname in members]
        mentions_str = ", ".join(f"👤 {m}" for m in mentions_list)

        text = (
            f"📢 <b>Призыв ВСЕХ участников чата!</b> ({count_label} чел.)\n"
            f"<blockquote>{mentions_str}</blockquote>"
        )
        await message.reply(text, parse_mode=ParseMode.HTML)
    else:
        # Разбиваем на батчи по 8 человек: ограничиваем длину сообщения; уведомления зависят от Telegram
        await message.reply(f"📢 <b>Призыв ВСЕХ участников чата!</b> ({count_label} чел.):", parse_mode=ParseMode.HTML)
        batch_size = 8
        for i in range(0, len(members), batch_size):
            chunk = members[i:i + batch_size]
            chunk_mentions = ", ".join(f"👤 {format_user_mention(uid, uname)}" for uid, uname in chunk)
            await message.answer(f"<blockquote>{chunk_mentions}</blockquote>", parse_mode=ParseMode.HTML)
            await asyncio.sleep(0.6)

router.callback_query.register(handle_party_callback, F.data.startswith("pty:"))

@router.message(Command("party"))
async def create_party_cmd(message: Message, command: CommandObject):
    if not await is_group(message): return

    args = command.args.split() if command.args else []
    max_slots = 5
    title_parts = []

    for arg in args:
        if arg.isdecimal() and len(arg) <= 2 and 2 <= int(arg) <= 10:
            max_slots = int(arg)
        else:
            title_parts.append(arg)

    title = " ".join(title_parts) if title_parts else "Группа"
    if len(title) > 150:
        await reply_temp(message, "Сократите название до 150 символов.")
        return
    user = message.from_user
    creator_name = display_name(user)

    party_id = await db.create_party(
        chat_id=message.chat.id,
        creator_id=user.id,
        creator_name=creator_name,
        title=title,
        max_slots=max_slots
    )

    party_data = await db.get_party(party_id)
    text, kb = format_party_message(party_data)
    try:
        msg = await send_smart_message(message.bot, message.chat.id, text, reply_markup=kb)
        await db.set_party_message_id(party_id, msg.message_id)
    except Exception:
        await db.cancel_party(party_id, user.id)
        raise
    # Мгновенно удаляем команду пользователя из группы
    _track_task(asyncio.create_task(_safe_delete_message(message.bot, message.chat.id, message.message_id)))

    # Ачивка за первый стак
    await db.unlock_achievement(message.chat.id, user.id, "party_starter")

@router.message(Command("party_title"))
async def change_party_title_cmd(message: Message, command: CommandObject, bot: Bot):
    if not await is_group(message): return
    if not command.args:
        await reply_temp(message, "💡 Использование: ответом на карточку сбора укажите <code>/party_title Новое название</code>", delay=TIMEOUT_USAGE)
        return

    if not message.reply_to_message:
        await reply_temp(message, "⚠️ Отправьте эту команду ответом на карточку сбора пати!", delay=TIMEOUT_WARNING)
        return

    reply_msg_id = message.reply_to_message.message_id
    async with db.get_db() as conn:
        cursor = await conn.execute('SELECT id, creator_id FROM parties WHERE chat_id = ? AND message_id = ?', (message.chat.id, reply_msg_id))
        p = await cursor.fetchone()

    if not p:
        await reply_temp(message, "❌ Сбор не найден или уже завершен.", delay=TIMEOUT_WARNING)
        return

    party_id, creator_id = p[0], p[1]
    is_creator = (message.from_user.id == creator_id)
    if not is_creator and not await check_admin(bot, message):
        await reply_temp(message, "⛔ Изменить название может только организатор сбора!", delay=TIMEOUT_WARNING)
        return

    new_title = command.args.strip()
    if len(new_title) > 150:
        await reply_temp(message, "Сократите название до 150 символов.")
        return
    async with card_lock(party_id):
        updated = await db.update_party_title(party_id, new_title)
        if not updated:
            await reply_temp(message, "Сбор закрыт или название не задано.")
        elif await render_card(bot, updated):
            await reply_temp(message, f"Название изменено на «{html.escape(new_title)}».", delay=TIMEOUT_SUCCESS)
        else:
            await reply_temp(message, "Название записано. Telegram не смог обновить карточку.")

# Набор имён команд, зарегистрированных в роутере — строится один раз при старте.
# Так dynamic_role_call никогда не обрабатывает «свои» команды.
KNOWN_COMMANDS: set[str] = set()

def _collect_known_commands() -> None:
    """Собирает все команды, зарегистрированные в router, в KNOWN_COMMANDS."""
    for handler in router.message.handlers:
        for flt in getattr(handler, 'filters', []):
            obj = flt.callback if hasattr(flt, 'callback') else flt
            if isinstance(obj, (Command, CommandStart)):
                cmds = getattr(obj, 'commands', [])
                for cmd in cmds:
                    name = cmd.command if hasattr(cmd, 'command') else str(cmd)
                    KNOWN_COMMANDS.add(name.lower())

    fallback = {
        "start", "help", "menu", "sync", "create", "delete", "join", "leave",
        "list", "add", "all", "everyone", "notify", "send", "party", "party_title",
        "alias", "unalias", "checkin", "check_in", "init", "чекин", "чекине", "чек", "перекличка"
    }
    KNOWN_COMMANDS.update(fallback)


@router.message(F.text.startswith("/"))
async def dynamic_role_call(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        return

    if message.from_user:
        user = message.from_user
        uname = display_name(user)
        await db.record_chat_user(message.chat.id, user.id, uname)

    cmd_parts = message.text[1:].split()
    if not cmd_parts:
        return
    raw_cmd = cmd_parts[0]
    command_text = raw_cmd.split('@')[0].lower()
    if not command_text:
        return

    if command_text in KNOWN_COMMANDS:
        return

    chat_id = message.chat.id
    role_name = await db.resolve_role_name(chat_id, command_text)

    emoji = html.escape(await db.get_role_emoji(chat_id, role_name))
    members = await db.get_role_members(chat_id, role_name)

    if members:
        # Для больших групп (10+ участников в роли) вызов доступен только администраторам
        if len(members) >= LARGE_ROLE_THRESHOLD:
            if not await check_admin(message.bot, message):
                await reply_temp(
                    message,
                    f"👑 Призыв роли {emoji} <b>{html.escape(role_name)}</b> с большим числом участников ({len(members)} чел.) доступен только администраторам.",
                    delay=TIMEOUT_WARNING
                )
                return

        # Ограничение частоты вызова ролей (cooldown)
        now = time.monotonic()
        last_role_call = _role_call_cooldowns.get((chat_id, role_name), 0.0)
        if now - last_role_call < ROLE_CALL_COOLDOWN_SECONDS:
            rem = int(ROLE_CALL_COOLDOWN_SECONDS - (now - last_role_call)) + 1
            await reply_temp(
                message,
                f"⏳ Роль {emoji} <b>{html.escape(role_name)}</b> уже вызывалась недавно. Подождите {rem} сек.",
                delay=TIMEOUT_WARNING
            )
            return

        total_count = len(members)
        if len(members) > MAX_MENTIONS_LIMIT:
            members = members[:MAX_MENTIONS_LIMIT]

        _role_call_cooldowns[(chat_id, role_name)] = now

        mentions_list = [format_user_mention(uid, uname) for uid, uname in members]
        mentions_str = ", ".join(f"👤 {m}" for m in mentions_list)

        count_label = f"первые {MAX_MENTIONS_LIMIT} из {total_count}" if total_count > MAX_MENTIONS_LIMIT else f"{len(members)}"
        text = (
            f"📢 <b>Призыв участников {emoji} {html.escape(role_name)}!</b> ({count_label} чел.)\n"
            f"<blockquote>{mentions_str}</blockquote>"
        )
        await message.reply(text, parse_mode=ParseMode.HTML)
