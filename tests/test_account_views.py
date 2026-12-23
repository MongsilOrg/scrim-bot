import unittest
from datetime import datetime
from unittest import mock

import discord

from commands import team_pipeline
from commands.ui.account_views import AccountResultView, AccountSelectView
from models import role_requests, team_data_manager as manager_module, user_team_cache
from models.team_accounts import NameMatch
from models.team_data import TeamData
from tests.test_team_accounts import AccountCase, person, text_of
from utils.helpers import KST


class FakeMessage:
    """임시 메시지 하나. 어느 토큰으로 고치든 마지막 화면이 남음"""

    def __init__(self):
        self.view = None

    async def edit(self, *, view, **_):
        self.view = view

    def click(self, user):
        interaction = mock.Mock(user=user)
        responded = []

        async def respond(**kwargs):
            if responded:
                raise discord.InteractionResponded(interaction)
            responded.append(True)
            if kwargs:
                await self.edit(**kwargs)

        interaction.response.edit_message = interaction.response.defer = respond
        interaction.edit_original_response = self.edit
        interaction.original_response = mock.AsyncMock(return_value=self)
        return interaction


def button(view):
    return next((item for item in view.walk_children() if isinstance(item, discord.ui.Button)), None)


class AccountFlowTest(AccountCase):
    def setUp(self):
        super().setUp()
        self.applicant.nick = self.applicant.display_name = '가'
        self.twin = person(9, '나')
        self.guild.members += [self.twin, person(4, '라')]
        self.message = FakeMessage()
        self.manager.log_action = mock.Mock()
        self.manager.is_maintenance = False
        bot = mock.Mock()
        bot.get_team_data_manager.return_value = self.manager
        bot.get_client.return_value.get_guild.return_value = self.guild
        processor = bot.get_team_processor.return_value
        processor.is_test_account.return_value = False
        self.roles = processor.discord_service.change_group_role = mock.AsyncMock()
        processor.discord_service.rename_group_voice_channel = mock.AsyncMock()
        self.recorded = mock.patch.object(team_pipeline, '_record_roster_change').start()
        self.sanction = mock.patch.object(
            team_pipeline, 'apply_roster_warnings', mock.AsyncMock(return_value='1명에게 주의를 부여했습니다.'),
        ).start()
        for target in (
            mock.patch.object(team_pipeline, 'BotManager', **{'get_instance.return_value': bot}),
            mock.patch.object(team_pipeline, 'validate_members_api', mock.AsyncMock(return_value=([], False))),
            mock.patch.object(team_pipeline, '_fetch_team_mmr_or', mock.AsyncMock(return_value=7000.0)),
            mock.patch.object(team_pipeline, 'schedule_mmr_refresh'),
            mock.patch.object(team_pipeline, '_update_mmr_message_for_individual_team', mock.AsyncMock()),
            mock.patch.object(team_pipeline, 'update_group_announcement', mock.AsyncMock()),
            mock.patch.object(role_requests, 'approved_members', return_value=set()),
            mock.patch.object(role_requests, 'sanctioned_out', return_value=set()),
            mock.patch.object(role_requests, 'rename_team'),
            mock.patch.object(role_requests, 'mark_roster_sanctioned'),
        ):
            target.start()
        self.addCleanup(mock.patch.stopall)
        team_pipeline._failed_inputs.clear()

    async def _register(self, players=('가', '나', '다')):
        team = TeamData(name='알파팀', players=list(players))
        await team_pipeline.process_team_registration(mock.Mock(user=self.applicant), team, self.message)

    async def _edit(self, players, *, user=None, **options):
        await team_pipeline.process_team_edit(
            mock.Mock(user=user or self.applicant), original_team_name='알파팀',
            original_team_data=self.manager.teams['알파팀'], new_team_data=TeamData(name='알파팀', players=list(players)),
            temp_message=self.message, **{'is_roster_change': False, **options},
        )

    async def _choose(self, user_id, *, index=0, user=None):
        view = self.message.view
        view.selects[index]._values = [str(user_id)]
        await view.selects[index].callback(self.message.click(user or self.applicant))

    async def _submit(self, user=None):
        await button(self.message.view).callback(self.message.click(user or self.applicant))

    async def test_team_is_saved_only_after_the_account_is_chosen(self):
        await self._register()

        view = self.message.view
        self.assertIsInstance(view, AccountSelectView)
        self.assertEqual(self.manager.teams, {})
        self.assertTrue(button(view).disabled)
        self.assertIn('`나`\n<@2> `user2`\n<@9> `user9`', text_of(view))

        await self._choose(9)
        self.assertFalse(button(self.message.view).disabled)
        self.assertEqual(self.manager.teams, {})
        await self._submit()

        self.assertEqual(self.manager.teams['알파팀'].member_ids, {'가': '1', '나': '9', '다': '3'})
        self.assertEqual(user_team_cache.get('1')['accounts']['나'], ['9'])
        self.assertEqual(self.manager.log_action.call_args.kwargs['ids'], {'가': '1', '나': '9', '다': '3'})
        self.assertIn('팀을 신청했습니다.', text_of(self.message.view))
        self.assertTrue(text_of(self.message.view).endswith('\n\n`나` <@9> `user9`'))
        self.assertIsNone(team_pipeline.recall_failed_input('1'))

    async def test_next_application_is_not_asked_again(self):
        await self._register()
        await self._choose(9)
        await self._submit()
        await self.manager.remove_team('알파팀')

        await self._register()

        self.assertEqual(self.manager.teams['알파팀'].account('나'), '9')

    async def test_every_name_needs_a_choice(self):
        self.guild.members.append(person(8, '다'))
        await self._register()

        await self._choose(2)
        self.assertTrue(button(self.message.view).disabled)
        await self._choose(8, index=1)
        self.assertFalse(button(self.message.view).disabled)

    async def test_choice_after_the_deadline_is_refused(self):
        self.manager.scrim_month, self.manager.scrim_day = 12, 23
        with mock.patch.object(team_pipeline, 'get_current_kst_time', return_value=datetime(2026, 12, 23, 16, 58, tzinfo=KST)):
            await self._register()
        await self._choose(9)
        late = datetime(2026, 12, 23, 17, 0, tzinfo=KST)
        with mock.patch.object(team_pipeline, 'get_current_kst_time', return_value=late):
            await self._submit()

        self.assertEqual(self.manager.teams, {})
        self.assertIn(manager_module.DEADLINE_PASSED_MSG, text_of(self.message.view))

    async def test_timeout_saves_nothing_and_keeps_the_input(self):
        await self._register()
        await self._choose(9)
        await self.message.view.on_timeout()

        self.assertEqual(self.manager.teams, {})
        self.assertEqual(
            text_of(self.message.view), '## 시간 초과\n10분 안에 계정을 선택하지 않아 팀을 신청하지 못했습니다.\n신청 및 수정을 다시 눌러주세요.',
        )
        self.assertEqual(team_pipeline.recall_failed_input('1')['players'], ['가', '나', '다'])

    async def test_timeout_of_an_edit_keeps_the_team(self):
        await self._register(('가', '다', '라'))
        before = self.manager.teams['알파팀']
        await self._edit(('가', '나', '다'))
        await self.message.view.on_timeout()

        self.assertIs(self.manager.teams['알파팀'], before)
        self.assertIn('10분 안에 계정을 선택하지 않아 팀을 수정하지 못했습니다.', text_of(self.message.view))

    async def test_own_name_is_not_shown_on_the_card(self):
        self.guild.members.append(person(8, '가'))
        self.guild.members.remove(self.twin)

        await self._register()

        self.assertIsNone(button(self.message.view))
        self.assertNotIn('<@', text_of(self.message.view))

    async def _registered_with_a_hidden_namesake(self):
        self.twin.nick, self.twin.global_name, self.twin.display_name = '별명', '나', '별명'
        await self._register()
        self.assertEqual(self.manager.teams['알파팀'].account('나'), '2')
        self.assertIsInstance(self.message.view, AccountResultView)

    async def test_account_decided_by_the_order_can_be_changed_on_the_card(self):
        await self._registered_with_a_hidden_namesake()
        await self._submit()
        view = self.message.view
        self.assertEqual([option.description for option in view.selects[0].options], [None, '별명 별명'])
        self.assertEqual([option.default for option in view.selects[0].options], [True, False])
        self.assertEqual(button(view).label, '저장')

        await self._choose(9)
        # 화면을 열어 둔 사이 다른 팀원이 명단을 바꿈
        self.guild.members.append(person(5, '코치'))
        self.manager.teams['알파팀'].staff.append('코치')
        self.manager.fill_accounts()
        await self._submit()

        team = self.manager.teams['알파팀']
        self.assertEqual((team.account('나'), team.staff), ('9', ['코치']))
        self.assertIn('계정 변경: 나', text_of(self.message.view))
        self.assertEqual(self.manager.log_action.call_args.kwargs['change'], '계정 변경 나')

    async def test_timeout_of_the_change_keeps_the_account(self):
        await self._registered_with_a_hidden_namesake()
        await self._submit()
        await self.message.view.on_timeout()

        self.assertEqual(text_of(self.message.view), '## 시간 초과\n10분 안에 저장하지 않아 계정을 변경하지 않았습니다.')
        self.assertEqual(self.manager.teams['알파팀'].account('나'), '2')

    async def test_member_who_left_is_asked_again_when_several_accounts_remain(self):
        await self._registered_with_a_hidden_namesake()
        self.guild.members.remove(self.mate)
        self.guild.members += [person(7, '나'), person(8, '나')]

        await self._edit(('가', '나', '다'))
        self.assertIsInstance(self.message.view, AccountSelectView)
        await self._choose(8)
        await self._submit()

        self.assertEqual(self.manager.teams['알파팀'].account('나'), '8')

    async def test_roster_change_keeps_the_account_of_a_player_who_left(self):
        self.guild.members.remove(self.twin)
        await self._register()
        self.guild.members.remove(self.mate)
        self.manager.is_team_assignment_started = True
        operator = person(50, '운영진')
        for namesakes in ([person(7, '나')], [person(8, '나')]):
            self.guild.members += namesakes
            self.manager.groups = [[('알파팀', self.manager.teams['알파팀'], 7000.0)]]

            await self._edit(('가', '나', '라'), user=operator, is_roster_change=True, group_letter='A')

            self.assertEqual(self.manager.teams['알파팀'].member_ids, {'가': '1', '나': '2', '라': '4'})
            self.assertNotIsInstance(self.message.view, AccountSelectView)

    async def test_timeout_of_the_card_removes_the_button_only(self):
        await self._registered_with_a_hidden_namesake()
        before = text_of(self.message.view)
        await self.message.view.on_timeout()

        self.assertIsNone(button(self.message.view))
        self.assertEqual(text_of(self.message.view), before)

    async def test_operator_changing_the_account_moves_the_group_role(self):
        await self._registered_with_a_hidden_namesake()
        self.manager.groups = [[('알파팀', self.manager.teams['알파팀'], 7000.0)]]
        self.manager.is_team_assignment_started = True
        operator = person(50, '운영진')

        await self._edit(('가', '나', '다'), user=operator, is_roster_change=True, group_letter='A')
        self.assertEqual(self.roles.await_args.args[2:4], (set(), set()))
        await self._submit(operator)
        await self._choose(9, user=operator)
        await self._submit(operator)

        self.assertEqual(self.roles.await_args.args[1:], ('A', {'9'}, {'2'}, {'1', '9', '3'}))
        self.assertEqual(self.manager.groups[0][0][1].account('나'), '9')

    async def test_roster_change_asks_before_the_sanction(self):
        await self._register(('가', '다', '라'))
        self.manager.groups = [[('알파팀', self.manager.teams['알파팀'], 7000.0)]]
        self.manager.is_team_assignment_started = True
        operator = person(50, '운영진')

        await self._edit(('가', '다', '나'), user=operator, is_roster_change=True, group_letter='A', apply_warning=True)
        self.assertEqual(button(self.message.view).label, '저장')
        self.sanction.assert_not_awaited()
        await self._choose(2, user=operator)
        await self._submit(operator)

        self.assertEqual(self.sanction.await_args.args[2], ['라'])
        self.assertEqual(self.roles.await_args.args[2:4], ({'2'}, set()))
        self.assertIsInstance(self.message.view, AccountResultView)
        self.assertIn('1명에게 주의를 부여했습니다.', text_of(self.message.view))


class AccountSelectLimitTest(unittest.IsolatedAsyncioTestCase):
    async def test_screen_stays_within_the_limits_of_discord(self):
        members = [person(10 ** 18 + n, '가' * 32, global_name='나' * 32, name='a' * 32) for n in range(40)]
        matches = [NameMatch('팀', f'{n}' * 16, members, '') for n in range(15)]

        view = AccountSelectView(matches, label='저장', closed_text='', on_submit=mock.AsyncMock())

        self.assertLessEqual(view.total_children_count, 40)
        self.assertLessEqual(len(text_of(view)), 4000)
        self.assertTrue(all(len(select.options) == 25 for select in view.selects))
        self.assertTrue(all(len(option.description) <= 100 for select in view.selects for option in select.options))


if __name__ == '__main__':
    unittest.main()
