import json
import unittest
from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx2
from aiogram.filters import CommandObject

from aiohttp.test_utils import make_mocked_request
from pydantic import HttpUrl, ValidationError

from kibernikto.ai.agent.addons.oauth_mcp import _send_login
from kibernikto.ai.agent.addons.samokat.oauth import SAMOKAT
from kibernikto.ai.agent.telegram.deps import TelegramDeps
from kibernikto.oauth import OAuthError, OAuthFlow
from kibernikto.storage.file.mcp_tokens import MCPTokenStore, TokenStoreError
from kibernikto.telegram.handlers.commands import cmd_start
from kibernikto.oauth_http.server import OAuthHttpSettings, build_app, oauth_server


class OAuthHttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = MCPTokenStore('test-key', self.root)
        self.requests: list[httpx2.Request] = []
        self.response = httpx2.Response(200, json={'access_token': 'fake-access', 'token_type': 'Bearer',
                                                   'refresh_token': 'fake-refresh', 'expires_in': 3600})
        self.flow = OAuthFlow(HttpUrl('https://auth.example.com/'), self.store,
                              transport=httpx2.MockTransport(self.exchange))
        self.flow.register(SAMOKAT)
        self.app = build_app(self.flow, 'testbot')

    def exchange(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.response

    def state(self) -> str:
        return parse_qs(urlsplit(self.flow.begin(42, 'samokat')).query)['state'][0]

    async def test_plain_start(self) -> None:
        message = SimpleNamespace(answer=AsyncMock())
        await cmd_start(message, CommandObject(), self.flow)
        self.assertIn('/help', message.answer.await_args.args[0])
        self.assertFalse(self.requests)

    async def test_private_login(self) -> None:
        message = SimpleNamespace(chat=SimpleNamespace(type='private', id=42), answer=AsyncMock(),
                                  from_user=SimpleNamespace(id=42, is_bot=False))
        await _send_login(TelegramDeps(message=message, user_id=42), SAMOKAT, self.flow)
        url = message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].url
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query['scope'], ['mcp.samokat.showcase:view'])
        state = query['state'][0]
        request = make_mocked_request('GET', f'/callback?code=private-code&state={state}&iss={SAMOKAT.issuer}')
        route = await self.app.router.resolve(request)
        response = await route.handler(request)
        self.assertEqual(response.status, 200)
        self.assertNotIn(state, response.text)
        self.assertNotIn('private-code', response.text)
        self.assertEqual((await route.handler(request)).status, 400)
        key = response.text.split('https://t.me/testbot?start=oauth_')[1].split('"')[0]
        with self.assertRaises(OAuthError):
            await self.flow.confirm(43, key)
        self.assertFalse(self.requests)
        await cmd_start(message, CommandObject(args='oauth_' + key), self.flow)
        message.answer.assert_awaited_with('Подключено: samokat. Повторите запрос.')
        with self.assertRaises(OAuthError):
            await self.flow.confirm(42, key)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(str(self.requests[0].url), SAMOKAT.token_url)
        form = parse_qs(self.requests[0].content.decode())
        self.assertEqual(form['code'], ['private-code'])
        for name in ('resource', 'redirect_uri', 'client_id'):
            self.assertEqual(form[name], query[name])
        digest = sha256(form['code_verifier'][0].encode()).digest()
        self.assertEqual(query['code_challenge'], [urlsafe_b64encode(digest).decode().rstrip('=')])
        token = await MCPTokenStore('test-key', self.root).load(42, 'samokat')
        self.assertEqual(token.access_token, 'fake-access')
        self.assertEqual(token.refresh_token, 'fake-refresh')
        self.assertIsNone(await self.store.load(43, 'samokat'))

    async def test_envelope(self) -> None:
        await self.flow.confirm(42, self.flow.callback(self.state(), SAMOKAT.issuer, 'code'))
        token = await self.store.load(42, 'samokat')
        await self.store.save(42, 'other', token.model_copy(update={'access_token': 'another'}))
        self.assertEqual(await self.store.load(42, 'samokat'), token)
        self.assertEqual((await self.store.load(42, 'other')).access_token, 'another')
        path = self.root / 'chat_data/mcp/42.json'
        raw = path.read_bytes()
        self.assertNotIn(b'fake-access', raw)
        self.assertNotIn(b'fake-refresh', raw)
        self.assertNotIn(b'samokat', raw)
        with self.assertRaises(TokenStoreError):
            await MCPTokenStore('rotated', self.root).save(42, 'other', token)
        self.assertEqual(path.read_bytes(), raw)
        path.with_name('43.json').write_bytes(raw)
        with self.assertRaises(TokenStoreError):
            await self.store.load(43, 'samokat')
        encoded = json.loads(raw)['v1']
        path.write_text(json.dumps({'v1': ('A' if encoded[0] != 'A' else 'B') + encoded[1:]}))
        with self.assertRaises(TokenStoreError):
            await self.store.load(42, 'samokat')

    async def test_expiry_and_issuer(self) -> None:
        with self.assertRaises(OAuthError):
            self.flow.callback(self.state(), 'https://other.example', 'code')
        state = self.state()
        key = self.flow.callback(self.state(), SAMOKAT.issuer, 'code')
        with patch('kibernikto.oauth.time') as clock:
            clock.monotonic.return_value = float('inf')
            with self.assertRaises(OAuthError):
                self.flow.callback(state, SAMOKAT.issuer, 'code')
            with self.assertRaises(OAuthError):
                await self.flow.confirm(42, key)
        self.assertFalse(self.requests)

    async def test_bad_exchange(self) -> None:
        for status, data in [(400, {'error': 'invalid_grant'}), (200, {}),
                             (200, {'access_token': 'fake', 'token_type': 'Bearer', 'scope': 'write'})]:
            self.response = httpx2.Response(status, json=data)
            key = self.flow.callback(self.state(), SAMOKAT.issuer, 'code')
            with self.assertRaises(OAuthError):
                await self.flow.confirm(42, key)
            self.assertIsNone(await self.store.load(42, 'samokat'))

    async def test_metadata(self) -> None:
        request = make_mocked_request('GET', '/client.json', headers={'Host': 'other.example.com'})
        route = await self.app.router.resolve(request)
        response = await route.handler(request)
        data = json.loads(response.text)
        self.assertEqual(data['client_id'], 'https://auth.example.com/client.json')
        self.assertEqual(data['redirect_uris'], ['https://auth.example.com/callback'])

    async def test_callback(self) -> None:
        for query, status in [('code=example&state=test', 400), ('error=example', 400), ('code=example', 400)]:
            request = make_mocked_request('GET', f'/callback?{query}')
            route = await self.app.router.resolve(request)
            response = await route.handler(request)
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertNotIn('example', response.text)

    async def test_disabled(self) -> None:
        with patch('kibernikto.oauth_http.server.web.AppRunner') as runner:
            async with oauth_server(OAuthHttpSettings(PUBLIC_URL=None)):
                runner.assert_not_called()

    @patch.dict('os.environ', {'APP_OAUTH_PUBLIC_URL': ''}, clear=True)
    def test_empty_url_disables_http(self) -> None:
        self.assertIsNone(OAuthHttpSettings().PUBLIC_URL)

    def test_invalid_origin(self) -> None:
        for url in ('http://example.com', 'https://example.com/path', 'https://example.com/?foo=bar'):
            with self.assertRaises(ValidationError):
                OAuthHttpSettings.model_validate({'PUBLIC_URL': url})
