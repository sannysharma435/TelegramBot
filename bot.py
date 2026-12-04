
import os
import re
import time
import sqlite3
import logging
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

user_message_times = defaultdict(lambda: defaultdict(list))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)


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

        connection.commit()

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
        chat_title = update.effective_chat.title or "the group"

        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=(
                f"👋 Hey {user.mention_html()}, welcome to "
                f"<b>{chat_title}</b>!\n\n"
                "Glad to have you here. 😊\n"
                "Please follow the group rules and keep things friendly. "
                "No spam, unauthorized links or abusive language."
            ),
            parse_mode="HTML",
        )


async def auto_moderate(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if (
        not update.message
        or not update.effective_user
        or not is_group_chat(update)
    ):
        return

    user = update.effective_user
    chat_id = update.effective_chat.id

    if user.is_bot:
        return

    if await is_admin(update, context, user.id):
        return

    now = time.time()
    timestamps = user_message_times[chat_id][user.id]

    timestamps.append(now)

    user_message_times[chat_id][user.id] = [
        timestamp
        for timestamp in timestamps
        if now - timestamp <= FLOOD_WINDOW
    ]

    if len(user_message_times[chat_id][user.id]) > FLOOD_LIMIT:
        user_message_times[chat_id][user.id].clear()

        try:
            await update.message.delete()
            await mute_user_temp(context, chat_id, user.id, 15)

            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"Hey {user.first_name}, slow down a bit! 😅\n\n"
                    "You're sending too many messages at once. "
                    "I've muted you for 15 minutes to keep the chat "
                    "comfortable for everyone.\n\n"
                    "Please avoid flooding the group. Thanks!"
                ),
            )
        except Exception as error:
            logger.error("Flood mute error: %s", error)

        return

    message_text = (
        update.message.text or update.message.caption or ""
    ).lower()

    if not message_text:
        return

    has_severe_word = any(
        re.search(rf"\b{re.escape(word)}\b", message_text)
        for word in SEVERE_WORDS
    )

    if has_severe_word:
        try:
            await update.message.delete()

            await context.bot.ban_chat_member(
                chat_id=chat_id,
                user_id=user.id,
            )

            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"{user.first_name} has been removed from the group "
                    "because of a serious rule violation. 🚫"
                ),
            )
        except Exception as error:
            logger.error("Severe ban error: %s", error)

        return

    has_abusive_word = any(
        re.search(rf"\b{re.escape(word)}\b", message_text)
        for word in ABUSIVE_WORDS
    )

    if has_abusive_word:
        count = increment_strike(chat_id, user.id, "abuse")

        try:
            await update.message.delete()

            if count == 1:
                await mute_user_temp(context, chat_id, user.id, 15)

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"Hey {user.first_name}, please watch your language.\n\n"
                        "Let's keep the group respectful and friendly "
                        "for everyone. I've removed your message and "
                        "muted you for 15 minutes.\n\n"
                        "Please don't let this happen again."
                    ),
                )
            else:
                await context.bot.ban_chat_member(chat_id, user.id)

                reset_strike(chat_id, user.id, "abuse")

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"{user.first_name}, I've already given you a chance, "
                        "but the abusive language continued.\n\n"
                        "I'm sorry, but I have to remove you from the group. "
                        "Please respect the group rules. 🚫"
                    ),
                )

        except Exception as error:
            logger.error("Abuse moderation error: %s", error)

        return

    has_spam_link = bool(URL_PATTERN.search(message_text))

    if has_spam_link:
        count = increment_strike(chat_id, user.id, "link")

        try:
            await update.message.delete()

            if count == 1:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"Hey {user.first_name}, please don't share links "
                        "in the group.\n\n"
                        "We don't allow promotional links or spam here. "
                        "I've removed your message. Please keep this in "
                        "mind next time. 🙂\n\n"
                        "This is your first warning (1/3)."
                    ),
                )

            elif count == 2:
                await mute_user_temp(context, chat_id, user.id, 15)

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"{user.first_name}, I already asked you not to "
                        "post links here.\n\n"
                        "Please follow the group rules. I've muted you "
                        "for 15 minutes.\n\n"
                        "This is your second warning (2/3). "
                        "If it happens again, you'll be removed from "
                        "the group."
                    ),
                )

            else:
                await context.bot.ban_chat_member(chat_id, user.id)

                reset_strike(chat_id, user.id, "link")

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"{user.first_name}, you've been warned twice, "
                        "but you're still posting unauthorized links.\n\n"
                        "I'm sorry, but I have to remove you from "
                        "the group. Please respect the group rules. 🚫"
                    ),
                )

        except Exception as error:
            logger.error("Link moderation error: %s", error)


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
        return await update.message.reply_text(
            "Cannot kick an admin."
        )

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
        return await update.message.reply_text(
            "Cannot ban an admin."
        )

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
        return await update.message.reply_text(
            "Cannot mute an admin."
        )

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
        return await update.message.reply_text(
            "Cannot unmute an admin."
        )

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

    reset_all_strikes(
        update.effective_chat.id,
        target.id,
    )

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
        "• Links: Warning → 15-min Mute → Ban\n"
        "• Abusive Language: 15-min Mute → Ban\n"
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

    await update.message.reply_text(
        help_text,
        parse_mode="HTML",
    )


def main():
    if not TOKEN:
        raise RuntimeError(
            "BOT_TOKEN is missing. Set it in your environment variables."
        )

    init_database()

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
                filters=group_filter,
            )
        )

    app.add_handler(
        ChatMemberHandler(
            welcome_new_member,
            ChatMemberHandler.CHAT_MEMBER,
        )
    )

    app.add_handler(
        MessageHandler(
            group_filter
            & ~filters.COMMAND
            & ~filters.StatusUpdate.ALL,
            auto_moderate,
        )
    )

    logger.info("Telegram Moderation Bot is starting...")

    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
