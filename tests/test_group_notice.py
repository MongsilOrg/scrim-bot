import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

import discord

from config.settings import settings
from models.team_data import TeamData
from services import discord_service, labs_api
from services.image_generator import ImageGenerator, ImageHeader

DAY = date(2026, 12, 28)
CODE = 'K3PQ8M'


def board(played=0, main='모래바람', **extra):
    return {
        'code': CODE, 'mode': 'points', 'plannedRounds': 4, 'played': played, 'url': 'https://labs.example/t/x',
        'host': {'id': '9', 'name': 'labs이름'}, 'next': {'roundNo': played + 1, 'main': main, 'sub': None, 'bans': []}, **extra,
    }


def texts(view):
    return [i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)]


def buttons(view):
    return [i.label for i in view.walk_children() if isinstance(i, discord.ui.Button)]


class GroupNoticeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (('LABS_SCRIM_TOKEN', 's' * 64), ('LABS_STATE_PATH', os.path.join(tmp.name, 'labs.json'))):
            self.enterContext(mock.patch.object(settings, name, value))
        self.guild = SimpleNamespace(get_member=lambda i: SimpleNamespace(display_name='서버이름'))
        labs_api.save_state({'date': DAY.isoformat(), 'code': CODE, 'groups': ['A', 'B'], 'posted': []})
        self.rewrite = self.enterContext(mock.patch('commands.team_pipeline.update_group_announcement', new=mock.AsyncMock(return_value=True)))

    async def test_facts_are_saved_and_the_notice_is_rewritten_only_when_they_change(self):
        await labs_api.update_notice(self.guild, 'A', board())
        await labs_api.update_notice(self.guild, 'A', board())

        self.rewrite.assert_awaited_once_with('A', alert=True)
        self.assertEqual(labs_api.notice_facts('A', DAY), {
            'info': '포인트제 | 4라운드 | 개최 서버이름', 'weather': '1라운드 | 날씨 모래바람', 'url': 'https://labs.example/t/x',
        })
        self.assertEqual(labs_api.notice_facts('B', DAY), {})
        self.assertEqual(labs_api.notice_facts('A', date(2026, 12, 29)), {})

        await labs_api.update_notice(self.guild, 'A', board(main='비'))
        self.assertEqual(self.rewrite.await_count, 2)

    async def test_first_round_weather_stays_after_the_first_round(self):
        await labs_api.update_notice(self.guild, 'A', board())
        await labs_api.update_notice(self.guild, 'A', board(played=1, main='비'))

        self.assertEqual(self.rewrite.await_count, 1)
        self.assertEqual(labs_api.notice_facts('A', DAY)['weather'], '1라운드 | 날씨 모래바람')

    async def test_facts_missed_before_the_first_round_are_added_later(self):
        await labs_api.update_notice(self.guild, 'A', board(played=1, mode='checkpoint', host=None))

        self.assertEqual(labs_api.notice_facts('A', DAY), {'info': '체크포인트', 'weather': '', 'url': 'https://labs.example/t/x'})

    async def test_failed_edit_is_tried_again_with_the_same_facts(self):
        self.rewrite.return_value = False
        await labs_api.update_notice(self.guild, 'A', board())
        self.rewrite.return_value = True
        await labs_api.update_notice(self.guild, 'A', board(played=1, main='비'))
        await labs_api.update_notice(self.guild, 'A', board(played=1, main='비'))

        self.assertEqual([c.kwargs['alert'] for c in self.rewrite.await_args_list], [True, False])
        self.assertEqual(labs_api.notice_facts('A', DAY)['weather'], '1라운드 | 날씨 모래바람')

    async def test_unreadable_board_does_not_raise(self):
        await labs_api.update_notice(self.guild, 'A', {'played': 0})

        self.rewrite.assert_not_awaited()

    def _service(self, image):
        self.processor = SimpleNamespace(generate_group_image=mock.AsyncMock(return_value=image))
        manager = SimpleNamespace(group_message_ids={'A': 5}, save_backup=mock.Mock())
        self.enterContext(mock.patch.object(discord_service, 'get_group_role_mention', return_value='<@&1>'))
        self.enterContext(mock.patch.object(discord_service, 'get_group_letter', return_value='A'))
        self.enterContext(mock.patch.object(discord_service, 'get_server_info', return_value={'operate': '라이브 서버'}))
        self.rest = self.enterContext(mock.patch.object(discord_service, 'get_rest_day_info', new=mock.AsyncMock(return_value={'is_rest_day': False})))
        return discord_service.DiscordService(self.processor, manager)

    async def _edited(self, image, created_at):
        service = self._service(image)
        message = SimpleNamespace(created_at=created_at, edit=mock.AsyncMock())
        channel = SimpleNamespace(guild=self.guild, fetch_message=mock.AsyncMock(return_value=message))
        self.assertTrue(await service.update_single_group_announcement(channel, 'A', [('알파', TeamData(name='알파', players=['a1']), 1.0)]))
        return message.edit.await_args.kwargs['view']

    async def test_edit_after_midnight_keeps_the_day_and_board_of_the_notice(self):
        await labs_api.update_notice(self.guild, 'A', board())
        view = await self._edited(BytesIO(b'png'), datetime(2026, 12, 28, 8, tzinfo=timezone.utc))

        self.assertEqual(self.processor.generate_group_image.await_args.kwargs['header'], ImageHeader(
            '12월 28일 월요일 스크림 A조', '포인트제 | 4라운드 | 개최 서버이름', '1라운드 | 날씨 모래바람',
        ))
        self.assertEqual(texts(view), ['<@&1>\n라이브 서버', '`알파`'])
        self.assertEqual(buttons(view), ['순위표', '로스터 변경'])

    async def test_text_replaces_the_header_when_the_image_fails(self):
        await labs_api.update_notice(self.guild, 'A', board())
        view = await self._edited(None, datetime(2026, 12, 28, 8, tzinfo=timezone.utc))

        self.assertEqual(texts(view)[0], (
            '## 12월 28일 월요일 스크림 A조\n<@&1>\n라이브 서버\n포인트제 | 4라운드 | 개최 서버이름\n1라운드 | 날씨 모래바람'
        ))

    async def test_new_day_notice_does_not_use_the_board_of_the_day_before(self):
        await labs_api.update_notice(self.guild, 'A', board())
        view = await self._edited(BytesIO(b'png'), datetime(2026, 12, 29, 8, tzinfo=timezone.utc))

        self.assertEqual(self.processor.generate_group_image.await_args.kwargs['header'], ImageHeader('12월 29일 화요일 스크림 A조'))
        self.assertEqual(buttons(view), ['로스터 변경'])

    async def test_rest_day_guide_is_in_the_notice_and_stays_after_an_edit(self):
        rest = {'is_rest_day': True, 'is_preseason': False}
        group = [('알파', TeamData(name='알파', players=['a1'], user_id='7'), 1.0), ('베타', TeamData(name='베타', players=['b1']), 1.0)]
        service = self._service(BytesIO(b'png'))
        channel = SimpleNamespace(id=1, name='a조', guild=self.guild, send=mock.AsyncMock(return_value=SimpleNamespace(id=5)))
        await service.send_group_announcement_with_image(channel, '라이브 서버', group, rest=rest)

        channel.send.assert_awaited_once()
        sent = channel.send.await_args.kwargs
        self.assertIn('## 공휴일, 주말 자율 진행\n<@7>\n', texts(sent['view'])[-1])
        self.assertTrue(sent['allowed_mentions'].users)

        self.rest.return_value = rest
        message = SimpleNamespace(created_at=datetime(2026, 12, 27, 8, tzinfo=timezone.utc), edit=mock.AsyncMock())
        channel.fetch_message = mock.AsyncMock(return_value=message)
        self.assertTrue(await service.update_single_group_announcement(channel, 'A', group))
        self.assertEqual(texts(message.edit.await_args.kwargs['view'])[-1], texts(sent['view'])[-1])
        self.rest.assert_awaited_once_with(date(2026, 12, 27))


class ImageHeaderTest(unittest.TestCase):
    def test_header_is_escaped_and_optional(self):
        teams = [('알파', TeamData(name='알파', players=['a1']))]
        html = lambda header: ImageGenerator._create_mmr_html_template(teams, server_info={'is_tournament': False}, header=header)

        self.assertIn('<td>개최 &lt;b&gt;</td>', html(ImageHeader('A조', '개최 <b>')))
        self.assertNotIn('class="title"', html(None))
