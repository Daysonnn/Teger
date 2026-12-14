import os
import asyncio
import logging
from aiohttp import web
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from aiogram.client.session.aiohttp import AiohttpSession

import database as db
import handlers
from api import create_web_app

load_dotenv()
TOKEN = os.getenv("TOKEN")
PROXY = os.getenv("PROXY")
PORT = int(os.getenv("PORT", 8000))
BIND_HOST = os.getenv("TEGER_BIND_HOST", "127.0.0.1")

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)

async def setup_commands(bot: Bot):
    commands = [
        BotCommand(command="menu", description="Панель управления ролями"),
        BotCommand(command="party", description="Собрать группу (например: /party 5 CS2)"),
        BotCommand(command="all", description="Позвать всех участников чата"),
        BotCommand(command="checkin", description="Перекличка чата (отметиться в базе)"),
        BotCommand(command="sync", description="(Админ) Синхронизировать участников"),
        BotCommand(command="notify", description="(Админ) Срочное уведомление роли"),
        BotCommand(command="help", description="Справка"),
        BotCommand(command="list", description="Список ролей"),
        BotCommand(command="join", description="Вступить в роль"),
        BotCommand(command="leave", description="Выйти из роли"),
        BotCommand(command="create", description="(Админ) Создать роль"),
        BotCommand(command="delete", description="(Админ) Удалить роль"),
    ]
    await bot.set_my_commands(commands)

async def start_web_server(bot: Bot):
    app = create_web_app(bot=bot)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, BIND_HOST, PORT)
    try:
        await site.start()
    except BaseException:
        await runner.cleanup()
        raise
    logging.info("Mini App listening on port %d", PORT)
    return runner

async def periodic_cleanup_task():
    """Фоновый таск: каждые 10 минут очищает завершенные/старые пати из БД."""
    while True:
        try:
            await db.cleanup_old_parties()
        except Exception as e:
            logging.error("Party cleanup failed (%s)", type(e).__name__)
        await asyncio.sleep(600)

async def main():
    if not TOKEN:
        raise SystemExit("TOKEN не найден. Проверьте конфигурацию Teger.")

    await db.init_db()
    session = AiohttpSession(proxy=PROXY) if PROXY else AiohttpSession()
    logging.info("Telegram transport: %s", "proxy" if PROXY else "direct")
    async with Bot(token=TOKEN, session=session) as bot:
        dp = Dispatcher()
        dp.update.outer_middleware(handlers.UserRecorderMiddleware())
        dp.include_router(handlers.router)
        handlers._collect_known_commands()
        me = await bot.get_me()
        handlers.set_bot_username(me.username)
        try:
            await setup_commands(bot)
        except Exception as exc:
            logging.warning("Could not register commands (%s)", type(exc).__name__)

        runner = await start_web_server(bot)
        cleanup = asyncio.create_task(periodic_cleanup_task(), name="party-cleanup")
        try:
            await dp.start_polling(
                bot,
                allowed_updates=[
                    "message", "edited_message", "callback_query", "chat_member",
                    "my_chat_member", "message_reaction", "poll_answer", "inline_query",
                ],
                close_bot_session=False,
            )
        finally:
            cleanup.cancel()
            await asyncio.gather(cleanup, return_exceptions=True)
            await runner.cleanup()
            await handlers.stop_background_tasks()


if __name__ == "__main__":
    asyncio.run(main())
