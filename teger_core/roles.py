"""Role membership and aliases, always scoped to one Telegram chat."""

from aiosqlite import Connection

from . import history, roster


async def _lookup(conn: Connection, chat_id: int, name: str, *, alias: bool = False):
    # SQLite's NOCASE only covers ASCII. If older names differ only by case,
    # an exact spelling wins; never mutate several ambiguous legacy records.
    sql = (
        """SELECT a.rowid, a.alias_name, r.name FROM role_aliases a JOIN roles r
           ON r.id=a.role_id AND r.chat_id=a.chat_id
           WHERE a.chat_id=? AND casefold(a.alias_name)=?"""
        if alias else
        "SELECT id, name, emoji FROM roles WHERE chat_id=? AND casefold(name)=?"
    )
    rows = await conn.execute_fetchall(sql, (chat_id, name.casefold()))
    if len(rows) == 1:
        return rows[0]
    return next((r for r in rows if r[1] == name), None)


async def _name_used(conn: Connection, chat_id: int, name: str) -> bool:
    folded = name.casefold()
    rows = await conn.execute_fetchall(
        """SELECT 1 FROM roles WHERE chat_id=? AND casefold(name)=?
           UNION ALL SELECT 1 FROM role_aliases WHERE chat_id=? AND casefold(alias_name)=?
           LIMIT 1""",
        (chat_id, folded, chat_id, folded),
    )
    return bool(rows)


async def resolve_role_name(conn: Connection, chat_id: int, name: str) -> str:
    role = await _lookup(conn, chat_id, name)
    if role:
        return role[1]
    alias = await _lookup(conn, chat_id, name, alias=True)
    return alias[2] if alias else name


async def add_role_alias(conn: Connection, chat_id: int, role_name: str, alias_name: str) -> str:
    name = await resolve_role_name(conn, chat_id, role_name)
    role = await _lookup(conn, chat_id, name)
    if not role:
        return "not_found"
    if await _name_used(conn, chat_id, alias_name):
        return "exists"
    await conn.execute(
        "INSERT INTO role_aliases (chat_id, alias_name, role_id) VALUES (?, ?, ?)",
        (chat_id, alias_name, role[0]),
    )
    return "success"


async def remove_role_alias(conn: Connection, chat_id: int, alias_name: str) -> bool:
    row = await _lookup(conn, chat_id, alias_name, alias=True)
    if not row:
        return False
    await conn.execute("DELETE FROM role_aliases WHERE rowid=? AND chat_id=?", (row[0], chat_id))
    return True


async def get_role_aliases(conn: Connection, chat_id: int, role_name: str) -> list[str]:
    name = await resolve_role_name(conn, chat_id, role_name)
    role = await _lookup(conn, chat_id, name)
    if not role:
        return []
    rows = await conn.execute_fetchall(
        "SELECT alias_name FROM role_aliases WHERE chat_id=? AND role_id=? ORDER BY alias_name",
        (chat_id, role[0]),
    )
    return [r[0] for r in rows]


async def create_role(conn: Connection, chat_id: int, role_name: str, emoji: str = "🛡️") -> bool:
    if await _name_used(conn, chat_id, role_name):
        return False
    await conn.execute(
        "INSERT INTO roles (chat_id, name, emoji) VALUES (?, ?, ?)", (chat_id, role_name, emoji)
    )
    return True


async def delete_role(conn: Connection, chat_id: int, role_name: str) -> bool:
    role = await _lookup(conn, chat_id, role_name)
    if not role:
        return False
    await conn.execute("DELETE FROM roles WHERE id=? AND chat_id=?", (role[0], chat_id))
    return True


async def _add(conn, role_id: int, uid: int, label: str) -> str:
    inserted = await conn.execute(
        """INSERT INTO members (role_id, user_id, username) VALUES (?, ?, ?)
           ON CONFLICT(role_id, user_id) DO NOTHING""",
        (role_id, uid, label),
    )
    return "success" if inserted.rowcount else "already_in"


async def _remove(conn, role_id: int, uid: int) -> bool:
    result = await conn.execute(
        "DELETE FROM members WHERE role_id=? AND user_id=?", (role_id, uid)
    )
    return result.rowcount == 1


async def join_role(conn: Connection, chat_id: int, role_name: str, user_id: int, username: str) -> str:
    role = await _lookup(conn, chat_id, role_name)
    if not role:
        return "not_found"
    uid = await roster.record_chat_user(conn, chat_id, user_id, username)
    result = await _add(conn, role[0], uid, username)
    if result == "success":
        await history.add_audit_log(conn, chat_id, uid, username, "Вступил в роль", f"Роль: {role[1]}")
    return result


