"""Travel routing, access control, MCP safety and timezone-aware durations."""
import asyncio
import importlib
import importlib.util
import os
import unittest
from unittest.mock import patch

os.environ['OPENROUTER_API_KEY'] = 'test-not-a-real-key'
os.environ['AGENT_KIBERNIKTO_MODEL_NAME'] = 'openrouter:test/offline'
os.environ['AGENT_KIBERNIKTO_IMAGE_MODEL_NAME'] = ''
os.environ['APP_STORAGE_DATA_BACKEND'] = 'file'
os.environ['APP_STORAGE_MEDIA_BACKEND'] = 'file'

from pydantic_ai import FunctionToolset, ModelResponse, RunContext, RunUsage, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.exceptions import ModelRetry

from kibernikto.ai.agent.core.config import AGENT_KIBERNIKTO_SETTINGS
from kibernikto.ai.agent.harness.delegation import CreditGatedSubAgents
from kibernikto.ai.agent.telegram.deps import TelegramDeps
from kibernikto.ai.agent.telegram.multi_agent import build_multi_agent
from kibernikto.ai.agent.addons.vkusvill.config import VKUSVILL_SETTINGS
from kibernikto.storage.base import MemoryHistoryStorage
from kibernikto.storage.models import ConversationInfo


def travel_module():
    spec = importlib.util.find_spec('kibernikto.ai.agent.addons.travel')
    if spec is None:
        raise AssertionError('travel expert package is missing')
    return importlib.import_module('kibernikto.ai.agent.addons.travel.agent')


def tutu_module():
    return importlib.import_module('kibernikto.ai.agent.addons.travel.tutu.agent')


