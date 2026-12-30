"""Per-user MCP OAuth alongside Telegram polling.

Set APP_OAUTH_PUBLIC_URL=https://auth.example.com (HTTPS origin only).
Unset or empty disables HTTP. Default listener: 127.0.0.1:8765.
Host /etc/caddy/Caddyfile (standard systemd service; sudo systemctl reload caddy)::

    auth.example.com {
        reverse_proxy 127.0.0.1:8765
    }

GET /client.json publishes the client ID. Keep /callback queries out of logs.
Providers must support public CIMD clients, PKCE S256 and response parameter iss.

Attach a provider to a Telegram agent or expert (example metadata)::

    from kibernikto.ai.agent.addons.oauth_mcp import oauth_capability
    from kibernikto.ai.agent.telegram.telegram_agent import build_telegram_agent
    from kibernikto.oauth import OAuthProvider

    books = OAuthProvider(
        name='books', issuer='https://login.example.org',
        authorize_url='https://login.example.org/authorize',
        token_url='https://login.example.org/token',
        resource='https://books.example.org/mcp',
        scopes=('catalog:read',), notice='Read the book catalog.',
    )
    catalog = oauth_capability(books, allowed=frozenset({'search_books'}))
    agent = build_telegram_agent(capabilities=[catalog])

Each service reports local account status in the deferred capability catalog.
Only loading a service can refresh tokens or send a private Telegram login button.
Browser consent → Telegram Start → repeat the request. For the bundled Samokat
expert set AGENT_SAMOKAT_ENABLED=true with --multi-agent.

Generated GET /client.json (no static file required)::

    {
        "client_id": "https://auth.example.com/client.json",
        "client_name": "Kibernikto",
        "client_uri": "https://github.com/solovieff/kibernikto",
        "redirect_uris": ["https://auth.example.com/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none"
    }

Tokens are encrypted under
{APP_STORAGE_FILESTORE_LOCATION}/chat_data/mcp/{user_id}.json using a key derived
from TG_BOT_KEY. Each run authenticates as TelegramDeps.user_id.
"""
