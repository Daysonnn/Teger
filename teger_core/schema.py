"""Startup is additive only. Never reconcile people by name during migrations."""

from aiosqlite import Connection


async def ensure_schema(conn: Connection) -> None:
    await conn.execute('''
        CREATE TABLE IF NOT EXISTS roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            name TEXT NOT NULL COLLATE NOCASE,
            emoji TEXT DEFAULT '🛡️',
            UNIQUE(chat_id, name)
        )
    ''')

    async with conn.execute("PRAGMA table_info(roles)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    if "emoji" not in columns:
        await conn.execute("ALTER TABLE roles ADD COLUMN emoji TEXT DEFAULT '🛡️'")
    await conn.execute('''
        CREATE TABLE IF NOT EXISTS members (
            role_id INTEGER,
            user_id INTEGER,
            username TEXT,
            FOREIGN KEY(role_id) REFERENCES roles(id) ON DELETE CASCADE,
            UNIQUE(role_id, user_id)
        )
    ''')

    await conn.execute('''
        CREATE TABLE IF NOT EXISTS chat_users (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            PRIMARY KEY(chat_id, user_id)
        )
    ''')

    await conn.execute('''
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            user_id INTEGER,
            username TEXT,
            action TEXT NOT NULL,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    await conn.execute('''
        CREATE TABLE IF NOT EXISTS user_achievements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            achievement_id TEXT NOT NULL,
            unlocked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(chat_id, user_id, achievement_id)
        )
    ''')

    await conn.execute('''
        CREATE TABLE IF NOT EXISTS parties (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            message_id INTEGER,
            creator_id INTEGER NOT NULL,
            creator_name TEXT NOT NULL,
            title TEXT NOT NULL,
            max_slots INTEGER NOT NULL DEFAULT 5,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    await conn.execute('''
        CREATE TABLE IF NOT EXISTS party_members (
            party_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(party_id) REFERENCES parties(id) ON DELETE CASCADE,
            PRIMARY KEY(party_id, user_id)
        )
    ''')

    await conn.execute('''
        CREATE TABLE IF NOT EXISTS role_aliases (
            chat_id INTEGER NOT NULL,
            alias_name TEXT NOT NULL COLLATE NOCASE,
            role_id INTEGER NOT NULL,
            FOREIGN KEY(role_id) REFERENCES roles(id) ON DELETE CASCADE,
            UNIQUE(chat_id, alias_name)
        )
    ''')
    # Индексы для оптимизации
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_members_role_user ON members(role_id, user_id)')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_members_lower_username ON members(LOWER(username))')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_parties_status ON parties(status)')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_parties_chat_id ON parties(chat_id)')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_party_members_party_id ON party_members(party_id)')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_roles_chat_id ON roles(chat_id)')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_chat_users_chat_id ON chat_users(chat_id)')
