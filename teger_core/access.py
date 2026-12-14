"""Telegram identity and membership policy shared by chat commands and Mini App."""

import logging
import os
import time

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

log = logging.getLogger(__name__)
BOT = web.AppKey("bot", object)
INIT_MAX_AGE_SECONDS = 3600
CLOCK_SKEW_SECONDS = 60
ADMIN_STATUSES = frozenset({"creator", "administrator"})


def bot_for(request: web.Request):
    return request.app.get(BOT) or request.app.get("bot")


def display_name(user) -> str:
    """Never represent a free-form first name as a verified @handle."""
    if user.username:
        return f"@{user.username}"
    name = (user.first_name or "").strip() or f"User {user.id}"
    return f"· {name}" if name.startswith("@") else name


def get_authenticated_user(request: web.Request) -> dict | None:
    raw = request.headers.get("X-Telegram-Init-Data")
    bot = bot_for(request)
    token = bot.token if bot else os.getenv("TOKEN")
    if not raw or len(raw) > 8192 or not token:
        return None
    try:
        data = safe_parse_webapp_init_data(token, raw)
        age = time.time() - data.auth_date.timestamp()
        if not -CLOCK_SKEW_SECONDS <= age <= INIT_MAX_AGE_SECONDS:
            return None
        user = data.user
        if not user or user.is_bot or user.id <= 0:
            return None
        return {
            "id": user.id, "first_name": user.first_name, "username": user.username,
            "is_bot": False, "label": display_name(user),
        }
    except (ValueError, TypeError, OverflowError, OSError):
        # Parsing errors can contain the signed payload. Never log the exception.
        return None


def get_request_user(request: web.Request, fallback_user=None) -> dict | None:
    """Compatibility entry point. Never trust a client-provided fallback."""
    return get_authenticated_user(request)


def check_is_owner(user_id: int | str | None) -> bool:
    try:
        return bool(user_id) and int(user_id) == int(os.environ.get("OWNER_ID", ""))
    except (ValueError, TypeError):
        return False


def check_admin_access(request: web.Request, fallback_user_id=None) -> bool:
    actor = get_authenticated_user(request)
    return bool(actor and check_is_owner(actor["id"]))


def is_present(member) -> bool:
    return member.status in {"member", *ADMIN_STATUSES} or (
        member.status == "restricted" and getattr(member, "is_member", False) is True
    )


async def group_member(bot, chat_id: int, user_id: int):
    if not bot or chat_id >= 0 or user_id <= 0:
        return None
    try:
        profile = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return profile if is_present(profile) else None
    except Exception as exc:
        log.warning("Group membership unavailable (%s)", type(exc).__name__)
        return None


async def is_group_admin(bot, chat_id: int, user_id: int) -> bool:
    member = await group_member(bot, chat_id, user_id)
    return bool(member and member.status in ADMIN_STATUSES)


async def check_chat_access(request: web.Request, chat_id: int, user_id: int) -> bool:
    return await group_member(bot_for(request), chat_id, user_id) is not None


async def check_chat_admin_permission(request: web.Request, chat_id: int, user_id: int) -> bool:
    return await is_group_admin(bot_for(request), chat_id, user_id)
