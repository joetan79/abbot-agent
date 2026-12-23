#!/usr/bin/env python3
"""AgentBot — ABbot Professional AI Agent"""

import os, logging, asyncio
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
load_dotenv()

from telegram import Update, BotCommand
from telegram.ext import (
    Application, CommandHandler,
    MessageHandler, ContextTypes, filters,
    CallbackQueryHandler,
)
from modules.utils import handle_photo, photo_cache_set, history_add
from modules import gmail_monitor
from modules import gout_tracker
from modules import water_tracker
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from modules.utils import (
    is_owner, is_allowed, schedule_load_all,
    ask_claude_with_history, MODEL_SMART, get_preferences_prompt,
    clear_old_published,
)
from modules.study import cmd_ask, cmd_math, cmd_chinese, cmd_homework, USER_PROFILES
from modules.agent import (
    handle_owner_message, run_scheduled_job,
    cmd_tasks, cmd_schedules, cmd_myreports, cmd_memory, cmd_news, cmd_xfeed, cmd_report, cmd_skills,
    cmd_memories, cmd_forget,
    handle_delete_last, fire_scheduled_deletion,
    fire_escalation,
    is_calendar_add_text, add_calendar_events_from_photos,
)

import re as _re_log, sys as _sys_log
from logging.handlers import RotatingFileHandler


class _RedactTokens(logging.Filter):
    """Never let a Telegram bot token reach a log file (httpx logs full URLs)."""
    _pat = _re_log.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")

    def filter(self, record):
        try:
            msg = record.getMessage()
            if ":" in msg and self._pat.search(msg):
                record.msg = self._pat.sub("<token>", msg)
                record.args = ()
        except Exception:
            pass
        return True


# One file handler (rotating, 10 MB x 5) + stdout for the screen session. The
# start command must NOT tee into bot.log any more — that was what wrote every
# line twice and let the file grow to 450 MB.
_fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
_fh = RotatingFileHandler("bot.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
_sh = logging.StreamHandler(_sys_log.stdout)
for _h in (_fh, _sh):
    _h.setFormatter(_fmt)
    _h.addFilter(_RedactTokens())
logging.basicConfig(level=logging.INFO, handlers=[_fh, _sh])
# httpx logs every getUpdates poll (~8,000 lines/day) at INFO — keep warnings only.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


from telegram.request import HTTPXRequest


from telegram.ext import BaseUpdateProcessor


class _PerChatUpdateProcessor(BaseUpdateProcessor):
    """Different chats are handled concurrently; messages within ONE chat are
    still handled strictly in order.

    python-telegram-bot's default handles ALL updates one at a time, so while
    ABbot was answering Isaac in a group, Joe's private message just waited
    (and vice versa). Fully concurrent updates would fix that but could let
    two quick messages in the same chat race each other (e.g. a reply to a
    pending calendar question overtaking the question's own handling), so
    each chat gets its own lock instead."""

    def __init__(self, max_concurrent_updates: int = 64):
        super().__init__(max_concurrent_updates)
        self._chat_locks: dict = {}

    async def do_process_update(self, update, coroutine) -> None:
        chat = getattr(update, "effective_chat", None)
        key = chat.id if chat else None
        if key is None:
            await coroutine
            return
        lock = self._chat_locks.setdefault(key, asyncio.Lock())
        async with lock:
            await coroutine

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass


class _RetryingTelegramRequest(HTTPXRequest):
    """Bot API requests (not getUpdates polling) with connect retries.

    The server's route to api.telegram.org intermittently takes 10-50s to
    establish a TCP connection (measured 2026-09-30: most connects ~0.17s,
    one 11s, one 54s, on both IPv4 and IPv6). With a single 20s connect
    timeout, a message that hit one slow connect simply failed ("route_message
    error: Timed out", 08:08/08:09) and Joe got no reply. Now a connect that
    hasn't completed in 6s is abandoned and retried on a fresh connection (up
    to 2 retries — httpx transport retries only cover connect failures, so a
    request is never sent twice). Idle connections are also kept for 30s
    instead of httpx's 5s default, so fewer requests need a new connect."""

    def _build_client(self):
        import httpx
        kwargs = dict(self._client_kwargs)
        limits = kwargs.pop("limits")
        kwargs["transport"] = httpx.AsyncHTTPTransport(
            retries=2,
            limits=httpx.Limits(
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=30.0,
            ),
            http1=kwargs.get("http1", True),
            http2=kwargs.get("http2", False),
        )
        return httpx.AsyncClient(**kwargs)
TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

# Deduplication: track processed update IDs to skip Telegram retries
_processed_updates: set = set()
_MAX_PROCESSED = 1000

# Module-level references set in main() — accessed via sys.modules['__main__']
scheduler = None
application = None

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_chat.id): return
    if is_owner(update.effective_user.id if update.effective_user else 0):
        msg = (
            "ABbot - Professional AI Agent\n\n"
            "Commands:\n"
            "/tasks - Pending tasks\n"
            "/schedules - Active schedules\n"
            "/myreports - Your configured recurring reports (weekly uric acid, etc.)\n"
            "/memory - Stored memory\n"
            "/memories - Memory by category\n"
            "/forget <key> - Delete a memory\n"
            "/news - Latest AI & Tech news\n"
            "/report - One-off daily briefing (news+weather+tasks)\n"
            "/skills - Loaded skills\n"
            "/newsstatus - News tracking stats\n"
            "/clear - Clear chat history\n\n"
            "Just talk naturally:\n"
            "- Schedule daily 7am weather in KL\n"
            "- Add task: review quarterly report\n"
            "- What is BTC price now?\n"
            "- Translate this to Traditional Chinese\n"
            "- Latest AI news last 8 hours"
        )
    else:
        msg = (
            "ABbot AI Assistant\n\n"
            "How can I help you today?\n\n"
            "I can help with:\n"
            "- Questions and research\n"
            "- Math and calculations\n"
            "- Language translation\n"
            "- Analysis and explanations\n\n"
            "Just type your question!"
        )
    await update.message.reply_text(msg, parse_mode=None)

