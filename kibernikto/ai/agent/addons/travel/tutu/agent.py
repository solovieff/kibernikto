"""Search-only Tutu expert for the travel coordinator."""

from datetime import datetime, timezone

from pydantic_ai import ModelRetry
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models import Model
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.usage import UsageLimits
from pydantic_ai_harness.sub_agents import SubAgent

from kibernikto.ai.agent.core.kibernikto_agent import build_kibernikto_agent, default_model_settings
from kibernikto.ai.agent.harness.delegation import allow_tools, resolve_expert_model, sequential_tools
from kibernikto.ai.agent.telegram.deps import TelegramDeps

from ._prompts import TUTU_DESCRIPTION, TUTU_INSTRUCTIONS
from .config import TUTU_SETTINGS, TutuSettings

TUTU_ALLOWED_TOOLS = frozenset({
    'search_hotels', 'search_avia', 'search_rail', 'search_bus', 'search_etrain', 'search_multitransport',
    'get_offer_details', 'get_rail_seatmap', 'get_avia_instructions', 'get_rail_instructions',
    'get_bus_instructions', 'get_etrain_instructions', 'get_hotels_instructions',
    'get_multitransport_instructions', 'create_checkout_link', 'fetch_resource',
})


def elapsed_minutes(departure: str, arrival: str) -> int:
    """Minutes between ISO-8601 timestamps with explicit time zones, including connections."""
    try:
        start = datetime.fromisoformat(departure)
        end = datetime.fromisoformat(arrival)
    except ValueError as exc:
        raise ModelRetry('Use ISO-8601 timestamps with UTC offsets') from exc
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ModelRetry('Both timestamps must include a UTC offset')
    seconds = (end.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds()
    if seconds < 0:
        raise ModelRetry('Arrival cannot precede departure')
    return int(seconds // 60)


def tutu_toolset(toolset: AbstractToolset) -> AbstractToolset:
    """Allow explicitly reviewed read-only tools and URL generation, running one MCP call at a time."""
    return sequential_tools(allow_tools(toolset, TUTU_ALLOWED_TOOLS))


def build_tutu_expert(*, settings: TutuSettings = TUTU_SETTINGS, model: Model | None = None,
                      toolset: AbstractToolset | None = None) -> SubAgent:
    """Build a Tutu delegate without network access until a run."""
    remote = toolset if toolset is not None else MCPToolset(settings.MCP_URL)
    agent = build_kibernikto_agent(
        model=resolve_expert_model(model, settings.MODEL_NAME), deps_type=TelegramDeps, name='tutu',
        persona=False, history_storage=None, instructions=TUTU_INSTRUCTIONS, metadata={'reaction': '🤓'},
        model_settings={**default_model_settings(), 'max_tokens': settings.MODEL_MAX_TOKENS},
        toolsets=[tutu_toolset(remote), FunctionToolset([elapsed_minutes])],
        max_concurrency=settings.MAX_CONCURRENCY,
    )
    return SubAgent(agent, name='tutu', description=TUTU_DESCRIPTION,
                    usage_limits=UsageLimits(tool_calls_limit=settings.MAX_TOOL_CALLS))
