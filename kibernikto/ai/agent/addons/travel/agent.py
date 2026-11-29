"""Travel coordinator with isolated, search-only Kiwi and Tutu delegates."""

from collections.abc import Sequence

from pydantic_ai.capabilities import AgentCapability
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits
from pydantic_ai_harness.sub_agents import SubAgent

from kibernikto.ai.agent.addons.travel.kiwi.agent import build_kiwi_expert
from kibernikto.ai.agent.addons.travel.kiwi.config import KIWI_SETTINGS
from kibernikto.ai.agent.addons.travel.travala.agent import build_travala_expert
from kibernikto.ai.agent.addons.travel.travala.config import TRAVALA_SETTINGS
from kibernikto.ai.agent.addons.travel.tutu.agent import build_tutu_expert
from kibernikto.ai.agent.addons.travel.tutu.config import TUTU_SETTINGS
from kibernikto.ai.agent.core.kibernikto_agent import build_kibernikto_agent, default_model_settings
from kibernikto.ai.agent.harness.delegation import KiberniktoSubAgents, resolve_expert_model
from kibernikto.ai.agent.harness.expert_memory import expert_memory
from kibernikto.ai.agent.telegram.deps import TelegramDeps

from ._prompts import TRAVEL_INSTRUCTIONS, TRAVEL_MEMORY_GUIDANCE, TRAVEL_MEMORY_HEADING
from .config import TRAVEL_SETTINGS, TravelSettings

TRAVEL_EXPERT_NAME = 'travel'
# Coordinator only dispatches to tutu/kiwi/travala; keep its tool-call ceiling tight.
COORDINATOR_MAX_TOOL_CALLS = 8


def _enabled_specialists() -> list[SubAgent]:
    """Specialists whose own ENABLED switch is on; tutu first (default for flights)."""
    candidates = ((TUTU_SETTINGS, build_tutu_expert), (KIWI_SETTINGS, build_kiwi_expert),
                  (TRAVALA_SETTINGS, build_travala_expert))
    return [build() for specialist_settings, build in candidates if specialist_settings.ENABLED]


def build_travel_expert(*, settings: TravelSettings = TRAVEL_SETTINGS, model: Model | None = None,
                        experts: list[SubAgent] | None = None,
                        shared_capabilities: Sequence[AgentCapability[TelegramDeps]] = ()) -> SubAgent:
    """Build the coordinator; its isolated delegates share the caller's deps and usage."""
    children = experts if experts is not None else _enabled_specialists()
    roster = KiberniktoSubAgents(agents=children, agent_folders=None, contain_errors=True,
                                shared_capabilities=shared_capabilities)
    agent = build_kibernikto_agent(
        model=resolve_expert_model(model, settings.MODEL_NAME), deps_type=TelegramDeps, name=TRAVEL_EXPERT_NAME,
        persona=False, history_storage=None, instructions=TRAVEL_INSTRUCTIONS, capabilities=[
            roster, expert_memory(TRAVEL_EXPERT_NAME, heading=TRAVEL_MEMORY_HEADING, guidance=TRAVEL_MEMORY_GUIDANCE),
        ],
        metadata={'reaction': '👀'},
        model_settings={**default_model_settings(), 'max_tokens': settings.MODEL_MAX_TOKENS},
    )
    return SubAgent(agent, name=TRAVEL_EXPERT_NAME,
                    description=(
                        'Live travel search: flights, stays (hotels, apartments, houses), trains, buses and commuter trains via Tutu, Kiwi and Travala. '
                        'Only searches offers and schedules, not for general advice on cities, visas and weather.'
                    ),
                    usage_limits=UsageLimits(tool_calls_limit=min(settings.MAX_TOOL_CALLS, COORDINATOR_MAX_TOOL_CALLS)))
