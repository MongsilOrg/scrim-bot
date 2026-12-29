import asyncio
from types import SimpleNamespace
from unittest import mock

import discord

from commands import team_pipeline
from commands.ui import views
from models import team_accounts, user_team_cache
from models.team_data import TeamData
from tests.test_pipeline_cancel import FakeInteraction, texts
from tests.test_team_accounts import AccountCase, person


class FakeUser:
    def __init__(self, error=None):
        self.error, self.sent = error, []

    async def send(self, *, view, allowed_mentions):
        if self.error:
            raise self.error
        self.sent.append((texts(view), allowed_mentions))


def forbidden():
    return discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), {'code': 50007, 'message': ''})


class MemberCancelTest(AccountCase):
    def setUp(self):
        super().setUp()
        self.applicant_user = FakeUser()
        self.client = SimpleNamespace(get_user=lambda user_id: self.applicant_user if user_id == 1 else None)
        self.tasks = []
        self.manager.spawn_task = lambda coro, keep=False: self.tasks.append(asyncio.ensure_future(coro))
        self.manager.log_action = mock.Mock()
        for target in (
            mock.patch.object(views, 'BotManager', **{'get_instance.return_value.get_team_data_manager.return_value': self.manager}),
            mock.patch.object(views, 'check_cooldown', mock.AsyncMock(return_value=False)),
            mock.patch.object(views, 'schedule_mmr_refresh'),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.view = views.TeamInputView(scrim_day=6, scrim_month=10, scrim_weekday='화요일')

    def _inter(self, member):
        inter = FakeInteraction()
        inter.user, inter.client = member, self.client
        return inter

    async def _press(self, member):
        inter = self._inter(member)
        await self.view.cancel_team_callback(inter)
        return texts(inter.response.sent[0])

    async def _confirm(self, member, team='알파팀'):
        result = texts(await self.view._process_team_cancellation(self._inter(member), team))
        await asyncio.gather(*self.tasks)
        return result

    async def test_linked_member_cancels_and_applicant_gets_a_dm(self):
        await self._apply()

        self.assertIn('취소하시겠습니까', await self._press(self.mate))
        self.assertIn('취소했습니다', await self._confirm(self.mate))

        self.assertEqual(self.manager.teams, {})
        [(text, mentions)] = self.applicant_user.sent
        self.assertEqual(text, '<@2> `나`님이 **알파팀** 팀 신청을 취소했습니다.')
        self.assertFalse(mentions.users)
        call = self.manager.log_action.call_args
        self.assertEqual((call.args[0], call.args[1], call.kwargs['applicant_id']), ('취소', self.mate, '1'))

    async def test_applicant_cancel_sends_no_dm(self):
        await self._apply()

        self.assertIn('취소했습니다', await self._confirm(self.applicant))

        self.assertEqual((self.applicant_user.sent, self.tasks), ([], []))
        self.assertIsNone(self.manager.log_action.call_args.kwargs['applicant_id'])

    async def test_blocked_dm_does_not_stop_the_cancel(self):
        self.applicant_user = FakeUser(forbidden())
        await self._apply()

        with self.assertLogs('scrim-bot.views', 'WARNING') as logs:
            self.assertIn('취소했습니다', await self._confirm(self.mate))

        self.assertEqual(self.manager.teams, {})
        self.assertIn('DM 차단', '\n'.join(logs.output))

    async def test_other_team_cannot_be_cancelled(self):
        await self._apply()
        stranger = person(7, '라')
        self.guild.members.append(stranger)

        self.assertIn('신청한 팀이 없습니다', await self._press(stranger))
        self.assertIn('연결된 팀원만', await self._confirm(stranger))
        self.assertIn('알파팀', self.manager.teams)

    async def test_same_nickname_is_not_enough(self):
        await self._apply(players=('가', '나', '늦게'))
        copycat = person(9, '늦게')
        self.guild.members.append(copycat)

        self.assertIn('연결된 팀원만', await self._press(copycat))
        self.assertNotIn('늦게', self.manager.teams['알파팀'].accounts)

        # 신청 및 수정을 누르면 별명으로 계정이 연결됨
        self.assertEqual(self.manager.find_user_team('9', member=copycat), '알파팀')
        self.assertIn('연결된 팀원만', await self._press(copycat))
        self.assertIn('연결된 팀원만', await self._confirm(copycat))

        old = self.manager.teams['알파팀']
        edited = TeamData(name='알파팀', players=['가', '나', '늦게'], user_id='1')
        self.assertTrue((await self.manager.replace_team('알파팀', edited, 0.0))[0])
        self.assertIsNot(self.manager.teams['알파팀'], old)
        restored = TeamData.from_dict('알파팀', edited.to_dict())
        for team in (edited, restored):
            self.assertEqual(team.account('늦게'), '9')
            self.assertFalse(self.manager.can_cancel(team, '9'))
            self.assertTrue(self.manager.can_cancel(team, '2'))

    async def test_member_removed_while_confirming_cannot_cancel(self):
        await self._apply()
        self.assertIn('취소하시겠습니까', await self._press(self.mate))

        edited = TeamData(name='알파팀', players=['가', '다'], user_id='1')
        self.assertTrue((await self.manager.replace_team('알파팀', edited, 0.0))[0])

        self.assertIn('연결된 팀원만', await self._confirm(self.mate))
        self.assertIn('알파팀', self.manager.teams)

    async def test_two_people_cancel_at_once(self):
        await self._apply()

        results = await asyncio.gather(self._confirm(self.mate), self._confirm(self.third), self._confirm(self.applicant))

        self.assertEqual(sum('팀 신청을 취소했습니다' in text for text in results), 1)
        self.assertEqual(sum('이미' in text for text in results), 2)
        self.assertEqual(self.manager.log_action.call_count, 1)
        self.assertEqual(len(self.applicant_user.sent), 1)

    async def test_closed_after_assignment(self):
        await self._apply()
        self.manager.is_team_assignment_started = True

        self.assertIn('조편성이 끝나', await self._confirm(self.mate))
        self.assertIn('알파팀', self.manager.teams)

    async def test_late_account_is_not_kept_for_the_next_application(self):
        await self._apply(players=('가', '나', '늦게'))
        copycat = person(9, '늦게')
        self.guild.members.append(copycat)
        self.manager.find_user_team('9', member=copycat)

        with mock.patch.object(user_team_cache, '_cache', {}), mock.patch.object(user_team_cache, 'save_json_atomic'):
            user_team_cache.save('1', self.manager.teams['알파팀'])
            self.assertEqual(sorted(user_team_cache.get('1')['accounts']), ['가', '나'])

    async def test_edit_by_late_account_gives_no_right_to_cancel(self):
        await self._apply(players=('가', '나', '늦게'))
        copycat = person(9, '늦게')
        self.guild.members.append(copycat)
        self.manager.find_user_team('9', member=copycat)
        old = self.manager.teams['알파팀']

        edited = TeamData(name='알파팀', players=['가', '나', '새이름'], user_id='1', accounts={'가': ['1'], '나': ['2'], '새이름': ['9']})
        team_accounts.keep_late(edited, old)

        self.assertEqual([self.manager.can_cancel(edited, user_id) for user_id in ('1', '2', '9')], [True, True, False])

    async def test_late_account_cannot_confirm_itself_by_submitting_an_edit(self):
        await self._apply(players=('가', '나', '늦게'))
        copycat = person(9, '늦게')
        self.guild.members.append(copycat)
        self.manager.find_user_team('9', member=copycat)
        copycat.nick = copycat.display_name = '새이름'

        for editor, expected in ((9, False), (1, True)):
            await self._edit(editor, ['가', '나', '새이름'])
            team = self.manager.teams['알파팀']
            self.assertEqual(team.account('새이름'), '9')
            self.assertEqual(self.manager.can_cancel(team, '9'), expected)
            self.assertTrue(self.manager.can_cancel(team, '2'))
            if editor == 9:
                await self._edit(1, ['가', '나', '다'])

    async def _edit(self, editor, players):
        bot = mock.Mock()
        bot.get_team_data_manager.return_value = self.manager
        with mock.patch.multiple(
            team_pipeline,
            BotManager=mock.Mock(**{'get_instance.return_value': bot}),
            _guild=lambda: self.guild,
            _validate_inputs=mock.AsyncMock(return_value=True),
            _validate_team_rules=mock.AsyncMock(return_value=(True, False)),
            _ask_accounts=mock.AsyncMock(return_value=False),
            _fetch_team_mmr_or=mock.AsyncMock(return_value=0.0),
            _apply_unverified_transition=mock.DEFAULT, _log_edit_diff=mock.DEFAULT, update_temp_message=mock.AsyncMock(),
        ), mock.patch.object(user_team_cache, 'save'):
            await team_pipeline.process_team_edit(
                SimpleNamespace(user=SimpleNamespace(id=editor)),
                original_team_name='알파팀', original_team_data=self.manager.teams['알파팀'],
                new_team_data=TeamData(name='알파팀', players=players), temp_message=mock.AsyncMock(), is_roster_change=False,
            )
