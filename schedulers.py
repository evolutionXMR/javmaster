"""Background schedulers, independent of the Discord bot.

The settings page is the single source of truth for scheduled work. These
loops are started by main.py next to the Web UI, so they run whether Discord
is disabled, has no token, failed to log in or is reconnecting. The Discord
bot is only a broadcast channel: every report goes through ``notify()``,
which sends to REPORT_CHANNEL_ID when Discord is enabled and the bot is
ready, and otherwise just logs the text.

Jobs:
- code search: every minute, if ``app_core.scheduler_due(settings, state,
  "code_search")``, mark the run and execute ``bot.perform_nyaa_check()``
  (shared lock with /check and the web /api/check).
- download completion: every minute, if
  ``download_completion_notify_enabled``, run
  ``app_core.check_download_completion_notifications()`` and report new rows.
  The "seen" state advances even when the report could not be delivered
  (bot disabled/not ready): announcing a backlog of stale completions when
  the bot comes back later is worse than missing them, and the Web UI still
  lists every completed task. The skipped report is logged.

The actress-work refresh stays in web.py's ``auto_search_loop``.
"""
import asyncio
import sys

import app_core

LOOP_INTERVAL_SECONDS = 60
# Give the Discord bot a moment to log in so a job that is due right at
# startup can still be broadcast.
BOT_READY_WAIT_SECONDS = 60


def _log(message):
    print(message, flush=True)


async def _discord_enabled():
    try:
        settings = await app_core.get_settings()
    except Exception:
        return False
    return bool(settings.get("discord_enabled", True))


def _ready_bot():
    """The connected Discord client, or None (never imports/starts Discord
    here: main.py imports bot only when Discord is enabled)."""
    mod = sys.modules.get("bot")
    client = getattr(mod, "bot", None) if mod else None
    if client is None:
        return None
    try:
        if client.is_closed() or not client.is_ready():
            return None
    except Exception:
        return None
    return client


async def notify(text):
    """Broadcast ``text`` to the report channel. Returns True when sent.

    Skips (logs, returns False) when Discord is disabled, the bot is not
    running/ready, the channel is unknown or sending fails; never raises.
    """
    text = str(text or "")
    if not text.strip():
        return False
    first_line = text.splitlines()[0][:120]
    if not await _discord_enabled():
        _log(f"ℹ️ report not sent (Discord disabled): {first_line}")
        return False
    client = _ready_bot()
    if client is None:
        _log(f"ℹ️ report not sent (Discord bot not ready): {first_line}")
        return False
    try:
        from config import REPORT_CHANNEL_ID
        channel = client.get_channel(REPORT_CHANNEL_ID)
        if channel is None:
            _log(f"⚠️ report not sent (report channel {REPORT_CHANNEL_ID} not found): {first_line}")
            return False
        await channel.send(text[:1990])
        return True
    except Exception as exc:
        _log(f"⚠️ report not sent ({exc!r}): {first_line}")
        return False


async def code_search_tick():
    """One scheduler step for the settings-driven Sukebei code search."""
    settings = await app_core.get_settings()
    state = await app_core.get_resource_state()
    if not app_core.scheduler_due(settings, state, "code_search"):
        return None
    # Mark first so a crash mid-check does not re-run it every minute.
    await app_core.scheduler_mark_run("code_search")
    # Importing bot only defines the client and slash commands; it does not
    # connect to Discord (that happens in main.start_optional_discord_bot).
    import bot
    pushed, logs = await bot.perform_nyaa_check()
    if logs == [bot.NYAA_CHECK_BUSY_MESSAGE]:
        return pushed, logs
    await notify(bot.format_code_check_report(pushed, logs))
    return pushed, logs


async def download_completion_tick():
    """One scheduler step for download-completion notifications."""
    settings = await app_core.get_settings()
    if not settings.get("download_completion_notify_enabled", True):
        return None
    result = await app_core.check_download_completion_notifications()
    rows = result.get("new") or []
    if rows:
        from bot import format_download_completion_message
        sent = await notify(format_download_completion_message(result.get("client"), rows))
        if not sent:
            # State already advanced on purpose (see module docstring).
            _log(f"ℹ️ {len(rows)} completed download(s) marked seen without a Discord report.")
    return result


async def run_loop(name, tick, interval=LOOP_INTERVAL_SECONDS, max_iterations=None, sleep=None):
    """Run ``tick()`` forever every ``interval`` seconds.

    Any exception in one iteration is logged and the loop keeps going;
    only cancellation stops it. ``max_iterations`` exists for tests.
    """
    sleep = sleep or asyncio.sleep
    done = 0
    while max_iterations is None or done < max_iterations:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log(f"⚠️ {name} error: {exc!r}")
        done += 1
        if max_iterations is not None and done >= max_iterations:
            break
        await sleep(interval)


async def _wait_for_bot_ready(timeout=BOT_READY_WAIT_SECONDS, poll=2):
    if not await _discord_enabled():
        return False
    try:
        from config import TOKEN
    except Exception:
        TOKEN = None
    if not TOKEN:
        return False
    waited = 0
    while waited < timeout:
        if _ready_bot() is not None:
            return True
        await asyncio.sleep(poll)
        waited += poll
    _log("ℹ️ Discord bot not ready yet; schedulers start anyway (reports are logged until it is).")
    return False


async def run_schedulers():
    """Started by main.py; never returns unless cancelled."""
    try:
        await _wait_for_bot_ready()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log(f"⚠️ scheduler startup wait failed: {exc!r}")
    _log("✅ Schedulers started (code search, download completion).")
    await asyncio.gather(
        run_loop("code_search_scheduler", code_search_tick),
        run_loop("download_completion_scheduler", download_completion_tick),
    )
