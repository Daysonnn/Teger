"""Compatibility surface for the bot, Mini App and optional sync tool.

One top-level operation owns its connection. Domain functions take the connection
explicitly, never commit, and can call each other without opening another writer.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import wraps
from typing import Concatenate, ParamSpec, TypeVar

import aiosqlite

from teger_core import history, parties, roles, roster, schema

DB_NAME = "roles_bot.db"
_db_initialized = False
_initialized_path: str | None = None
P = ParamSpec("P")
R = TypeVar("R")


@asynccontextmanager
async def _connection() -> AsyncIterator[aiosqlite.Connection]:
    async with aiosqlite.connect(DB_NAME, timeout=5) as conn:
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA synchronous = NORMAL")
        await conn.create_function("casefold", 1, str.casefold, deterministic=True)
        yield conn


async def init_db() -> None:
    global _db_initialized, _initialized_path
    # WAL selection must happen outside a transaction. DDL itself is atomic.
    async with _connection() as conn:
        await conn.execute("PRAGMA journal_mode = WAL")
        await conn.execute("BEGIN IMMEDIATE")
        await schema.ensure_schema(conn)
        await conn.commit()
    _initialized_path = str(DB_NAME)
    _db_initialized = True


@asynccontextmanager
async def get_db() -> AsyncIterator[aiosqlite.Connection]:
    if not _db_initialized or _initialized_path != str(DB_NAME):
        await init_db()
    async with _connection() as conn:
        yield conn


def _operation(
    function: Callable[Concatenate[aiosqlite.Connection, P], Awaitable[R]],
    *,
    write: bool = False,
) -> Callable[P, Awaitable[R]]:
    @wraps(function)
    async def call(*args: P.args, **kwargs: P.kwargs) -> R:
        async with get_db() as conn:
            # Reserve the write slot *before* inspecting shared state. Readers
            # see one snapshot; no network call belongs inside a transaction.
            await conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                result = await function(conn, *args, **kwargs)
                await conn.commit()
                return result
            except BaseException:
                await conn.rollback()
                raise

    return call


get_user_id_from_username = roster.get_user_id_from_username
record_chat_user = _operation(roster.record_chat_user, write=True)
record_chat_users_batch = _operation(roster.record_chat_users_batch, write=True)
add_chat_user_by_username = _operation(roster.add_chat_user_by_username, write=True)
checkin_chat_user = _operation(roster.checkin_chat_user, write=True)
get_all_chat_users = _operation(roster.get_all_chat_users)
get_all_chat_ids = _operation(roster.get_all_chat_ids)
get_chat_users_count = _operation(roster.get_chat_users_count)
get_chat_unique_users_count = get_chat_users_count
get_roster = _operation(roster.get_roster)

create_role = _operation(roles.create_role, write=True)
delete_role = _operation(roles.delete_role, write=True)
join_role = _operation(roles.join_role, write=True)
leave_role = _operation(roles.leave_role, write=True)
set_role_member = _operation(roles.set_role_member, write=True)
add_handles = _operation(roles.add_handles, write=True)
get_all_roles = _operation(roles.get_all_roles)
get_role_name_by_id = _operation(roles.get_role_name_by_id)
get_role_emoji = _operation(roles.get_role_emoji)
get_role_members = _operation(roles.get_role_members)
get_roles_with_members = _operation(roles.get_roles_with_members)
count_user_roles = _operation(roles.count_user_roles)
resolve_role_name = _operation(roles.resolve_role_name)
add_role_alias = _operation(roles.add_role_alias, write=True)
remove_role_alias = _operation(roles.remove_role_alias, write=True)
get_role_aliases = _operation(roles.get_role_aliases)

ACHIEVEMENTS_DEF = history.ACHIEVEMENTS_DEF
add_audit_log = _operation(history.add_audit_log, write=True)
get_audit_logs = _operation(history.get_audit_logs)
unlock_achievement = _operation(history.unlock_achievement, write=True)
get_user_achievements = _operation(history.get_user_achievements)
get_user_achievements_global = _operation(history.get_user_achievements_global)

create_party = _operation(parties.create_party, write=True)
set_party_message_id = _operation(parties.set_party_message_id, write=True)
get_party = _operation(parties.get_party)
join_party = _operation(parties.join_party, write=True)
leave_party = _operation(parties.leave_party, write=True)
cancel_party = _operation(parties.cancel_party, write=True)
update_party_slots = _operation(parties.update_party_slots, write=True)
adjust_party_slots = _operation(parties.adjust_party_slots, write=True)
update_party_title = _operation(parties.update_party_title, write=True)
cleanup_old_parties = _operation(parties.cleanup_old_parties, write=True)