async def route_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _processed_updates

    # Deduplicate Telegram retries
    update_id = update.update_id
    if update_id in _processed_updates:
        logger.debug(f"Duplicate update {update_id}, skipping")
        return
    _processed_updates.add(update_id)
    if len(_processed_updates) > _MAX_PROCESSED:
        oldest = sorted(_processed_updates)
        _processed_updates = set(oldest[-500:])

    if not update.message or not update.message.text:
        return
    chat_id = update.effective_chat.id
    if not is_allowed(chat_id):
        return

    msg = update.message
    is_private = msg.chat.type == "private"
    bot_mentioned = (
        context.bot.username and
        f"@{context.bot.username}" in (msg.text or "")
    )
    is_reply_to_bot = (
        msg.reply_to_message and
        msg.reply_to_message.from_user and
        msg.reply_to_message.from_user.id == context.bot.id
    )

    if not (is_private or bot_mentioned or is_reply_to_bot):
        return

    # Extract the user's message text
    text = (msg.text or "").strip()
    if context.bot.username:
        text = text.replace(f"@{context.bot.username}", "").strip()
    if not text:
        return

    logger.info(
        f"Message from "
        f"{update.effective_user.username}: "
        f"{text[:50]}"
    )

    # Extract quoted/replied message content
    quoted_text = ""
    if msg.reply_to_message:
        replied_msg = msg.reply_to_message
        if replied_msg.text:
            quoted_text = replied_msg.text
        elif replied_msg.caption:
            quoted_text = replied_msg.caption
        logger.info(
            f"DEBUG reply_to_message present | "
            f"replied_from={replied_msg.from_user.username if replied_msg.from_user else None} | "
            f"replied_text={quoted_text[:80]!r} | "
            f"replied_has_text={replied_msg.text is not None} | "
            f"replied_has_caption={replied_msg.caption is not None}"
        )
    else:
        logger.info("DEBUG no reply_to_message on this update (not a reply)")

    # Build full context with quoted message
    if quoted_text:
        full_context = (
            f"[The user is replying to this message:\n"
            f"\"{quoted_text[:500]}\"\n]\n\n"
            f"User's reply: {text}"
        )
    else:
        full_context = text

    try:
        sender_id = update.effective_user.id if update.effective_user else 0
        sender_name = (
            update.effective_user.first_name
            or update.effective_user.username
            or "Someone"
        )

        # Record every message to the group thread buffer (owner messages too)
        if not msg.chat.type == "private":
            from modules.group_context import record_message
            record_message(chat_id, sender_name, text)

        if is_owner(sender_id):
            # Water log: "w250" / "w250 咖啡" / "w-250" (correction). Handled
            # directly — never sent to the intent classifier.
            _w_pending = water_tracker.handle_pending(text)
            if _w_pending:
                await msg.reply_text(_w_pending)
                return
            if water_tracker.is_query(text):
                await msg.reply_text(water_tracker.build_today_report())
                return
            water_cmd = water_tracker.parse_command(text)
            if water_cmd:
                await msg.reply_text(water_tracker.log_water(*water_cmd))
                return
            # Pasted Google OAuth redirect URL (http://localhost/?...code=...) —
            # handled directly rather than trusting the intent classifier to
            # pick the code out of a long URL.
            from modules.gcal import extract_auth_code, complete_auth
            if extract_auth_code(text):
                ok = await asyncio.to_thread(complete_auth, text)
                await msg.reply_text(
                    "✅ Google Calendar connected!" if ok
                    else "❌ Auth failed — say 'connect google calendar' to get a fresh link and try again."
                )
                return
            # "add in my calendar" right after sending a photo, with no event
            # details of its own (no digits) — the photo IS the details. Text
            # messages can't see photos, so previously this got answered as
            # chat with nothing to add (bot.log 2026-09-25 11:11).
            recent = _recent_photo_context.get((chat_id, sender_id))
            if (
                recent
                and is_calendar_add_text(text)
                and not any(ch.isdigit() for ch in text)
                and datetime.now(timezone.utc) - recent["ts"] <= _RECENT_PHOTO_WINDOW
            ):
                await msg.chat.send_action("typing")
                await _reply_calendar_from_photos(context.bot, recent["photos"][-1:], text, msg)
                return
            await handle_owner_message(update, context)
            return

        username = update.effective_user.username or ""
        user_id = str(update.effective_user.id)
        from modules.study import _get_user_context, load_skills
        from modules.group_context import get_context_str
        ctx = _get_user_context(username)
        prefs = get_preferences_prompt()
        thread = get_context_str(chat_id, exclude_sender=sender_name)
        thread_section = f"\n\n{thread}" if thread else ""

        # Load study skills when message looks like homework/language help
        _hw_keywords = [
            "homework", "help me", "sentence", "重組", "造句", "chinese",
            "math", "solve", "explain", "question", "answer", "what is",
            "how to", "why", "calculate", "essay", "write", "translate",
        ]
        _looks_like_hw = any(kw in text.lower() for kw in _hw_keywords)
        study_section = f"\n\n{load_skills(scope='study')}" if _looks_like_hw else ""

        system = (
            f"{ctx}\n{prefs}{study_section}{thread_section}\n\n"
            "Be friendly and encouraging. "
            "Use the recent group conversation above (if any) to give context-aware replies."
        )
        await msg.chat.send_action("typing")
        reply = (await asyncio.to_thread(ask_claude_with_history, system, full_context, user_id, model=MODEL_SMART, history_text=text))
        await msg.reply_text(reply)

        # Log interaction for daily family digest
        try:
            from modules.insights import log_interaction
            log_interaction(sender_name, text, reply)
        except Exception:
            pass

    except Exception as e:
        logger.error(f"route_message error: {e}")
        try:
            await msg.reply_text(
                "Sorry, I had trouble with that. Please try again."
            )
        except Exception:
            pass

