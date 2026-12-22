import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from commands import team_pipeline
from models import team_accounts
from models import team_data_manager as manager_module
from models.team_data import TeamData
from services import discord_service
from services.discord_service import DiscordService
from tests.test_pipeline_concurrency import make_manager


class FakeRole(SimpleNamespace):
    def __hash__(self):
        return hash(self.name)

    def is_default(self):
        return False


def person(user_id, nick=None, *, global_name=None, name=None, roles=()):
    name = name or f'user{user_id}'
    return SimpleNamespace(
        id=user_id, nick=nick, global_name=global_name, name=name,
        display_name=nick or global_name or name, roles=list(roles),
    )


class FakeGuild(SimpleNamespace):
    def get_member(self, user_id):
        return next((member for member in self.members if member.id == user_id), None)


def text_of(view):
    return '\n'.join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


class AccountCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.applicant = person(1, '가')
        self.mate = person(2, '나')
        self.third = person(3, '다')
        self.guild = FakeGuild(members=[self.applicant, self.mate, self.third])
        self.manager = make_manager()
        self.manager.client = SimpleNamespace(get_guild=lambda _: self.guild)
        self.alerts = []
        self.manager.spawn_task = lambda coro, keep=False: coro.close()
        self.warnings = mock.Mock()
        self.warnings.is_restricted.return_value = (False, None)
        bot = mock.Mock()
        bot.get_warning_manager.return_value = self.warnings
        for target in (
            mock.patch.object(manager_module, 'BotManager', **{'get_instance.return_value': bot}),
            mock.patch.object(manager_module.alerts, 'send', self._alert),
        ):
            target.start()
            self.addCleanup(target.stop)

    async def _nothing(self):
        return None

    def _alert(self, _client, view):
        self.alerts.append(text_of(view))
        return self._nothing()

    async def _apply(self, name='알파팀', players=('가', '나', '다'), staff=(), user_id=1):
        team = TeamData(name=name, players=list(players), staff=list(staff))
        ok, reason = await self.manager.add_team(name, team, SimpleNamespace(id=user_id))
        self.assertTrue(ok, reason)
        return self.manager.teams[name]


class FindTeamTest(AccountCase):
    async def test_account_renamed_after_the_application_does_not_get_the_team(self):
        await self._apply()
        copycat = person(9, '나')
        self.guild.members.append(copycat)

        self.assertIsNone(self.manager.find_user_team('9', member=copycat))
        self.assertFalse(self.manager.is_team_account(self.manager.teams['알파팀'], '9'))
        self.assertEqual(self.manager.find_user_team('2', member=self.mate), '알파팀')

    async def test_member_keeps_the_team_after_changing_the_nickname(self):
        await self._apply()
        self.mate.nick = self.mate.display_name = '새이름'

        self.assertEqual(self.manager.find_user_team('2', member=self.mate), '알파팀')

    async def test_name_missing_in_the_server_is_filled_when_the_member_joins(self):
        await self._apply(players=('가', '나', '늦게'))
        self.assertNotIn('늦게', self.manager.teams['알파팀'].accounts)
        late = person(4, '늦게')
        self.guild.members.append(late)

        self.assertEqual(self.manager.find_user_team('4', member=late), '알파팀')

    async def test_backup_without_accounts_is_filled_after_restore(self):
        old = {'name': '알파팀', 'players': ['가', '나'], 'staff': ['다'], 'user_id': '1'}
        team, grouped = TeamData.from_dict('알파팀', old), TeamData.from_dict('알파팀', old)
        self.manager.teams = {'알파팀': team}
        self.manager.groups = [[('알파팀', grouped, 0.0)]]

        self.manager.fill_accounts()

        expected = {'가': ['1'], '나': ['2'], '다': ['3']}
        self.assertEqual((team.accounts, grouped.accounts), (expected, expected))
        self.assertEqual(TeamData.from_dict('알파팀', team.to_dict()).accounts, expected)
        self.assertEqual(self.alerts, [])


