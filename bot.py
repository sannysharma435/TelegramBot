import os
import re
import time
import html
import sqlite3
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from telegram import Update, ChatPermissions
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ChatMemberHandler,
    filters,
    ContextTypes,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "moderation.db")

ABUSIVE_WORDS = [
    "gali1",
    "gali2",
    "abuse1",
    "mc",
    "bc",
    "idiot",
    "stupid",
]

SEVERE_WORDS = [
    "scamlink",
    "hackgroup",
    "extremegali1",
    "extremegali2",
]

URL_PATTERN = re.compile(
    r"(?i)(?:https?://\S+|www\.\S+|(?:t\.me|telegram\.me)/\S+)"
)

FLOOD_LIMIT = 5
FLOOD_WINDOW = 5

WARNING_MESSAGES = {
    1: (
        "⚠️ <b>Warning (1/3)</b>\n"
        "{name}, your message was removed because it contained {reason}. "
        "Please follow the group rules. A second violation will result "
        "in a 15-minute mute."
    ),
    2: (
        "🔇 <b>Temporary Mute (2/3)</b>\n"
        "{name}, your message contained {reason}. You have been muted "
        "for 15 minutes. A further violation will result in a ban."
    ),
    3: (
        "🚫 <b>Member Banned (3/3)</b>\n"
        "{name} has been removed from the group after repeated "
        "violations of the group rules."
    ),
}

user_message_times = defaultdict(lambda: defaultdict(list))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx ke logs mein bot token dikh sakta hai, isliye band
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


# ---------------- Database ----------------

