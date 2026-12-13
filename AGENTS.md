# Kibernikto Project Rules

## Project Context
Kibernikto is a multi-agent AI framework with Telegram bot integration, built on pydantic-ai + aiogram v3.
- Package: `kibernikto` (PyPI, v2.0.0b1)
- Core: `build_kibernikto_agent()` — a plain `pydantic_ai.Agent` with `ConversationHistory` + `PersonaCapability`; file-backed by default, PostgreSQL/SQLite via `APP_STORAGE_DATA_BACKEND`
- Telegram: aiogram dispatcher with conversation handlers, middlewares, multimodal preprocessor
- Dependencies: `pydantic-ai`, `aiogram`, `logfire`, `pydantic-ai-harness`
- Config: global settings via `pydantic_settings.BaseSettings` (env vars: `APP_*`, `APP_STORAGE_*`, `AGENT_KIBERNIKTO_*`, `TG_*`, `TRANSCRIBE_*`); agent constructors retain dependency-injection arguments

## Coding Conventions

### Imports
- In __init__ files maximum same packes relative imports. No __all__ etc.
- `chat_id` is Telegram-only; `conversation_id` (`str`) on `agent.run` enables per-conversation history (via `ConversationHistory`) (when `history_storage` is not `None`), capability scoping (`CreditTier`, `chat_memory`) and mid-run steering; omit it and automatic history is skipped

### Model Providers
- `openrouter:foo/bar` and OpenAI-compatible gateways (`vsegpt:`, `routerai:`, `beget:`, `airub:`) — routed by `infer_kibernikto_model`
- New OpenAI-compatible gateway = one `OPENAI_COMPATIBLE_PROVIDERS` entry in `kibernikto/ai/agent/utils.py` (base URL, key env var, `image_api`)
- Everything else falls through to `pydantic_ai.infer_model`

### Configuration
- Most global settings are env-only — don't pass as constructor args

### Architecture Layers
```
CLI (kibernikto command / main.py)
  ├── kibernikto.telegram (aiogram dispatcher)
  │     ├── handlers/  conversation handlers (private, group, edited)
  │     ├── middleware/ (message: Peer → optional Service → Firewall → optional Subscription)
  │     │               (edited: Peer context → Firewall; error: optional Errors)
  │     ├── pre_processors/ (text, photo, voice, audio; PDF parsing is a stub)
  │     ├── payment/ (Telegram Stars)
  │     └── agent/telegram_app.py (TelegramApp: Bot + Dispatcher + polling)
  ├── kibernikto.ai.agent
  │     ├── core/kibernikto_agent.py (build_kibernikto_agent)
  │     ├── telegram/telegram_agent.py (build_telegram_agent)
  │     ├── telegram/telegram_capability.py (TelegramCapability)
  │     ├── addons/ (vkusvill, business, travel+tutu+kiwi+travala, herenow: config.py, _prompts.py, agent.py)
  │     │     vkusvill: (build_vkusvill_agent: MCPToolset over mcp.vkusvill.ru + shopping prompt;
  │     │              AGENT_VKUSVILL_* settings, anonymous or OAuth 2.0 + PKCE)
  │     └── utils.py (infer_kibernikto_model)
  └── kibernikto.storage
        ├── base.py (HistoryStorage contract; opt-in MemoryHistoryStorage)
        ├── factory.py + singletons.py (backend selection + lazy defaults)
        └── file/ + sql/ + s3/ (history/chat data: file or SQL; media: file or S3)
```

### Agent Patterns
- No agent superclass: compose `Agent(capabilities=[...])` or call `build_kibernikto_agent(...)`, then add tools
- Telegram: build the agent with `build_telegram_agent(...)` (or add `TelegramCapability` to any `Agent`), wrap it in `TelegramBridge(agent, pre_processor=..., capture_peer_media=...)` (`kibernikto/telegram/bridge.py`: process_message + reply_to) and run `TelegramApp.from_bridge(bridge)`; there is no agent subclass
- `agent.run` returns `AgentRunResult` — use `result.output` for text or structured output, not `result.data`
- VkusVill: `main.py --vkusvill` swaps the agent, the transport stays stock; tools come from `MCPToolset`
  (`kibernikto/ai/agent/addons/vkusvill/mcp.py`). There is no order tool upstream — the flow ends with a cart share link
- VkusVill as an expert (`AGENT_VKUSVILL_ENABLED=true`): `build_vkusvill_expert()` joins the delegation roster and
  `CreditGatedSubAgents` drops it per run unless the chat is private and in the rich credit tier (`AGENT_KIBERNIKTO_RICH_CREDITS`)
