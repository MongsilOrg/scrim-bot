import asyncio
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from bot.manager import BotManager
from config.settings import settings
from models import scrim_orchestrator
from models.team_data_manager import TeamDataManager
from utils.helpers import KST


def _kst(hour, minute=0, second=0):
    return datetime(2026, 10, 6, hour, minute, second, tzinfo=KST)


class TransitionDashboardFailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_background_tasks_start_even_if_dashboard_fails(self):
        calls = MagicMock()
        old_tdm = MagicMock(mmr_message_id=None, cancel_message_id=None, dashboard_message_id=55)
        new_tdm = MagicMock(teams={})
        new_tdm.initialize_new_scrim = AsyncMock()
        new_tdm.start_background_tasks = calls.start
        new_tdm.save_backup = calls.save
        refresh = AsyncMock(side_effect=RuntimeError("dashboard down"))

        async def _refresh(channel):
            calls.refresh()
            await refresh(channel)

        with patch.object(scrim_orchestrator, 'BotManager') as BM:
            manager = BM.get_instance.return_value
            manager.get_team_data_manager.return_value = old_tdm
            manager.reset_team_data_manager = AsyncMock(return_value=new_tdm)
            await scrim_orchestrator.transition_to_next_scrim(MagicMock(), _refresh)

        names = [c[0] for c in calls.mock_calls]
        self.assertEqual(names[:3], ['start', 'refresh', 'save'])
        self.assertEqual(new_tdm.dashboard_message_id, 55)


class CancellationNoticeCleanupTest(unittest.IsolatedAsyncioTestCase):
    async def _transition(self, channel, cancel_message_id=777, mmr_message_id=None):
        old_tdm = MagicMock(mmr_message_id=mmr_message_id, cancel_message_id=cancel_message_id)
        new_tdm = MagicMock(teams={})
        new_tdm.initialize_new_scrim = AsyncMock()
        with patch.object(scrim_orchestrator, 'BotManager') as BM:
            manager = BM.get_instance.return_value
            manager.get_team_data_manager.return_value = old_tdm
            manager.reset_team_data_manager = AsyncMock(return_value=new_tdm)
            await scrim_orchestrator.transition_to_next_scrim(channel, AsyncMock())
        return manager

    async def test_notice_sends_and_stores_message_id(self):
        channel = MagicMock()
        channel.send = AsyncMock(return_value=MagicMock(id=777))
        tdm = MagicMock(scrim_month=10, scrim_day=6, teams={}, cancel_message_id=None)
        tdm.client.get_channel.return_value = channel
        await scrim_orchestrator.ScrimOrchestrator(tdm)._send_cancellation_notice(tdm, 3)
        channel.send.assert_awaited_once()
        body = channel.send.await_args.kwargs['view'].children[0].children[0].content
        self.assertRegex(body, r"^## 10월 6일 \w요일 스크림 취소\n### 신청 3팀, 8팀 미만\n<t:\d+:t> 다음 스크림 신청 시작$")
        self.assertEqual(tdm.cancel_message_id, 777)
        tdm.save_backup.assert_called_once()

    async def test_transition_deletes_cancel_notice_before_reset(self):
        order = []
        channel = MagicMock()
        channel.get_partial_message.return_value.delete = AsyncMock(side_effect=lambda: order.append('delete'))
        new_tdm = MagicMock(teams={})
        new_tdm.initialize_new_scrim = AsyncMock()

        async def _reset():
            order.append('reset')
            return new_tdm

        old_tdm = MagicMock(mmr_message_id=None, cancel_message_id=777)
        with patch.object(scrim_orchestrator, 'BotManager') as BM:
            manager = BM.get_instance.return_value
            manager.get_team_data_manager.return_value = old_tdm
            manager.reset_team_data_manager = _reset
            await scrim_orchestrator.transition_to_next_scrim(channel, AsyncMock())
        channel.get_partial_message.assert_called_once_with(777)
        self.assertEqual(order, ['delete', 'reset'])

    async def test_already_deleted_notice_is_ignored(self):
        import discord
        channel = MagicMock()
        not_found = discord.NotFound(MagicMock(status=404), 'Unknown Message')
        channel.get_partial_message.return_value.delete = AsyncMock(side_effect=not_found)
        with self.assertNoLogs('scrim-bot.scrim_orchestrator', level='WARNING'):
            manager = await self._transition(channel)
        manager.reset_team_data_manager.assert_awaited_once()

    async def test_other_delete_error_logs_warning(self):
        channel = MagicMock()
        channel.get_partial_message.return_value.delete = AsyncMock(side_effect=RuntimeError("boom"))
        with self.assertLogs('scrim-bot.scrim_orchestrator', level='WARNING') as logs:
            manager = await self._transition(channel)
        self.assertTrue(any('이전 취소 안내 삭제 실패' in r.getMessage() for r in logs.records))
        manager.reset_team_data_manager.assert_awaited_once()

    async def test_no_cancel_notice_skips_delete(self):
        channel = MagicMock()
        await self._transition(channel, cancel_message_id=None)
        channel.get_partial_message.assert_not_called()

    async def test_mmr_message_is_deleted_too(self):
        channel = MagicMock()
        channel.get_partial_message.return_value.delete = AsyncMock()
        await self._transition(channel, mmr_message_id=88)
        self.assertEqual([call.args[0] for call in channel.get_partial_message.call_args_list], [88, 777])


