from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from html import escape
from typing import Literal

from aiohttp import web
from pydantic import Field, HttpUrl, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from kibernikto.oauth import CALLBACK_PATH, START_PREFIX, OAuthError, OAuthFlow


class OAuthHttpSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='APP_OAUTH_', env_ignore_empty=True)

    PUBLIC_URL: HttpUrl | None = None
    HOST: Literal['127.0.0.1', '0.0.0.0'] = '127.0.0.1'
    PORT: int = Field(default=8765, ge=1, le=65535)

    @field_validator('PUBLIC_URL')
    @classmethod
    def validate_origin(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is None:
            return None
        if (url.scheme != 'https' or url.path != '/' or url.username is not None or url.password is not None
                or url.query is not None or url.fragment is not None):
            raise ValueError('APP_OAUTH_PUBLIC_URL must be an HTTPS origin, e.g. https://auth.example.com')
        return url


HTTP_SETTINGS = OAuthHttpSettings()


def build_app(flow: OAuthFlow, username: str) -> web.Application:
    async def oauth_callback(request: web.Request) -> web.Response:
        headers = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                   'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"}
        query = request.query
        try:
            if len(query.getall('state', [])) != 1:
                raise OAuthError
            valid = 'error' not in query and all(len(query.getall(k, [])) == 1 for k in ('iss', 'code'))
            key = flow.callback(query['state'], query.get('iss', ''), query['code'] if valid else '')
        except OAuthError:
            return web.Response(status=400, text='Вход не завершён. Повторите запрос в Telegram.', headers=headers)
        link = f'https://t.me/{escape(username)}?start={START_PREFIX}{key}'
        return web.Response(content_type='text/html', headers=headers, text=(
            '<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<p>Если вы сами начали вход, вернитесь в Telegram и нажмите Start в течение двух минут.</p>'
            f'<a href="{link}">Подтвердить в Telegram</a>'
        ))

    async def client_metadata(request: web.Request) -> web.Response:
        return web.json_response({
            'client_id': flow.client_id,
            'client_name': 'Kibernikto',
            'client_uri': 'https://github.com/solovieff/kibernikto',
            'redirect_uris': [flow.redirect_uri],
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
            'token_endpoint_auth_method': 'none',
        })

    app = web.Application()
    app.router.add_get('/client.json', client_metadata)
    app.router.add_get(CALLBACK_PATH, oauth_callback, allow_head=False)
    return app


@asynccontextmanager
async def oauth_server(settings: OAuthHttpSettings = HTTP_SETTINGS, *, flow: OAuthFlow | None = None,
                       username: str | None = None) -> AsyncIterator[None]:
    if settings.PUBLIC_URL is None:
        yield
        return

    if not username or flow is None:
        raise ValueError('OAuth requires a bot username and flow')

    # Access logs would include the OAuth code and state in the query string.
    runner = web.AppRunner(build_app(flow, username), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, settings.HOST, settings.PORT).start()
        yield
    finally:
        await runner.cleanup()