class SameNameTest(AccountCase):
    async def test_server_nickname_wins_over_the_global_name(self):
        self.guild.members.append(person(9, '다른별명', global_name='나'))

        team = await self._apply()

        self.assertEqual(team.accounts['나'], ['2'])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn('`나` <@2>, 제외 <@9>', self.alerts[0])

    async def test_accounts_sharing_a_nickname_are_kept_and_reported_once(self):
        self.guild.members.append(person(9, '나'))

        team = await self._apply()
        await self.manager.remove_team('알파팀')
        await self._apply()

        self.assertEqual(team.accounts['나'], ['2', '9'])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn('같은 이름 확인', self.alerts[0])
        self.assertIn('`나` <@2> <@9>', self.alerts[0])

    async def test_applicant_is_always_accepted_for_the_own_name(self):
        self.guild.members.append(person(9, '글로벌'))
        self.applicant.nick, self.applicant.global_name = '별명', '글로벌'
        self.applicant.display_name = '별명'

        team = await self._apply(players=('글로벌', '나', '다'))

        self.assertEqual(team.accounts['글로벌'], ['1'])

    async def test_shared_name_cannot_edit_until_one_account_is_left(self):
        impostor = person(9, '나')
        self.guild.members.append(impostor)
        team = await self._apply()
        for member in (self.mate, impostor):
            self.assertIsNone(self.manager.find_user_team(str(member.id), member=member))
            self.assertFalse(self.manager.is_team_account(team, str(member.id)))
        self.assertEqual(self.manager.find_user_team('1', member=self.applicant), '알파팀')

        impostor.nick = impostor.display_name = '바꾼이름'
        self.guild.members.append(person(10, '나'))

        self.assertEqual(self.manager.find_user_team('2', member=self.mate), '알파팀')
        self.assertIsNone(self.manager.find_user_team('9', member=impostor))
        self.assertEqual(team_accounts.account_ids(team, guild=self.guild), {'1', '2', '3'})

        # 서버 별명을 바꿔도 전역 이름은 그대로일 수 있음
        impostor.global_name = '나'
        self.assertEqual(self.manager.find_user_team('2', member=self.mate), '알파팀')

        # 저장한 계정은 그대로라 별명을 되돌리면 다시 막고, 제재 대상은 운영진이 고름
        impostor.nick = impostor.display_name = '나'
        self.assertIsNone(self.manager.find_user_team('2', member=self.mate))
        self.assertEqual(team_accounts.account_ids(team, ['나']), {'2', '9'})

    async def test_global_name_of_the_applicant_does_not_take_the_name_of_a_player(self):
        self.applicant.global_name = '나'

        team = await self._apply()

        self.assertEqual(team.accounts['나'], ['2'])
        self.assertEqual(self.manager.find_user_team('2', member=self.mate), '알파팀')

    async def test_name_of_an_absent_player_is_not_given_to_another_player(self):
        self.applicant.global_name = '나'
        self.guild.members.remove(self.mate)

        team = await self._apply()
        self.assertNotIn('나', team.accounts)

        self.guild.members.append(self.mate)
        self.manager.fill_accounts()
        self.assertEqual(team.accounts['나'], ['2'])

    async def test_player_whose_nickname_belongs_to_another_account_is_found_by_the_global_name(self):
        team = await self._apply()
        self.guild.members.append(person(9, '나', global_name='엠나'))
        team.players.append('엠나')

        self.manager.fill_accounts()

        self.assertEqual((team.accounts['나'], team.accounts['엠나']), (['2'], ['9']))

    async def test_restricted_account_with_the_same_name_is_reported_without_a_refusal(self):
        self.guild.members.append(person(9, '나'))
        self.warnings.is_restricted.side_effect = (
            lambda user_id, name, when: (True, '2026-12-31') if user_id == '9' else (False, None)
        )

        await self._apply()

        self.assertIn('알파팀', self.manager.teams)
        restricted = [text for text in self.alerts if '참가 제한 확인' in text]
        self.assertEqual(len(restricted), 1)
        self.assertIn('`나` <@9> 12월 31일', restricted[0])

    async def test_restricted_sub_is_reported_even_under_another_name(self):
        self.warnings.is_restricted.side_effect = (
            lambda user_id, name, when: (True, '2026-12-31') if user_id == '9' else (False, None)
        )

        self.manager.report_restricted('알파팀', [person(8, '대타'), person(9, '새이름')])

        self.assertEqual(len(self.alerts), 1)
        self.assertIn('`알파팀` `새이름` <@9> 12월 31일', self.alerts[0])

    async def test_failed_alert_does_not_fail_the_application(self):
        self.guild.members.append(person(9, '나'))
        self.warnings.is_restricted.side_effect = RuntimeError('broken')

        with self.assertLogs('scrim-bot.team_data_manager', level='ERROR'):
            await self._apply()

        self.assertIn('알파팀', self.manager.teams)