def restore_reminders(scheduler, bot):
    from modules.reminders import (
        _load_reminders, delete_reminder)
    from modules.agent import fire_reminder
    reminders = _load_reminders()
    now = datetime.now(timezone.utc)
    restored = 0
    expired = 0
    for rid, reminder in reminders.items():
        try:
            chat_id = reminder.get("chat_id")
            message = reminder.get("message", "")

            # Restore pending escalations (reminder already fired, awaiting ack)
            if reminder.get("pending_ack", False):
                escalation_count = reminder.get("escalation_count", 0)
                max_esc = reminder.get("max_escalations", 3)
                next_num = escalation_count + 1
                if next_num > max_esc:
                    delete_reminder(rid)
                    expired += 1
                    continue
                next_at_str = reminder.get("next_escalation_at")
                if next_at_str:
                    next_at = datetime.fromisoformat(next_at_str)
                    if next_at.tzinfo is None:
                        next_at = next_at.replace(tzinfo=timezone.utc)
                else:
                    next_at = now
                run_date = max(next_at, now + timedelta(seconds=30))
                scheduler.add_job(
                    fire_escalation,
                    "date",
                    run_date=run_date,
                    args=[bot, rid, next_num],
                    id=f"esc_{rid}_{next_num}",
                    replace_existing=True,
                )
                restored += 1
                continue

            fire_at_str = reminder.get("fire_at", "")
            if not fire_at_str:
                continue
            fire_at = datetime.fromisoformat(fire_at_str)
            if fire_at.tzinfo is None:
                fire_at = fire_at.replace(tzinfo=timezone.utc)
            if fire_at <= now:
                if fire_at >= now - timedelta(hours=2):
                    scheduler.add_job(
                        fire_reminder,
                        "date",
                        run_date=now + timedelta(seconds=10),
                        args=[bot, rid, chat_id, f"(Delayed) {message}"],
                        id=f"delayed_{rid}",
                        replace_existing=True,
                    )
                else:
                    delete_reminder(rid)
                    expired += 1
            else:
                scheduler.add_job(
                    fire_reminder,
                    "date",
                    run_date=fire_at,
                    args=[bot, rid, chat_id, message],
                    id=rid,
                    replace_existing=True,
                )
                restored += 1
        except Exception as e:
            logger.error(f"Restore reminder error {rid}: {e}")
    logger.info(f"Reminders restored={restored} expired={expired}")


def restore_scheduled_deletions(application, scheduler):
    """Re-queue pending deletions after bot restart."""
    from modules.message_manager import get_all_scheduled_deletions, remove_scheduled_deletion
    now = datetime.now()
    all_deletions = get_all_scheduled_deletions()
    restored = 0
    fired_late = 0
    cleaned = 0
    for deletion_id, entry in list(all_deletions.items()):
        try:
            fire_at = datetime.fromisoformat(entry["fire_at"])
        except Exception:
            remove_scheduled_deletion(deletion_id)
            cleaned += 1
            continue
        try:
            age_hours = (now - datetime.fromisoformat(entry["created_at"])).total_seconds() / 3600
        except Exception:
            age_hours = 0
        if age_hours > 48:
            remove_scheduled_deletion(deletion_id)
            cleaned += 1
            continue
        if fire_at <= now:
            scheduler.add_job(
                fire_scheduled_deletion,
                "date",
                run_date=now + timedelta(seconds=2),
                args=[application.bot, deletion_id],
                id=deletion_id,
                replace_existing=True,
            )
            fired_late += 1
        else:
            scheduler.add_job(
                fire_scheduled_deletion,
                "date",
                run_date=fire_at,
                args=[application.bot, deletion_id],
                id=deletion_id,
                replace_existing=True,
            )
            restored += 1
    logger.info(f"Deletions restored={restored} fired_late={fired_late} cleaned={cleaned}")


def restore_schedules(scheduler, bot):
    from modules.quiz import _run_ai_quiz_sync, _run_python_quiz_sync
    jobs = schedule_load_all()
    for job_id, j in jobs.items():
        if j.get("paused"):
            logger.info(f"[SCHEDULER] Skipping paused job: {job_id}")
            continue
        try:
            h, m = map(int, j["time"].split(":"))
            freq = j.get("frequency", "daily")
            action = j.get("action", "chat")
            logger.info(f"[SCHEDULER] Restoring job: label={j.get('label')} action={j.get('action')} time={j.get('time')}")
            if "ai_quiz" in action:
                scheduler.add_job(
                    _run_ai_quiz_sync,
                    trigger=CronTrigger(hour=h, minute=m),
                    id=job_id,
                    replace_existing=True,
                )
                logger.info(f"[SCHEDULER] Registered ai_quiz direct job at {h}:{m:02d}")
            elif "python_quiz" in action:
                scheduler.add_job(
                    _run_python_quiz_sync,
                    trigger=CronTrigger(hour=h, minute=m),
                    id=job_id,
                    replace_existing=True,
                )
                logger.info(f"[SCHEDULER] Registered python_quiz direct job at {h}:{m:02d}")
            else:
                if freq == "daily":
                    scheduler.add_job(
                        run_scheduled_job, "cron",
                        hour=h, minute=m,
                        args=[bot, job_id, action],
                        id=job_id, replace_existing=True,
                    )
                elif freq == "weekly" and j.get("day"):
                    scheduler.add_job(
                        run_scheduled_job, "cron",
                        day_of_week=j["day"][:3].lower(),
                        hour=h, minute=m,
                        args=[bot, job_id, action],
                        id=job_id, replace_existing=True,
                    )
                logger.info(f"Restored: {job_id} at {j['time']} ({freq})")
        except Exception as e:
            logger.error(f"Failed to restore {job_id}: {e}")

