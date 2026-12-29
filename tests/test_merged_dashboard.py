"""신청 메시지와 팀 MMR을 합친 대시보드"""
import asyncio
import os
import tempfile
import time
import unittest
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

import discord

from commands import scrim
from models.team_data import TeamData
from models.team_data_manager import PHASE_ASSIGNED, PHASE_OPEN
from utils.helpers import KST

NOW = datetime(2026, 12, 29, 16, 32, tzinfo=KST)
UPDATED = int(datetime(2026, 12, 29, 16, 30, tzinfo=KST).timestamp())
INFO = {'operate': '라이브 서버, 송출 가능', 'is_tournament': False}


def _error(status, cls=discord.HTTPException):
    return cls(mock.Mock(status=status, reason=''), 'x')


def _team(name, mmr=7000.0):
    return TeamData(name=name, players=['가1', '가2', '가3'], mmr=mmr)


def _parts(view):
    """컨테이너 안의 컴포넌트를 순서대로 (종류, 내용)으로"""
    result = []
    for item in view.children[0].children:
        if isinstance(item, discord.ui.Section):
            result.append(('text', item.children[0].content))
        elif isinstance(item, discord.ui.TextDisplay):
            result.append(('text', item.content))
        elif isinstance(item, discord.ui.ActionRow):
            result.append(('buttons', [b.label for b in item.children if not b.disabled]))
        elif isinstance(item, discord.ui.MediaGallery):
            result.append(('image', item.items[0].media.url))
    return result


class MergedDashboardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scrim = scrim
        self.now = NOW
        self.old = mock.Mock(delete=mock.AsyncMock())
        self.message = mock.Mock(edit=mock.AsyncMock(), delete=mock.AsyncMock())
        self.channel = mock.Mock(send=mock.AsyncMock(return_value=SimpleNamespace(id=9)))
        self.channel.get_partial_message.side_effect = lambda i: self.old if i == 88 else self.message
        self.tdm = mock.Mock(
            scrim_day=29, scrim_month=12, dashboard_message_id=55, mmr_message_id=88, teams={'알파': _team('알파')},
            unverified_teams=set(), is_maintenance=False, _last_success_at=UPDATED, mmr_fail_count=0, _mmr_dirty=True,
        )
        self.tdm.registration_phase.return_value = PHASE_OPEN
        self.image = mock.AsyncMock(side_effect=lambda *a, **k: BytesIO(b'png'))
        bot = mock.Mock()
        bot.get_team_data_manager.return_value = self.tdm
        bot.get_client.return_value.get_channel.return_value = self.channel
        for target in (
            mock.patch.object(scrim, 'get_server_info', return_value=INFO),
            mock.patch.object(scrim, 'get_rest_day_info', mock.AsyncMock(return_value={'is_rest_day': False})),
            mock.patch.object(scrim.ImageGenerator, 'generate_mmr_image_async', self.image),
            mock.patch.object(scrim, 'get_current_kst_time', side_effect=lambda: self.now),
            mock.patch.object(scrim.settings, 'ANNOUNCEMENT_MESSAGE', ''),
            mock.patch.object(scrim, 'DASHBOARD_REFRESH_DELAY_SECONDS', 0),
            mock.patch.object(scrim, 'is_scrim_expired', return_value=False),
            mock.patch.object(scrim, '_dashboard_refresh_task', None),
            mock.patch.object(scrim, '_dashboard_lock', asyncio.Lock()),
        ):
            target.start()
        mock.patch.object(scrim, 'BotManager').start().get_instance.return_value = bot
        self.addCleanup(mock.patch.stopall)

    async def asyncTearDown(self):
        if self.scrim._dashboard_refresh_task:
            self.scrim._dashboard_refresh_task.cancel()

    def _sent(self):
        return self.message.edit.await_args.kwargs

    async def _refresh(self):
        await self.scrim._refresh_scrim_dashboard(self.channel)
        return _parts(self._sent()['view'])

    async def test_buttons_come_before_the_image(self):
        parts = await self._refresh()
        self.assertEqual([kind for kind, _ in parts], ['text', 'text', 'buttons', 'text', 'image'])
        self.assertEqual(parts[2][1], ['신청 및 수정', '취소', '내 제재'])
        self.assertEqual(parts[3][1], f'-# 팀 MMR, 마지막 갱신 <t:{UPDATED}:t>')
        body = '\n'.join(text for kind, text in parts if kind == 'text')
        self.assertEqual(body.count(INFO['operate']), 1)
        self.assertEqual(self._sent()['attachments'][0].fp.read(), b'png')

    async def test_conditions_and_the_announcement_link_share_the_small_line(self):
        link = '[대회 일정](https://example.com/schedule)'
        with mock.patch.object(scrim.settings, 'ANNOUNCEMENT_MESSAGE', link):
            parts = await self._refresh()
        self.assertEqual([kind for kind, _ in parts], ['text', 'text', 'buttons', 'text', 'image'])
        self.assertEqual(parts[1][1].split('\n')[-1], f"-# {scrim.settings.TOTAL_ROUNDS}라운드, {INFO['operate']}, {link}")

    async def test_update_time_of_the_day_before_shows_the_date(self):
        self.now = datetime(2026, 12, 30, 0, 5, tzinfo=KST)
        self.assertIn(f'마지막 갱신 <t:{UPDATED}:f>', (await self._refresh())[3][1])

    async def test_no_team_leaves_no_image(self):
        self.tdm.teams = {}
        parts = await self._refresh()
        self.assertEqual([kind for kind, _ in parts], ['text', 'text', 'buttons'])
        self.assertEqual(self._sent()['attachments'], [])
        self.image.assert_not_awaited()

    async def test_status_shows_maintenance_and_failures(self):
        self.tdm.mmr_fail_count = 2
        self.assertIn('2개 팀 갱신 실패', (await self._refresh())[3][1])
        self.tdm.is_maintenance = True
        self.assertEqual((await self._refresh())[3][1], f'-# 팀 MMR, 마지막 갱신 <t:{UPDATED}:t>, 서버 점검 중')

    async def test_image_stays_after_the_assignment(self):
        self.tdm.registration_phase.return_value = PHASE_ASSIGNED
        parts = await self._refresh()
        self.assertEqual(parts[2][1], ['내 제재'])
        self.assertEqual(parts[-1][0], 'image')

    async def test_failed_image_becomes_a_list_and_buttons_stay(self):
        self.tdm.teams = {'알파': _team('알파', 6000.4), '베타': _team('베타'), '감마': _team('감마')}
        self.tdm.unverified_teams = {'감마'}
        self.image.side_effect = lambda *a, **k: None
        parts = await self._refresh()
        self.assertEqual(parts[2][1], ['신청 및 수정', '취소', '내 제재'])
        self.assertEqual(parts[-1], ('text', '1. `베타` 7000\n2. `알파` 6000\n3. `감마` 점검'))
        self.assertIsNotNone(self.scrim._dashboard_refresh_task)

    async def test_slow_image_does_not_block_the_dashboard(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(30)

        self.image.side_effect = slow
        with mock.patch.object(self.scrim, 'IMAGE_TIMEOUT_SECONDS', 0.01):
            started = time.monotonic()
            parts = await self._refresh()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(parts[-1][0], 'text')

    async def test_old_mmr_message_is_deleted_after_the_edit(self):
        order = []
        self.message.edit.side_effect = lambda **k: order.append('edit')
        self.old.delete.side_effect = lambda: order.append('delete')
        await self._refresh()
        await self._refresh()
        self.assertEqual(order, ['edit', 'delete', 'edit'])
        self.assertIsNone(self.tdm.mmr_message_id)

    async def test_old_mmr_message_is_tried_again_when_delete_fails(self):
        self.old.delete.side_effect = [_error(503), None]
        await self._refresh()
        self.assertEqual(self.tdm.mmr_message_id, 88)
        await self._refresh()
        self.assertIsNone(self.tdm.mmr_message_id)

    async def test_failed_edit_keeps_both_messages_and_is_retried(self):
        self.message.edit.side_effect = _error(503)
        with self.assertRaises(discord.HTTPException):
            await self.scrim._refresh_scrim_dashboard(self.channel)
        self.old.delete.assert_not_awaited()
        self.message.delete.assert_not_awaited()
        self.assertTrue(self.tdm._mmr_dirty)
        self.assertIsNotNone(self.scrim._dashboard_refresh_task)

    async def test_burst_while_drawing_ends_with_the_latest_teams(self):
        running = most = 0
        counts = []

        async def draw(teams, **kwargs):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.02)
            running -= 1
            counts.append(len(teams))
            return BytesIO(b'png')

        self.image.side_effect = draw
        for i in range(30):
            self.tdm.teams = {**self.tdm.teams, f'팀{i}': _team(f'팀{i}')}
            self.scrim.request_dashboard_refresh()
            await asyncio.sleep(0.003)
        while self.scrim._dashboard_refresh_task or self.scrim._dashboard_lock.locked():
            await asyncio.sleep(0.005)
        self.assertEqual(most, 1)
        self.assertEqual(counts[-1], 31)
        self.assertLess(len(counts), 15)
        self.assertIn('현재 31팀', _parts(self._sent()['view'])[0][1])


