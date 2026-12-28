import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from commands import team_pipeline
from models import team_accounts, user_team_cache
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


def person(user_id, nick=None, *, global_name=None, name=None, roles=(), bot=False):
    name = name or f'user{user_id}'
    return SimpleNamespace(
        id=user_id, nick=nick, global_name=global_name, name=name,
        display_name=nick or global_name or name, roles=list(roles), bot=bot, mention=f'<@{user_id}>',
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
            mock.patch.object(user_team_cache, '_cache', {}),
            mock.patch.object(user_team_cache, 'save_json_atomic'),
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

        for _ in range(2):
            self.assertEqual(self.manager.find_user_team('4', member=late), '알파팀')
        self.assertEqual(self.alerts, [
            '팀을 신청한 뒤에 계정이 연결된 팀원이 있습니다.\n`알파팀` `늦게` <@4>\n같은 사람인지 확인해주세요.',
        ])

    async def test_restricted_member_is_reported_in_the_same_message(self):
        await self._apply(players=('가', '나', '늦게'))
        self.guild.members.append(person(4, '늦게'))
        self.warnings.is_restricted.side_effect = lambda user_id, *_: (user_id == '4', '2027-01-05')

        self.manager.fill_accounts()

        self.assertEqual(self.alerts, [
            '팀을 신청한 뒤에 계정이 연결된 팀원이 있습니다.\n`알파팀` `늦게` <@4>\n'
            '명단에 참가가 제한된 선수와 이름이 같은 사람이 있습니다.\n`알파팀` `늦게` <@4> 1월 5일 화요일까지\n'
            '같은 사람인지 확인해주세요.',
        ])

    async def test_backup_without_accounts_is_filled_after_restore(self):
        old = {'name': '알파팀', 'players': ['가', '나'], 'staff': ['다'], 'user_id': '1'}
        team, grouped = TeamData.from_dict('알파팀', old), TeamData.from_dict('알파팀', old)
        self.manager.teams = {'알파팀': team}
        self.manager.groups = [[('알파팀', grouped, 0.0)]]

        self.manager.fill_accounts()

        expected = {'가': ['1'], '나': ['2'], '다': ['3']}
        self.assertEqual((team.accounts, grouped.accounts), (expected, expected))
        self.assertEqual(TeamData.from_dict('알파팀', team.to_dict()).accounts, expected)
        self.assertEqual(len(self.alerts), 1)


class SameNameTest(AccountCase):
    def _last_team(self, **accounts):
        user_team_cache.save('1', TeamData(name='알파팀', accounts={name: [user_id] for name, user_id in accounts.items()}))

    def _undecided(self, team):
        return [(match.name, [member.id for member in match.members]) for match in team_accounts.undecided(self.guild, team)]

    async def test_applicant_comes_first_for_the_own_name(self):
        self.guild.members.append(person(9, '글로벌'))
        self.applicant.nick = self.applicant.display_name = '별명'
        self.applicant.global_name = '글로벌'
        self._last_team(글로벌='9')

        team = await self._apply(players=('글로벌', '나', '다'))

        self.assertEqual(team.accounts['글로벌'], ['1'])

    async def test_account_of_the_last_application_comes_before_the_server_nickname(self):
        self.guild.members.append(person(9, '별명', global_name='나'))
        self._last_team(나='9')

        self.assertEqual((await self._apply()).accounts['나'], ['9'])

    async def test_last_account_is_ignored_after_it_stopped_using_the_name(self):
        self.guild.members.append(person(9, '새이름'))
        self._last_team(나='9')

        self.assertEqual((await self._apply()).accounts['나'], ['2'])

    async def test_server_nickname_comes_before_the_display_name(self):
        self.guild.members.insert(0, person(9, global_name='나'))

        self.assertEqual((await self._apply()).accounts['나'], ['2'])
        self.assertEqual(self.alerts, [])

    async def test_visible_name_comes_before_the_hidden_name(self):
        self.guild.members += [person(8, '별명', global_name='라'), person(9, global_name='라')]

        self.assertEqual((await self._apply(players=('가', '나', '라'))).accounts['라'], ['9'])

    async def test_accounts_with_the_same_nickname_are_left_open(self):
        self.guild.members += [person(9, '나'), person(8, '별명', global_name='나'), person(7, '나', bot=True)]

        team = await self._apply()

        self.assertNotIn('나', team.accounts)
        self.assertEqual(self._undecided(team), [('나', [2, 9, 8])])
        self.assertFalse(self.manager.is_team_account(team, '2'))
        self.assertEqual(self.alerts, [])

    async def test_backup_with_two_accounts_is_decided_again(self):
        self.guild.members += [person(9, global_name='나'), person(8, '다')]
        team = TeamData.from_dict('알파팀', {
            'players': ['가', '나', '다'], 'user_id': '1', 'accounts': {'가': ['1'], '나': ['2', '9'], '다': ['3', '8']},
        })
        self.manager.teams = {'알파팀': team}

        self.manager.fill_accounts()

        self.assertEqual(team.member_ids, {'가': '1', '나': '2'})
        self.assertEqual(self._undecided(team), [('다', [3, 8])])

    async def test_account_that_left_the_server_is_replaced(self):
        team = await self._apply()
        self.guild.members.remove(self.mate)
        self.manager.fill_accounts()
        self.assertEqual(team.accounts['나'], ['2'])

        self.guild.members.append(person(9, '나'))
        self.manager.fill_accounts()
        self.assertEqual(team.accounts['나'], ['9'])

    async def test_account_decided_after_the_assignment_gets_the_group_role(self):
        twin = person(9, '나')
        self.guild.members.append(twin)
        team = await self._apply()
        self.manager.groups = [[('베타팀', TeamData(name='베타팀'), 0.0)], [('알파팀', team, 0.0)]]
        self.manager.is_team_assignment_started = True
        change = manager_module.BotManager.get_instance().get_team_processor.return_value.discord_service.change_group_role
        change.side_effect = lambda *_: self._nothing()
        twin.nick = twin.display_name = '새이름'

        self.manager.fill_accounts()

        change.assert_called_once_with(self.guild, 'B', {'2'})

    async def test_member_who_left_after_the_assignment_keeps_the_account(self):
        team = await self._apply()
        self.manager.is_team_assignment_started = True
        self.guild.members.remove(self.mate)
        self.guild.members.append(person(9, '나'))

        self.manager.fill_accounts()

        self.assertEqual(team.accounts['나'], ['2'])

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


class RestrictionTest(AccountCase):
    def setUp(self):
        super().setUp()
        self.guild.members.append(person(9, '별명', global_name='나'))

    def _restrict(self, restricted):
        self.warnings.is_restricted.side_effect = (
            lambda user_id, name, when: (True, '2026-12-31') if user_id == restricted else (False, None)
        )

    async def _check(self, team, previous=None):
        return await self.manager.check_member_restrictions(manager_module.get_current_kst_time(), team, previous)

    async def test_namesake_is_reported_once_without_a_refusal(self):
        self._restrict('9')

        await self._apply()
        await self.manager.remove_team('알파팀')
        team = await self._apply()

        self.assertTrue((await self._check(team))[0])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn('참가가 제한된 선수와 이름이 같은', self.alerts[0])
        self.assertIn('`알파팀` `나` <@9> 12월 31일', self.alerts[0])

    async def test_saved_account_is_refused_even_under_another_name(self):
        self._restrict('2')
        self.mate.nick = self.mate.display_name = '새이름'

        allowed, text = await self._check(TeamData(name='알파팀', players=['가', '나', '다'], accounts={'나': ['2']}))

        self.assertFalse(allowed)
        self.assertIn('**나**: 12월 31일', text)

    async def test_edit_checks_the_name_whose_account_changed(self):
        self._restrict('9')
        before = await self._apply()
        after = TeamData(name='알파팀', players=before.players, accounts={**before.accounts, '나': ['9']})

        self.assertTrue((await self._check(before, before))[0])
        self.assertFalse((await self._check(after, before))[0])

    async def test_name_waiting_for_a_choice_is_not_refused(self):
        self.guild.members.append(person(8, '나'))
        self._restrict(None)

        self.assertTrue((await self._check(TeamData(name='알파팀', players=['나'])))[0])

    async def test_failed_alert_does_not_fail_the_application(self):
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

    async def test_name_taken_by_another_person_stays_with_the_saved_account(self):
        await self._apply()
        self.mate.nick = self.mate.display_name = '새이름'
        self.guild.members.append(person(9, '나'))

        edited = await self._replace(('가', '나', '다'))

        self.assertEqual(edited.accounts['나'], ['2'])
        match, = team_accounts.same_names(self.guild, edited)
        self.assertEqual((match.account, [member.id for member in match.members]), ('2', [2, 9]))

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

    async def test_name_without_a_decided_account_gets_no_role_and_is_reported(self):
        role = FakeRole(name='A조')
        self.guild.members.append(person(9, '나'))
        team = await self._apply()
        self.guild.roles = [role]
        service = DiscordService(processor=SimpleNamespace(client=None), team_data_manager=SimpleNamespace())
        service._apply_role_updates = mock.AsyncMock(return_value=[])

        with mock.patch.object(discord_service.settings, 'GROUP_CHANNEL_IDS', {'A': 1}):
            await service.handle_discord_roles(self.guild, [[('알파팀', team, 0.0)]])

        self.assertEqual({member.id for member, _, _ in service._apply_role_updates.await_args.args[0]}, {1, 3})
        self.assertEqual(self.alerts, [
            '계정이 정해지지 않아 조 역할을 주지 않았습니다.\n`알파팀` `나` <@2> <@9>\n'
            '로스터 변경에서 계정을 선택해주세요.'
        ])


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

    async def test_player_who_left_the_server_is_sanctioned_with_the_saved_account(self):
        team = await self._apply()
        self.guild.members.remove(self.mate)
        for namesakes in ([person(9, '나')], [person(9, '나'), person(8, '나')]):
            self.guild.members[2:] = namesakes

            _, add = await self._sanction(team, ['나'])

            self.assertEqual(add.await_args.kwargs['target_id'], '2')

    async def test_name_with_several_accounts_is_left_to_the_operator(self):
        self.guild.members.append(person(9, '나'))
        team = await self._apply()

        line, add = await self._sanction(team, ['나'])

        add.assert_not_awaited()
        self.assertIn('나', line)


if __name__ == '__main__':
    unittest.main()
