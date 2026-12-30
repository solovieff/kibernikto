import asyncio
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx2
from pydantic import HttpUrl
from pydantic_ai import Agent, RunContext, RunUsage
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from kibernikto.ai.agent.addons.oauth_mcp import oauth_capability, oauth_toolset
from kibernikto.ai.agent.addons.samokat.agent import build_samokat_expert_agent
from kibernikto.ai.agent.addons.samokat.config import SAMOKAT_SETTINGS
from kibernikto.ai.agent.addons.samokat.oauth import SAMOKAT
from kibernikto.ai.agent.harness.delegation import CreditGatedSubAgents
from kibernikto.ai.agent.telegram.deps import TelegramDeps
from kibernikto.ai.agent.telegram.multi_agent import build_multi_agent
from kibernikto.oauth import OAuthError, OAuthFlow
from kibernikto.storage.config import STORAGE_SETTINGS
from kibernikto.storage.file.mcp_tokens import MCPTokenStore
from kibernikto.storage.models import ConversationInfo


def search(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    names = {tool.name for tool in info.function_tools}
    assert not names.intersection({'cart_clear_cart', 'user_addresses', 'request_login'})
    if len(messages) == 1:
        assert 'showcase_search_products' not in names
        return ModelResponse(parts=[ToolCallPart('load_capability', {'id': 'samokat'})])
    if len(messages) == 3 and 'showcase_search_products' in names:
        return ModelResponse(parts=[ToolCallPart('showcase_search_products', {})])
    for part in messages[-1].parts:
        if isinstance(part, ToolReturnPart) and part.tool_name == 'showcase_search_products':
            return ModelResponse(parts=[TextPart(str(part.content))])
    return ModelResponse(parts=[TextPart('done')])


class SamokatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'kibernikto-agent'
        with patch.object(STORAGE_SETTINGS, 'FILESTORE_LOCATION', str(self.root)):
            self.store = MCPTokenStore('test-only')
        self.grants: list[dict[str, list[str]]] = []
        self.flow = OAuthFlow(HttpUrl('https://bot.example/'), self.store,
                              transport=httpx2.MockTransport(self.exchange))
        self.agent = build_samokat_expert_agent(self.flow, model=FunctionModel(search))
        self.message = SimpleNamespace(chat=SimpleNamespace(type='private', id=42), answer=AsyncMock(),
                                       from_user=SimpleNamespace(id=42, is_bot=False))
        self.deps = TelegramDeps(user_id=42, message=self.message)

    def exchange(self, request: httpx2.Request) -> httpx2.Response:
        self.assertEqual(str(request.url), SAMOKAT.token_url)
        form = parse_qs(request.content.decode())
        self.grants.append(form)
        name = form.get('code', ['renewed'])[0]
        return httpx2.Response(200, json={'access_token': f'test-{name}', 'token_type': 'Bearer',
                                          'refresh_token': f'refresh-{name}', 'expires_in': 3600})

    async def login(self, uid: int) -> None:
        url = self.flow.begin(uid, SAMOKAT.name)
        state = parse_qs(urlsplit(url).query)['state'][0]
        key = self.flow.callback(state, SAMOKAT.issuer, str(uid))
        await self.flow.confirm(uid, key)

    def test_toolset_registration(self) -> None:
        flow = OAuthFlow(HttpUrl('https://bot.example/'), self.store)
        self.assertFalse(flow.providers)
        with patch('kibernikto.ai.agent.addons.oauth_mcp.get_oauth_flow', return_value=flow):
            oauth_toolset(SAMOKAT)
            oauth_toolset(replace(SAMOKAT))
            with self.assertRaisesRegex(ValueError, 'Conflicting OAuth provider'):
                oauth_toolset(replace(SAMOKAT, resource='https://other.example/mcp'))
        self.assertEqual(flow.providers, {'samokat': SAMOKAT})

    async def test_parallel_sessions(self) -> None:
        await asyncio.gather(self.login(41), self.login(42))
        self.assertTrue((self.root / 'chat_data/mcp/41.json').is_file())
        calls: list[tuple[str, str]] = []

        async def respond(request: httpx2.Request) -> httpx2.Response:
            self.assertEqual(str(request.url), SAMOKAT.resource)
            data = json.loads(request.content)
            method = data['method']
            auth = request.headers['authorization']
            calls.append((method, auth))
            if method.startswith('notifications/'):
                return httpx2.Response(202, request=request)
            match method:
                case 'server/discover':
                    return httpx2.Response(200, request=request, json={
                        'jsonrpc': '2.0', 'id': data['id'], 'error': {'code': -32601, 'message': 'Method not found'},
                    })
                case 'initialize':
                    result = {'protocolVersion': data['params']['protocolVersion'], 'capabilities': {'tools': {}},
                              'serverInfo': {'name': 'offline', 'version': '1'}}
                case 'tools/list':
                    result = {'tools': [{'name': name, 'inputSchema': {'type': 'object', 'properties': {}}}
                                        for name in ('showcase_search_products', 'cart_clear_cart', 'user_addresses')]}
                case 'tools/call':
                    self.assertEqual(data['params']['name'], 'showcase_search_products')
                    result = {'content': [{'type': 'text', 'text': 'product-' + auth[-2:]}]}
                case _:
                    self.fail(method)
            return httpx2.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': result}, request=request)

        with patch.object(httpx2.AsyncClient, '_transport_for_url', return_value=httpx2.MockTransport(respond)):
            results = await asyncio.gather(*(self.agent.run('search', deps=TelegramDeps(user_id=uid),
                                                          conversation_id=f'task-{uid}') for uid in (41, 42)))
        for uid, run in zip((41, 42), results, strict=True):
            self.assertIn('Account: connected', run.all_messages()[0].instructions)
            self.assertIn(f'product-{uid}', run.output)
            self.assertNotIn('Bearer test-', str(run.all_messages()))
            self.assertIn(('initialize', f'Bearer test-{uid}'), calls)

    async def test_no_login_and_group(self) -> None:
        await self.login(42)
        with patch.object(httpx2.AsyncClient, 'send', side_effect=AssertionError('unexpected HTTP')):
            missing = await self.agent.run('search', deps=TelegramDeps(user_id=43))
            group = await self.agent.run('search', deps=TelegramDeps(user_id=42, is_personal=False))
        self.assertIn('Account: login required', missing.all_messages()[0].instructions)
        self.assertIn('only in private', group.all_messages()[0].instructions)

    async def test_lazy_selection(self) -> None:
        books = replace(SAMOKAT, name='books', resource='https://books.example/mcp')
        agent = Agent(deps_type=TelegramDeps, capabilities=[
            oauth_capability(provider, allowed=frozenset({'search'}), flow=self.flow)
            for provider in (books, SAMOKAT)
        ])
        with patch.object(self.flow, 'begin', wraps=self.flow.begin) as begin:
            idle = await agent.run('hello', deps=self.deps, model=TestModel(call_tools=[], custom_output_text='hi'))
            catalog = idle.all_messages()[0].instructions
            self.assertIn('books', catalog)
            self.assertIn('samokat', catalog)
            self.assertEqual(catalog.count('Account: login required'), 2)
            begin.assert_not_called()
            self.message.answer.assert_not_awaited()
            for _ in range(2):
                result = await agent.run('search', deps=self.deps, model=FunctionModel(search))
                self.assertIn('Login button sent', str(result.all_messages()[-2].parts))
                self.assertNotIn(SAMOKAT.authorize_url, str(result.all_messages()))
                self.assertNotIn('code_challenge', str(result.all_messages()))
            begin.assert_called_once_with(42, 'samokat')
        self.message.answer.assert_awaited_once()
        self.assertTrue(self.message.answer.await_args.kwargs['protect_content'])
        self.assertFalse(self.grants)

    async def test_disabled_http(self) -> None:
        with patch('kibernikto.ai.agent.addons.oauth_mcp.get_oauth_flow', return_value=None):
            agent = build_samokat_expert_agent(model=FunctionModel(search))
            result = await agent.run('search', deps=self.deps)
        self.assertIn('HTTP is not configured', str(result.all_messages()[-2].parts))
        self.message.answer.assert_not_awaited()

    async def test_refresh_failure(self) -> None:
        await self.login(42)
        token = await self.store.load(42, SAMOKAT.name)
        token.expires_at = 1
        await self.store.save(42, SAMOKAT.name, token)
        for status in (503, 400):
            response = httpx2.Response(status, json={'error': 'invalid_grant'})
            with patch.object(httpx2.AsyncClient, 'post', return_value=response):
                result = await self.agent.run('search', deps=self.deps)
            self.assertIn('Account: refresh required', result.all_messages()[0].instructions)
            if status == 503:
                self.message.answer.assert_not_awaited()
                self.assertIn('Account unavailable', str(result.all_messages()[-2].parts))
        self.message.answer.assert_awaited_once()

    async def test_storage_failure(self) -> None:
        with patch.object(self.store, 'load', side_effect=OSError):
            result = await self.agent.run('search', deps=self.deps)
        self.assertIn('storage unavailable', result.all_messages()[0].instructions)
        self.assertIn('Account unavailable', str(result.all_messages()[-2].parts))
        self.message.answer.assert_not_awaited()

    async def test_refresh_and_reconnect(self) -> None:
        await self.login(42)
        token = await self.store.load(42, SAMOKAT.name)
        token.expires_at = 1
        await self.store.save(42, SAMOKAT.name, token)
        values = await asyncio.gather(*(self.flow.access_token(42, SAMOKAT) for _ in range(3)))
        self.assertEqual(values, ['test-renewed'] * 3)
        self.assertEqual(len(self.grants), 2)
        self.assertEqual(self.grants[-1]['refresh_token'], ['refresh-42'])
        self.assertEqual((await self.store.load(42, SAMOKAT.name)).refresh_token, 'refresh-renewed')
        await self.login(42)
        self.assertEqual(await self.flow.access_token(42, SAMOKAT), 'test-42')
        token.resource = 'https://other.example/mcp'
        await self.store.save(42, SAMOKAT.name, token)
        with self.assertRaises(OAuthError):
            await self.flow.access_token(42, SAMOKAT)
        self.assertEqual(len(self.grants), 3)

    async def test_gated_roster(self) -> None:
        with patch.object(SAMOKAT_SETTINGS, 'ENABLED', True), \
                patch('kibernikto.ai.agent.addons.oauth_mcp.get_oauth_flow', return_value=None), \
                patch('kibernikto.ai.agent.telegram.multi_agent.build_telegram_agent') as parent, \
                patch('kibernikto.ai.agent.addons.samokat.agent.resolve_expert_model', return_value=TestModel()), \
                patch('kibernikto.ai.agent.telegram.multi_agent.build_kibernikto_model', return_value=TestModel()), \
                patch('kibernikto.ai.agent.telegram.multi_agent.infer_kibernikto_model', return_value=TestModel()):
            build_multi_agent()
        roster = next(c for c in parent.call_args.kwargs['capabilities'] if isinstance(c, CreditGatedSubAgents))
        for personal, credits, expected in [(True, 99999, True), (False, 99999, False), (True, 0, False)]:
            deps = TelegramDeps(user_id=42, is_personal=personal, chat_info=ConversationInfo(credits=credits))
            ctx = RunContext(deps=deps, model=TestModel(), usage=RunUsage(), conversation_id='42')
            run = await roster.for_run(ctx)
            self.assertEqual(any(a.name == 'samokat' for a in run.agents), expected)
