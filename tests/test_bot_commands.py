"""Offline regressions: bot menu is published from the same COMMANDS that /help renders."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage, SetMyCommands

from kibernikto.ai.agent.telegram.deps import TelegramDeps
from kibernikto.telegram.handlers import commands
from kibernikto.telegram.handlers.commands import COMMANDS, help_text, set_bot_commands
from kibernikto.telegram.utils.permissions import can_use_admin_commands, can_use_admin_commands_from_message


class BotCommandsTests(unittest.IsolatedAsyncioTestCase):
    def test_admin_command_permissions_cover_primary_and_additional_ids(self) -> None:
        with patch.multiple(commands.TELEGRAM_SETTINGS, ADMIN_COMMANDS_ALLOWED=True, MASTER_ID=1, MASTER_IDS=[2]):
            self.assertTrue(can_use_admin_commands(1))
            self.assertTrue(can_use_admin_commands(2))
            self.assertFalse(can_use_admin_commands(3))
            self.assertFalse(can_use_admin_commands(None))
            message = _message()
            message.from_user = None
            self.assertFalse(can_use_admin_commands_from_message(message))
        with patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', False):
            self.assertFalse(can_use_admin_commands(1))

    def test_telegram_deps_uses_shared_permissions_and_preserves_explicit_admin(self) -> None:
        with patch.multiple(commands.TELEGRAM_SETTINGS, ADMIN_COMMANDS_ALLOWED=True, MASTER_ID=1, MASTER_IDS=[2]):
            self.assertTrue(TelegramDeps(user_id=2).is_admin)
            self.assertFalse(TelegramDeps(user_id=3).is_admin)
            self.assertTrue(TelegramDeps(user_id=3, is_admin=True).is_admin)

    async def test_menu_publishes_commands(self) -> None:
        bot = AsyncMock(spec=Bot)
        await set_bot_commands(bot)
        bot.set_my_commands.assert_awaited_once_with(list(COMMANDS))

    async def test_menu_failure_is_only_logged(self) -> None:
        bot = AsyncMock(spec=Bot)
        bot.set_my_commands.side_effect = TelegramNetworkError(method=SetMyCommands(commands=[]), message='down')
        with self.assertLogs('kibernikto.telegram.handlers.commands', 'WARNING'):
            await set_bot_commands(bot)

    def test_help_lists_every_menu_command_html_safe(self) -> None:
        text = help_text()
        for command in COMMANDS:
            self.assertIn(f'/{command.command} - ', text)
        self.assertIn('&lt;tg_id&gt;', text)
        self.assertIn('/announcement --test MESSAGE', text)
        self.assertNotIn('<', text)

    async def test_announcement_requires_admin(self) -> None:
        message = _message()
        with patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', False):
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))
        message.answer.assert_awaited_once_with('Only admins can send announcements.')
        message.bot.send_message.assert_not_awaited()
        message.answer.reset_mock()
        message.from_user = None
        with patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True):
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))
        message.answer.assert_awaited_once_with('Only admins can send announcements.')
        message.bot.send_message.assert_not_awaited()

    async def test_announcement_requires_text_and_private_chat(self) -> None:
        message = _message()
        with (patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True),
              patch.object(commands.TELEGRAM_SETTINGS, 'MASTER_ID', 111)):
            for args in (None, '  ', '--test', '—test', '–test'):
                message.answer.reset_mock()
                await commands.cmd_announcement(message, SimpleNamespace(args=args))
                message.answer.assert_awaited_once_with(f'Usage: {commands.ANNOUNCEMENT_USAGE}', parse_mode=None)

            message.answer.reset_mock()
            message.chat.type = ChatType.GROUP
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))
        message.answer.assert_awaited_once_with('Run /announcement in a private chat.')
        message.bot.send_message.assert_not_awaited()

    async def test_announcement_unknown_option_is_rejected_without_loading_history(self) -> None:
        message = _message()
        with (patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True),
              patch.object(commands.TELEGRAM_SETTINGS, 'MASTER_ID', 111),
              patch.object(commands._bridge_module, 'get_telegram_bridge') as get_bridge):
            for args in ('--all Secret', '—tset Secret', '–testx Secret'):
                message.answer.reset_mock()
                await commands.cmd_announcement(message, SimpleNamespace(args=args))
                message.answer.assert_awaited_once_with(f'Usage: {commands.ANNOUNCEMENT_USAGE}', parse_mode=None)
        message.bot.send_message.assert_not_awaited()
        get_bridge.assert_not_called()

    async def test_announcement_test_mode_sends_only_to_current_chat_without_history(self) -> None:
        message = _message()
        bridge = SimpleNamespace(agent=SimpleNamespace(name='test-agent'))
        with (patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True),
              patch.object(commands.TELEGRAM_SETTINGS, 'MASTER_ID', 111),
              patch.object(commands._bridge_module, 'get_telegram_bridge', return_value=bridge) as get_bridge,
              self.assertLogs('kibernikto.telegram.handlers.commands', 'INFO') as logs):
            await commands.cmd_announcement(message, SimpleNamespace(args='--test <b>Preview</b>'))

        message.bot.send_message.assert_awaited_once_with(chat_id=999, text='<b>Preview</b>', parse_mode=None)
        message.answer.assert_awaited_once_with('Test message sent only to this chat.')
        get_bridge.assert_called_once_with()
        self.assertIn('mode=test agent=test-agent chat=999', '\n'.join(logs.output))
        self.assertNotIn('Preview', '\n'.join(logs.output))

    async def test_announcement_smart_dashes_only_preview(self) -> None:
        bridge = SimpleNamespace(agent=SimpleNamespace(name='test-agent'))
        with (patch.multiple(commands.TELEGRAM_SETTINGS, ADMIN_COMMANDS_ALLOWED=True, MASTER_ID=111),
              patch.object(commands._bridge_module, 'get_telegram_bridge', return_value=bridge)):
            for flag in ('—test', '–test'):
                message = _message()
                await commands.cmd_announcement(message, SimpleNamespace(args=f'{flag}\nПривет — всем!'))
                message.bot.send_message.assert_awaited_once_with(chat_id=999, text='Привет — всем!', parse_mode=None)

    async def test_announcement_without_history_does_not_send_to_anyone(self) -> None:
        message = _message()
        bridge = SimpleNamespace(agent=SimpleNamespace(name='test-agent'), history_storage=None)
        with (patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True),
              patch.object(commands.TELEGRAM_SETTINGS, 'MASTER_ID', 111),
              patch.object(commands._bridge_module, 'get_telegram_bridge', return_value=bridge),
              self.assertLogs('kibernikto.telegram.handlers.commands', 'WARNING') as logs):
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))

        message.bot.send_message.assert_not_awaited()
        message.answer.assert_awaited_once_with(
            'The current agent has no conversation history enabled. No messages were sent.',
        )
        self.assertIn('result=no_history', '\n'.join(logs.output))

    async def test_announcement_empty_or_failed_lookup_never_sends(self) -> None:
        message = _message()
        lookup = AsyncMock(side_effect=[set(), RuntimeError('storage unavailable')])
        bridge = SimpleNamespace(agent=SimpleNamespace(name='test-agent'),
                                 history_storage=SimpleNamespace(get_active_conversations=lookup))
        with (patch.multiple(commands.TELEGRAM_SETTINGS, ADMIN_COMMANDS_ALLOWED=True, MASTER_ID=111),
              patch.object(commands._bridge_module, 'get_telegram_bridge', return_value=bridge),
              self.assertLogs(commands.logger, 'INFO') as logs):
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))
            self.assertIn('No active private users', message.answer.await_args.args[0])
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))
            self.assertIn('Could not load active users', message.answer.await_args.args[0])
        self.assertIn('selected=0 sender_active=False', '\n'.join(logs.output))
        message.bot.send_message.assert_not_awaited()

    async def test_announcement_filters_private_users_and_sends_plain_text(self) -> None:
        message = _message()
        history = SimpleNamespace(get_active_conversations=AsyncMock(return_value={
            '123', '-456', 'invalid', '123', '0', '789',
        }))
        bridge = SimpleNamespace(agent=SimpleNamespace(name='test-agent'), history_storage=history)
        with (patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True),
              patch.object(commands.TELEGRAM_SETTINGS, 'MASTER_ID', 111),
              patch.object(commands._bridge_module, 'get_telegram_bridge', return_value=bridge),
              patch.object(commands.asyncio, 'sleep', new=AsyncMock())):
            await commands.cmd_announcement(message, SimpleNamespace(args='<b>Hi</b>'))

        self.assertEqual(message.bot.send_message.await_count, 2)
        message.bot.send_message.assert_any_await(chat_id=123, text='<b>Hi</b>', parse_mode=None)
        message.bot.send_message.assert_any_await(chat_id=789, text='<b>Hi</b>', parse_mode=None)
        message.answer.assert_awaited_once_with(
            'Announcement sent: 2 successful, 0 failed out of 2. Your chat included: no.',
        )

    async def test_announcement_includes_admin_when_current_chat_is_active(self) -> None:
        message = _message()
        message.chat.id = message.from_user.id
        history = SimpleNamespace(get_active_conversations=AsyncMock(return_value={'111', '222'}))
        bridge = SimpleNamespace(agent=SimpleNamespace(name='test-agent'), history_storage=history)
        with (patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True),
              patch.object(commands.TELEGRAM_SETTINGS, 'MASTER_ID', 111),
              patch.object(commands._bridge_module, 'get_telegram_bridge', return_value=bridge),
              patch.object(commands.asyncio, 'sleep', new=AsyncMock()),
              self.assertLogs('kibernikto.telegram.handlers.commands', 'INFO') as logs):
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))

        message.bot.send_message.assert_any_await(chat_id=111, text='News', parse_mode=None)
        message.answer.assert_awaited_once_with(
            'Announcement sent: 2 successful, 0 failed out of 2. Your chat included: yes.',
        )
        self.assertIn('selected=2 sender_active=True', '\n'.join(logs.output))

    async def test_announcement_retries_rate_limit_and_continues_after_failure(self) -> None:
        message = _message()
        history = SimpleNamespace(get_active_conversations=AsyncMock(return_value={'101', '202', '303'}))
        calls: dict[int, int] = {}
        retry = TelegramRetryAfter(
            method=SendMessage(chat_id=101, text='News'), message='Slow down', retry_after=0,
        )
        failure = TelegramAPIError(method=SendMessage(chat_id=202, text='News'), message='Blocked')

        async def send(*, chat_id: int, **kwargs: object) -> None:
            calls[chat_id] = calls.get(chat_id, 0) + 1
            if chat_id == 101 and calls[chat_id] == 1:
                raise retry
            if chat_id == 202:
                raise failure

        message.bot.send_message.side_effect = send
        bridge = SimpleNamespace(agent=SimpleNamespace(name='test-agent'), history_storage=history)
        with (patch.object(commands.TELEGRAM_SETTINGS, 'ADMIN_COMMANDS_ALLOWED', True),
              patch.object(commands.TELEGRAM_SETTINGS, 'MASTER_ID', 111),
              patch.object(commands._bridge_module, 'get_telegram_bridge', return_value=bridge),
              patch.object(commands.asyncio, 'sleep', new=AsyncMock())):
            await commands.cmd_announcement(message, SimpleNamespace(args='News'))

        self.assertEqual(calls, {101: 2, 202: 1, 303: 1})
        message.answer.assert_awaited_once_with(
            'Announcement sent: 2 successful, 1 failed out of 3. Your chat included: no.',
        )


def _message():
    message = AsyncMock()
    message.chat = SimpleNamespace(id=999, type=ChatType.PRIVATE)
    message.from_user = SimpleNamespace(id=111, is_bot=False)
    message.bot = AsyncMock()
    return message