class EditTest(AccountCase):
    async def _replace(self, players):
        edited = TeamData(name='알파팀', players=list(players), user_id='1')
        ok, reason = await self.manager.replace_team('알파팀', edited, 0.0)
        self.assertTrue(ok, reason)
        return edited

    async def test_edit_keeps_the_accounts_of_the_players_who_stay(self):
        await self._apply()
        self.guild.members += [person(9, '나'), person(4, '라')]

        edited = await self._replace(('가', '나', '라'))

        self.assertEqual(edited.accounts, {'가': ['1'], '나': ['2'], '라': ['4']})
        self.assertEqual(self.alerts, [])

    async def test_name_handed_to_another_person_is_matched_again(self):
        await self._apply()
        self.mate.nick = self.mate.display_name = '새이름'
        self.guild.members.append(person(9, '나'))

        edited = await self._replace(('가', '나', '다'))

        self.assertEqual(edited.accounts['나'], ['9'])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn('팀원 계정 확인', self.alerts[0])
        self.assertIn('`나` <@9>, 전에 저장한 계정 <@2>', self.alerts[0])

    async def test_renamed_player_stays_when_another_player_is_replaced(self):
        await self._apply()
        self.mate.nick = self.mate.display_name = '새이름'
        self.guild.members.append(person(4, '라'))

        edited = await self._replace(('가', '나', '라'))

        self.assertEqual(edited.accounts, {'가': ['1'], '나': ['2'], '라': ['4']})

    async def test_sub_from_a_reserve_team_belongs_to_the_team_saved_last(self):
        await self._apply()
        spare = person(5, 's1')
        self.guild.members.append(spare)
        await self._apply('예비팀', players=('s1', 's2', 's3'), user_id=50)
        edited = TeamData(name='알파팀', players=['가', '나', 's1'], user_id='1')

        ok, reason = await self.manager.replace_team('알파팀', edited, 0.0, enforce_rules=False)

        self.assertTrue(ok, reason)
        self.assertEqual(self.manager.find_user_team('5', member=spare), '알파팀')

    async def test_applicant_of_a_reserve_team_who_subs_in_belongs_to_the_other_team(self):
        await self._apply()
        spare = person(5, 's1')
        self.guild.members.append(spare)
        await self._apply('예비팀', players=('s1', 's2', 's3'), user_id=5)
        self.manager.groups = [[('알파팀', self.manager.teams['알파팀'], 0.0)]]
        self.assertEqual(self.manager.find_user_team('5', member=spare), '예비팀')

        edited = TeamData(name='알파팀', players=['가', '나', 's1'], user_id='1')
        ok, reason = await self.manager.replace_team('알파팀', edited, 0.0, enforce_rules=False)

        self.assertTrue(ok, reason)
        self.assertEqual(self.manager.find_user_team('5', member=spare), '알파팀')

    async def _submit_edit(self, user_id):
        team = self.manager.teams['알파팀']
        update = mock.AsyncMock()
        bot = mock.Mock()
        bot.get_team_data_manager.return_value = self.manager
        with mock.patch.object(team_pipeline, 'BotManager', **{'get_instance.return_value': bot}), \
                mock.patch.object(team_pipeline, 'update_temp_message', update), \
                mock.patch.object(team_pipeline, '_validate_inputs', mock.AsyncMock(return_value=False)) as validate:
            await team_pipeline.process_team_edit(
                SimpleNamespace(user=SimpleNamespace(id=user_id)),
                group_letter=None,
                original_team_name='알파팀',
                original_team_data=team,
                new_team_data=TeamData(name='알파팀', players=['가', '나', '다']),
                temp_message=mock.Mock(),
                is_roster_change=False,
            )
        return update, validate

    async def test_edit_submitted_by_an_account_outside_the_team_is_refused(self):
        await self._apply()

        update, validate = await self._submit_edit(9)

        self.assertEqual(update.await_args.args[1], team_pipeline.NOT_TEAM_ACCOUNT_TEXT)
        validate.assert_not_awaited()

    async def test_edit_submitted_by_a_member_of_the_team_goes_on(self):
        await self._apply()

        update, validate = await self._submit_edit(2)

        update.assert_not_awaited()
        validate.assert_awaited_once()


