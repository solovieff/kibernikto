"""One OAuth service for polling, HTTP callbacks and local Telegram experts."""
from functools import cache

from kibernikto.oauth_http.server import HTTP_SETTINGS
from kibernikto.oauth import OAuthFlow
from kibernikto.storage.file.mcp_tokens import MCPTokenStore

from .config import TELEGRAM_SETTINGS


@cache
def get_oauth_flow() -> OAuthFlow | None:
    if not HTTP_SETTINGS.PUBLIC_URL or not TELEGRAM_SETTINGS.BOT_KEY:
        return None
    return OAuthFlow(HTTP_SETTINGS.PUBLIC_URL, MCPTokenStore(TELEGRAM_SETTINGS.BOT_KEY))