async def handle_location_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.location:
        return
    if not is_owner(update.effective_user.id if update.effective_user else 0):
        return

    loc = update.message.location
    lat, lon = loc.latitude, loc.longitude

    from modules.utils import memory_set
    import httpx

    city_info = None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"lat": lat, "lon": lon, "format": "json"},
                headers={"User-Agent": "ABbot/1.0"},
            )
            data = r.json()
            addr = data.get("address", {})
            city = (
                addr.get("city") or addr.get("town") or
                addr.get("municipality") or addr.get("suburb") or
                addr.get("county") or ""
            )
            country = addr.get("country", "")
            if city and country:
                city_info = f"{city}, {country}"
            elif data.get("display_name"):
                # fallback: first two parts of display name
                parts = data["display_name"].split(",")
                city_info = ", ".join(p.strip() for p in parts[:2])
    except Exception as e:
        logger.warning(f"Reverse geocode failed: {e}")

    if not city_info:
        city_info = f"{lat:.4f}, {lon:.4f}"

    memory_set("location_lat", str(lat))
    memory_set("location_lon", str(lon))
    memory_set("city", city_info)

    await update.message.reply_text(
        f"📍 Location saved: {city_info}\n({lat:.4f}, {lon:.4f})\n\nI'll use this for weather, restaurants, and other nearby queries."
    )


async def handle_photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.photo:
        return
    chat_id = update.effective_chat.id
    if not is_allowed(chat_id):
        return

    msg = update.message
    is_private = msg.chat.type == "private"
    bot_mentioned = (
        context.bot.username and
        f"@{context.bot.username}" in (msg.caption or "")
    )
    is_reply_to_bot = (
        msg.reply_to_message and
        msg.reply_to_message.from_user and
        msg.reply_to_message.from_user.id == context.bot.id
    )

    # In group — only respond if mentioned or replied to
    if not (is_private or bot_mentioned or is_reply_to_bot):
        return

    caption = msg.caption or ""
    # Remove bot mention from caption if present
    if context.bot.username:
        caption = caption.replace(f"@{context.bot.username}", "").strip()
    is_owner_sender = is_owner(update.effective_user.id if update.effective_user else 0)

    # Telegram delivers a multi-photo "album" (media group) as separate
    # messages, with the caption attached to only ONE of them — and there's
    # no guarantee that one is processed first. Buffer every photo sharing a
    # media_group_id for a short window so they're analysed TOGETHER as one
    # meal (one combined vision call, one log entry) once the whole album is
    # in, instead of each photo firing its own reply immediately. See chat
    # 2026-09-11 13:37-13:41 / _MEDIA_GROUP_WAIT_SECONDS below.
    if msg.media_group_id:
        group_id = msg.media_group_id
        entry = _media_group_buffer.get(group_id)
        if entry is None:
            entry = {"photos": [], "caption": "", "chat_id": chat_id, "is_owner_sender": is_owner_sender, "reply_msg": msg}
            _media_group_buffer[group_id] = entry
            asyncio.create_task(_flush_media_group(group_id, context.bot))
        entry["photos"].append(msg.photo)
        if caption:
            entry["caption"] = caption
        return

    await msg.chat.send_action("typing")
    await _process_photo_batch(context.bot, chat_id, [msg.photo], caption, is_owner_sender, msg)


_media_group_buffer: dict = {}
_MEDIA_GROUP_WAIT_SECONDS = 2.5  # generous margin over how long Telegram typically takes to deliver every photo in an album

# Telegram's media_group_id only catches photos sent together in one
# multi-select — it does NOT cover someone sending single photos one at a
# time across several messages, which is exactly how a multi-part task (a
# vocabulary list, then separately the fill-in-the-blank exercise) often
# actually arrives. Without this, each single photo only ever gets analysed
# alone, which looks like "the bot can only see one photo" to the sender —
# see chat 2026-09-24 (Isaac's vocabulary homework, sent as 2 separate
# single-photo messages ~1-2 minutes apart, not one album). Keyed by
# (chat_id, sender_id): a new single (non-grouped) generic photo within the
# window gets combined with whatever was recently sent, not just analysed
# on its own — accepting the trade-off that two genuinely unrelated photos
# sent back-to-back may get wrongly combined too (Joe's call, 2026-09-24).
_recent_photo_context: dict = {}
_RECENT_PHOTO_WINDOW = timedelta(minutes=5)
_MAX_COMBINED_PHOTOS = 6


async def _flush_media_group(group_id: str, bot) -> None:
    await asyncio.sleep(_MEDIA_GROUP_WAIT_SECONDS)
    entry = _media_group_buffer.pop(group_id, None)
    if not entry or not entry["photos"]:
        return
    await bot.send_chat_action(chat_id=entry["chat_id"], action="typing")
    await _process_photo_batch(bot, entry["chat_id"], entry["photos"], entry["caption"], entry["is_owner_sender"], entry["reply_msg"])


def _photo_history_add(user_id, n_photos: int, caption: str, reply: str) -> None:
    """Records a photo exchange in the sender's chat history. Photo replies
    used to skip history entirely, so a text follow-up had no idea what was
    discussed — e.g. Isaac: "2,4,5 and 7 are the wrong words, can you check
    the list again" → "I don't have the word list you're referring to"
    (history.json, 2026-09-24). The image itself isn't stored — only the
    caption and ABbot's reply (which normally restates what's in the photo)."""
    try:
        label = "a photo" if n_photos == 1 else f"{n_photos} photos"
        history_add(str(user_id), "user", f"[Sent {label}] {caption}".strip())
        history_add(str(user_id), "assistant", reply)
    except Exception as e:
        logger.error(f"photo history_add failed: {e}")


async def _reply_calendar_from_photos(bot, photos: list, caption: str, reply_msg) -> None:
    try:
        reply = await add_calendar_events_from_photos(bot, photos, caption)
    except Exception as e:
        logger.error(f"[GCal] add from photo failed: {e}")
        reply = "❌ Sorry, something went wrong adding that to your calendar. Please try again."
    if reply_msg.from_user:
        _photo_history_add(reply_msg.from_user.id, len(photos), caption, reply)
    try:
        await reply_msg.reply_text(reply, parse_mode="Markdown")
    except Exception:
        # Titles with stray * / _ break Markdown parsing — resend plain.
        await reply_msg.reply_text(reply)


