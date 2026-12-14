"""Telegram HTML presentation, kept independent from persistence."""

import html


def format_user_mention(user_id: int, username: str) -> str:
    label = html.escape(username or f"User {user_id}")
    if user_id < 0:
        return label  # unresolved manual @handle
    return f'<a href="tg://user?id={user_id}">{label}</a>'


def format_roles_list(roles: list[dict]) -> str:
    if not roles:
        return (
            "📋 <b>Список ролей группы:</b>\n\n"
            "<i>В этой группе пока нет ролей.</i>\n\n"
            "Администратор может создать роль: <code>/create &lt;название&gt;</code>"
        )
    lines = ["📋 <b>Список ролей группы:</b>\n"]
    # Stop at an element boundary; Telegram limits parsed text, not markup.
    remaining = 3600
    for role in roles:
        name = html.escape(role["name"])
        icon = html.escape(role.get("emoji") or "🛡️")
        members = role["members"]
        header = f"{icon} <b>{name}</b> ({len(members)}):"
        size = len(header.encode("utf-16-le")) // 2 + 25
        if size > remaining:
            lines.append("Полный список доступен в Mini App.")
            break
        remaining -= size
        labels = []
        for uid, label in members:
            cost = len(label.encode("utf-16-le")) // 2 + 2
            if cost > remaining:
                break
            labels.append(format_user_mention(uid, label))
            remaining -= cost
        if not members:
            lines.append(f"{icon} <b>{name}</b> <i>(нет участников)</i>")
            continue
        lines.append(header)
        if labels:
            lines.append("<blockquote>" + ", ".join(labels) + "</blockquote>")
        if len(labels) != len(members):
            lines.append("Полный список доступен в Mini App.")
            break
    return "\n".join(lines)
