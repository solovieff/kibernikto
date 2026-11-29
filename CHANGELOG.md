# Changelog

## Unreleased

### Changed
- Upgraded `pydantic-ai`/`pydantic-ai-slim` to 2.77 and `pydantic-ai-harness` to 0.77, which renamed `subagents` → `sub_agents`, `FileStore` → `FileMemoryStore`, `LocalFileStore` → `LocalFileOverflowStore` and `InMemoryStore` → `InMemoryMemoryStore`. Memory snapshots are now recognised by dict metadata (`origin`) when sanitising history, and the anonymous-run guard uses the new `get_default_conversation_id` hook.

### Fixed
- `BackgroundDelegation` no longer keeps the deps (and their attachment binaries) of every conversation's last run forever: the entry is dropped once the run ended and none of its tasks is still running or being delivered.

### Added
- Inbound peer text carries provenance: a bot's message reaches the model as a `TextContent` framed `<peer_message sender=... id=...>` with the harness `PeerMessage` metadata (`origin = pydantic-ai-harness.peers.message.v1`), so peer words are never indistinguishable from the user's own prompt and third-party bots read like harness `Peers`.
- Peer sends are deduplicated per delegation: `TelegramPeerAgent` passes a key (delegating run id + digest of peer and prompt) and `PeerHub.request` joins a live duplicate, replays a finished answer, and never caches a failure — a retried `delegate_task` no longer sends the same Telegram message twice.
- `AGENT_KIBERNIKTO_BACKGROUND_MAX` (default 3, `0` = no limit): a chat with that many delegations already in the background gets further `delegate_task` calls refused with "wait for the reports" (the tool is skipped, not retried), and a slow foreground task stays in the foreground.
- Background delegation (`BackgroundDelegation`, `AGENT_KIBERNIKTO_BACKGROUND_AFTER`, default 20 s, `0` disables): a top-level `delegate_task` still running after the threshold moves to the background, the parent answers the user with an acceptance note, and the finished report starts a new run in the same chat (`TelegramBridge._deliver_report`). Inert outside `TelegramApp`; tasks are lost on restart.
- `AgentReaction.tool_reactions` (default: a pool of Telegram-allowed emojis): each tool call of a delegate (the root keeps its own emoji) sets a random emoji from the pool, never repeating the current one, so the reaction visibly changes while the expert works; an empty tuple disables it.
- `AgentReaction.reaction_interval` (default 5 s, `0` disables; `background_interval`, default 30 s, applies while a delegation of the run works in the background): one run-wide throttle inside `AgentReaction._set`, shared by every reaction source (agent start, root and delegate tool calls) across the whole agent tree, so bursts and parallel calls send a single `setMessageReaction`.
- `APP_REACTIONS_ENABLED` (default `true`): master switch for every Telegram reaction (agent emojis, tool-call emojis, steered ✍). `AgentReaction(enabled=...)` overrides it per instance.
- `AgentReaction.react(ctx, deps, emoji)` is the single entry point that sets the reaction.
- `AgentReaction` sends reactions fire-and-forget (tasks tracked in `deps.extra`): the agent no longer waits for Telegram.
- Every expert now has an `ENABLED` switch: `AGENT_TRAVEL_KIWI_ENABLED`, `AGENT_TRAVEL_TRAVALA_ENABLED`, `AGENT_TRAVEL_TUTU_ENABLED`
  (default `false`, each must be enabled explicitly to join the travel roster; the coordinator turns off when none is left).
- `AGENT_BUSINESS_ENABLED` (default `false`) must be `true` to load the business expert; the DaData token alone no longer enables it.
- Travala accommodation search expert (`travel/travala`) under the travel coordinator: anonymous read-only access to
  `travel-mcp.travala.com` (client registered once and cached under `FILESTORE/travala-oauth`, `client_credentials`
  token renewed automatically); only `travala_search_hotel` and `travala_search_package` are exposed, wallet and
  booking tools stay hidden. Env: `AGENT_TRAVEL_TRAVALA_*`.
  The expert builds `travala.com/hotel/<slug>-<id>?check_in&check_out&hotel_id&r1` links itself (search results carry none).
