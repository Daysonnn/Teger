"""Teger Mini App HTTP adapter. No business mutations before authentication."""

import logging
import time
import re
from collections.abc import Mapping
from pathlib import Path

from aiohttp import web
from cachetools import TTLCache

import database as db
from teger_core.access import (
    ADMIN_STATUSES,
    BOT,
    bot_for,
    check_admin_access,  # re-exported for existing integrations
    check_chat_access,
    check_chat_admin_permission,
    check_is_owner,
    display_name,
    get_authenticated_user,
    get_request_user,
    group_member,
)
from teger_core.roster import normalize_handle

BASE_DIR = Path(__file__).resolve().parent
WEB = BASE_DIR / "web"
log = logging.getLogger(__name__)
routes = web.RouteTableDef()
RequestKey = getattr(web, 'RequestKey', web.AppKey)
ACTOR = RequestKey('actor', dict)
PAYLOAD = RequestKey('payload', dict)
MAX_JSON_BYTES = 64 * 1024
MAX_HANDLES = 50
MAX_ID = (1 << 53) - 1


class ApiLimits:
    """Bound work per authenticated user and across the server process."""
    def __init__(self):
        self.buckets = TTLCache(maxsize=16384, ttl=120)
        self.active = 0

    def take(self, actor_id, method):
        if self.active >= 64:
            return False
        write = method == "POST"
        capacity, per_second = (12, 0.5) if write else (30, 1.5)
        key = (actor_id, write)
        now = time.monotonic()
        tokens, last = self.buckets.get(key, (capacity, now))
        tokens = min(capacity, tokens + max(0, now - last) * per_second)
        if tokens < 1:
            return False
        self.buckets[key] = (tokens - 1, now)
        return True


LIMITS = web.AppKey("api_limits", ApiLimits)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@web.middleware
async def api_guard(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    limits = request.app[LIMITS]
    counted = False
    try:
        actor = get_authenticated_user(request)
        if not actor:
            raise ApiError(401, "Откройте Mini App заново из Telegram.")
        if not limits.take(actor["id"], request.method):
            raise ApiError(429, "Слишком много запросов. Попробуйте чуть позже.")
        limits.active += 1
        counted = True
        request[ACTOR] = actor
        if request.method == "POST":
            if request.content_type != "application/json":
                raise ApiError(415, "Ожидается JSON.")
            try:
                payload = await request.json()
            except (ValueError, UnicodeError, RecursionError):
                raise ApiError(400, "Не удалось прочитать данные.") from None
            if not isinstance(payload, dict):
                raise ApiError(400, "Ожидается объект JSON.")
            request[PAYLOAD] = payload
        response = await handler(request)
    except ApiError as exc:
        response = web.json_response({"error": str(exc)}, status=exc.status)
    except web.HTTPException as exc:
        response = web.json_response({"error": exc.reason}, status=exc.status)
    except Exception as exc:
        # Never return a raw SQLite/Telegram error or signed data to a client.
        log.error("Mini App request failed (%s)", type(exc).__name__)
        response = web.json_response({"error": "Не удалось выполнить операцию."}, status=500)
    finally:
        if counted:
            limits.active -= 1
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if response.status == 429:
        response.headers["Retry-After"] = "2"
    return response


def identifier(value) -> int:
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,16}", value):
        value = int(value)
    if type(value) is not int or not 0 < abs(value) <= MAX_ID:
        raise ApiError(400, "Некорректный идентификатор.")
    return value


def field(values: Mapping, key: str, limit: int = 128) -> str:
    value = values.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ApiError(400, f"Проверьте поле {key}.")
    return value.strip()


async def group(request, *, admin=False):
    data = request.get(PAYLOAD, request.query)
    chat_id = identifier(data.get("chat_id"))
    actor = request[ACTOR]
    member = await group_member(bot_for(request), chat_id, actor["id"])
    if not member:
        raise ApiError(403, "Не удалось подтвердить участие в группе.")
    can_manage = member.status in ADMIN_STATUSES
    if admin and not can_manage:
        raise ApiError(403, "Действие доступно только администраторам группы.")
    return chat_id, can_manage


def owner(request):
    if not check_is_owner(request[ACTOR]["id"]):
        raise ApiError(403, "Действие доступно только владельцу бота.")


