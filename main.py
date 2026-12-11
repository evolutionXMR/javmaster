import asyncio

import uvicorn

import app_core
import schedulers
from web import app


async def start_web():
    config = uvicorn.Config(app, host="0.0.0.0", port=18080, log_level="info")
    server = uvicorn.Server(config)
    await server.serve()


async def _idle_forever():
    while True:
        await asyncio.sleep(3600)


async def start_optional_discord_bot():
    """Run the Discord bot without ever taking the Web UI down with it.

    A bot crash (network blip, Discord outage) is retried with backoff; an
    invalid token is reported once and the Web UI keeps running.
    """
    try:
        settings = await app_core.get_settings()
        if not settings.get("discord_enabled", True):
            print("ℹ️ Discord bot disabled in settings; Web GUI only.")
            return await _idle_forever()
        from config import TOKEN
        if not TOKEN:
            print("ℹ️ DISCORD_BOT_TOKEN is not set; Web GUI only.")
            return await _idle_forever()
        import discord
        from bot import bot, start_discord_bot
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"❌ Discord bot could not start ({exc!r}); Web GUI keeps running.")
        return await _idle_forever()
    delay = 30
    while True:
        try:
            await start_discord_bot()
            print("⚠️ Discord bot stopped; restarting.")
        except discord.LoginFailure as exc:
            print(f"❌ Discord login failed ({exc}); bot disabled, Web GUI keeps running.")
            return await _idle_forever()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"⚠️ Discord bot crashed: {exc!r}; retrying in {delay}s.")
        try:
            if not bot.is_closed():
                await bot.close()
        except Exception:
            pass
        await asyncio.sleep(delay)
        delay = min(delay * 2, 900)
        # A closed discord.Client must be reset before start() can run again.
        try:
            bot.clear()
        except Exception:
            pass


async def start_schedulers():
    """Scheduled jobs run independently of the Discord bot (which only
    broadcasts their reports); a scheduler failure never stops the Web UI."""
    try:
        await schedulers.run_schedulers()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"❌ Schedulers stopped ({exc!r}); Web GUI keeps running.")
        await _idle_forever()


async def main():
    await asyncio.gather(start_optional_discord_bot(), start_schedulers(), start_web())


if __name__ == "__main__":
    asyncio.run(main())