async def _process_photo_batch(bot, chat_id: int, photos: list, caption: str, is_owner_sender: bool, reply_msg) -> None:
    """Routes a collected batch of one or more same-meal photos. `reply_msg`
    is whichever Update.message we have handy to reply into (first photo of
    an album, or the lone photo) — purely for a nicer threaded reply in
    Telegram; the actual send always targets chat_id."""
    # Gout/uric acid food diary — only the owner, and only when the caption
    # marks it as food (keeps it separate from homework/general photos on
    # this same handler). "ask"/"問" wins over the log keywords — e.g. "ask
    # food"/"問餐" answers without saving to the diary. See modules/gout_tracker.py.
    # "add this to my calendar" photo (a poster, invitation, schedule
    # screenshot) — checked before the food keywords so e.g. "add dinner
    # with Tom to calendar" isn't logged as a meal. Without this, calendar
    # photos fell into the generic vision reply below and nothing was added.
    # Water: caption "w" (or "w 咖啡") → estimate the volume only, no logging
    # (Joe's choice). A caption that is itself a log command ("w250") logs it.
    if is_owner_sender and water_tracker.is_estimate_caption(caption):
        logger.info(f"DEBUG photo batch caption={caption!r} n_photos={len(photos)} -> water estimate")
        try:
            reply = await water_tracker.estimate_from_photos(bot, photos, caption)
        except Exception as e:
            logger.error(f"[Water] estimate failed: {e}")
            reply = "❌ 估算失敗，請再試一次。Sorry, the estimate failed — please try again."
        await reply_msg.reply_text(reply)
        if reply_msg.from_user:
            _photo_history_add(reply_msg.from_user.id, len(photos), caption, reply)
        return
    if is_owner_sender and water_tracker.parse_command(caption):
        await reply_msg.reply_text(water_tracker.log_water(*water_tracker.parse_command(caption)))
        return

    if is_owner_sender and is_calendar_add_text(caption):
        logger.info(f"DEBUG photo batch caption={caption!r} n_photos={len(photos)} -> calendar")
        await _reply_calendar_from_photos(bot, photos, caption, reply_msg)
        return

    food_mode = None
    if is_owner_sender:
        if gout_tracker.is_food_query_caption(caption):
            food_mode = "query"
        elif gout_tracker.is_food_log_caption(caption):
            food_mode = "log"
    logger.info(f"DEBUG photo batch caption={caption!r} n_photos={len(photos)} food_mode={food_mode}")

    if food_mode in ("query", "log"):
        if food_mode == "query":
            reply = await gout_tracker.query_meal_photo(bot, photos, caption)
        else:
            reply = await gout_tracker.analyze_meal_photo(bot, photos, caption)
        # Longer-than-default network timeout — a full meal analysis
        # (purine + all 4 secondary indicators) is large enough to
        # occasionally exceed python-telegram-bot's 5s default. See
        # food_log_status's comment in modules/agent.py for the bug this avoids.
        sent = await reply_msg.reply_text(f"🩺 {reply}", read_timeout=20.0, write_timeout=20.0, connect_timeout=20.0)
        # Cache with scope="gout" so a later reply (to either the original
        # photo message or this bot reply) re-analyses with the purine/
        # calorie reference instead of generic study skills — previously
        # food photos were never cached at all, so a follow-up like "would
        # one packet a day be OK?" replying to an "ask 這如何？" food photo
        # lost the image entirely. See chat 2026-09-12.
        fid = photos[0][-1].file_id
        photo_cache_set(reply_msg.message_id, fid, scope="gout")
        photo_cache_set(sent.message_id, fid, scope="gout")
        return

    # Generic (non-food) — ALL photos from this batch go into ONE combined
    # reply, not one reply per photo. A multi-photo album is very often one
    # task split across images (a vocabulary list + a fill-in-the-blank
    # exercise, a multi-page question) that can't be solved correctly if
    # each photo is only ever analysed alone — see handle_photo's docstring.
    #
    # Also fold in any single (non-grouped) photo(s) this same sender sent
    # within the window — see _recent_photo_context's comment above.
    sender_id = reply_msg.from_user.id if reply_msg.from_user else 0
    ctx_key = (chat_id, sender_id)
    now = datetime.now(timezone.utc)
    prev = _recent_photo_context.get(ctx_key)
    if prev and (now - prev["ts"]) <= _RECENT_PHOTO_WINDOW:
        combined_photos = (prev["photos"] + photos)[-_MAX_COMBINED_PHOTOS:]
        combined_caption = "\n".join(c for c in [prev["caption"], caption] if c)
    else:
        combined_photos = photos
        combined_caption = caption
    _recent_photo_context[ctx_key] = {"photos": combined_photos, "caption": combined_caption, "ts": now}

    reply = await handle_photo(bot, combined_photos, combined_caption)
    sent = await bot.send_message(chat_id=chat_id, text=f"🖼 {reply}")
    photo_cache_set(sent.message_id, combined_photos[0][-1].file_id)
    _photo_history_add(sender_id, len(photos), caption, reply)

    # Log interaction for daily family digest — photo replies (e.g.
    # Isaac's homework photos) previously never reached log_interaction,
    # so the digest always saw "no interactions" even on days he was
    # actively using the bot. See modules/insights.py / route_message's
    # matching call for text messages.
    if not is_owner_sender:
        try:
            from modules.insights import log_interaction
            sender_name = (
                reply_msg.from_user.first_name
                or reply_msg.from_user.username
                or "Someone"
            ) if reply_msg.from_user else "Someone"
            log_interaction(sender_name, combined_caption or "[photo]", reply)
        except Exception:
            pass