class GroupRoleTest(AccountCase):
    async def test_group_role_goes_to_the_saved_accounts_only(self):
        role = FakeRole(name='A조')
        team = await self._apply()
        copycat = person(9, '나', roles=[role])
        self.guild.members.append(copycat)
        self.guild.roles = [role]
        service = DiscordService(processor=SimpleNamespace(client=None), team_data_manager=SimpleNamespace())
        service._apply_role_updates = mock.AsyncMock(return_value=[])

        with mock.patch.object(discord_service.settings, 'GROUP_CHANNEL_IDS', {'A': 1}):
            await service.handle_discord_roles(self.guild, [[('알파팀', team, 0.0)]])

        updates = service._apply_role_updates.await_args.args[0]
        self.assertEqual(
            sorted((member.id, bool(remove), bool(add)) for member, remove, add in updates),
            [(1, False, True), (2, False, True), (3, False, True), (9, True, False)],
        )


class SanctionTargetTest(AccountCase):
    async def _sanction(self, team, players):
        bot = mock.Mock()
        bot.get_client.return_value.get_guild.return_value = self.guild
        add = bot.get_warning_manager.return_value.add_warning = mock.AsyncMock(return_value=(True, '', None, 0))
        interaction = SimpleNamespace(user=SimpleNamespace(display_name='운영진', name='admin'))
        with mock.patch.object(team_pipeline, 'BotManager', **{'get_instance.return_value': bot}), \
                mock.patch.object(team_pipeline, 'send_sanction_dm', mock.AsyncMock(return_value=True)):
            line = await team_pipeline.apply_roster_warnings(interaction, team, players, '대타')
        return line, add

    async def test_sanction_follows_the_saved_account_after_the_name_was_copied(self):
        team = await self._apply()
        self.mate.nick = self.mate.display_name = '새이름'
        self.guild.members.append(person(9, '나'))

        _, add = await self._sanction(team, ['나'])

        self.assertIn('2', add.await_args.args + tuple(add.await_args.kwargs.values()))
        self.assertNotIn('9', add.await_args.args + tuple(add.await_args.kwargs.values()))

    async def test_name_with_several_accounts_is_left_to_the_operator(self):
        self.guild.members.append(person(9, '나'))
        team = await self._apply()

        line, add = await self._sanction(team, ['나'])

        add.assert_not_awaited()
        self.assertIn('나', line)


if __name__ == '__main__':
    unittest.main()
