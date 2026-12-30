# Server layout

Copy this folder to the server as is. One folder in `tg_bots/` per bot; the folder name is the bot, service, container and image name.

```
scripts/                 shared: rebuild, update, start, stop, logs; known_hosts = pinned GitHub host keys
tg_bots/kibernikto/
  kibernikto.env         bot config (or .env)
  deploy.conf            REPO= (required), BRANCH= (default main)
  Dockerfile             image recipe: clones REPO, uv sync, state in /data
  github.key             deploy key of REPO, read-only, no passphrase (add it yourself, never commit)
  data/                  created on first run: history, credits, media, sqlite
```

New bot: copy `tg_bots/kibernikto` to `tg_bots/<bot>`, rename the env file to `<bot>.env`, set `REPO`, add `github.key`.

As root:

```shell
scripts/rebuild.sh -b <bot>   # build from git and (re)start as <bot>.service
scripts/update.sh             # rebuild every bot whose branch has new commits (cron-friendly)
scripts/log.sh <bot>          # follow output; start.sh / stop.sh / save_todays_log.sh / bash_container.sh
```

Inside `tg_bots/<bot>/` the bot argument can be omitted.

Moving an existing bot whose state is in an anonymous volume: copy it out before the first `rebuild.sh`,
`podman cp <bot>:/data/. tg_bots/<bot>/data/`.

## Optional OAuth HTTP endpoints

Point `auth.example.com` at the host and allow inbound TCP 80/443. For the standard Caddy systemd service,
add this block to `/etc/caddy/Caddyfile` on the host (outside Podman) and apply with `sudo systemctl reload caddy`:

```caddyfile
auth.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

Set `APP_OAUTH_PUBLIC_URL=https://auth.example.com` in the bot's env file (plain `KEY=value`, no quotes).
An absent or empty URL disables HTTP. Direct runs listen on `127.0.0.1:8765` by default. For Podman, recreate the
container with `scripts/rebuild.sh <bot>` after changes: it sets `APP_OAUTH_HOST=0.0.0.0` inside the container
and publishes the port only on host loopback when enabled. If you set `APP_OAUTH_PORT`, update the proxy upstream
to match. Caddy is optional if another proxy provides HTTPS. Do not share the port with the local
VkusVill OAuth callback. Keep proxy access logs off for callbacks: their query strings may contain authorization codes.

Check `https://auth.example.com/client.json` for the public client ID and shared redirect URI. `/callback`
requires a single-use state and matching issuer. Request a catalog search in a private Telegram chat.
Only the selected service sends a login button when needed. Start login within 10 minutes and confirm the browser return link in the
same Telegram account within 2 minutes. Restarting the bot cancels pending logins. Samokat acceptance of independent
client domains is unverified.
Set `AGENT_SAMOKAT_ENABLED=true` to enable the catalog expert in `--multi-agent` for private rich-tier chats.
`AGENT_SAMOKAT_MODEL_NAME` optionally overrides the default model. The MCP auth callback refreshes
expiring tokens before a run; only catalog tools are exposed. Login does not replay the original request.

One process owns the filestore. `chat_data/mcp/<telegram_user_id>.json` under `APP_STORAGE_FILESTORE_LOCATION`
contains the encrypted provider map (AES-GCM, key derived from `TG_BOT_KEY`). Rotating that token makes old files
unreadable; archive them outside the filestore before reconnecting. Anyone with both the bot token and files can
read the credentials. Keep backups separate. HTTP alone registers no providers. Use `oauth_capability(provider, allowed=...)`
for lazy activation; see `kibernikto/oauth_http/__init__.py` for a Python example.

## Voice replies

`/toggle_voice` switches a chat between text (the default) and spoken replies. Voice is synthesized with an
OpenAI-compatible speech API; configure `TTS_OPENAI_API_KEY` in the private runtime environment. Defaults are
`TTS_OPENAI_API_BASE_URL=https://openrouter.ai/api/v1`, `TTS_OPENAI_API_MODEL=elevenlabs/eleven-v4`, and
`TTS_OPENAI_API_VOICE=adam`. For ElevenLabs models, `TTS_OPENAI_API_DELIVERY_TAGS` defaults to
`[tired] [low, gravelly] [cynical] [dark]`; the agent may also add delivery tags at the start of a voice reply.
Optional `TTS_OPENAI_API_PROVIDER_OPTIONS` is a JSON object passed as OpenRouter `provider.options`; for example,
`{"elevenlabs":{"voice_settings":{"stability":0.35,"similarity_boost":0.8}}}`.
When omitted or empty, no provider options are sent. Synthesis is billed by the provider separately from chat
credits. A voice reply has a 30-second overall synthesis deadline, without SDK retries; if synthesis or delivery
fails, the reply falls back to text. A response with links, code, or attachments also retains text.

