"""Multi-agent Kibernikto for Telegram — credit-tiered parent delegating to experts via delegate_task."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from pydantic_ai import Agent, ModelSettings
from pydantic_ai_harness.sub_agents import SubAgent

from kibernikto.ai.agent.core.config import AGENT_KIBERNIKTO_SETTINGS
from kibernikto.ai.agent.harness.background import BackgroundDelegation
from kibernikto.ai.agent.harness.conversation_memory import ConversationMemory
from kibernikto.ai.agent.harness.credit_tier import CreditTier
from kibernikto.ai.agent.harness.delegation import KiberniktoSubAgents
from kibernikto.ai.agent.harness.image_agent import image_agent
from kibernikto.ai.agent.harness.web import web_layout
from kibernikto.ai.agent.utils import build_kibernikto_model, infer_kibernikto_model
from kibernikto.storage.factory import get_history_storage

from .agent_reaction import AgentReaction
from .deps import TelegramDeps
from .telegram_agent import build_telegram_agent

if TYPE_CHECKING:
    from .peer_agent import TelegramPeerAgent

logger = logging.getLogger(__name__)

# Default experts. report_agent (needs VSEGPT_API_KEY) and scheduler_agent (no daemon) are opt-in:
# importing them builds their models, so they must never load as a side effect of this module.
_EXPERT_AGENTS = [image_agent]


def build_multi_agent() -> Agent[TelegramDeps]:
    """Build the credit-tiered parent with all experts wired via SubAgents delegation."""
    return _build_parent([])


def build_multi_agent_with_tg_peers(
        peers: list[TelegramPeerAgent],
) -> Agent[TelegramDeps]:
    """Build local experts plus explicitly supplied Telegram peers.

    No remote tokens, polling or network requests are needed at construction.
    Wrap the result in TelegramBridge and pass it to TelegramApp.from_bridge.
    Correlated answers are admitted automatically; no duplicate env allowlist.
    """
    # No timeout_seconds: the peer owns its deadline; an equal outer one races it and cancels mid-reply.
    return _build_parent([SubAgent(peer) for peer in peers])


def _build_parent(delegates: list[SubAgent]) -> Agent[TelegramDeps]:
    """Credit-tiered parent; the constructor model serves non-billable (peer envelope) runs."""
    name = AGENT_KIBERNIKTO_SETTINGS.NAME
    if image_agent.model is None:
        image_agent.model = infer_kibernikto_model(AGENT_KIBERNIKTO_SETTINGS.POOR_MODEL)
    web_capabilities, web_experts = web_layout()
    experts = [*(SubAgent(agent) for agent in _EXPERT_AGENTS), *web_experts, *delegates]
    gated_names: list[str] = []
    roster: KiberniktoSubAgents
    # Optional experts are loaded only when enabled.
    from kibernikto.ai.agent.addons.business.config import BUSINESS_SETTINGS
    from kibernikto.ai.agent.addons.herenow.config import HERENOW_SETTINGS
    from kibernikto.ai.agent.addons.samokat.config import SAMOKAT_SETTINGS
    from kibernikto.ai.agent.addons.travel.config import TRAVEL_SETTINGS
    from kibernikto.ai.agent.addons.vkusvill.config import VKUSVILL_SETTINGS

    if BUSINESS_SETTINGS.ENABLED and BUSINESS_SETTINGS.DADATA_TOKEN is not None and not BUSINESS_SETTINGS.configured:
        logger.warning('Invalid AGENT_BUSINESS_DADATA_TOKEN; business expert is disabled')

    if (SAMOKAT_SETTINGS.ENABLED or VKUSVILL_SETTINGS.ENABLED or TRAVEL_SETTINGS.active or BUSINESS_SETTINGS.active
            or HERENOW_SETTINGS.active):
        from kibernikto.ai.agent.harness.delegation import CreditGatedSubAgents

        reaction = AgentReaction()
        if SAMOKAT_SETTINGS.ENABLED:
            from kibernikto.ai.agent.addons.samokat.agent import build_samokat_expert

            experts.append(build_samokat_expert())
            gated_names.append('samokat')
        if VKUSVILL_SETTINGS.ENABLED:
            from kibernikto.ai.agent.addons.vkusvill.agent import build_vkusvill_expert

            experts.append(build_vkusvill_expert())
            gated_names.append('vkusvill')
        if TRAVEL_SETTINGS.active:
            from kibernikto.ai.agent.addons.travel.agent import build_travel_expert

            experts.append(build_travel_expert(shared_capabilities=[reaction]))
            gated_names.append('travel')
        if BUSINESS_SETTINGS.active:
            from kibernikto.ai.agent.addons.business.agent import build_business_expert

            experts.append(build_business_expert())
            gated_names.append('business')
        if HERENOW_SETTINGS.active:
            from kibernikto.ai.agent.addons.herenow.agent import build_herenow_expert

            experts.append(build_herenow_expert())
            gated_names.append('herenow')
        roster = CreditGatedSubAgents(
            agents=experts,
            agent_folders=None,
            contain_errors=True,
            shared_capabilities=[reaction],
            gated_names=tuple(gated_names),
        )
    else:
        roster = KiberniktoSubAgents(
            agents=experts,
            agent_folders=None,
            contain_errors=True,
            shared_capabilities=[AgentReaction()],
        )
    return build_telegram_agent(
        model=build_kibernikto_model(AGENT_KIBERNIKTO_SETTINGS.MODEL_NAME, AGENT_KIBERNIKTO_SETTINGS.FALLBACK_MODELS),
        model_settings=_common_model_settings(),
        name=name,
        reaction=AGENT_KIBERNIKTO_SETTINGS.REACTION,
        history_storage=get_history_storage(name),
        # Memory/recall live on the parent: no extra LLM hop per remembered fact.
        capabilities=[
            CreditTier(), ConversationMemory(name), *web_capabilities, roster,
            BackgroundDelegation(),
        ],
    )


def _common_model_settings() -> ModelSettings:
    return ModelSettings(
        max_tokens=AGENT_KIBERNIKTO_SETTINGS.MODEL_MAX_TOKENS,
        temperature=AGENT_KIBERNIKTO_SETTINGS.MODEL_TEMPERATURE,
        parallel_tool_calls=AGENT_KIBERNIKTO_SETTINGS.MODEL_PARALLEL_TOOL_CALLS,
    )