@routes.get("/api/roles")
async def handle_get_roles(request):
    chat_id, can_manage = await group(request)
    from handlers import get_bot_username

    roles = await db.get_roles_with_members(chat_id)
    return web.json_response({
        "bot_username": get_bot_username(),
        "can_manage": can_manage,
        "roles": [
            {
                "id": role["id"], "name": role["name"], "emoji": role["emoji"],
                "members": [{"user_id": uid, "username": name} for uid, name in role["members"]],
            }
            for role in roles
        ],
    })


@routes.post("/api/join")
@routes.post("/api/leave")
async def handle_membership(request):
    data = request[PAYLOAD]
    actor = request[ACTOR]
    # Also protect old cached clients whose modal reused these self-service routes.
    if "user_id" in data and data["user_id"] != actor["id"]:
        raise ApiError(400, "Обновите Mini App для управления участниками.")
    chat_id, _ = await group(request)
    role = field(data, "role_name")
    if request.path == "/api/join":
        result = await db.join_role(chat_id, role, actor["id"], actor["label"])
        if result == "success":
            from handlers import process_join_achievements

            await process_join_achievements(bot_for(request), chat_id, actor["id"])
    else:
        left = await db.leave_role(chat_id, role, actor["id"])
        if left:
            await db.add_audit_log(chat_id, actor["id"], actor["label"], "Покинул роль", f"Роль: {role}")
        result = "success" if left else "not_in"
    return web.json_response({"status": result})


@routes.post("/api/roles/member")
async def handle_role_member(request):
    """Only group administrators may change another known member's role."""
    data = request[PAYLOAD]
    chat_id, _ = await group(request, admin=True)
    actor = request[ACTOR]
    uid = identifier(data.get("user_id"))
    role = field(data, "role_name")
    action = data.get("action")
    if action not in ("add", "remove"):
        raise ApiError(400, "Выберите действие с участником.")
    if uid > 0 and action == "add":
        member = await group_member(bot_for(request), chat_id, uid)
        if not member or member.user.is_bot:
            raise ApiError(409, "Не удалось подтвердить участие в группе.")
    result = await db.set_role_member(
        chat_id, role, uid, action == "add", actor["id"], actor["label"]
    )
    if result in ("unknown_user", "not_found"):
        raise ApiError(404, "Роль или участник не найдены. Обновите список.")
    return web.json_response({"status": result})


@routes.post("/api/create")
@routes.post("/api/delete")
async def handle_role(request):
    data = request[PAYLOAD]
    actor = request[ACTOR]
    chat_id, _ = await group(request, admin=True)
    role = field(data, "role_name")
    if request.path == "/api/create":
        emoji = data.get("emoji", "🛡️")
        if not isinstance(emoji, str) or not 1 <= len(emoji) <= 16 or any(c in emoji for c in "<>&\r\n"):
            raise ApiError(400, "Выберите иконку роли.")
        success = await db.create_role(chat_id, role, emoji)
        failure, action = "already_exists", "Создана роль"
    else:
        success = await db.delete_role(chat_id, role)
        failure, action = "not_found", "Удалена роль"
    if success:
        await db.add_audit_log(chat_id, actor["id"], actor["label"], action, role)
    return web.json_response({"status": "success" if success else failure})


@routes.get("/api/aliases")
async def handle_get_aliases(request):
    chat_id, _ = await group(request)
    aliases = await db.get_role_aliases(chat_id, field(request.query, "role_name"))
    return web.json_response({"aliases": aliases})


@routes.post("/api/aliases")
@routes.post("/api/delete_alias")
async def handle_aliases(request):
    data = request[PAYLOAD]
    chat_id, _ = await group(request, admin=True)
    alias = field(data, "alias_name")
    if request.path == "/api/aliases":
        result = await db.add_role_alias(chat_id, field(data, "role_name"), alias)
    else:
        result = "success" if await db.remove_role_alias(chat_id, alias) else "not_found"
    return web.json_response({"status": result})


@routes.get("/api/chat_members")
async def handle_get_chat_members(request):
    chat_id, can_manage = await group(request)
    members = await db.get_roster(chat_id)
    return web.json_response({"members": members, "can_manage": can_manage})