- Optional Telegram voice replies: `/toggle_voice` stores each chat's text/audio mode (legacy
  chats default to text). Audio mode uses an OpenAI-compatible TTS service and falls back to
  text when synthesis or delivery fails. See [voice configuration](deploy/README.md#voice-replies).
  Speech input is stripped of code blocks, URLs and Markdown markers, split on sentence
  boundaries, synthesized concurrently, and shows the "recording voice" chat action.

### Changed
- Travel coordinator, Tutu, Kiwi and Travala prompts are now in English (replies still follow the user's language).

### Breaking
- `KiberniktoAgent` is gone: `build_kibernikto_agent()` returns a plain `pydantic_ai.Agent`
  with `ConversationHistory` (history + mid-run steering) and `PersonaCapability`.
  A steered run returns an empty result; check it with `is_steered(result)`.
- `TelegramAgent` is gone: `build_telegram_agent()` returns a plain `Agent[TelegramDeps]` with
  `TelegramCapability`; Telegram I/O lives in `TelegramBridge(agent)`; run with
  `TelegramApp.from_bridge(bridge)`. `get/set_telegram_agent` → `get/set_telegram_bridge`.
- Agent reaction emoji is `Agent(metadata={"reaction": "👀"})`, not an attribute.

### Changed
- Logging knobs: `APP_LOG_CONSOLE=stdlib|logfire` (merge records and spans into one Logfire console), `APP_LOG_PYDANTIC_LEVEL` (stdlib level of `pydantic_ai`), `APP_LOG_HTTP` (raw provider HTTP spans).
- App integrations moved to `kibernikto.ai.agent.addons.{vkusvill,business,travel}` (`tutu` and `kiwi` live in `travel/tutu` and `travel/kiwi`, each with its own `config.py` + `_prompts.py` + `agent.py`; `AGENT_TRAVEL_TUTU_*` env names unchanged); each package is `config.py` + `_prompts.py` + `agent.py` (`expert.py` merged into `agent.py`, `vkusvill/prompts.py` → `_prompts.py`).
- `AGENT_KIBERNIKTO_RUN_EFFORT` (default 1, `0` = free) sets the credits charged per successful main-agent run; `CreditTier.effort` defaults to it. Chats in voice (`audio`) mode pay it twice.
- Sub-agent delegation is billed: every successful `delegate_task` call costs `AGENT_KIBERNIKTO_SUBAGENT_EFFORT`
  credits (default 1, `0` = free) on top of the run's own cost; failed calls and non-billable runs are free.
- `/pay [stars]` works in groups: the invoice is issued in the group and the paid credits go to the group balance.
- `business` and `travel` experts keep a per-chat notebook like VkusVill (stock `Memory` via `harness/expert_memory.py`,
  namespace = Telegram chat id, not the delegated task id); `/reset` wipes it with the chat.

## 2.0.0b1 — first 2.x beta

Complete rewrite on [pydantic-ai](https://ai.pydantic.dev) + aiogram 3. Not API-compatible with 1.x:
the old executors, `kibernikto.bots`, `kibernikto.interactors` and plugins are gone. The Telegram
bot entry point (`kibernikto --env_file_path=...`) is unchanged.

### Highlights

- `KiberniktoAgent` (a `pydantic_ai.Agent`) with per-chat history; `--multi-agent` builds a
  credit-tiered parent (`CreditTier` capability) with per-chat memory (harness `Memory` +
  `ConversationSearch`), web research (Exa when `EXA_API_KEY` is set, else the harness
  `Researcher`; or a tool-less delegate on a search-native model via `AGENT_KIBERNIKTO_WEB_MODEL_NAME`)
  and an image expert. Experts run without the persona.
- Harness capabilities are transport-free: `kibernikto.ai.agent.harness` (`CreditTier`, `chat_memory`,
  delegation, web) keys on `KiberniktoDeps.chat_id` / `billable` / `chat_info` / `timezone`, so they work
  on a plain `KiberniktoAgent`. The Telegram multi-agent assembly is `kibernikto.ai.agent.telegram.multi_agent`
  (`build_multi_agent`, `build_multi_agent_with_tg_peers`).
- Persona: `WHO_AM_I` / `{NAME}-instructions.txt` may be a Handlebars template
  (`{{name}}`, `{{traits.x}}`; `AGENT_KIBERNIKTO_PERSONA_NAME`, `AGENT_KIBERNIKTO_PERSONA_TRAITS`).
  An unknown `{{field}}` fails at startup: escape literal braces as `\{{`, or set
  `AGENT_KIBERNIKTO_PERSONA_TEMPLATE=false` to treat the persona as plain text.
- `/reset`: erases a chat's history and the bot's notes after confirmation (credits stay);
  in groups only admins can do it.
- Agent reactions: `KiberniktoAgent(reaction=emoji)` + `AgentReaction` mark the user's message —
  delegates on start (`image-agent` ✍, `web-agent` 👨‍💻, peers 🤝), the parent (`AGENT_KIBERNIKTO_REACTION`,
  default 👀) only on its own tool calls. Plain chatter gets none.
- Bot menu: commands are published via `set_my_commands` on startup; `/help` renders the same list.
- Telegram peer sub-agents: other Telegram bots as delegated experts, text or multimodal.
- Storage: history/chat data/memory in files, SQLite or PostgreSQL; media in files or S3.
- Public image hosting: `imgbb` (default) or **`s3`** with a public base URL.
- Telegram Stars: subscription checks plus `/pay [stars]` top-ups (1 ⭐ = 1 credit) and
  `/balance`; admins adjust balances with `/pay ±N tg_id`, `/balance tg_id`.
- Model HTTP errors become user-facing messages; reports go to the service group.
- Logging: one formatted console line per record, everything (including third-party
  warnings) exported to Logfire when `LOGFIRE_TOKEN` is set; agent spans in the console.
- Docker image (`python:3.14-slim`, non-root, state in `/data`) and a deployment runbook.

### Migrating from 1.10.x

Start from [`deploy/tg_bots/kibernikto/kibernikto.env`](deploy/tg_bots/kibernikto/kibernikto.env).

| 1.x | 2.0 |
|---|---|
| `OPENAI_API_KEY`, `OPENAI_BASE_URL` | provider key for the model prefix, e.g. `OPENROUTER_API_KEY` |
| `OPENAI_API_MODEL` | `AGENT_KIBERNIKTO_MODEL_NAME=openrouter:vendor/model` |
| `OPENAI_MAX_TOKENS`, `OPENAI_TEMPERATURE` | `AGENT_KIBERNIKTO_MODEL_MAX_TOKENS`, `AGENT_KIBERNIKTO_MODEL_TEMPERATURE` |
| `OPENAI_MAX_MESSAGES` | `AGENT_KIBERNIKTO_HISTORY_SIZE` (model messages) |
| `OPENAI_WHO_AM_I` | `AGENT_KIBERNIKTO_WHO_AM_I` or `{FILESTORE}/{NAME}-instructions.txt` |
| `VOICE_OPENAI_API_KEY`, `VOICE_OPENAI_API_MODEL`, `VOICE_OPENAI_API_BASE_URL` | `TRANSCRIBE_OPENAI_API_KEY`, `TRANSCRIBE_OPENAI_API_MODEL`, `TRANSCRIBE_OPENAI_API_BASE_URL` |
| `TG_STICKER_LIST` | `TG_STICKER_IDS` |
| `TG_FILES_LOCATION`, `VOICE_FILE_LOCATION` | `APP_STORAGE_FILESTORE_LOCATION` |
| `IMGBB_API_KEY` | `IMAGE_STORAGE_API_KEY` |

1.x chat history is not migrated; conversations start fresh.

### Known limitations

- PDF/document parsing is a stub; documents produce an explanatory marker.
- Peer sub-agent waits are in-memory; restarts drop in-flight remote calls.
- Stars billing has no durable ledger or charge-id dedup; a redelivered payment update may credit twice.
- Requires Python 3.14+.
- One poller per bot token; no built-in health endpoint.