class RejectedEditTest(unittest.IsolatedAsyncioTestCase):
    async def test_old_message_stays_when_the_new_one_is_rejected_too(self):
        from utils.layout_helpers import upsert_persistent_message
        message = mock.Mock(edit=mock.AsyncMock(side_effect=_error(400)), delete=mock.AsyncMock())
        channel = mock.Mock(send=mock.AsyncMock(side_effect=_error(400)))
        channel.get_partial_message.return_value = message
        with self.assertRaises(discord.HTTPException):
            await upsert_persistent_message(channel, 5, mock.Mock())
        message.delete.assert_not_awaited()


class MmrLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_is_requested_only_when_something_changed(self):
        from models import mmr_updater
        mgr = mock.Mock(
            is_team_assignment_started=False, teams={}, unverified_teams=set(), is_maintenance=False,
            _mmr_dirty=False, mmr_fail_count=0, update_all_team_mmr=mock.AsyncMock(),
        )
        mgr.is_scrim_date_today.return_value = False
        requested = []
        cycles = 0

        async def sleep(_seconds):
            nonlocal cycles
            requested.append(mgr.request_dashboard_refresh.call_count)
            cycles += 1
            if cycles == 4:
                raise asyncio.CancelledError

        other = {**INFO, 'operate': '대회 서버, 송출 불가'}
        with mock.patch.object(mmr_updater.asyncio, 'sleep', sleep), \
                mock.patch.object(mmr_updater, 'get_server_info', side_effect=[INFO, INFO, other]):
            await mmr_updater.MmrUpdater(mgr).mmr_update_loop()
        self.assertEqual(requested, [0, 1, 1, 2])

    async def test_signup_refresh_clears_an_old_fail_count_and_sets_the_time(self):
        from commands import team_pipeline
        mgr = mock.Mock(_mmr_dirty=False, mmr_fail_count=1, _last_success_at=None)
        mgr.update_all_team_mmr = mock.AsyncMock(return_value=(1, 0))
        await team_pipeline._update_mmr_background(mgr)
        self.assertEqual(mgr.mmr_fail_count, 0)
        mgr.mark_mmr_success.assert_called_once()
        mgr.request_dashboard_refresh.assert_called_once()


class RenderTimeoutTest(unittest.TestCase):
    def test_a_stuck_renderer_is_killed_before_the_dashboard_gives_up(self):
        from services import image_generator
        self.assertLess(image_generator.RENDER_TIMEOUT_SECONDS, scrim.IMAGE_TIMEOUT_SECONDS)
        with tempfile.TemporaryDirectory() as folder:
            stuck = os.path.join(folder, 'wkhtmltoimage')
            with open(stuck, 'w') as f:
                f.write('#!/bin/sh\nexec sleep 30\n')
            os.chmod(stuck, 0o755)
            with mock.patch.object(image_generator, 'WKHTML_PATH', stuck), \
                    mock.patch.object(image_generator, 'RENDER_TIMEOUT_SECONDS', 0.2):
                self.assertIsNone(image_generator._render_html_to_image('<head></head>'))


if __name__ == '__main__':
    unittest.main()