class DailyResetLoopTest(unittest.IsolatedAsyncioTestCase):
    def _client(self, iterations=1, guild=True):
        client = MagicMock()
        client.wait_until_ready = AsyncMock()
        client.is_closed.side_effect = [False] * iterations + [True]
        client.guilds = []
        if guild:
            client.get_guild.return_value.get_channel.return_value = MagicMock()
        else:
            client.get_guild.return_value = None
        return client

    async def _run(self, client, now, expired):
        sleep = AsyncMock()
        transition = AsyncMock()
        with patch.object(scrim_orchestrator, 'BotManager'), \
             patch.object(scrim_orchestrator, 'is_scrim_expired', side_effect=expired), \
             patch.object(scrim_orchestrator, 'transition_to_next_scrim', transition), \
             patch.object(scrim_orchestrator, 'get_current_kst_time', return_value=now), \
             patch.object(scrim_orchestrator.asyncio, 'sleep', sleep):
            await scrim_orchestrator.daily_reset_loop(client, AsyncMock())
        return transition, sleep

    async def test_transitions_at_once_when_already_expired(self):
        client = self._client()
        transition, _ = await self._run(client, _kst(22, 0, 30), [True])
        transition.assert_awaited_once()
        client.get_guild.assert_called_with(settings.GUILD_ID)

    async def test_waits_until_22_when_not_expired(self):
        transition, sleep = await self._run(self._client(), _kst(21, 59, 30), [False])
        transition.assert_not_awaited()
        self.assertEqual(sleep.await_args.args[0], 31)

    async def test_missing_guild_retries_and_logs_error_once(self):
        client = self._client(iterations=2, guild=False)
        with self.assertLogs('scrim-bot.scrim_orchestrator', level='WARNING') as logs:
            transition, sleep = await self._run(client, _kst(22, 1), [True, True])
        transition.assert_not_awaited()
        levels = [r.levelname for r in logs.records if '자동 전환 건너뜀' in r.getMessage()]
        self.assertEqual(levels, ['ERROR', 'WARNING'])
        self.assertEqual(sleep.await_args.args[0], scrim_orchestrator.RESET_RETRY_SECONDS)


class SetupScrimDashboardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from commands import scrim
        self.scrim = scrim
        self.addCleanup(setattr, scrim, '_daily_reset_task', None)
        self.addCleanup(scrim.set_dashboard_refresh_hook, None)

    async def _setup(self, client, refresh_error=None):
        loop_coro = AsyncMock()
        tdm = MagicMock(scrim_day=6, scrim_month=10, is_team_assignment_started=False, teams={})
        with patch.object(self.scrim, 'daily_reset_loop', loop_coro), \
             patch.object(self.scrim, 'is_scrim_expired', return_value=False), \
             patch.object(self.scrim, '_refresh_scrim_dashboard', AsyncMock(side_effect=refresh_error)), \
             patch.object(self.scrim, 'BotManager') as BM:
            BM.get_instance.return_value.get_team_data_manager.return_value = tdm
            try:
                await self.scrim.setup_scrim_dashboard(client)
            finally:
                await asyncio.sleep(0)
        return loop_coro

    async def test_loop_starts_when_guild_missing(self):
        client = MagicMock()
        client.get_guild.return_value = None
        loop_coro = await self._setup(client)
        loop_coro.assert_awaited_once()
        self.assertTrue(client.add_view.call_args.args[0].is_persistent())
        client.get_guild.assert_called_once_with(settings.GUILD_ID)

    async def test_loop_starts_when_dashboard_refresh_fails(self):
        client = MagicMock()
        with self.assertRaises(RuntimeError):
            await self._setup(client, RuntimeError("send failed"))
        self.assertIsNotNone(self.scrim._daily_reset_task)
        await asyncio.sleep(0)
        self.assertTrue(self.scrim._daily_reset_task.done())


class ManagerResetTest(unittest.IsolatedAsyncioTestCase):
    async def test_reset_keeps_instance_and_clears_group_images(self):
        manager = BotManager()
        tdm = manager._team_data_manager = MagicMock(reset_team_data=AsyncMock())
        manager._team_processor = MagicMock(group_image_cache={'A:mmr': b'old'})
        self.assertIs(await manager.reset_team_data_manager(), tdm)
        tdm.reset_team_data.assert_awaited_once()
        self.assertEqual(manager._team_processor.group_image_cache, {})


class KeptTaskTest(unittest.IsolatedAsyncioTestCase):
    async def test_labs_retry_survives_reset(self):
        mgr = TeamDataManager()
        with patch.object(mgr, 'clear_backup'):
            gate = asyncio.Event()
            retry = mgr.spawn_task(gate.wait(), keep=True)
            other = mgr.spawn_task(gate.wait())
            loop = mgr.mmr_update_task = asyncio.create_task(gate.wait())
            await asyncio.sleep(0)
            await mgr.reset_team_data()
            self.assertTrue(loop.cancelled())
            await asyncio.sleep(0)
            self.assertTrue(other.cancelled())
            self.assertFalse(retry.done())
            gate.set()
            await retry
            await asyncio.sleep(0)
        self.assertEqual(mgr._kept_tasks, set())


if __name__ == '__main__':
    unittest.main()
