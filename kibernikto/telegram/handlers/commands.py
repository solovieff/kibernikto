import asyncio
import html
import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from aiogram import Bot, Router, types
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.types import BotCommand, BufferedInputFile, ReplyParameters

import kibernikto.telegram.bridge as _bridge_module
from kibernikto.ai.speech import synthesize_speech
from kibernikto.oauth import START_PREFIX, OAuthError, OAuthFlow
from kibernikto.storage.singletons import chat_data
from kibernikto.telegram.config import TELEGRAM_SETTINGS
from kibernikto.telegram.utils.permissions import can_use_admin_commands_from_message
from kibernikto.telegram.utils.voice import VOICE_PRIVACY_NOTICE, voice_messages_restricted

logger = logging.getLogger(__name__)

commands_router = Router(name="commands_router")
ANNOUNCEMENT_WINDOW = timedelta(days=30)
ANNOUNCEMENT_SEND_INTERVAL = 1 / 30
ANNOUNCEMENT_RETRY_LIMIT = 3

# Single source for the bot menu and /help.
COMMANDS: tuple[BotCommand, ...] = (
    BotCommand(command="start", description="Start the bot"),
    BotCommand(command="help", description="Show this help message"),
    BotCommand(command="balance", description="Show your credits"),
    BotCommand(command="pay", description="Top up credits with Telegram Stars: /pay [stars]"),
    BotCommand(command="reset", description="Erase this chat's history and my notes (credits stay)"),
    BotCommand(command="toggle_voice", description="Switch between voice and text replies"),
    BotCommand(command="announcement", description="Send an announcement to active users (admins)"),
)
ANNOUNCEMENT_USAGE = "/announcement MESSAGE (all active users) or /announcement --test MESSAGE (only you)"
ADMIN_HELP = f"Admins: /pay <±credits> <tg_id>, /balance <tg_id>, {ANNOUNCEMENT_USAGE}"


async def set_bot_commands(bot: Bot) -> None:
    """Publish ``COMMANDS`` as the bot menu; cosmetic, so failures are only logged."""
    try:
        await bot.set_my_commands(list(COMMANDS))
    except TelegramAPIError as error:
        logger.warning("Bot menu not set: %s", error)


def help_text() -> str:
    """``/help`` body, HTML-escaped: the bot's default parse mode is HTML and ``<tg_id>`` is not a tag."""
    lines = (f"/{c.command} - {c.description}" for c in COMMANDS)
    return html.escape("\n".join(("Available commands:", *lines, ADMIN_HELP)), quote=False)


def _private_user(message: types.Message) -> int | None:
    user = message.from_user
    if message.chat.type != ChatType.PRIVATE or not user or user.is_bot or message.chat.id != user.id:
        return None
    return user.id


@commands_router.message(CommandStart())
async def cmd_start(message: types.Message, command: CommandObject | None = None, oauth: OAuthFlow | None = None) -> None:
    if command and command.args and command.args.startswith(START_PREFIX):
        if not (user_id := _private_user(message)) or not oauth:
            return
        try:
            name = await oauth.confirm(user_id, command.args.removeprefix(START_PREFIX))
        except OAuthError:
            await message.answer('Подключение не удалось. Повторите запрос в чате.')
            return
        await message.answer(f'Подключено: {name}. Повторите запрос.')
        return
    await message.answer(
        "Hello! I am Kibernikto, your AI-powered assistant.\n"
        "Use /help to see available commands."
    )


@commands_router.message(Command("help"))
async def cmd_help(message: types.Message):
    """Handle /help command."""
    await message.answer(help_text())


def _private_user_ids(conversation_ids: Iterable[str]) -> list[int]:
    chat_ids: set[int] = set()
    for conversation_id in conversation_ids:
        if not conversation_id.isascii() or not conversation_id.isdigit():
            continue
        chat_id = int(conversation_id)
        if chat_id > 0:
            chat_ids.add(chat_id)
    return sorted(chat_ids)


async def _send_announcement(bot: Bot, chat_ids: list[int], text: str) -> tuple[int, int]:
    sent = failed = 0
    for index, chat_id in enumerate(chat_ids):
        if index:
            await asyncio.sleep(ANNOUNCEMENT_SEND_INTERVAL)
        for attempt in range(ANNOUNCEMENT_RETRY_LIMIT):
            try:
                await bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
            except TelegramRetryAfter as error:
                if attempt + 1 == ANNOUNCEMENT_RETRY_LIMIT:
                    logger.warning("Announcement retries exhausted for chat %s", chat_id)
                    failed += 1
                    break
                await asyncio.sleep(error.retry_after)
            except TelegramAPIError:
                logger.exception("Announcement failed for chat %s", chat_id)
                failed += 1
                break
            else:
                sent += 1
                break
    return sent, failed


