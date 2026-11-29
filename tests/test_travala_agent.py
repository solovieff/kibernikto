"""Travala hotel expert: search-only tools and OAuth 2.0 + PKCE session management."""
import base64
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

os.environ['OPENROUTER_API_KEY'] = 'test-not-a-real-key'
os.environ['AGENT_KIBERNIKTO_MODEL_NAME'] = 'openrouter:test/offline'
os.environ['AGENT_KIBERNIKTO_IMAGE_MODEL_NAME'] = ''
os.environ['APP_STORAGE_DATA_BACKEND'] = 'file'
os.environ['APP_STORAGE_MEDIA_BACKEND'] = 'file'

import httpx2
from pydantic_ai import FunctionToolset, RunContext, RunUsage
from pydantic_ai.models.test import TestModel

from kibernikto.ai.agent.addons.travel.travala.agent import build_travala_expert, search_only_toolset
from kibernikto.ai.agent.addons.travel.travala.auth import (
    TravalaAuth,
    TravalaAuthError,
    TravalaSession,
    _handle_callback_path,
    login_travala,
)
from kibernikto.ai.agent.addons.travel.travala.config import TravalaSettings
from kibernikto.ai.agent.telegram.deps import TelegramDeps

REAL_CLIENT = httpx2.AsyncClient


class TravalaSettingsTests(unittest.TestCase):
    def test_defaults_and_env(self):
        self.assertEqual(TravalaSettings(_env_file=None).MCP_URL, 'https://travel-mcp.travala.com/mcp')
        with patch.dict(os.environ, {'AGENT_TRAVEL_TRAVALA_MAX_TOOL_CALLS': '7'}):
            self.assertEqual(TravalaSettings(_env_file=None).MAX_TOOL_CALLS, 7)

    def test_builds_offline(self):
        expert = build_travala_expert(settings=TravalaSettings(_env_file=None), model=TestModel())
        self.assertEqual(expert.name, 'travala')


class TravalaToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_search_tools_are_available(self):
        server = FunctionToolset()
        for name in ('travala_search_hotel', 'travala_search_package', 'travala_confirm_wallet_booking',
                     'travala_cancel_booking', 'travala_wallet_balance'):
            server.add_function(lambda: 'ok', name=name)
        toolset = search_only_toolset(server)
        ctx = RunContext(deps=TelegramDeps(), model=TestModel(), usage=RunUsage())
        async with toolset:
            self.assertEqual(set(await toolset.get_tools(ctx)), {'travala_search_hotel', 'travala_search_package'})