async def leave_role(conn: Connection, chat_id: int, role_name: str, user_id: int) -> bool:
    role = await _lookup(conn, chat_id, role_name)
    return bool(role and await _remove(conn, role[0], user_id))


async def set_role_member(
    conn: Connection, chat_id: int, role_name: str, user_id: int, add: bool,
    actor_id: int, actor_name: str,
) -> str:
    """Admin operation, using the group's own roster as identity source."""
    role = await _lookup(conn, chat_id, role_name)
    if not role:
        return "not_found"
    known = await conn.execute_fetchall(
        """SELECT username FROM chat_users WHERE chat_id=? AND user_id=?
           UNION ALL SELECT m.username FROM roles r JOIN members m ON r.id=m.role_id
           WHERE r.chat_id=? AND m.user_id=? LIMIT 1""",
        (chat_id, user_id, chat_id, user_id),
    )
    if not known:
        return "unknown_user"
    label = known[0][0] or f"User {user_id}"
    if add:
        result = await _add(conn, role[0], user_id, label)
    else:
        result = "success" if await _remove(conn, role[0], user_id) else "not_in"
    if result == "success":
        action = "Добавление в роль" if add else "Исключение из роли"
        await history.add_audit_log(conn, chat_id, actor_id, actor_name, action, f"{label} → {role[1]}")
    return result


async def add_handles(
    conn: Connection, chat_id: int, handles: list[str], role_name: str | None,
    actor_id: int, actor_name: str,
) -> dict:
    role = await _lookup(conn, chat_id, role_name) if role_name else None
    if role_name and not role:
        return {"status": "not_found", "members": [], "count": 0}
    added, existing = [], []
    for value in handles:
        label = roster.normalize_handle(value)
        uid = await roster.add_chat_user_by_username(conn, chat_id, label)
        if role and await _add(conn, role[0], uid, label) == "already_in":
            existing.append(label)
        else:
            added.append(label)
    if added:
        details = ", ".join(added) + (f" → {role[1]}" if role else "")
        await history.add_audit_log(conn, chat_id, actor_id, actor_name, "Добавлены участники", details)
    return {"status": "success", "count": len(added), "members": added, "existing": existing}


async def get_all_roles(conn: Connection, chat_id: int) -> list[str]:
    rows = await conn.execute_fetchall("SELECT name FROM roles WHERE chat_id=? ORDER BY name", (chat_id,))
    return [r[0] for r in rows]


async def get_role_emoji(conn: Connection, chat_id: int, role_name: str) -> str:
    role = await _lookup(conn, chat_id, role_name)
    return (role[2] if role else None) or "🛡️"


async def get_role_members(conn: Connection, chat_id: int, role_name: str) -> list[tuple[int, str]]:
    role = await _lookup(conn, chat_id, role_name)
    if not role:
        return []
    rows = await conn.execute_fetchall(
        """SELECT m.user_id, coalesce(c.username, m.username)
           FROM members m LEFT JOIN chat_users c ON c.chat_id=? AND c.user_id=m.user_id
           WHERE m.role_id=? AND m.user_id IS NOT NULL ORDER BY m.user_id DESC""",
        (chat_id, role[0]),
    )
    return [(uid, name or f"User {uid}") for uid, name in rows]


async def get_roles_with_members(conn: Connection, chat_id: int) -> list[dict]:
    rows = await conn.execute_fetchall(
        """SELECT r.id, r.name, r.emoji, m.user_id, coalesce(c.username, m.username)
           FROM roles r LEFT JOIN members m ON r.id=m.role_id
           LEFT JOIN chat_users c ON c.chat_id=r.chat_id AND c.user_id=m.user_id
           WHERE r.chat_id=? ORDER BY r.name, m.user_id DESC""",
        (chat_id,),
    )
    groups = {}
    seen = set()
    for rid, name, emoji, uid, label in rows:
        if rid not in groups:
            groups[rid] = {"id": rid, "name": name, "emoji": emoji or "🛡️", "members": []}
        if uid is not None and (rid, uid) not in seen:
            groups[rid]["members"].append((uid, label or f"User {uid}"))
            seen.add((rid, uid))
    return list(groups.values())


async def count_user_roles(conn: Connection, chat_id: int, user_id: int) -> int:
    rows = await conn.execute_fetchall(
        """SELECT COUNT(*) FROM roles r JOIN members m ON m.role_id=r.id
           WHERE r.chat_id=? AND m.user_id=?""", (chat_id, user_id)
    )
    return rows[0][0]


async def get_role_name_by_id(conn: Connection, chat_id: int, role_id: int) -> str | None:
    rows = await conn.execute_fetchall(
        "SELECT name FROM roles WHERE chat_id=? AND id=?", (chat_id, role_id)
    )
    return rows[0][0] if rows else None