class TravelTests(unittest.IsolatedAsyncioTestCase):
    def context(self, credits, personal):
        return RunContext(deps=TelegramDeps(is_personal=personal, chat_info=ConversationInfo(credits=credits)),
                          model=TestModel(), usage=RunUsage(), conversation_id='42')

    async def test_travel_and_tutu_have_configurable_larger_output(self):
        travel, tutu_agent = travel_module(), tutu_module()
        config = importlib.import_module('kibernikto.ai.agent.addons.travel.config')
        tutu_config = importlib.import_module('kibernikto.ai.agent.addons.travel.tutu.config')
        settings, tutu_settings = config.TravelSettings(_env_file=None), tutu_config.TutuSettings(_env_file=None)
        self.assertEqual(settings.MODEL_MAX_TOKENS, 8192)
        coordinator = travel.build_travel_expert(settings=settings, model=TestModel(), experts=[]).agent
        tutu = tutu_agent.build_tutu_expert(settings=tutu_settings, model=TestModel(), toolset=FunctionToolset()).agent
        self.assertEqual(coordinator.model_settings['max_tokens'], 8192)
        self.assertEqual(tutu.model_settings['max_tokens'], 8192)
        with patch.dict(os.environ, {'AGENT_TRAVEL_TUTU_MODEL_MAX_TOKENS': '32768'}, clear=False):
            configured = tutu_config.TutuSettings(_env_file=None)
            tutu = tutu_agent.build_tutu_expert(settings=configured, model=TestModel(), toolset=FunctionToolset()).agent
            coordinator = travel.build_travel_expert(settings=settings, model=TestModel(), experts=[]).agent
            self.assertEqual(tutu.model_settings['max_tokens'], 32768)
            self.assertEqual(coordinator.model_settings['max_tokens'], 8192)
        with patch.dict(os.environ, {'AGENT_TRAVEL_MODEL_MAX_TOKENS': '12000'}, clear=False):
            configured = config.TravelSettings(_env_file=None)
            tutu = tutu_agent.build_tutu_expert(settings=tutu_settings, model=TestModel(), toolset=FunctionToolset()).agent
            coordinator = travel.build_travel_expert(settings=configured, model=TestModel(), experts=[]).agent
            self.assertEqual(tutu.model_settings['max_tokens'], 8192)
            self.assertEqual(coordinator.model_settings['max_tokens'], 12000)

    async def test_tutu_tool_call_limit_follows_travel_knob_unless_overridden(self):
        tutu_config = importlib.import_module('kibernikto.ai.agent.addons.travel.tutu.config')
        with patch.dict(os.environ, {'AGENT_TRAVEL_MAX_TOOL_CALLS': '7'}, clear=False):
            self.assertEqual(tutu_config.TutuSettings(_env_file=None).MAX_TOOL_CALLS, 7)
            with patch.dict(os.environ, {'AGENT_TRAVEL_TUTU_MAX_TOOL_CALLS': '9'}, clear=False):
                self.assertEqual(tutu_config.TutuSettings(_env_file=None).MAX_TOOL_CALLS, 9)

    async def test_model_requests_receive_configured_output_limits(self):
        travel, tutu_agent = travel_module(), tutu_module()
        from kibernikto.ai.agent.addons.travel.kiwi.agent import build_kiwi_expert
        seen = []
        def model(messages, info):
            seen.append(info.model_settings['max_tokens'])
            return ModelResponse(parts=[TextPart('ok')])
        fn = FunctionModel(model)
        agents = [travel.build_travel_expert(model=fn, experts=[]).agent,
                  tutu_agent.build_tutu_expert(model=fn, toolset=FunctionToolset()).agent,
                  build_kiwi_expert(model=fn, toolset=FunctionToolset()).agent]
        for agent in agents:
            await agent.run('hello', deps=TelegramDeps())
        self.assertEqual(seen, [8192, 8192, 8192])

    async def test_tutu_override_reaches_model_without_changing_coordinator(self):
        travel, tutu_agent = travel_module(), tutu_module()
        config = importlib.import_module('kibernikto.ai.agent.addons.travel.config')
        tutu_config = importlib.import_module('kibernikto.ai.agent.addons.travel.tutu.config')
        settings = config.TravelSettings(_env_file=None)
        tutu_settings = tutu_config.TutuSettings(_env_file=None, MODEL_MAX_TOKENS=32768)
        seen = []
        def model(messages, info):
            seen.append(info.model_settings['max_tokens'])
            return ModelResponse(parts=[TextPart('ok')])
        fn = FunctionModel(model)
        coordinator = travel.build_travel_expert(settings=settings, model=fn, experts=[]).agent
        tutu = tutu_agent.build_tutu_expert(settings=tutu_settings, model=fn, toolset=FunctionToolset()).agent
        await coordinator.run('hello', deps=TelegramDeps())
        await tutu.run('hello', deps=TelegramDeps())
        self.assertEqual(seen, [8192, 32768])

    async def test_tutu_allowlist_excludes_personal_data_and_unknown_tools(self):
        tutu_agent = tutu_module()
        server = FunctionToolset()
        for name in ('search_avia', 'search_hotels', 'get_offer_details', 'create_checkout_link',
                     'register_checkout_passengers', 'future_write_tool'):
            def tool():
                return 'ok'
            server.add_function(tool, name=name)
        filtered = tutu_agent.tutu_toolset(server)
        ctx = self.context(3000, True)
        async with filtered:
            tools = await filtered.get_tools(ctx)
        self.assertEqual(set(tools), {'search_avia', 'search_hotels', 'get_offer_details', 'create_checkout_link'})

        def force_forbidden(messages, info):
            if any((p.part_kind == 'retry-prompt' or getattr(p, 'outcome', None) == 'retried') for m in messages for p in m.parts):
                return ModelResponse(parts=[TextPart('not allowed')])
            return ModelResponse(parts=[ToolCallPart('register_checkout_passengers', {})])

        agent = tutu_agent.build_tutu_expert(model=FunctionModel(force_forbidden), toolset=server).agent
        result = await agent.run('register a passport', deps=TelegramDeps())
        self.assertEqual(result.output, 'not allowed')

    async def test_elapsed_time_includes_layover_and_timezone(self):
        tutu_agent = tutu_module()
        self.assertEqual(tutu_agent.elapsed_minutes('2027-01-27T21:15:00+03:00',
                                               '2027-01-28T18:50:00+07:00'), 1055)
        self.assertEqual(tutu_agent.elapsed_minutes('2027-01-28T08:10:00+08:00',
                                               '2027-01-28T13:25:00+08:00'), 315)
        with self.assertRaises(ModelRetry):
            tutu_agent.elapsed_minutes('2027-01-27T21:15:00', '2027-01-28T18:50:00+07:00')
        with self.assertRaises(ModelRetry):
            tutu_agent.elapsed_minutes('2027-01-28T18:50:00+07:00', '2027-01-27T21:15:00+03:00')
        with self.assertRaises(ModelRetry):
            tutu_agent.elapsed_minutes('invalid', '2027-01-28T18:50:00+07:00')

    async def test_duration_tool_retries_bad_input_then_returns_real_result(self):
        tutu_agent = tutu_module()
        def model(messages, info):
            parts = [p for m in messages for p in m.parts]
            if any(isinstance(p, ToolReturnPart) and p.tool_name == 'elapsed_minutes' and p.outcome == 'success' for p in parts):
                return ModelResponse(parts=[TextPart('duration calculated')])
            if any((p.part_kind == 'retry-prompt' or getattr(p, 'outcome', None) == 'retried') for p in parts):
                args = {'departure': '2027-01-27T21:15:00+03:00', 'arrival': '2027-01-28T18:50:00+07:00'}
            else:
                args = {'departure': '2027-01-27T21:15:00', 'arrival': '2027-01-28T18:50:00+07:00'}
            return ModelResponse(parts=[ToolCallPart('elapsed_minutes', args)])
        agent = tutu_agent.build_tutu_expert(model=FunctionModel(model), toolset=FunctionToolset()).agent
        result = await agent.run('calculate total travel time', deps=TelegramDeps())
        results = [p.content for m in result.all_messages() for p in m.parts
                   if isinstance(p, ToolReturnPart) and p.tool_name == 'elapsed_minutes' and p.outcome == 'success']
        self.assertEqual(results, [1055])

    async def test_tutu_instruction_requires_timezone_calculation_and_honest_freshness(self):
        from kibernikto.ai.agent.addons.travel.tutu._prompts import TUTU_INSTRUCTIONS
        text = TUTU_INSTRUCTIONS.lower()
        self.assertIn('elapsed_minutes', text)
        self.assertIn('connection', text)
        self.assertIn('may change', text)
        self.assertIn('price', text)

    async def test_parent_delegates_through_travel_to_tutu_and_denies_low_credit_and_groups(self):
        travel, tutu_agent = travel_module(), tutu_module()
        config = importlib.import_module('kibernikto.ai.agent.addons.travel.config')
        seen = []
        server = FunctionToolset()

        @server.tool_plain(name='search_hotels')
        def search_hotels() -> str:
            seen.append('searched')
            return 'hotel-found-from-tutu'

        def child_model(messages, info):
            if any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
                return ModelResponse(parts=[TextPart('hotel-found-from-tutu')])
            return ModelResponse(parts=[ToolCallPart('search_hotels', {})])

        child = tutu_agent.build_tutu_expert(model=FunctionModel(child_model), toolset=server)

        def middle(messages, info):
            returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if returns:
                return ModelResponse(parts=[TextPart(str(returns[-1].content))])
            return ModelResponse(parts=[ToolCallPart('delegate_task', {'agent_name': 'tutu', 'task': 'find hotel'})])

        expert = travel.build_travel_expert(model=FunctionModel(middle), experts=[child])

        def parent_model(messages, info):
            returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if returns:
                return ModelResponse(parts=[TextPart(str(returns[-1].content))])
            if any((p.part_kind == 'retry-prompt' or getattr(p, 'outcome', None) == 'retried') for m in messages for p in m.parts):
                return ModelResponse(parts=[TextPart('expert unavailable')])
            return ModelResponse(parts=[ToolCallPart('delegate_task', {'agent_name': 'travel', 'task': 'find hotel'})])

        with patch.object(config.TRAVEL_SETTINGS, 'ENABLED', True), \
             patch('kibernikto.ai.agent.addons.travel.tutu.config.TUTU_SETTINGS.ENABLED', True), \
             patch.object(VKUSVILL_SETTINGS, 'ENABLED', False), \
             patch('kibernikto.ai.agent.addons.travel.agent.build_travel_expert', return_value=expert), \
             patch('kibernikto.ai.agent.telegram.multi_agent.get_history_storage', return_value=MemoryHistoryStorage()), \
             patch('kibernikto.ai.agent.telegram.multi_agent.ConversationMemory', return_value=AbstractCapability()), \
             patch.object(AGENT_KIBERNIKTO_SETTINGS, 'RICH_CREDITS', 500):
            parent = build_multi_agent()
            for credits, personal, expected in [(500, True, 1), (499, True, 0), (5000, False, 0)]:
                with self.subTest(credits=credits, personal=personal):
                    seen.clear()
                    deps = TelegramDeps(is_personal=personal, chat_info=ConversationInfo(credits=credits), billable=False)
                    with parent.override(model=FunctionModel(parent_model)):
                        result = await parent.run('find hotel', deps=deps,
                                                  conversation_id=f'travel-{credits}-{personal}')
                    self.assertEqual(len(seen), expected, result.output)
                    if expected:
                        self.assertIn('hotel-found-from-tutu', str(result.output))

    async def test_parent_roster_exposes_travel_but_not_kiwi(self):
        travel_module()
        config = importlib.import_module('kibernikto.ai.agent.addons.travel.config')
        with patch.object(config.TRAVEL_SETTINGS, 'ENABLED', True), \
             patch('kibernikto.ai.agent.addons.travel.tutu.config.TUTU_SETTINGS.ENABLED', True), \
             patch.object(VKUSVILL_SETTINGS, 'ENABLED', False):
            parent = build_multi_agent()
            found = []
            parent.root_capability.apply(lambda cap: found.append(cap) if isinstance(cap, CreditGatedSubAgents) else None)
            names = {a.name for cap in found for a in cap.agents}
            self.assertIn('travel', names)
            self.assertNotIn('kiwi', names)
            self.assertNotIn('tutu', names)

    async def test_default_travel_roster_includes_both_sources(self):
        travel = travel_module()
        from kibernikto.ai.agent.addons.travel.kiwi.config import KIWI_SETTINGS
        from kibernikto.ai.agent.addons.travel.travala.config import TRAVALA_SETTINGS
        from kibernikto.ai.agent.addons.travel.tutu.config import TUTU_SETTINGS
        with patch.object(KIWI_SETTINGS, 'ENABLED', True), patch.object(TRAVALA_SETTINGS, 'ENABLED', True), \
             patch.object(TUTU_SETTINGS, 'ENABLED', True):
            agent = travel.build_travel_expert(model=TestModel()).agent
        from kibernikto.ai.agent.harness.delegation import KiberniktoSubAgents
        rosters = []
        agent.root_capability.apply(lambda c: rosters.append(c) if isinstance(c, KiberniktoSubAgents) else None)
        self.assertEqual({a.name for r in rosters for a in r.agents}, {'kiwi', 'tutu', 'travala'})

    async def test_specialist_enabled_flags_trim_roster_and_coordinator(self):
        travel = travel_module()
        from kibernikto.ai.agent.addons.travel.kiwi.config import KIWI_SETTINGS
        from kibernikto.ai.agent.addons.travel.travala.config import TRAVALA_SETTINGS
        from kibernikto.ai.agent.addons.travel.tutu.config import TUTU_SETTINGS
        config = importlib.import_module('kibernikto.ai.agent.addons.travel.config')
        for cls in (type(KIWI_SETTINGS), type(TRAVALA_SETTINGS), type(TUTU_SETTINGS)):
            self.assertFalse(cls(_env_file=None).ENABLED)
        with patch.object(config.TRAVEL_SETTINGS, 'ENABLED', True), \
             patch.object(TUTU_SETTINGS, 'ENABLED', True), \
             patch.object(KIWI_SETTINGS, 'ENABLED', False), patch.object(TRAVALA_SETTINGS, 'ENABLED', False):
            self.assertEqual([a.name for a in travel._enabled_specialists()], ['tutu'])
            self.assertTrue(config.TRAVEL_SETTINGS.active)
            with patch.object(TUTU_SETTINGS, 'ENABLED', False):
                self.assertEqual(travel._enabled_specialists(), [])
                self.assertFalse(config.TRAVEL_SETTINGS.active)

    async def test_defaults_flags_and_shop_are_independent(self):
        travel_module()
        config = importlib.import_module('kibernikto.ai.agent.addons.travel.config')
        defaults = config.TravelSettings(_env_file=None)
        self.assertFalse(defaults.ENABLED)
        for travel_on in (False, True):
            for shop_on in (False, True):
                with self.subTest(travel=travel_on, shop=shop_on), \
                     patch.object(config.TRAVEL_SETTINGS, 'ENABLED', travel_on), \
                     patch('kibernikto.ai.agent.addons.travel.tutu.config.TUTU_SETTINGS.ENABLED', True), \
                     patch.object(VKUSVILL_SETTINGS, 'ENABLED', shop_on):
                    parent = build_multi_agent()
                    rosters = []
                    parent.root_capability.apply(
                        lambda c: rosters.append(c) if isinstance(c, CreditGatedSubAgents) else None)
                    names = {a.name for roster in rosters for a in roster.agents}
                    self.assertEqual('travel' in names, travel_on)
                    self.assertEqual('vkusvill' in names, shop_on)
                    self.assertNotIn('kiwi', names)

    async def test_travel_and_shop_share_the_rich_tier_rule(self):
        travel_module()
        config = importlib.import_module('kibernikto.ai.agent.addons.travel.config')
        with patch.object(config.TRAVEL_SETTINGS, 'ENABLED', True), \
             patch('kibernikto.ai.agent.addons.travel.tutu.config.TUTU_SETTINGS.ENABLED', True), \
             patch.object(VKUSVILL_SETTINGS, 'ENABLED', True), \
             patch.object(AGENT_KIBERNIKTO_SETTINGS, 'RICH_CREDITS', 500):
            parent = build_multi_agent()
            rosters = []
            parent.root_capability.apply(
                lambda c: rosters.append(c) if isinstance(c, CreditGatedSubAgents) else None)
            for credits, personal, expected in [(499, True, set()), (500, True, {'travel', 'vkusvill'}),
                                                (9000, False, set())]:
                with self.subTest(credits=credits, personal=personal):
                    run = await rosters[0].for_run(self.context(credits, personal))
                    self.assertEqual({a.name for a in run.agents} & {'travel', 'vkusvill'}, expected)

    async def test_expert_failure_is_contained_for_travel_agent(self):
        travel, tutu_agent = travel_module(), tutu_module()
        def fail():
            raise RuntimeError('provider unavailable')
        bad = FunctionToolset()
        bad.add_function(fail, name='search_hotels')
        child = tutu_agent.build_tutu_expert(model=TestModel(), toolset=bad)
        def middle(messages, info):
            if any((p.part_kind == 'retry-prompt' or getattr(p, 'outcome', None) == 'retried') for m in messages for p in m.parts):
                return ModelResponse(parts=[TextPart('provider unavailable')])
            return ModelResponse(parts=[ToolCallPart('delegate_task', {'agent_name': 'tutu', 'task': 'find hotel'})])
        expert = travel.build_travel_expert(model=FunctionModel(middle), experts=[child])
        with self.assertLogs(level='WARNING'):
            result = await expert.agent.run('find hotel', deps=TelegramDeps())
        self.assertIn('unavailable', result.output)

    async def test_tutu_toolset_marks_tools_sequential_and_serializes_batched_calls(self):
        tutu_agent = tutu_module()
        active = 0
        peak = 0
        server = FunctionToolset()

        @server.tool_plain(name='search_avia')
        async def search_avia(leg: str) -> str:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return f'ok:{leg}'

        filtered = tutu_agent.tutu_toolset(server)
        ctx = self.context(3000, True)
        async with filtered:
            tools = await filtered.get_tools(ctx)
        self.assertTrue(tools['search_avia'].tool_def.sequential)

        def batched_model(messages, info):
            returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if returns:
                return ModelResponse(parts=[TextPart(','.join(str(p.content) for p in returns))])
            return ModelResponse(parts=[
                ToolCallPart('search_avia', {'leg': 'a'}),
                ToolCallPart('search_avia', {'leg': 'b'}),
                ToolCallPart('search_avia', {'leg': 'c'}),
            ])

        agent = tutu_agent.build_tutu_expert(model=FunctionModel(batched_model), toolset=server).agent
        result = await agent.run('compare dates', deps=TelegramDeps())
        self.assertEqual(peak, 1)
        self.assertEqual(result.output, 'ok:a,ok:b,ok:c')

    async def test_tutu_max_concurrency_caps_overlapping_runs(self):
        tutu_agent = tutu_module()
        tutu_config = importlib.import_module('kibernikto.ai.agent.addons.travel.tutu.config')
        self.assertEqual(tutu_config.TutuSettings(_env_file=None).MAX_CONCURRENCY, 1)

        active = 0
        peak = 0

        async def slow_model(messages, info):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.03)
            active -= 1
            return ModelResponse(parts=[TextPart('done')])

        agent = tutu_agent.build_tutu_expert(
            settings=tutu_config.TutuSettings(_env_file=None),
            model=FunctionModel(slow_model),
            toolset=FunctionToolset(),
        ).agent
        results = await asyncio.gather(
            agent.run('first', deps=TelegramDeps()),
            agent.run('second', deps=TelegramDeps()),
        )
        self.assertEqual(peak, 1)
        self.assertEqual([r.output for r in results], ['done', 'done'])

    async def test_travel_coordinator_delegates_sequentially_by_default(self):
        travel, tutu_agent = travel_module(), tutu_module()
        tutu_config = importlib.import_module('kibernikto.ai.agent.addons.travel.tutu.config')
        active = 0
        peak = 0

        async def slow_child(messages, info):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return ModelResponse(parts=[TextPart('found')])

        # Allow 2 concurrent child runs so serialization is proven to come from KiberniktoSubAgents.
        child = tutu_agent.build_tutu_expert(
            settings=tutu_config.TutuSettings(_env_file=None, MAX_CONCURRENCY=2),
            model=FunctionModel(slow_child),
            toolset=FunctionToolset(),
        )

        def coordinator_model(messages, info):
            returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            if returns:
                return ModelResponse(parts=[TextPart(f'count={len(returns)}')])
            return ModelResponse(parts=[
                ToolCallPart('delegate_task', {'agent_name': 'tutu', 'task': 'one'}),
                ToolCallPart('delegate_task', {'agent_name': 'tutu', 'task': 'two'}),
            ])

        expert = travel.build_travel_expert(model=FunctionModel(coordinator_model), experts=[child])
        result = await expert.agent.run('search two routes', deps=TelegramDeps())
        self.assertEqual(peak, 1)
        self.assertEqual(result.output, 'count=2')
