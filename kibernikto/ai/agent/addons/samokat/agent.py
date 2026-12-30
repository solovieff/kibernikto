"""Read-only Samokat expert. Construction never registers it with a parent."""
from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits
from pydantic_ai_harness.sub_agents import SubAgent

from kibernikto.ai.agent.core.kibernikto_agent import build_kibernikto_agent
from kibernikto.ai.agent.harness.delegation import resolve_expert_model
from kibernikto.ai.agent.telegram.deps import TelegramDeps
from kibernikto.oauth import OAuthFlow

from ..oauth_mcp import oauth_capability
from .config import SAMOKAT_SETTINGS
from .oauth import SAMOKAT

CATALOG_TOOLS = frozenset({
    'showcase_resolve_showcase', 'showcase_search_products', 'showcase_get_category',
    'showcase_get_product', 'showcase_get_products',
})


def build_samokat_expert_agent(flow: OAuthFlow | None = None, *, model: Model | None = None) -> Agent[TelegramDeps]:
    return build_kibernikto_agent(
        name=SAMOKAT.name, deps_type=TelegramDeps, persona=False,
        model=resolve_expert_model(model, SAMOKAT_SETTINGS.MODEL_NAME),
        instructions=(
            'Search the Samokat catalog for the current storefront. Report relevant products, sizes, prices '
            'and availability in the user’s language using only tool results. Never invent stock or prices. '
            'Do not return addresses, payment details or account identifiers. No cart changes or orders. '
            'Load samokat for catalog requests. Report login or service status to the caller; never invent links.'
        ),
        capabilities=[oauth_capability(SAMOKAT, flow=flow, allowed=CATALOG_TOOLS)],
    )


def build_samokat_expert(flow: OAuthFlow | None = None, *, model: Model | None = None) -> SubAgent:
    return SubAgent(
        build_samokat_expert_agent(flow, model=model), name=SAMOKAT.name,
        description='Search Samokat products, prices and availability. Read-only; relay the reported connection status.',
        usage_limits=UsageLimits(tool_calls_limit=12),
    )