async def cmd_clear_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clear conversation history for fresh start."""
    if not is_owner(update.effective_user.id if update.effective_user else 0): return
    from modules.utils import history_clear
    user_id = str(update.effective_user.id)
    history_clear(user_id)
    await update.message.reply_text("Memory cleared! Fresh start. 🧹")

async def cmd_feedhealth(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id if update.effective_user else 0):
        return
    await update.message.chat.send_action("typing")
    from modules.rssfeed import check_feed_health
    health = (await asyncio.to_thread(check_feed_health))
    ok = sum(1 for v in health.values() if v["status"] == "ok")
    empty = sum(1 for v in health.values() if v["status"] == "empty")
    error = sum(1 for v in health.values() if v["status"] == "error")
    lines = [
        "RSS Feed Health",
        f"OK: {ok} | Empty: {empty} | Error: {error}",
        "",
    ]
    for name, result in health.items():
        status = result["status"]
        icon = "✅" if status == "ok" else "⚠️" if status == "empty" else "❌"
        entries = result.get("entries", 0)
        lines.append(
            f"{icon} {name}: {entries} entries"
            if status == "ok" else
            f"{icon} {name}: {status}"
        )
    await update.message.reply_text("\n".join(lines))


async def cmd_newsstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id if update.effective_user else 0):
        return
    from modules.utils import get_published_count
    count = get_published_count()
    await update.message.reply_text(
        f"News Stats:\n"
        f"Total articles tracked: {count}\n"
        f"(Articles already sent won't repeat)"
    )


async def cmd_reminders(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id if update.effective_user else 0):
        return
    from modules.reminders import get_all_reminders
    reminders = get_all_reminders()
    if not reminders:
        await update.message.reply_text(
            "No pending reminders.\n\n"
            "Tell me when you finish any activity\n"
            "and I will set a reminder automatically!"
        )
        return
    now = datetime.now(timezone.utc)
    MYT = timedelta(hours=8)
    lines = [
        f"Pending Reminders ({len(reminders)})\n"
    ]
    for rid, r in reminders.items():
        try:
            fire_at = datetime.fromisoformat(
                r.get("fire_at", ""))
            if fire_at.tzinfo is None:
                fire_at = fire_at.replace(
                    tzinfo=timezone.utc)
            fire_local = fire_at + MYT
            diff = fire_at - now
            if diff.total_seconds() > 0:
                hrs = diff.total_seconds() / 3600
                if hrs < 1:
                    tl = f"{int(hrs*60)}min"
                elif hrs < 24:
                    tl = f"{hrs:.1f}hrs"
                else:
                    tl = f"{hrs/24:.1f}days"
                status = f"in {tl}"
            else:
                status = "firing soon"
            rtype = r.get("type", "general")
            preview = r.get("message", "")[:50]
            lines.append(
                f"• [{rtype}] "
                f"{fire_local.strftime('%d %b %H:%M')} "
                f"MYT ({status})\n"
                f"  {preview}...\n"
                f"  ID: {rid}"
            )
        except Exception:
            lines.append(f"• {rid}: (error)")
    lines.append(
        "\nUse /cancelreminder <id> to cancel."
    )
    await update.message.reply_text(
        "\n".join(lines))


async def cmd_cancel_reminder(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id if update.effective_user else 0):
        return
    rid = " ".join(context.args).strip()
    if not rid:
        await update.message.reply_text(
            "Usage: /cancelreminder <id>\n"
            "Use /reminders to see IDs."
        )
        return
    from modules.reminders import delete_reminder
    scheduler = context.application.bot_data.get(
        "scheduler")
    if scheduler:
        try:
            scheduler.remove_job(rid)
        except Exception:
            pass
    if delete_reminder(rid):
        await update.message.reply_text(
            f"Reminder cancelled: {rid}")
    else:
        await update.message.reply_text(
            f"Reminder not found: {rid}")


async def cmd_windows(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id if update.effective_user else 0):
        return
    from modules.utils import (
        get_all_time_windows,
        _load,
        TIME_WINDOWS_FILE,
        DEFAULT_TIME_WINDOWS,
    )
    custom = _load(TIME_WINDOWS_FILE)
    emoji_map = {
        "meal": "🍽️", "food": "🍽️",
        "breakfast": "🍽️", "lunch": "🍽️",
        "dinner": "🍽️", "supper": "🍽️",
        "study": "📚", "homework": "📚",
        "learning": "📚", "revision": "📚",
        "exercise": "💪", "workout": "💪",
        "gym": "💪", "run": "💪",
        "medication": "💊", "medicine": "💊",
        "pill": "💊", "vitamin": "💊",
        "supplement": "💊",
        "sleep": "😴", "nap": "😴", "rest": "😴",
        "prayer": "🙏",
        "water": "💧", "drink": "💧",
        "work": "💼", "meeting": "🤝",
        "reading": "📖", "break": "☕",
    }
    lines = ["Time Windows\n"]
    if custom:
        lines.append("Your Custom Windows:")
        for key, val in custom.items():
            if isinstance(val, dict):
                hours = val.get("hours", 0)
                emoji = emoji_map.get(key, "⏰")
                lines.append(
                    f"  {emoji} {key}: "
                    f"{hours} hours"
                )
        lines.append("")
    lines.append("Default Windows:")
    shown = set()
    for key, val in DEFAULT_TIME_WINDOWS.items():
        if isinstance(val, dict):
            label = val.get("label", key)
            if label not in shown:
                hours = val.get("hours", 0)
                emoji = emoji_map.get(key, "⏰")
                lines.append(
                    f"  {emoji} {label}: "
                    f"{hours} hours"
                )
                shown.add(label)
    lines.append(
        "\nTo set custom window:\n"
        "Remember my [activity] window "
        "is [X] hours\n\n"
        "Example:\n"
        "Remember my study window is 4 hours"
    )
    await update.message.reply_text(
        "\n".join(lines))

async def cmd_delete_last(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from modules.utils import OWNER_CHAT_ID
    if update.effective_user.id != OWNER_CHAT_ID or update.effective_chat.type != "private":
        return
    try:
        n = int(context.args[0]) if context.args else 1
    except (ValueError, IndexError):
        n = 1
    await handle_delete_last(update, context, n)


async def cmd_knowledge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/knowledge — list ABbot's AI notes; /knowledge <n> — read one."""
    from modules.utils import OWNER_CHAT_ID
    from modules.ai_knowledge import chunks, list_notes, read_note
    if update.effective_user.id != OWNER_CHAT_ID or update.effective_chat.type != "private":
        return
    notes = list_notes()
    arg = context.args[0] if context.args else ""
    if arg.isdigit() and 1 <= int(arg) <= len(notes):
        text = read_note(notes[int(arg) - 1][0])
    else:
        text = "📚 我的 AI 知識庫\n\n" + "\n".join(
            f"{i}. {title}" for i, (_, title) in enumerate(notes, 1)
        ) + "\n\n看筆記：/knowledge 5\n看 ABbotnews 發展計劃：/newsplan"
    for part in chunks(text):
        await update.message.reply_text(part, disable_web_page_preview=True)