The command confirms enabling with a voice message and disabling with text. If enabling fails, the chat stays in
text mode. Telegram recipients can restrict voice messages in **Settings → Privacy and Security → Voice Messages**;
if Telegram rejects delivery for that reason, the bot reports the restriction and sends text instead. Incoming
voice transcription is separate and uses `TRANSCRIBE_OPENAI_*`. Bot-to-bot replies are not synthesized. The
speech provider receives the reply text and delivery tags; no FFmpeg processing is required.

## Travel expert

`AGENT_TRAVEL_ENABLED=true` enables one travel coordinator in the multi-agent bot. It can delegate to
Tutu (hotels, flights, rail, buses and commuter trains) and Kiwi (flight search). The bundled deployment
example enables it; the library default is disabled. Access is limited to private chats in the rich credit tier
(`AGENT_KIBERNIKTO_RICH_CREDITS`).
The coordinator, Tutu and Kiwi models can be set independently with `AGENT_TRAVEL_MODEL_NAME`,
`AGENT_TRAVEL_TUTU_MODEL_NAME` and `AGENT_TRAVEL_KIWI_MODEL_NAME`; when unset, each uses the default agent model.
`AGENT_TRAVEL_TUTU_MCP_URL` and `AGENT_TRAVEL_KIWI_MCP_URL` override the endpoints. `AGENT_TRAVEL_MAX_TOOL_CALLS`
limits the coordinator and Tutu runs; `AGENT_TRAVEL_KIWI_MAX_TOOL_CALLS` limits the Kiwi run. `AGENT_TRAVEL_TUTU_MAX_CONCURRENCY`
(default `1`) caps concurrent Tutu runs across delegations and chats, and Tutu MCP tool calls execute sequentially. These are per-delegation
limits, not a global cap; child usage is forwarded to the parent. `AGENT_TRAVEL_TUTU_ENABLED`, `AGENT_TRAVEL_KIWI_ENABLED`
and `AGENT_TRAVEL_TRAVALA_ENABLED` (default `false`) opt each specialist in; with all three off the coordinator is not loaded. No API keys are required by the MCP endpoints.
The maximum model output defaults to 8192 tokens for each travel agent. Override the coordinator, Tutu,
and Kiwi independently with `AGENT_TRAVEL_MODEL_MAX_TOKENS`, `AGENT_TRAVEL_TUTU_MODEL_MAX_TOKENS`,
and `AGENT_TRAVEL_KIWI_MODEL_MAX_TOKENS`, respectively.

Travala (hotels, search only) is a third delegate: `AGENT_TRAVEL_TRAVALA_MODEL_NAME`, `AGENT_TRAVEL_TRAVALA_MODEL_MAX_TOKENS`,
`AGENT_TRAVEL_TRAVALA_MAX_TOOL_CALLS`, `AGENT_TRAVEL_TRAVALA_MCP_URL`. Authorize once locally in a browser with
`python main.py --travala-login` (requests read-only `mcp:read` scope) and copy the resulting
`$APP_STORAGE_FILESTORE_LOCATION/travala-oauth/tokens.json` to the server; the bot refreshes access tokens
automatically. Wallet and booking tools are not exposed.

Tutu passenger registration is excluded from the toolset; search and checkout-link generation do not book or
pay. Travelers complete checkout themselves. Search criteria go to the selected provider. Prices and
availability may change; inspect baggage and cancellation terms before purchasing.

## Business expert

Set `AGENT_BUSINESS_DADATA_TOKEN` to the DaData API key and secret key joined by a colon in the bot's
private runtime environment. Never commit the value or put it in the MCP URL. The agent is available only when
both keys are present and the token is well-formed; a malformed token disables it and emits a warning without
printing the token. `AGENT_BUSINESS_ENABLED` (default `false`) is an opt-in: set it to `true` to load the
agent; without it the token alone does nothing. Access is limited to private chats in the rich credit tier.
`AGENT_BUSINESS_MODEL_NAME` is optional,
and `AGENT_BUSINESS_MAX_TOOL_CALLS` defaults to 20. The official MCP provides company and entrepreneur lookup,
company lookup by domain/email, and address standardization. A subset of calls can incur DaData charges; check
https://dadata.ru/mcp/ and your account's tariff. Requests send the supplied business identifiers or addresses
to DaData. The MCP output is reference data, not a guarantee of a counterparty's reliability.