def get_db_connection():
    connection = sqlite3.connect(DB_PATH, timeout=15)
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def init_database():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

    with get_db_connection() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS user_strikes (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                offense_type TEXT NOT NULL,
                strike_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, user_id, offense_type)
            )
        """)

    logger.info("SQLite database initialized successfully")


def increment_strike(chat_id, user_id, offense_type):
    now = datetime.now(timezone.utc).isoformat()

    with get_db_connection() as connection:
        connection.execute("""
            INSERT INTO user_strikes (
                chat_id, user_id, offense_type, strike_count, updated_at
            )
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(chat_id, user_id, offense_type)
            DO UPDATE SET
                strike_count = strike_count + 1,
                updated_at = excluded.updated_at
        """, (chat_id, user_id, offense_type, now))

        row = connection.execute("""
            SELECT strike_count
            FROM user_strikes
            WHERE chat_id = ? AND user_id = ? AND offense_type = ?
        """, (chat_id, user_id, offense_type)).fetchone()

        return row[0]


def reset_strike(chat_id, user_id, offense_type):
    with get_db_connection() as connection:
        connection.execute("""
            UPDATE user_strikes
            SET strike_count = 0, updated_at = ?
            WHERE chat_id = ? AND user_id = ? AND offense_type = ?
        """, (
            datetime.now(timezone.utc).isoformat(),
            chat_id,
            user_id,
            offense_type,
        ))


def reset_all_strikes(chat_id, user_id):
    with get_db_connection() as connection:
        connection.execute("""
            UPDATE user_strikes
            SET strike_count = 0, updated_at = ?
            WHERE chat_id = ? AND user_id = ?
        """, (
            datetime.now(timezone.utc).isoformat(),
            chat_id,
            user_id,
        ))


# ---------------- Helpers ----------------

def is_group_chat(update):
    chat = update.effective_chat
    return chat is not None and chat.type in ("group", "supergroup")


async def is_admin(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int = None,
) -> bool:
    if not is_group_chat(update):
        return False

    target_id = user_id or update.effective_user.id

    try:
        member = await context.bot.get_chat_member(
            update.effective_chat.id,
            target_id,
        )
        return member.status in ("administrator", "creator")
    except Exception as error:
        logger.warning("Admin check failed: %s", error)
        return False


async def mute_user_temp(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    minutes: int,
):
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)

    await context.bot.restrict_chat_member(
        chat_id=chat_id,
        user_id=user_id,
        permissions=ChatPermissions(can_send_messages=False),
        until_date=until,
    )


def contains_word(text, words):
    return any(re.search(rf"\b{re.escape(w)}\b", text) for w in words)


def contains_link(message, text):
    entities = [*message.entities, *message.caption_entities]
    return bool(URL_PATTERN.search(text)) or any(
        e.type in ("url", "text_link") for e in entities
    )


# ---------------- Welcome ----------------

async def welcome_new_member(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not is_group_chat(update):
        return

    result = update.chat_member

    if not result:
        return

    old_status = result.old_chat_member.status
    new_status = result.new_chat_member.status
    user = result.new_chat_member.user

    if (
        old_status in ("left", "kicked")
        and new_status == "member"
        and not user.is_bot
    ):
        chat_title = html.escape(update.effective_chat.title or "the group")

        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=(
                f"👋 Hello {user.mention_html()}, welcome to "
                f"<b>{chat_title}</b>!\n\n"
                "We're glad to have you here.\n"
                "Please follow the group rules: no spam, unauthorized "
                "links or abusive language."
            ),
            parse_mode="HTML",
        )


# ---------------- Auto moderation ----------------

async def auto_moderate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user

    if not message or not user or not is_group_chat(update):
        return

    # Linked channel ki posts ko chhod do
    if user.is_bot or message.is_automatic_forward:
        return

    if await is_admin(update, context, user.id):
        return

    chat_id = update.effective_chat.id
    name = user.mention_html()

    # Flood check (edited messages count nahi honge)
    if not update.edited_message:
        now = time.time()
        recent = [
            t for t in user_message_times[chat_id][user.id]
            if now - t <= FLOOD_WINDOW
        ]
        recent.append(now)
        user_message_times[chat_id][user.id] = recent

        if len(recent) > FLOOD_LIMIT:
            recent.clear()
            try:
                await message.delete()
                await mute_user_temp(context, chat_id, user.id, 15)
                await context.bot.send_message(
                    chat_id,
                    f"🔇 {name}, you have been muted for 15 minutes for "
                    "sending too many messages in a short time.",
                    parse_mode="HTML",
                )
            except Exception as error:
                logger.error("Flood mute error: %s", error)
            return

    text = (message.text or message.caption or "").lower()

    try:
        if contains_word(text, SEVERE_WORDS):
            await message.delete()
            await context.bot.ban_chat_member(chat_id, user.id)
            await context.bot.send_message(
                chat_id,
                f"🚫 {name} has been banned for a serious violation "
                "of the group rules.",
                parse_mode="HTML",
            )
            return

        if contains_word(text, ABUSIVE_WORDS):
            reason = "abusive language"
        elif contains_link(message, text):
            reason = "an unauthorized link"
        else:
            return

        await message.delete()
        count = min(increment_strike(chat_id, user.id, "violation"), 3)

        if count == 2:
            await mute_user_temp(context, chat_id, user.id, 15)
        elif count == 3:
            await context.bot.ban_chat_member(chat_id, user.id)
            reset_strike(chat_id, user.id, "violation")

        await context.bot.send_message(
            chat_id,
            WARNING_MESSAGES[count].format(name=name, reason=reason),
            parse_mode="HTML",
        )

    except Exception as error:
        logger.error("Moderation error: %s", error)


# ---------------- Admin commands ----------------

async def get_reply_target(update):
    if not update.message.reply_to_message:
        return None

    return update.message.reply_to_message.from_user


async def cmd_kick(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    target = await get_reply_target(update)

    if not target:
        return await update.message.reply_text(
            "Reply to a user's message with /kick."
        )

    if await is_admin(update, context, target.id):
        return await update.message.reply_text("Cannot kick an admin.")

    try:
        chat_id = update.effective_chat.id

        await context.bot.ban_chat_member(chat_id, target.id)
        await context.bot.unban_chat_member(chat_id, target.id)

        await update.message.reply_text(
            f"👢 {target.first_name} has been kicked from the group."
        )
    except Exception as error:
        logger.error("Kick error: %s", error)
        await update.message.reply_text("Unable to kick this user.")


async def cmd_ban(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    target = await get_reply_target(update)

    if not target:
        return await update.message.reply_text(
            "Reply to a user's message with /ban."
        )

    if await is_admin(update, context, target.id):
        return await update.message.reply_text("Cannot ban an admin.")

    try:
        await context.bot.ban_chat_member(
            update.effective_chat.id,
            target.id,
        )

        await update.message.reply_text(
            f"🚫 {target.first_name} has been permanently banned."
        )
    except Exception as error:
        logger.error("Ban error: %s", error)
        await update.message.reply_text("Unable to ban this user.")


async def cmd_unban(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    target = await get_reply_target(update)

    if not target:
        return await update.message.reply_text(
            "Reply to a banned user's message with /unban."
        )

    try:
        await context.bot.unban_chat_member(
            update.effective_chat.id,
            target.id,
            only_if_banned=True,
        )

        await update.message.reply_text(
            f"✅ {target.first_name} has been unbanned."
        )
    except Exception as error:
        logger.error("Unban error: %s", error)
        await update.message.reply_text("Unable to unban this user.")


async def cmd_mute(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    target = await get_reply_target(update)

    if not target:
        return await update.message.reply_text(
            "Reply to a user's message with /mute [minutes]."
        )

    if await is_admin(update, context, target.id):
        return await update.message.reply_text("Cannot mute an admin.")

    minutes = 15

    if context.args:
        if not context.args[0].isdigit():
            return await update.message.reply_text(
                "Please enter a valid number of minutes."
            )

        minutes = int(context.args[0])

    if not 1 <= minutes <= 525600:
        return await update.message.reply_text(
            "Mute duration must be between 1 and 525600 minutes."
        )

    try:
        await mute_user_temp(
            context,
            update.effective_chat.id,
            target.id,
            minutes,
        )

        await update.message.reply_text(
            f"🔇 {target.first_name}'s messaging access "
            f"is restricted for {minutes} minutes."
        )
    except Exception as error:
        logger.error("Mute error: %s", error)
        await update.message.reply_text("Unable to mute this user.")


async def cmd_unmute(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    target = await get_reply_target(update)

    if not target:
        return await update.message.reply_text(
            "Reply to a user's message with /unmute."
        )

    if await is_admin(update, context, target.id):
        return await update.message.reply_text("Cannot unmute an admin.")

    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id,
            user_id=target.id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            ),
        )

        await update.message.reply_text(
            f"🔊 {target.first_name} can send messages again."
        )
    except Exception as error:
        logger.error("Unmute error: %s", error)
        await update.message.reply_text("Unable to unmute this user.")


async def cmd_resetwarns(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    target = await get_reply_target(update)

    if not target:
        return await update.message.reply_text(
            "Reply to a user's message with /resetwarns."
        )

    reset_all_strikes(update.effective_chat.id, target.id)

    await update.message.reply_text(
        f"✅ All strikes and warnings cleared for {target.first_name}."
    )


async def cmd_pin(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    if not update.message.reply_to_message:
        return await update.message.reply_text(
            "Reply to a message with /pin."
        )

    try:
        await context.bot.pin_chat_message(
            chat_id=update.effective_chat.id,
            message_id=update.message.reply_to_message.message_id,
        )

        await update.message.reply_text("📌 Message pinned.")
    except Exception as error:
        logger.error("Pin error: %s", error)
        await update.message.reply_text("Unable to pin this message.")


async def cmd_unpin(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    if not update.message.reply_to_message:
        return await update.message.reply_text(
            "Reply to a pinned message with /unpin."
        )

    try:
        await context.bot.unpin_chat_message(
            chat_id=update.effective_chat.id,
            message_id=update.message.reply_to_message.message_id,
        )

        await update.message.reply_text("Message unpinned.")
    except Exception as error:
        logger.error("Unpin error: %s", error)
        await update.message.reply_text("Unable to unpin this message.")


async def cmd_del(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    if not update.message.reply_to_message:
        return await update.message.reply_text(
            "Reply to a message with /del."
        )

    try:
        await update.message.reply_to_message.delete()
        await update.message.delete()
    except Exception as error:
        logger.error("Delete error: %s", error)
        await update.message.reply_text("Unable to delete this message.")


async def cmd_settitle(update, context):
    if not await is_admin(update, context):
        return await update.message.reply_text(
            "Only admins can use this command."
        )

    if not context.args:
        return await update.message.reply_text(
            "Usage: /settitle New Group Name"
        )

    new_title = " ".join(context.args)

    try:
        await context.bot.set_chat_title(
            update.effective_chat.id,
            new_title,
        )

        await update.message.reply_text(
            f"✏️ Group title changed to: {new_title}"
        )
    except Exception as error:
        logger.error("Set title error: %s", error)
        await update.message.reply_text("Unable to change group title.")


async def cmd_help(update, context):
    help_text = (
        "🤖 <b>Group Help & Commands</b>\n\n"
        "<b>Group Rules:</b>\n"
        "• Please avoid unauthorized links and spam.\n"
        "• Keep your language respectful.\n"
        "• Don't flood the group with messages.\n\n"
        "<b>Moderation:</b>\n"
        "• Links / Abusive Language: Warning → 15-min Mute → Ban\n"
        "• Serious violations: Immediate Ban\n"
        "• Flooding: 15-min Mute\n\n"
        "<b>Admin Commands (Reply to a message):</b>\n"
        "• /kick, /ban, /unban\n"
        "• /mute [mins], /unmute\n"
        "• /resetwarns\n"
        "• /pin, /unpin, /del\n"
        "• /settitle [name]\n"
        "• /help"
    )

    await update.message.reply_text(help_text, parse_mode="HTML")


# ---------------- Health check server ----------------

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.getenv("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info("Health server listening on port %s", port)


# ---------------- Main ----------------

def main():
    if not TOKEN:
        raise RuntimeError(
            "BOT_TOKEN is missing. Set it in your environment variables."
        )

    init_database()
    start_health_server()

    app = Application.builder().token(TOKEN).build()

    group_filter = filters.ChatType.GROUPS

    command_handlers = [
        ("help", cmd_help),
        ("kick", cmd_kick),
        ("ban", cmd_ban),
        ("unban", cmd_unban),
        ("mute", cmd_mute),
        ("unmute", cmd_unmute),
        ("resetwarns", cmd_resetwarns),
        ("pin", cmd_pin),
        ("unpin", cmd_unpin),
        ("del", cmd_del),
        ("settitle", cmd_settitle),
    ]

    for command, callback in command_handlers:
        app.add_handler(
            CommandHandler(
                command,
                callback,
                filters=group_filter & filters.UpdateType.MESSAGE,
            )
        )

    app.add_handler(
        ChatMemberHandler(
            welcome_new_member,
            ChatMemberHandler.CHAT_MEMBER,
        )
    )

    # group=1: commands wale messages bhi moderation se guzrenge
    app.add_handler(
        MessageHandler(
            group_filter & ~filters.StatusUpdate.ALL,
            auto_moderate,
        ),
        group=1,
    )

    logger.info("Telegram Moderation Bot is starting...")

    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()