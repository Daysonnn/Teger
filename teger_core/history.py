"""Audit and achievement operations. The caller owns the transaction."""



async def add_audit_log(conn, chat_id, user_id, username, action, details=""):
    await conn.execute(
        """INSERT INTO audit_logs (chat_id, user_id, username, action, details)
           VALUES (?, ?, ?, ?, ?)""",
        (chat_id, user_id, username, action, details),
    )


async def get_audit_logs(conn, chat_id, limit=20):
    cursor = await conn.execute(
        """SELECT username, action, details, strftime('%H:%M %d.%m', created_at)
           FROM audit_logs WHERE chat_id = ? AND created_at >= datetime('now', '-90 days')
           ORDER BY id DESC LIMIT ?""",
        (chat_id, limit),
    )
    return [
        {"username": r[0] or "Система", "action": r[1], "details": r[2], "time": r[3]}
        for r in await cursor.fetchall()
    ]


ACHIEVEMENTS_DEF = {
    "first_join": {
        "title": "Первая роль",
        "desc": "Получена первая роль в чате"
    },
    "multiclass": {
        "title": "Мультикласс",
        "desc": "Участие в 3 и более ролях одновременно"
    },
    "party_starter": {
        "title": "Организатор группы",
        "desc": "Собрана первая группа в чате"
    },
    "party_hero": {
        "title": "Участник сбора",
        "desc": "Присоединение к группе участников"
    },
    "sheriff": {
        "title": "Создатель ролей",
        "desc": "Создана новая роль для чата"
    },
    "night_shift": {
        "title": "Ночная активность",
        "desc": "Вход в роль в период с 00:00 до 06:00"
    }
}


async def unlock_achievement(conn, chat_id: int, user_id: int, achievement_id: str) -> bool:
    if achievement_id not in ACHIEVEMENTS_DEF:
        return False
    result = await conn.execute(
        """INSERT INTO user_achievements (chat_id, user_id, achievement_id)
           VALUES (?, ?, ?) ON CONFLICT(chat_id, user_id, achievement_id) DO NOTHING""",
        (chat_id, user_id, achievement_id),
    )
    return result.rowcount == 1


async def get_user_achievements(conn, chat_id: int | None, user_id: int) -> list[dict]:
    cursor = await conn.execute(
        """SELECT achievement_id, MIN(unlocked_at)
           FROM user_achievements WHERE user_id = ? AND (? IS NULL OR chat_id = ?)
           GROUP BY achievement_id""",
        (user_id, chat_id, chat_id),
    )
    unlocked = dict(await cursor.fetchall())
    return [
        {"id": key, **meta, "unlocked": key in unlocked, "unlocked_at": unlocked.get(key)}
        for key, meta in ACHIEVEMENTS_DEF.items()
    ]


async def get_user_achievements_global(conn, user_id: int) -> list[dict]:
    return await get_user_achievements(conn, None, user_id)