class TravalaAuthTests(unittest.IsolatedAsyncioTestCase):
    def patch_http(self, handler) -> list[httpx2.Request]:
        seen: list[httpx2.Request] = []

        def record(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return handler(request)

        transport = httpx2.MockTransport(record)
        patcher = patch('kibernikto.ai.agent.addons.travel.travala.auth.httpx2.AsyncClient',
                        lambda **kw: REAL_CLIENT(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def make_auth(self, handler, path: Path) -> tuple[TravalaAuth, list[httpx2.Request]]:
        seen = self.patch_http(handler)
        return TravalaAuth(TravalaSettings(_env_file=None), token_path=path), seen

    async def test_missing_token_file_raises_actionable_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'missing' / 'tokens.json'
            auth, seen = self.make_auth(lambda r: httpx2.Response(500), path)
            with self.assertRaises(TravalaAuthError) as ctx:
                await auth._bearer()
            self.assertIn('--travala-login', str(ctx.exception))
            self.assertEqual(seen, [])

    async def test_reuses_valid_token_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tokens.json'
            path.write_text(json.dumps({
                'client_id': 'cid', 'client_secret': 'sec',
                'access_token': 'live-tok', 'refresh_token': 'ref-1',
                'expires_at': time.time() + 3600,
            }))
            auth, seen = self.make_auth(lambda r: httpx2.Response(500), path)
            self.assertEqual(await auth._bearer(), 'live-tok')
            self.assertEqual(await auth._bearer(), 'live-tok')
            self.assertEqual(seen, [])

    async def test_refreshes_expired_token_and_persists_rotation(self):
        def handler(request: httpx2.Request) -> httpx2.Response:
            form = parse_qs(request.content.decode())
            self.assertEqual(form['grant_type'], ['refresh_token'])
            self.assertEqual(form['refresh_token'], ['ref-1'])
            self.assertEqual(form['client_id'], ['cid'])
            self.assertEqual(form['client_secret'], ['sec'])
            return httpx2.Response(200, json={
                'access_token': 'new-tok', 'refresh_token': 'ref-2', 'expires_in': 3600,
            })

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tokens.json'
            path.write_text(json.dumps({
                'client_id': 'cid', 'client_secret': 'sec',
                'access_token': 'old-tok', 'refresh_token': 'ref-1',
                'expires_at': time.time() - 10,
            }))
            auth, seen = self.make_auth(handler, path)
            self.assertEqual(await auth._bearer(), 'new-tok')
            self.assertEqual([r.url.path for r in seen], ['/oauth/token'])
            saved = json.loads(path.read_text())
            self.assertEqual(saved['access_token'], 'new-tok')
            self.assertEqual(saved['refresh_token'], 'ref-2')

    async def test_401_triggers_refresh_and_retries_once(self):
        def oauth_handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(200, json={'access_token': 'fresh-tok', 'expires_in': 3600})

        mcp_auth_headers: list[str] = []

        def mcp_handler(request: httpx2.Request) -> httpx2.Response:
            mcp_auth_headers.append(request.headers['Authorization'])
            if len(mcp_auth_headers) == 1:
                return httpx2.Response(401, json={'error': 'invalid_token'})
            return httpx2.Response(200, json={'ok': True})

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tokens.json'
            path.write_text(json.dumps({
                'client_id': 'cid', 'client_secret': 'sec',
                'access_token': 'stale-tok', 'refresh_token': 'ref-1',
                'expires_at': time.time() + 3600,
            }))
            auth, seen = self.make_auth(oauth_handler, path)
            async with REAL_CLIENT(transport=httpx2.MockTransport(mcp_handler), auth=auth) as client:
                response = await client.post('https://travel-mcp.travala.com/mcp')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(mcp_auth_headers, ['Bearer stale-tok', 'Bearer fresh-tok'])
            self.assertEqual(len(seen), 1)
            # Server omitted refresh_token on refresh: existing refresh_token must be preserved.
            self.assertEqual(json.loads(path.read_text())['refresh_token'], 'ref-1')

    async def test_picks_up_externally_updated_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tokens.json'
            path.write_text(json.dumps({
                'client_id': 'cid', 'client_secret': 'sec',
                'access_token': 'old-tok', 'refresh_token': 'ref-1',
                'expires_at': time.time() + 3600,
            }))
            auth, seen = self.make_auth(lambda r: httpx2.Response(500), path)
            self.assertEqual(await auth._bearer(), 'old-tok')
            # Simulate operator uploading a fresh tokens.json without restarting the bot.
            path.write_text(json.dumps({
                'client_id': 'cid2', 'client_secret': 'sec2',
                'access_token': 'uploaded-tok', 'refresh_token': 'ref-2',
                'expires_at': time.time() + 3600,
            }))
            self.assertEqual(await auth._bearer(failed_token='old-tok'), 'uploaded-tok')
            self.assertEqual(seen, [])

    async def test_failed_refresh_exposes_status_and_body(self):
        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(400, json={'error': 'invalid_grant', 'error_description': 'revoked'})

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tokens.json'
            path.write_text(json.dumps({
                'client_id': 'cid', 'client_secret': 'sec',
                'access_token': 'old-tok', 'refresh_token': 'ref-1',
                'expires_at': 0.0,
            }))
            auth, _ = self.make_auth(handler, path)
            with self.assertRaises(TravalaAuthError) as ctx:
                await auth._bearer()
            self.assertIn('400', str(ctx.exception))
            self.assertIn('invalid_grant', str(ctx.exception))

    async def test_login_travala_pkce_flow_saves_session(self):
        captured: dict[str, object] = {}

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == '/oauth/register':
                captured['register'] = json.loads(request.content.decode())
                return httpx2.Response(201, json={'client_id': 'dyn-cid', 'client_secret': 'dyn-sec'})
            if request.url.path == '/oauth/token':
                captured['token'] = parse_qs(request.content.decode())
                return httpx2.Response(200, json={
                    'access_token': 'pkce-access', 'refresh_token': 'pkce-refresh', 'expires_in': 7200,
                })
            return httpx2.Response(404)

        seen = self.patch_http(handler)
        auth_urls: list[str] = []

        class FakeCallback:
            def __init__(self, expected_state: str, port: int) -> None:
                self.expected_state = expected_state
                self.redirect_uri = f'http://127.0.0.1:{port or 54321}/callback'

            def __enter__(self) -> 'FakeCallback':
                return self

            def __exit__(self, *_: object) -> None:
                return None

            async def wait_code(self, timeout: float) -> str:
                status, _, code, error = _handle_callback_path(
                    f'/callback?code=auth-code-123&state={self.expected_state}', self.expected_state,
                )
                assert status == 200 and code is not None and error is None
                return code

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'travala-oauth' / 'tokens.json'
            session = await login_travala(
                TravalaSettings(_env_file=None),
                token_path=path,
                open_browser=False,
                timeout=10.0,
                on_authorize_url=auth_urls.append,
                callback_factory=FakeCallback,
            )

            self.assertIsInstance(session, TravalaSession)
            self.assertEqual(session.access_token, 'pkce-access')
            self.assertEqual(session.refresh_token, 'pkce-refresh')
            self.assertEqual([r.url.path for r in seen], ['/oauth/register', '/oauth/token'])

            authorize_params = parse_qs(urlsplit(auth_urls[0]).query)
            token_params = captured['token']
            assert isinstance(token_params, dict)
            self.assertEqual(authorize_params['scope'], ['mcp:read'])
            verifier = token_params['code_verifier'][0]
            expected_challenge = base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode('ascii')).digest(),
            ).rstrip(b'=').decode('ascii')
            self.assertEqual(authorize_params['code_challenge'], [expected_challenge])
            self.assertEqual(token_params['code'], ['auth-code-123'])

            saved = json.loads(path.read_text())
            self.assertEqual(saved['client_id'], 'dyn-cid')
            self.assertEqual(saved['access_token'], 'pkce-access')
            self.assertEqual(saved['refresh_token'], 'pkce-refresh')

    def test_callback_parser_handles_probes_errors_and_state_mismatch(self):
        status, _, code, err = _handle_callback_path('/favicon.ico', 'expected')
        self.assertEqual((status, code, err), (404, None, None))

        status, _, code, err = _handle_callback_path('/callback?code=x&state=wrong', 'expected')
        self.assertEqual(status, 400)
        self.assertIsNone(code)
        self.assertIsInstance(err, TravalaAuthError)
        self.assertIn('state mismatch', str(err))

        status, _, code, err = _handle_callback_path(
            '/callback?error=access_denied&error_description=cancelled', 'expected',
        )
        self.assertEqual(status, 400)
        self.assertIsNone(code)
        self.assertIsInstance(err, TravalaAuthError)
        self.assertIn('access_denied', str(err))


if __name__ == '__main__':
    unittest.main()
