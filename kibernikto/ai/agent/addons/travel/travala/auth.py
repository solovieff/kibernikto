"""Read-only OAuth 2.0 (authorization_code + PKCE) access to the Travala MCP."""

import argparse
import asyncio
import base64
from collections.abc import AsyncGenerator, Callable
from dataclasses import asdict, dataclass
import hashlib
import html
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from typing import Protocol
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

import httpx2

from .config import TRAVALA_SETTINGS, TravalaSettings

TOKEN_FILE = 'tokens.json'
TOKEN_DIRNAME = 'travala-oauth'
READ_SCOPE = 'mcp:read'
CALLBACK_HOST = '127.0.0.1'
CALLBACK_PATH = '/callback'
EXPIRY_MARGIN_S = 60
HTTP_TIMEOUT_S = 20.0
LOGIN_TIMEOUT_S = 300.0
LOGIN_HINT = 'python main.py --travala-login'


class TravalaAuthError(RuntimeError):
    """Raised when Travala OAuth registration, login, or token refresh fails."""


@dataclass(slots=True)
class TravalaSession:
    client_id: str
    client_secret: str
    access_token: str
    refresh_token: str | None = None
    expires_at: float = 0.0


def default_token_path() -> Path:
    from kibernikto.storage.config import STORAGE_SETTINGS

    return Path(STORAGE_SETTINGS.FILESTORE_LOCATION).expanduser() / TOKEN_DIRNAME / TOKEN_FILE


def _pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 S256 PKCE verifier and challenge."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return verifier, challenge


def _load_session(path: Path) -> TravalaSession | None:
    try:
        data = json.loads(path.read_text())
    except OSError, ValueError:
        return None
    if not isinstance(data, dict):
        return None
    client_id = data.get('client_id')
    client_secret = data.get('client_secret')
    access_token = data.get('access_token')
    if not (client_id and client_secret and access_token):
        return None
    refresh_raw = data.get('refresh_token')
    try:
        expires_at = float(data.get('expires_at', 0.0))
    except TypeError, ValueError:
        expires_at = 0.0
    return TravalaSession(
        client_id=str(client_id),
        client_secret=str(client_secret),
        access_token=str(access_token),
        refresh_token=str(refresh_raw) if refresh_raw else None,
        expires_at=expires_at,
    )