@routes.post("/api/chat_members/sync")
async def handle_sync_chat_members(request):
    chat_id, _ = await group(request, admin=True)
    admins = await bot_for(request).get_chat_administrators(chat_id)
    records = [(chat_id, m.user.id, display_name(m.user)) for m in admins if not m.user.is_bot]
    await db.record_chat_users_batch(records)
    return web.json_response({"status": "success", "synced": len(records)})


@routes.post("/api/chat_members/add")
async def handle_add_chat_member(request):
    data, actor = request[PAYLOAD], request[ACTOR]
    chat_id, _ = await group(request, admin=True)
    role = field(data, "role_name") if data.get("role_name") else None
    values = [s for s in re.split(r"[,\s]+", field(data, "username", 2048)) if s]
    if not 1 <= len(values) <= MAX_HANDLES:
        raise ApiError(400, "Укажите от 1 до 50 имён пользователей.")
    try:
        handles = {normalize_handle(value).lower(): normalize_handle(value) for value in values}
        result = await db.add_handles(chat_id, list(handles.values()), role, actor["id"], actor["label"])
    except ValueError:
        raise ApiError(400, "Проверьте @username или выберите человека из списка.") from None
    if result["status"] == "not_found":
        raise ApiError(404, "Роль не найдена. Обновите список.")
    return web.json_response(result)


@routes.get("/api/audit_logs")
async def handle_get_audit_logs(request):
    chat_id, _ = await group(request)
    return web.json_response({"logs": await db.get_audit_logs(chat_id)})


@routes.get("/api/achievements")
async def handle_get_achievements(request):
    uid = request[ACTOR]["id"]
    requested = request.query.get("user_id")
    if requested is not None and identifier(requested) != uid:
        raise ApiError(403, "Можно смотреть только свои достижения.")
    if request.query.get("chat_id"):
        chat_id, _ = await group(request)
        result = await db.get_user_achievements(chat_id, uid)
    else:
        result = await db.get_user_achievements_global(uid)
    return web.json_response({"achievements": result})


@routes.get("/api/admin/check")
async def handle_admin_check(request):
    return web.json_response({"is_owner": check_is_owner(request[ACTOR]["id"])})


@routes.post("/api/admin/send")
async def handle_admin_send(request):
    owner(request)
    data = request[PAYLOAD]
    bot = bot_for(request)
    message = field(data, "message", 4096)
    if data.get("is_global") is not True:
        target = identifier(data.get("chat_id"))
        await bot.send_message(chat_id=target, text=message, parse_mode="HTML")
        return web.json_response({"status": "success", "message": "Сообщение отправлено."})
    targets = await db.get_all_chat_ids()
    if not targets:
        raise ApiError(404, "В базе пока нет групп для рассылки.")
    sent = 0
    for target in targets:
        try:
            await bot.send_message(chat_id=target, text=message, parse_mode="HTML")
            sent += 1
        except Exception as exc:
            log.warning("Broadcast delivery failed (%s)", type(exc).__name__)
    return web.json_response({
        "status": "success" if sent == len(targets) else "partial",
        "message": f"Отправлено: {sent} из {len(targets)}. Не доставлено: {len(targets)-sent}.",
    })


@routes.get("/api/admin/stats")
async def handle_admin_stats(request):
    owner(request)
    async with db.get_db() as conn:
        rows = await conn.execute_fetchall(
            """SELECT (SELECT count(*) FROM roles),
                      (SELECT COUNT(DISTINCT chat_id) FROM roles),
                      (SELECT COUNT(DISTINCT user_id) FROM members),
                      (SELECT COUNT(*) FROM audit_logs)"""
        )
    return web.json_response({"stats": dict(zip(("roles", "chats", "users", "logs"), rows[0]))})


@routes.get("/")
async def handle_index(request):
    return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})


@routes.get("/app.js")
@routes.get("/style.css")
async def handle_static(request):
    return web.FileResponse(WEB / request.path[1:], headers={"Cache-Control": "no-cache"})


def create_web_app(bot=None) -> web.Application:
    app = web.Application(middlewares=[api_guard], client_max_size=MAX_JSON_BYTES)
    app[LIMITS] = ApiLimits()
    if bot is not None:
        app[BOT] = bot
    app.add_routes(routes)
    app.router.add_static("/static/", WEB, name="static")
    app.router.add_static("/assets/", BASE_DIR / "assets", name="assets")
    return app