async def cmd_newsplan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/newsplan — ABbot's development plan for ABbotnews."""
    from modules.utils import OWNER_CHAT_ID
    from modules.ai_knowledge import PLAN_FILE, chunks
    if update.effective_user.id != OWNER_CHAT_ID or update.effective_chat.type != "private":
        return
    text = PLAN_FILE.read_text() if PLAN_FILE.exists() else "還沒有 ABbotnews 發展計劃。"
    for part in chunks(text):
        await update.message.reply_text(part, disable_web_page_preview=True)


async def cmd_pending_deletes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from modules.utils import OWNER_CHAT_ID
    from modules.message_manager import get_all_scheduled_deletions
    if update.effective_user.id != OWNER_CHAT_ID or update.effective_chat.type != "private":
        return
    data = get_all_scheduled_deletions()
    if not data:
        await update.message.reply_text("No pending deletions.")
        return
    lines = ["Pending deletions:"]
    for did, entry in sorted(data.items(), key=lambda kv: kv[1]["fire_at"]):
        fire_at = datetime.fromisoformat(entry["fire_at"]).strftime("%d %b %H:%M")
        lines.append(f"• {did}: msg {entry['message_id']} → {fire_at}")
    await update.message.reply_text("\n".join(lines))


async def handle_reminder_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    data = query.data
    if data.startswith("ack:"):
        reminder_id = data[4:]
        from modules.reminders import delete_reminder, update_reminder_fields
        update_reminder_fields(reminder_id, pending_ack=False)
        sched = context.application.bot_data.get("scheduler")
        if sched:
            for i in range(1, 10):
                try:
                    sched.remove_job(f"esc_{reminder_id}_{i}")
                except Exception:
                    pass
        delete_reminder(reminder_id)
        try:
            original = query.message.text or ""
            await query.edit_message_text(text=f"{original}\n\n✅ Acknowledged!")
        except Exception:
            pass
        logger.info(f"Reminder {reminder_id} acknowledged via button")

    elif data.startswith("snooze:"):
        reminder_id = data[7:]
        from modules.reminders import _load_reminders, update_reminder_fields
        reminders = _load_reminders()
        reminder = reminders.get(reminder_id)
        if not reminder:
            await query.edit_message_text(text="Reminder already completed.")
            return
        escalation_count = reminder.get("escalation_count", 0)
        next_num = escalation_count + 1
        sched = context.application.bot_data.get("scheduler")
        if sched:
            try:
                sched.remove_job(f"esc_{reminder_id}_{next_num}")
            except Exception:
                pass
            snooze_at = datetime.now(timezone.utc) + timedelta(minutes=10)
            sched.add_job(
                fire_escalation,
                "date",
                run_date=snooze_at,
                args=[context.bot, reminder_id, next_num],
                id=f"esc_{reminder_id}_{next_num}",
                replace_existing=True,
            )
            update_reminder_fields(reminder_id, next_escalation_at=snooze_at.isoformat())
        try:
            original = query.message.text or ""
            await query.edit_message_text(text=f"{original}\n\n⏰ Snoozed 10 minutes")
        except Exception:
            pass
        logger.info(f"Reminder {reminder_id} snoozed 10min")


async def error_handler(
        update: object,
        context: ContextTypes.DEFAULT_TYPE):
    logger.error(
        f"Update caused error: {context.error}",
        exc_info=context.error,
    )
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Sorry, something went wrong. Please try again."
            )
        except Exception:
            pass