def _save_session(path: Path, session: TravalaSession) -> None:
    """Atomically persist the OAuth session with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix='.tokens-', suffix='.tmp')
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(asdict(session), fh, indent=2)
        tmp_path.chmod(0o600)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _session_from_token_payload(
        client_id: str,
        client_secret: str,
        payload: dict[str, object],
        *,
        fallback_refresh: str | None = None,
) -> TravalaSession:
    access_token = payload.get('access_token')
    if not isinstance(access_token, str) or not access_token:
        raise TravalaAuthError('Travala token response missing access_token')
    refresh_raw = payload.get('refresh_token')
    refresh_token = str(refresh_raw) if isinstance(refresh_raw, str) and refresh_raw else fallback_refresh
    raw_expires = payload.get('expires_in', 3600)
    try:
        expires_in = int(raw_expires) if isinstance(raw_expires, int | float | str) else 3600
    except ValueError:
        expires_in = 3600
    expires_at = time.time() + max(expires_in - EXPIRY_MARGIN_S, 0)
    return TravalaSession(
        client_id=client_id,
        client_secret=client_secret,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
    )


async def _register_client(
        http: httpx2.AsyncClient, settings: TravalaSettings, redirect_uri: str,
) -> tuple[str, str]:
    response = await http.post(f'{settings.OAUTH_BASE_URL}/oauth/register', json={
        'client_name': 'kibernikto',
        'redirect_uris': [redirect_uri],
        'grant_types': ['authorization_code', 'refresh_token'],
        'token_endpoint_auth_method': 'client_secret_post',
        'scope': READ_SCOPE,
    })
    if response.status_code >= 400:
        raise TravalaAuthError(f'Travala client registration failed: {response.status_code} {response.text[:200]}')
    data = response.json()
    client_id = data.get('client_id')
    client_secret = data.get('client_secret')
    if not (client_id and client_secret):
        raise TravalaAuthError('Travala client registration response missing credentials')
    return str(client_id), str(client_secret)


def build_authorize_url(
        settings: TravalaSettings,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        code_challenge: str,
) -> str:
    params = {
        'response_type': 'code',
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'scope': READ_SCOPE,
        'state': state,
        'code_challenge': code_challenge,
        'code_challenge_method': 'S256',
        'resource': settings.MCP_URL,
    }
    return f'{settings.OAUTH_BASE_URL}/oauth/authorize?{urlencode(params)}'


def _handle_callback_path(
        raw_path: str, expected_state: str,
) -> tuple[int, str, str | None, TravalaAuthError | None]:
    """Parse an OAuth redirect request into (http_status, html_body, code, error)."""
    parsed = urlsplit(raw_path)
    if parsed.path != CALLBACK_PATH:
        return 404, 'Not found', None, None
    params = parse_qs(parsed.query)
    if 'error' in params:
        err = params['error'][0]
        desc = params.get('error_description', [''])[0]
        detail = f'{err}: {desc}' if desc else err
        return (
            400,
            f'<h2>Travala authorization failed</h2><p>{html.escape(detail)}</p>',
            None,
            TravalaAuthError(f'Travala authorization refused: {detail}'),
        )
    if params.get('state', [''])[0] != expected_state:
        return 400, '<h2>Invalid OAuth state</h2>', None, TravalaAuthError('Travala OAuth callback state mismatch')
    code = params.get('code', [''])[0]
    if not code:
        return 400, '<h2>Missing authorization code</h2>', None, TravalaAuthError('Travala OAuth callback missing code')
    return 200, '<h2>Travala authorized</h2><p>You can close this tab.</p>', code, None


class _CallbackReceiver(Protocol):
    redirect_uri: str

    def __enter__(self) -> '_CallbackReceiver': ...
    def __exit__(self, *args: object) -> None: ...
    async def wait_code(self, timeout: float) -> str: ...


class _CallbackServer:
    """One-shot loopback HTTP server that captures the OAuth authorization code."""

    def __init__(self, expected_state: str, port: int = 0) -> None:
        self._loop = asyncio.get_running_loop()
        self._future: asyncio.Future[str] = self._loop.create_future()
        self._expected_state = expected_state
        self._server = HTTPServer((CALLBACK_HOST, port), self._make_handler())
        self.port: int = self._server.server_address[1]
        self.redirect_uri: str = f'http://{CALLBACK_HOST}:{self.port}{CALLBACK_PATH}'
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)

    def _finish(self, *, code: str | None = None, error: TravalaAuthError | None = None) -> None:
        if self._future.done():
            return
        if error is not None:
            self._loop.call_soon_threadsafe(self._future.set_exception, error)
        elif code is not None:
            self._loop.call_soon_threadsafe(self._future.set_result, code)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                status, body, code, error = _handle_callback_path(self.path, owner._expected_state)
                self._send_html(status, body)
                owner._finish(code=code, error=error)

            def _send_html(self, status: int, body: str) -> None:
                payload = f'<!doctype html><html><body>{body}</body></html>'.encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        return Handler

    def __enter__(self) -> '_CallbackServer':
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    async def wait_code(self, timeout: float) -> str:
        try:
            return await asyncio.wait_for(self._future, timeout=timeout)
        except TimeoutError as exc:
            raise TravalaAuthError(f'Timed out waiting for Travala OAuth callback after {int(timeout)}s') from exc


async def login_travala(
        settings: TravalaSettings = TRAVALA_SETTINGS,
        *,
        token_path: Path | None = None,
        port: int = 0,
        open_browser: bool = True,
        timeout: float = LOGIN_TIMEOUT_S,
        on_authorize_url: Callable[[str], None] | None = None,
        callback_factory: Callable[[str, int], _CallbackReceiver] = _CallbackServer,
) -> TravalaSession:
    """Run an interactive browser OAuth 2.0 + PKCE login and persist the session on disk."""
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    target_path = token_path or default_token_path()

    with callback_factory(state, port) as callback:
        async with httpx2.AsyncClient(
                timeout=HTTP_TIMEOUT_S, headers={'User-Agent': settings.USER_AGENT},
        ) as http:
            client_id, client_secret = await _register_client(http, settings, callback.redirect_uri)
            auth_url = build_authorize_url(
                settings,
                client_id=client_id,
                redirect_uri=callback.redirect_uri,
                state=state,
                code_challenge=challenge,
            )
            if on_authorize_url is not None:
                on_authorize_url(auth_url)
            else:
                print(f'Open this URL in your browser to authorize Travala (scope: {READ_SCOPE}):\n\n{auth_url}\n')
            if open_browser:
                webbrowser.open(auth_url)
            code = await callback.wait_code(timeout)
            response = await http.post(f'{settings.OAUTH_BASE_URL}/oauth/token', data={
                'grant_type': 'authorization_code',
                'code': code,
                'redirect_uri': callback.redirect_uri,
                'code_verifier': verifier,
                'client_id': client_id,
                'client_secret': client_secret,
                'resource': settings.MCP_URL,
            })
            if response.status_code >= 400:
                raise TravalaAuthError(f'Travala token exchange failed: {response.status_code} {response.text[:200]}')
            session = _session_from_token_payload(client_id, client_secret, response.json())

    _save_session(target_path, session)
    return session


class TravalaAuth(httpx2.Auth):
    """Bearer auth backed by a persisted OAuth session; refreshes access tokens automatically."""

    def __init__(self, settings: TravalaSettings = TRAVALA_SETTINGS, token_path: Path | None = None) -> None:
        self._settings = settings
        self._token_path = token_path or default_token_path()
        self._session: TravalaSession | None = None
        self._lock = asyncio.Lock()

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = await self._bearer()
        request.headers['Authorization'] = f'Bearer {token}'
        response = yield request
        if response.status_code != 401:
            return
        request.headers['Authorization'] = f'Bearer {await self._bearer(failed_token=token)}'
        yield request

    async def _bearer(self, *, failed_token: str | None = None) -> str:
        async with self._lock:
            if self._session is None:
                self._session = _load_session(self._token_path)
            if self._session is None:
                raise TravalaAuthError(
                    f'Travala OAuth token not found at {self._token_path}. Run `{LOGIN_HINT}` to authorize.'
                )
            if failed_token is not None and self._session.access_token != failed_token:
                return self._session.access_token
            if failed_token is not None or time.time() >= self._session.expires_at:
                await self._refresh(failed_token=failed_token)
            return self._session.access_token

    async def _refresh(self, *, failed_token: str | None = None) -> None:
        # Pick up a freshly uploaded token file without requiring a bot restart.
        disk = _load_session(self._token_path)
        current_token = failed_token or (self._session.access_token if self._session else None)
        if disk is not None and disk.access_token != current_token and time.time() < disk.expires_at:
            self._session = disk
            return

        session = disk or self._session
        if session is None or not session.refresh_token:
            raise TravalaAuthError(
                f'Travala OAuth token expired and has no refresh_token at {self._token_path}. '
                f'Run `{LOGIN_HINT}` to re-authorize.'
            )

        async with httpx2.AsyncClient(
                timeout=HTTP_TIMEOUT_S, headers={'User-Agent': self._settings.USER_AGENT},
        ) as http:
            response = await http.post(f'{self._settings.OAUTH_BASE_URL}/oauth/token', data={
                'grant_type': 'refresh_token',
                'refresh_token': session.refresh_token,
                'client_id': session.client_id,
                'client_secret': session.client_secret,
                'scope': READ_SCOPE,
            })
        if response.status_code >= 400:
            raise TravalaAuthError(
                f'Travala token refresh failed: {response.status_code} {response.text[:200]}. '
                f'Run `{LOGIN_HINT}` to re-authorize.'
            )
        updated = _session_from_token_payload(
            session.client_id, session.client_secret, response.json(), fallback_refresh=session.refresh_token,
        )
        _save_session(self._token_path, updated)
        self._session = updated


def run_login_cli(argv: list[str] | None = None, *, load_env: bool = True) -> None:
    """CLI wrapper for one-time browser login; writes FILESTORE/travala-oauth/tokens.json."""
    parser = argparse.ArgumentParser(description='Authorize Travala MCP via OAuth 2.0 + PKCE')
    parser.add_argument('--env-file', default='.env', help='env file location (default: .env)')
    parser.add_argument('--token-path', type=Path, default=None, help='override path for tokens.json')
    parser.add_argument('--port', type=int, default=0, help='local callback port (default: random free port)')
    parser.add_argument('--no-browser', action='store_true', help='do not auto-open the system browser')
    parser.add_argument('--timeout', type=float, default=LOGIN_TIMEOUT_S, help='callback timeout in seconds')
    args = parser.parse_args(argv)

    if load_env:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=args.env_file)

    settings = TravalaSettings()
    target = args.token_path or default_token_path()
    session = asyncio.run(login_travala(
        settings,
        token_path=target,
        port=args.port,
        open_browser=not args.no_browser,
        timeout=args.timeout,
    ))
    has_refresh = 'yes' if session.refresh_token else 'no'
    print(f'Travala OAuth session saved to {target} (refresh_token: {has_refresh})')


if __name__ == '__main__':
    run_login_cli()
