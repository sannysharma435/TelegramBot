
# Telegram Moderation Bot

A Python Telegram group moderation bot with automatic spam detection, anti-flood protection and admin commands.

## Features

- Welcome new members
- Automatic link detection
- Anti-flood protection
- Abusive language detection
- Severe abuse and scam detection
- Automatic warnings, mutes and bans
- Admin kick, ban and unban
- Admin mute and unmute
- Reset user warnings
- Pin, unpin and delete messages
- Change group title
- SQLite persistent strike storage

## Installation

```bash
pip install -r requirements.txt
```

## Environment Variables

BOT_TOKEN=YOUR_TELEGRAM_BOT_TOKEN

DB_PATH=moderation.db

## Run

```bash
python bot.py
```

## Database

SQLite stores moderation strikes and warnings.

For Render deployment, use a persistent disk.

## Platform

Python Telegram Bot API
SQLite
Render Background Worker