- here.now expert (`AGENT_HERENOW_ENABLED=true` + `AGENT_HERENOW_API_KEY`): `build_herenow_expert()` publishes static
  sites into the workspace from `AGENT_HERENOW_WORKSPACE`; the chat→site mapping is the provider's site label
  (`{label}.{workspace}.here.now`, label = Telegram username or `u<chat_id>`), so no local registry exists — see
  `kibernikto/ai/agent/addons/herenow/routing.py`. `delete_site` removes the site for good on an explicit request;
  here.now drops the label and versions with it, and the next publish mints a fresh site under the same label.
  `publish_site` runs a static gate first (closed `</html>`, viewport meta, balanced style/script, no placeholder text)
  and hands failures back to the model to rewrite; `read_site` returns the live `index.html` so edits patch the real page.
- Credits (`CreditTier`, `kibernikto/ai/agent/harness/credit_tier.py`): a successful run is billed by its tokens —
  one credit per `AGENT_KIBERNIKTO_TOKENS_PER_CREDIT` (default 5000), cache reads weighted by
  `AGENT_KIBERNIKTO_CACHE_TOKEN_WEIGHT` — and never below `RUN_EFFORT` + `SUBAGENT_EFFORT` per successful
  `delegate_task`. Harness `forward_usage` is on, so every expert's tokens land in the parent run's usage.

### Logging
- All logging through Logfire (`logfire.instrument_pydantic_ai()`)
- Prefer pydantic_ai patterns for new model calls (auto-traced)
- Env switches: `APP_LOG_CONSOLE=stdlib|logfire` (one merged console stream), `APP_LOG_PYDANTIC_LEVEL`, `APP_LOG_HTTP` (raw HTTP, not for prod)
- Tool-call arguments are already in Logfire spans (`gen_ai.tool.call.arguments`); console shows them with `LOGFIRE_CONSOLE_VERBOSE=true` — no agent wrapper needed

## Known Gotchas

- **Preprocessing**: `TelegramBridge` accepts a `pre_processor=` instance; its settings are module-level state, so don't mutate runtime settings
- **History window alignment**: `get_conversation` walks back from last N messages to find a `request` — it's intentional, don't "fix" it
- **Subscription period**: hard-coded 30 days in `payment_utils.py` (`DEFAULT_SUBSCRIPTION_PERIOD = 2592000`)
- **ServiceMiddleware debug policy**: the historical `or 1 == 1` forwarding shortcut was deliberate, not an invitation to harden it. Current source skips admin messages and no longer contains that expression; do not change or reintroduce forwarding behavior merely to reconcile old documentation.

## Skills Available
- `.agents/skills/kibernikto/SKILL.md` — source map, cross-module contracts and traps
- `.agents/skills/pydantic-ai-harness/SKILL.md` — CodeMode sandboxing
- `.agents/skills/building-pydantic-ai-agents/SKILL.md` — building pydantic-ai agents

## Python Style
Write code as an expert top level senior mega cto developer. Cold and effective pro. One line good comments!

Python Development (3.14+)

Core Philosophy

Stdlib and Mature Libraries First

Always prefer Python stdlib solutions
External deps only when stdlib insufficient
Prefer dataclasses over attrs, pathlib over os.path
Type Hints Everywhere (No Any)

Python 3.14 has lazy annotations by default
Use Protocol for structural typing (duck typing)
Avoid Any—use concrete types or generics
NEVER use typing.Optional. Use Type | None instead (e.g., str | None).
Protocol Over ABC

Protocol for implicit interface satisfaction
ABC only when runtime isinstance() needed
Protocols are more flexible and Pythonic
Flat Control Flow

Guard clauses with early returns
Pattern matching to flatten conditionals
Maximum 2 levels of nesting
Explicit Error Handling

Custom exception hierarchy for domain errors
Raise early, handle at boundaries
except ValueError | TypeError: (no parens)

## Build & Run
- Don't install packages yourself — ask first
- Read `pyproject.toml` for Python requirements, dependencies and the `kibernikto` entry point; use the existing virtual environment. No IDE configuration is required.
- From the repository root, check docs offline with `.venv/bin/python -B .agents/skills/kibernikto/scripts/check_docs.py`; add `--tests` to run unittest discovery in its isolated, network-blocked environment.
- Standard test command: `.venv/bin/python -B -m unittest discover -s tests -t .` in an already isolated test environment; prefer the helper above when live credentials or storage may be inherited.
- Authorized live run: `.venv/bin/python main.py` with configuration prepared before agent imports. Do not start polling without authorization or a second poller for an active bot token. Startup order lives in `kibernikto/cmd/__start.py`.
- On Windows, use the existing virtual environment's `Scripts/python.exe` instead of `.venv/bin/python`.