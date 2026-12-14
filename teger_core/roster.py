"""Group directory: people are identified by Telegram ID, not by their name."""

import hashlib
import re

from aiosqlite import Connection


def normalize_handle(value: str) -> str:
    name = value.strip().removeprefix("@")
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,32}", name):
        raise ValueError("Invalid Telegram username")
    return "@" + name


def get_user_id_from_username(username: str) -> int:
    """Preserve old negative placeholder keys. Never use these as Telegram IDs."""
    handle = normalize_handle(username).lower()
    digest = hashlib.md5(handle.encode(), usedforsecurity=False).hexdigest()
    return -(int(digest[:8], 16) or 2**32)


async def _promote(conn: Connection, chat_id: int, uid: int, handle: str) -> None:
    """Only a matching, manually added placeholder can be folded into a real ID."""
    placeholder = get_user_id_from_username(handle)
    row = await conn.execute_fetchall(
        """SELECT 1 FROM chat_users
           WHERE chat_id=? AND user_id=? AND username=? COLLATE NOCASE
           UNION ALL
           SELECT 1 FROM members m JOIN roles r ON r.id=m.role_id
           WHERE r.chat_id=? AND m.user_id=? AND LOWER(m.username)=? LIMIT 1""",
        (chat_id, placeholder, handle, chat_id, placeholder, handle.lower()),
    )
    if not row:
        return
    await conn.execute(
        """INSERT OR IGNORE INTO members (role_id, user_id, username)
           SELECT m.role_id, ?, ? FROM members m JOIN roles r ON r.id=m.role_id
           WHERE r.chat_id=? AND m.user_id=? AND m.username=? COLLATE NOCASE""",
        (uid, handle, chat_id, placeholder, handle),
    )
    await conn.execute(
        """DELETE FROM members WHERE role_id IN (SELECT id FROM roles WHERE chat_id=?)
           AND user_id=? AND username=? COLLATE NOCASE""",
        (chat_id, placeholder, handle),
    )
    await conn.execute(
        "DELETE FROM chat_users WHERE chat_id=? AND user_id=? AND username=? COLLATE NOCASE",
        (chat_id, placeholder, handle),
    )


_UPSERT = """
    INSERT INTO chat_users (chat_id, user_id, username) VALUES (?, ?, ?)
    ON CONFLICT(chat_id, user_id) DO UPDATE SET username=excluded.username
    WHERE chat_users.username IS NOT excluded.username
"""


async def record_chat_user(conn: Connection, chat_id: int, user_id: int, username: str) -> int:
    """Only pass @handles from Telegram's username field for real users."""
    if not chat_id or not user_id:
        raise ValueError("A chat and an identity are required")
    if user_id < 0:
        return await add_chat_user_by_username(conn, chat_id, username)

    if username and username.startswith("@"):
        await _promote(conn, chat_id, user_id, normalize_handle(username))
    await conn.execute(_UPSERT, (chat_id, user_id, username))
    return user_id


async def add_chat_user_by_username(conn: Connection, chat_id: int, username: str) -> int:
    handle = normalize_handle(username)
    matches = await conn.execute_fetchall(
        """SELECT user_id FROM chat_users
           WHERE chat_id=? AND user_id>0 AND username=? COLLATE NOCASE LIMIT 2""",
        (chat_id, handle),
    )
    if len(matches) == 1:
        return matches[0][0]
    if len(matches) > 1:
        raise ValueError("Ambiguous username; select a user instead")
    placeholder = get_user_id_from_username(handle)
    existing = await conn.execute_fetchall(
        "SELECT username FROM chat_users WHERE chat_id=? AND user_id=?", (chat_id, placeholder)
    )
    if existing and (existing[0][0] or "").lower() != handle.lower():
        raise ValueError("Ambiguous placeholder; select a user instead")
    await conn.execute(_UPSERT, (chat_id, placeholder, handle))
    return placeholder


async def record_chat_users_batch(conn: Connection, records: list[tuple[int, int, str]]) -> None:
    # Sync tools import real Telegram profiles. Most groups have no placeholders.
    if not records:
        return
    if any(not cid or uid <= 0 for cid, uid, _ in records):
        raise ValueError("Expected Telegram profiles")
    for chat_id in {r[0] for r in records}:
        pending = await conn.execute_fetchall(
            """SELECT user_id FROM chat_users WHERE chat_id=? AND user_id<0
               UNION ALL SELECT m.user_id FROM members m JOIN roles r ON r.id=m.role_id
               WHERE r.chat_id=? AND m.user_id<0""",
            (chat_id, chat_id),
        )
        if not pending:
            continue
        keys = {r[0] for r in pending}
        for cid, uid, label in records:
            if cid == chat_id and label and label.startswith("@") and get_user_id_from_username(label) in keys:
                await _promote(conn, cid, uid, label)
    await conn.executemany(_UPSERT, records)


# A legacy installation may have memberships without a chat_users row. Prefer
# the latest known directory label but never lose those members from /all.
_DIRECTORY = """
    SELECT user_id, username FROM chat_users WHERE chat_id=?
    UNION ALL
    SELECT m.user_id, MAX(m.username)
    FROM roles r JOIN members m ON r.id=m.role_id
    WHERE r.chat_id=? AND m.user_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM chat_users cu WHERE cu.chat_id=r.chat_id AND cu.user_id=m.user_id
    )
    GROUP BY m.user_id
"""


async def get_all_chat_users(conn: Connection, chat_id: int) -> list[tuple[int, str]]:
    rows = await conn.execute_fetchall(_DIRECTORY + " ORDER BY 1", (chat_id, chat_id))
    return [(uid, name or f"User {uid}") for uid, name in rows]


async def get_chat_users_count(conn: Connection, chat_id: int) -> int:
    rows = await conn.execute_fetchall(
        f"SELECT COUNT(*) FROM ({_DIRECTORY})", (chat_id, chat_id)
    )
    return rows[0][0]


async def checkin_chat_user(conn: Connection, chat_id: int, user_id: int, username: str):
    exists = await conn.execute_fetchall(
        "SELECT 1 FROM chat_users WHERE chat_id=? AND user_id=?", (chat_id, user_id)
    )
    await record_chat_user(conn, chat_id, user_id, username)
    return not exists, await get_chat_users_count(conn, chat_id)


async def get_roster(conn: Connection, chat_id: int) -> list[dict]:
    directory = {
        uid: {"user_id": uid, "username": name, "roles": []}
        for uid, name in await get_all_chat_users(conn, chat_id)
    }
    rows = await conn.execute_fetchall(
        """SELECT m.user_id, r.name FROM roles r JOIN members m ON m.role_id=r.id
           WHERE r.chat_id=? AND m.user_id IS NOT NULL ORDER BY r.name""",
        (chat_id,),
    )
    for uid, name in rows:
        directory[uid]["roles"].append(name)
    return list(directory.values())


async def get_all_chat_ids(conn: Connection) -> list[int]:
    rows = await conn.execute_fetchall(
        """SELECT chat_id FROM roles WHERE chat_id < 0
           UNION SELECT chat_id FROM chat_users WHERE chat_id < 0
           UNION SELECT chat_id FROM audit_logs WHERE chat_id < 0"""
    )
    return [r[0] for r in rows]
