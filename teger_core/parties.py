"""Transactional party state machine. Only active parties can change.

Each mutation runs inside a single BEGIN IMMEDIATE transaction, including the
capacity check, status transition and returned snapshot. Terminal is terminal.
"""

from aiosqlite import Connection


async def create_party(
    conn: Connection, chat_id: int, creator_id: int, creator_name: str,
    title: str, max_slots: int = 5,
) -> int:
    if not 2 <= max_slots <= 10 or not title.strip():
        raise ValueError("Invalid party settings")
    result = await conn.execute(
        """INSERT INTO parties (chat_id, creator_id, creator_name, title, max_slots)
           VALUES (?, ?, ?, ?, ?)""",
        (chat_id, creator_id, creator_name, title.strip(), max_slots),
    )
    party_id = result.lastrowid
    await conn.execute(
        "INSERT INTO party_members (party_id, user_id, username) VALUES (?, ?, ?)",
        (party_id, creator_id, creator_name),
    )
    return party_id


async def set_party_message_id(conn: Connection, party_id: int, message_id: int):
    await conn.execute(
        "UPDATE parties SET message_id=? WHERE id=? AND message_id IS NULL",
        (message_id, party_id),
    )


async def get_party(conn: Connection, party_id: int) -> dict | None:
    async with conn.execute(
        """SELECT id, chat_id, message_id, creator_id, creator_name, title,
                  max_slots, status, created_at FROM parties WHERE id=?""",
        (party_id,),
    ) as cursor:
        row = await cursor.fetchone()
        if not row:
            return None
        result = dict(zip((column[0] for column in cursor.description), row))
    members = await conn.execute_fetchall(
        """SELECT user_id, username FROM party_members
           WHERE party_id=? ORDER BY joined_at, rowid""", (party_id,)
    )
    result["members"] = [{"user_id": uid, "username": name} for uid, name in members]
    return result


async def _finish_if_full(conn: Connection, party_id: int) -> dict:
    await conn.execute(
        """UPDATE parties SET status='completed' WHERE id=? AND status='active'
           AND max_slots <= (SELECT count(*) FROM party_members WHERE party_id=?)""",
        (party_id, party_id),
    )
    return await get_party(conn, party_id)


async def join_party(conn: Connection, party_id: int, user_id: int, username: str):
    party = await get_party(conn, party_id)
    if not party:
        return "not_found", None
    if party["status"] != "active":
        return "closed", None
    if any(m["user_id"] == user_id for m in party["members"]):
        return "already_in", None
    if len(party["members"]) >= party["max_slots"]:
        return "full", None
    await conn.execute(
        "INSERT INTO party_members (party_id, user_id, username) VALUES (?, ?, ?)",
        (party_id, user_id, username),
    )
    return "success", await _finish_if_full(conn, party_id)


async def leave_party(conn: Connection, party_id: int, user_id: int):
    party = await get_party(conn, party_id)
    if not party:
        return "not_found", None
    if party["status"] != "active":
        return "closed", None
    result = await conn.execute(
        "DELETE FROM party_members WHERE party_id=? AND user_id=?", (party_id, user_id)
    )
    if not result.rowcount:
        return "not_in", None
    return "success", await get_party(conn, party_id)


async def cancel_party(conn: Connection, party_id: int, user_id: int, *, is_admin: bool = False):
    party = await get_party(conn, party_id)
    if not party:
        return "not_found", None
    if user_id != party["creator_id"] and not is_admin:
        return "forbidden", None
    if party["status"] != "active":
        return "closed", None
    await conn.execute("UPDATE parties SET status='cancelled' WHERE id=?", (party_id,))
    return "success", await get_party(conn, party_id)


async def update_party_slots(conn: Connection, party_id: int, new_max_slots: int):
    if not 2 <= new_max_slots <= 10:
        return None
    result = await conn.execute(
        """UPDATE parties SET max_slots=? WHERE id=? AND status='active'
           AND ? >= (SELECT COUNT(*) FROM party_members WHERE party_id=?)""",
        (new_max_slots, party_id, new_max_slots, party_id),
    )
    if not result.rowcount:
        return None
    return await _finish_if_full(conn, party_id)


async def adjust_party_slots(conn: Connection, party_id: int, delta: int):
    if delta not in (-1, 1):
        raise ValueError("Invalid slot increment")
    party = await get_party(conn, party_id)
    if not party or party["status"] != "active":
        return None
    return await update_party_slots(conn, party_id, party["max_slots"] + delta)


async def update_party_title(conn: Connection, party_id: int, new_title: str):
    title = new_title.strip()
    if not title:
        return None
    result = await conn.execute(
        "UPDATE parties SET title=? WHERE id=? AND status='active'", (title, party_id)
    )
    return await get_party(conn, party_id) if result.rowcount else None


async def cleanup_old_parties(conn: Connection) -> None:
    await conn.execute(
        """DELETE FROM parties WHERE status IN ('completed','cancelled')
           OR datetime(created_at, '+12 hours') < datetime('now')"""
    )
