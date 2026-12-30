"""Per-run MCP authentication. Only the transport receives the bearer token."""
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import httpx2
import logfire
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pydantic_ai.capabilities import Capability
from pydantic_ai import FunctionToolset, RunContext
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.toolsets import AbstractToolset, WrapperToolset

from kibernikto.ai.agent.telegram.deps import TelegramDeps
from kibernikto.oauth import LoginRequired, OAuthError, OAuthFlow, OAuthProvider
from kibernikto.telegram.oauth import get_oauth_flow


class _Bearer(httpx2.Auth):
    def __init__(self, token: str) -> None:
        self._token = token

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        with logfire.suppress_instrumentation():
            request.headers['Authorization'] = f'Bearer {self._token}'
            yield request


def _private_user(deps: TelegramDeps) -> int | None:
    if not isinstance(deps, TelegramDeps) or not deps.is_personal or not deps.user_id:
        return None
    message = deps.message
    if message and (message.chat.type != ChatType.PRIVATE or message.chat.id != deps.user_id
                    or not message.from_user or message.from_user.is_bot or message.from_user.id != deps.user_id):
        return None
    return deps.user_id


async def _send_login(deps: TelegramDeps, provider: OAuthProvider, flow: OAuthFlow) -> str:
    message = deps.message
    user_id = _private_user(deps)
    if not message or not user_id:
        return 'Login requires a private Telegram message.'
    key = f'oauth:{provider.name}:{user_id}'
    if key not in deps.extra:
        deps.extra[key] = True
        try:
            url = flow.begin(user_id, provider.name)
            button = InlineKeyboardButton(text=f'Войти: {provider.name}', url=url)
            await message.answer(provider.notice + '\nБот сохранит токены доступа. Не пересылайте ссылку.',
                                 parse_mode=None, protect_content=True,
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))
        except OAuthError, TelegramAPIError:
            deps.extra.pop(key, None)
            return 'Could not send the login button. Try later.'
    return 'Login button sent in Telegram. Awaiting authorization. Ask to repeat the request after login.'


@dataclass
class _LoginFallback(WrapperToolset[TelegramDeps]):
    provider: OAuthProvider
    flow: OAuthFlow

    async def for_run(self, ctx: RunContext[TelegramDeps]) -> AbstractToolset[TelegramDeps]:
        if not _private_user(ctx.deps):
            status = 'Personal accounts are available only in private Telegram chats.'
        else:
            try:
                return await self.wrapped.for_run(ctx)
            except LoginRequired:
                status = await _send_login(ctx.deps, self.provider, self.flow)
            except OAuthError:
                status = 'Account unavailable. Retry later; no login was initiated.'
        return FunctionToolset(instructions=f'{self.provider.name}: {status} Never request credentials or invent URLs.')


def oauth_toolset(provider: OAuthProvider, flow: OAuthFlow | None = None) -> AbstractToolset[TelegramDeps]:
    """Low-level eager toolset. Use oauth_capability for on-demand activation."""
    service = flow if flow is not None else get_oauth_flow()
    if service is None:
        return FunctionToolset(instructions=f'{provider.name}: OAuth HTTP is not configured.')
    service.register(provider)

    async def auth(ctx: RunContext[TelegramDeps]) -> httpx2.Auth:
        if not (user_id := _private_user(ctx.deps)):
            raise OAuthError
        return _Bearer(await service.access_token(user_id, provider))

    return _LoginFallback(MCPToolset(provider.resource, auth=auth, tool_error_behavior='failed'), provider, service)


def oauth_capability(provider: OAuthProvider, *, allowed: frozenset[str], flow: OAuthFlow | None = None) -> Capability[TelegramDeps]:
    """Expose account status in the catalog; activate only the selected MCP."""
    service = flow if flow is not None else get_oauth_flow()
    tools = oauth_toolset(provider, service).filtered(lambda ctx, tool: tool.name in allowed)

    async def description(ctx: RunContext[TelegramDeps]) -> str:
        if not (user_id := _private_user(ctx.deps)):
            return 'Available only in private Telegram chats.'
        if service is None:
            return 'OAuth HTTP is not configured. Tell the user to contact the operator.'
        status = await service.status(user_id, provider)
        return f'{provider.notice} Account: {status}. Load only if needed; loading may send a login button.'

    def selected(ctx: RunContext[TelegramDeps]) -> AbstractToolset[TelegramDeps] | None:
        return tools if provider.name in ctx.active_capability_ids else None

    return Capability(id=provider.name, description=description, defer_loading=True, toolsets=[selected])
