"""Public CIMD clients with PKCE and issuer identification on a shared redirect URI."""
import asyncio
import secrets
import time
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from weakref import WeakValueDictionary
from hashlib import sha256
from urllib.parse import urlencode, urlsplit

import httpx2
import logfire
from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from kibernikto.storage.file.mcp_tokens import MCPToken, MCPTokenStore, TokenStoreError

CALLBACK_PATH = '/callback'
START_PREFIX = 'oauth_'


@dataclass(frozen=True, slots=True)
class OAuthProvider:
    name: str
    issuer: str
    authorize_url: str
    token_url: str
    resource: str
    scopes: tuple[str, ...]
    notice: str

    def __post_init__(self) -> None:
        for url in (self.issuer, self.authorize_url, self.token_url, self.resource):
            parts = urlsplit(url)
            if parts.scheme != 'https' or not parts.hostname or parts.username is not None or parts.fragment or parts.query:
                raise ValueError('Expected a fixed HTTPS URL')
        if not self.scopes or not self.name.isidentifier():
            raise ValueError('Invalid OAuth provider')


@dataclass(slots=True, repr=False)
class _Login:
    user_id: int
    provider: OAuthProvider
    verifier: str
    deadline: float
    code: str | None = None


class _TokenResponse(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str | None = Field(default=None, min_length=1, repr=False)
    expires_in: int | None = Field(default=None, gt=0)
    token_type: str
    scope: str | None = None
    error: None = None


class OAuthError(Exception):
    pass


class LoginRequired(OAuthError):
    """Only a fresh user grant can restore access."""


class OAuthFlow:
    def __init__(self, origin: HttpUrl, store: MCPTokenStore,
                 *, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        self.client_id = f'{origin}client.json'
        self.redirect_uri = f'{origin}{CALLBACK_PATH.lstrip("/")}'
        self.providers: dict[str, OAuthProvider] = {}
        self._store = store
        self._transport = transport
        self._pending: dict[str, _Login] = {}
        self._locks: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()

    def register(self, provider: OAuthProvider) -> None:
        if self.providers.setdefault(provider.name, provider) != provider:
            raise ValueError(f'Conflicting OAuth provider: {provider.name}')

    def _lock(self, user_id: int, name: str) -> asyncio.Lock:
        return self._locks.setdefault((user_id, name), asyncio.Lock())

    def _issue(self, login: _Login, ttl: int) -> str:
        key = secrets.token_urlsafe(32)
        self._pending[key] = login
        asyncio.get_running_loop().call_later(ttl, self._pending.pop, key, None)
        return key

    def begin(self, user_id: int, name: str) -> str:
        provider = self.providers.get(name)
        if provider is None or len(self._pending) >= 1024:
            raise OAuthError
        verifier = secrets.token_urlsafe(48)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip('=')
        state = self._issue(_Login(user_id, provider, verifier, time.monotonic() + 600), 600)
        query = urlencode({
            'client_id': self.client_id, 'redirect_uri': self.redirect_uri, 'response_type': 'code',
            'resource': provider.resource, 'scope': ' '.join(provider.scopes), 'state': state,
            'code_challenge': challenge, 'code_challenge_method': 'S256',
        })
        return f'{provider.authorize_url}?{query}'

    def callback(self, state: str, issuer: str, code: str) -> str:
        login = self._pending.pop(state, None)
        if not login or login.code is not None or login.deadline <= time.monotonic():
            raise OAuthError
        if issuer != login.provider.issuer or not code.strip():
            raise OAuthError
        login.code = code
        login.deadline = time.monotonic() + 120
        return self._issue(login, 120)

    async def confirm(self, user_id: int, key: str) -> str:
        login = self._pending.get(key)
        if not login or login.user_id != user_id or not login.code or login.deadline <= time.monotonic():
            raise OAuthError
        del self._pending[key]  # Consume before the first await.
        try:
            with logfire.suppress_instrumentation():
                async with self._lock(user_id, login.provider.name):
                    token = await self._exchange(login.provider, {
                        'grant_type': 'authorization_code', 'code': login.code,
                        'code_verifier': login.verifier, 'redirect_uri': self.redirect_uri,
                    })
                    await self._store.save(user_id, login.provider.name, token)
        except httpx2.HTTPError, ValueError, OSError, TokenStoreError:
            raise OAuthError from None
        return login.provider.name

    async def access_token(self, user_id: int, provider: OAuthProvider) -> str:
        if self.providers.get(provider.name) != provider:
            raise OAuthError
        try:
            async with self._lock(user_id, provider.name):
                return await self._resolve(user_id, provider)
        except httpx2.HTTPError, ValueError, OSError, TokenStoreError:
            raise OAuthError from None

    def _matches(self, token: MCPToken, provider: OAuthProvider) -> bool:
        return (token.issuer == provider.issuer and token.resource == provider.resource
                and token.client_id == self.client_id and set(token.scope.split()) == set(provider.scopes))

    async def status(self, user_id: int, provider: OAuthProvider) -> str:
        """Local snapshot only: never refresh or initiate login during discovery."""
        try:
            token = await self._store.load(user_id, provider.name)
        except OSError, TokenStoreError:
            return 'storage unavailable'
        if not token or not self._matches(token, provider):
            return 'login required'
        if token.expires_at is not None and token.expires_at <= time.time():
            return 'refresh required' if token.refresh_token else 'login required'
        return 'connected'

    async def _resolve(self, user_id: int, provider: OAuthProvider) -> str:
        token = await self._store.load(user_id, provider.name)
        if not token or not self._matches(token, provider):
            raise LoginRequired
        if token.expires_at is None or token.expires_at > time.time() + 30:
            return token.access_token
        if not token.refresh_token:
            if token.expires_at > time.time():
                return token.access_token
            raise LoginRequired
        with logfire.suppress_instrumentation():
            updated = await self._exchange(provider, {
                'grant_type': 'refresh_token', 'refresh_token': token.refresh_token,
            })
            if updated.refresh_token is None:
                updated.refresh_token = token.refresh_token
            await self._store.save(user_id, provider.name, updated)
        return updated.access_token

    async def _exchange(self, provider: OAuthProvider, grant: dict[str, str]) -> MCPToken:
        async with httpx2.AsyncClient(transport=self._transport, timeout=10, follow_redirects=False) as client:
            response = await client.post(provider.token_url, data={
                **grant, 'client_id': self.client_id, 'resource': provider.resource,
            })
        if response.status_code != 200:
            if response.status_code == 400 and grant['grant_type'] == 'refresh_token':
                error = response.json()
                if isinstance(error, dict) and error.get('error') == 'invalid_grant':
                    raise LoginRequired
            raise OAuthError
        result = _TokenResponse.model_validate_json(response.content)
        scope = result.scope if result.scope is not None else ' '.join(provider.scopes)
        if result.token_type.lower() != 'bearer' or set(scope.split()) != set(provider.scopes):
            raise OAuthError
        return MCPToken(access_token=result.access_token, refresh_token=result.refresh_token,
                        expires_at=int(time.time()) + result.expires_in if result.expires_in else None,
                        scope=scope, issuer=provider.issuer, resource=provider.resource, client_id=self.client_id)