async def main():
    global scheduler, application
    # python-telegram-bot's built-in defaults (5s read/write/connect, 1s pool
    # timeout, pool size 1) are too tight for this bot's normal load — a
    # single slow reply/photo-analysis holding the one pooled connection was
    # enough to make an unrelated, lightweight call like send_action("typing")
    # fail with a bare "Timed out" a few seconds later (see chat 2026-09-22,
    # 14:58 food_log_correct). This had been patched call-by-call in a few
    # hot spots (gout_tracker's weekly report, food_log_status, photo replies)
    # with explicit read_timeout=20.0 etc., but any call without that override
    # — like this one — was still exposed. Raising the global defaults here
    # covers every call, patched or not, instead of continuing to whack-a-mole
    # individual call sites.
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .request(_RetryingTelegramRequest(
            connection_pool_size=8,
            connect_timeout=6.0,
            read_timeout=20.0,
            write_timeout=20.0,
            pool_timeout=20.0,
        ))
        .concurrent_updates(_PerChatUpdateProcessor())
        .build()
    )
    application = app
    # misfire_grace_time: APScheduler's default is 1s — a job delayed longer
    # than that is silently SKIPPED. A slow job blocking the event loop (e.g.
    # the 18:00 AI-news report, ~23s) made the 18:00 water report get skipped
    # on 2026-10-04 ("was missed by 0:00:23"). Allow up to 10 minutes late;
    # coalesce so a backlog of the same job runs once, not N times.
    scheduler = AsyncIOScheduler(job_defaults={"misfire_grace_time": 600, "coalesce": True})
    app.bot_data["scheduler"] = scheduler
    restore_schedules(scheduler, app.bot)
    restore_reminders(scheduler, app.bot)
    restore_scheduled_deletions(app, scheduler)
    from modules.quiz import restore_quiz_timeouts
    restore_quiz_timeouts(scheduler, app.bot)
    scheduler.add_job(
        clear_old_published, "cron",
        hour=3, minute=0,
        id="daily_published_cleanup",
        replace_existing=True,
    )
    scheduler.add_job(
        gmail_monitor.check_new_emails,
        "interval",
        minutes=30,
        args=[app.bot],
        id="gmail_monitor",
        replace_existing=True,
        next_run_time=datetime.now(timezone.utc),
    )
    from modules.health_monitor import run_api_fail_check, run_weekly_analysis
    scheduler.add_job(
        run_api_fail_check,
        "interval",
        minutes=10,
        args=[app.bot],
        id="health_api_fail_check",
        replace_existing=True,
    )
    scheduler.add_job(
        run_weekly_analysis,
        CronTrigger(day_of_week="mon", hour=9, minute=0),
        args=[app.bot],
        id="health_weekly_analysis",
        replace_existing=True,
    )
    from modules.group_health import check_group_membership
    scheduler.add_job(
        check_group_membership,
        "interval",
        minutes=30,
        args=[app.bot],
        id="group_health_check",
        replace_existing=True,
        next_run_time=datetime.now(timezone.utc),
    )
    from modules.gcal import run_daily_check as gcal_daily_check
    scheduler.add_job(
        gcal_daily_check,
        CronTrigger(hour=8, minute=30),
        args=[app.bot],
        id="gcal_daily_check",
        replace_existing=True,
    )
    from modules.insights import send_daily_digest
    scheduler.add_job(
        send_daily_digest,
        CronTrigger(hour=23, minute=0),
        args=[app.bot],
        id="family_daily_digest",
        replace_existing=True,
    )
    from modules.ai_knowledge import run_weekly_update
    scheduler.add_job(
        run_weekly_update,
        CronTrigger(day_of_week="sun", hour=10, minute=0),
        args=[app.bot],
        id="ai_knowledge_weekly",
        replace_existing=True,
    )
    from modules.newsroom import run_daily_desk, run_weekly_brief
    scheduler.add_job(  # after the 18:00 news run
        run_daily_desk,
        CronTrigger(hour=18, minute=45),
        args=[app.bot],
        id="newsroom_daily",
        replace_existing=True,
    )
    scheduler.add_job(
        run_weekly_brief,
        CronTrigger(day_of_week="sat", hour=20, minute=0),
        args=[app.bot],
        id="newsroom_weekly",
        replace_existing=True,
    )
    # Weekly reports (family digest, gout food log) live in schedules.json /
    # restore_schedules instead of being hardcoded here — see run_scheduled_job's
    # "family_weekly_digest" and "gout_weekly_report" actions — so they're all
    # visible/manageable via /schedules and the schedule_pause/resume intents,
    # same as any other recurring report.
    scheduler.start()
    logger.info("⏰ Scheduler started")
    logger.info("[SCHEDULER] All registered jobs at startup:")
    for job in scheduler.get_jobs():
        logger.info(f"  job_id={job.id} | next_run={job.next_run_time} | func={job.func_ref if hasattr(job, 'func_ref') else job.func}")
    logger.info("📧 Gmail monitor scheduled every 30 minutes")
    logger.info("🗑️ Daily published_articles cleanup scheduled at 03:00")
    app.add_handler(CommandHandler("start",     cmd_start))
    app.add_handler(CommandHandler("ask",       cmd_ask))
    app.add_handler(CommandHandler("math",      cmd_math))
    app.add_handler(CommandHandler("chinese",   cmd_chinese))
    app.add_handler(CommandHandler("homework",  cmd_homework))
    app.add_handler(CommandHandler("tasks",     cmd_tasks))
    app.add_handler(CommandHandler("schedules", cmd_schedules))
    app.add_handler(CommandHandler("myreports", cmd_myreports))
    app.add_handler(CommandHandler("memory",    cmd_memory))
    app.add_handler(CommandHandler("news",      cmd_news))
    app.add_handler(CommandHandler("xfeed",     cmd_xfeed))
    app.add_handler(CommandHandler("report",    cmd_report))
    app.add_handler(CommandHandler("skills",    cmd_skills))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, route_message))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo_message))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location_message))
    app.add_handler(CommandHandler("clear",      cmd_clear_history))
    app.add_handler(CommandHandler("newsstatus", cmd_newsstatus))
    app.add_handler(CommandHandler("feedhealth", cmd_feedhealth))
    app.add_handler(CommandHandler("memories",       cmd_memories))
    app.add_handler(CommandHandler("forget",         cmd_forget))
    app.add_handler(CommandHandler("reminders",      cmd_reminders))
    app.add_handler(CommandHandler("cancelreminder", cmd_cancel_reminder))
    app.add_handler(CommandHandler("windows",        cmd_windows))
    app.add_handler(CommandHandler("deletelast",     cmd_delete_last))
    app.add_handler(CommandHandler("pendingdeletes", cmd_pending_deletes))
    app.add_handler(CommandHandler("knowledge",      cmd_knowledge))
    app.add_handler(CommandHandler("newsplan",       cmd_newsplan))
    app.add_handler(CallbackQueryHandler(handle_reminder_callback, pattern=r"^(ack|snooze):"))
    app.add_error_handler(error_handler)
    await app.bot.set_my_commands([
        BotCommand("start",          "Welcome & help"),
        BotCommand("tasks",          "View pending tasks"),
        BotCommand("schedules",      "View active schedules"),
        BotCommand("myreports",      "View your configured recurring reports"),
        BotCommand("memory",         "View bot memory"),
        BotCommand("news",           "Top AI & Tech news"),
        BotCommand("xfeed",          "Fetch latest X / Twitter AI updates"),
        BotCommand("report",         "One-off daily briefing now (not your configured reports — see /myreports)"),
        BotCommand("skills",         "View loaded AI skills"),
        BotCommand("knowledge",      "ABbot's AI knowledge notes"),
        BotCommand("newsplan",       "ABbotnews development plan"),
        BotCommand("newsstatus",     "News tracking stats"),
        BotCommand("feedhealth",     "Check RSS feed health"),
        BotCommand("memories",       "View all stored memories"),
        BotCommand("forget",         "Delete a memory entry"),
        BotCommand("clear",          "Clear conversation history"),
        BotCommand("reminders",      "View pending reminders"),
        BotCommand("cancelreminder", "Cancel a reminder"),
        BotCommand("windows",        "View time windows"),
        BotCommand("deletelast",     "Delete last N bot messages (owner)"),
        BotCommand("pendingdeletes", "View pending scheduled deletions"),
    ])
    logger.info("🤖 AgentBot is running...")
    await app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    import nest_asyncio
    nest_asyncio.apply()
    asyncio.run(main())