@commands_router.message(Command("announcement"))
async def cmd_announcement(message: types.Message, command: CommandObject) -> None:
    if not can_use_admin_commands_from_message(message):
        await message.answer("Only admins can send announcements.")
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Run /announcement in a private chat.")
        return
    text = (command.args or "").strip()
    args = text.split(maxsplit=1)
    test_mode = bool(args) and args[0] in ("--test", "—test", "–test")
    if test_mode:
        text = args[1] if len(args) == 2 else ""
    if not text or (not test_mode and text.startswith(("-", "—", "–"))):
        await message.answer(f"Usage: {ANNOUNCEMENT_USAGE}", parse_mode=None)
        return
    if len(text) > TELEGRAM_SETTINGS.MAX_MESSAGE_LENGTH:
        await message.answer(f"Message is too long. Maximum length is {TELEGRAM_SETTINGS.MAX_MESSAGE_LENGTH} characters.")
        return

    bridge = _bridge_module.get_telegram_bridge()
    agent_name = bridge.agent.name
    sender_chat_id = message.chat.id
    if test_mode:
        sent, failed = await _send_announcement(message.bot, [sender_chat_id], text)
        logger.info("Announcement complete: mode=test agent=%s chat=%s successful=%d failed=%d",
                    agent_name, sender_chat_id, sent, failed)
        await message.answer("Test message sent only to this chat." if sent else "Announcement test failed.")
        return

    history = bridge.history_storage
    if history is None:
        logger.warning("Announcement skipped: mode=all agent=%s selected=0 sender_active=unknown result=no_history",
                       agent_name)
        await message.answer("The current agent has no conversation history enabled. No messages were sent.")
        return
    try:
        active = await history.get_active_conversations(datetime.now(UTC) - ANNOUNCEMENT_WINDOW)
    except Exception:
        logger.exception("Could not load active conversations: mode=all agent=%s", agent_name)
        await message.answer("Could not load active users. No messages were sent.")
        return
    chat_ids = _private_user_ids(active)
    sender_active = sender_chat_id in chat_ids
    logger.info("Announcement selected: mode=all agent=%s active=%d selected=%d sender_active=%s", agent_name,
                len(active), len(chat_ids), sender_active)
    if not chat_ids:
        await message.answer("No active private users in the last 30 days. To test only on yourself, use /announcement --test MESSAGE.")
        return
    sent, failed = await _send_announcement(message.bot, chat_ids, text)
    logger.info("Announcement complete: mode=all agent=%s selected=%d sender_active=%s successful=%d failed=%d",
                agent_name, len(chat_ids), sender_active, sent, failed)
    await message.answer(
        f"Announcement sent: {sent} successful, {failed} failed out of {len(chat_ids)}. "
        f"Your chat included: {'yes' if sender_active else 'no'}."
    )


@commands_router.message(Command('toggle_voice'))
async def cmd_toggle_voice(message: types.Message) -> None:
    """Switch voice replies for this chat; confirm the enabled mode with speech."""
    if message.from_user is None or message.from_user.is_bot:
        return
    cid = str(message.chat.id)
    info = await chat_data.load(cid)
    if info.response_mode == 'audio':
        info.response_mode = 'text'
        await chat_data.save(cid, info)
        await message.answer('Ok, replying with text now.')
        return
    try:
        audio = await synthesize_speech('Ok, replying with voice now.')
    except Exception:
        logger.exception('Failed to enable voice replies')
        await message.answer('Could not enable voice. Replying with text for now.')
        return
    info = await chat_data.load(cid)
    info.response_mode = 'audio'
    await chat_data.save(cid, info)
    try:
        await message.bot.send_voice(
            chat_id=message.chat.id, voice=BufferedInputFile(audio, filename='voice.mp3'),
            reply_parameters=ReplyParameters(message_id=message.message_id),
        )
    except Exception as error:
        logger.exception('Failed to send voice confirmation')
        info = await chat_data.load(cid)
        info.response_mode = 'text'
        await chat_data.save(cid, info)
        notice = VOICE_PRIVACY_NOTICE if voice_messages_restricted(error) else 'Could not send the voice message. Replying with text for now.'
        await message.answer(notice)
