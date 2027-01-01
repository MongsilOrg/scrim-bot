import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import discord

from commands import team_pipeline
from commands.ui.seed_views import SeedCheckView
from models import team_data_manager as manager_module
from models.team_data import TeamData
from models.team_processor import TeamProcessor
from services import labs_ops, labs_renames, seed_check
from tests.test_team_accounts import AccountCase, person
from utils.helpers import KST

ROSTER = ['은하수길', '모래시계탑', '카이로행', '라벤더차']
LUMIERE = {'team_name': 'Lumiere', 'players': ROSTER}
TRIO = {'team_name': 'Trio', 'players': ['종이배', '연필깎이', '노을바다']}
QNA = '<#1092450904982163527>에 글을 남겨주세요.'
ASK = [
    '이대로 신청하면 **Lumiere** 시드권을 받지 못합니다.\n빠진 선수: **카이로행**\n시드 명단에 없는 선수: **나침반**',
    f'시드 명단이 잘못됐다면 시드 명단으로 신청한 뒤 {QNA}',
]


def texts(view):
    return [item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)]


class FakeMessage:
    def __init__(self):
        self.views = []

    async def edit(self, *, view, **_):
        self.views.append(view)

    @property
    def last(self):
        return texts(self.views[-1])


class SeedCase(AccountCase):
    def setUp(self):
        super().setUp()
        people = ['은하수길', '모래시계탑', '카이로행', '라벤더차', '나침반', '바람개비', '도토리묵', '종이배', '연필깎이', '노을바다']
        self.people = {name: person(uid, name) for uid, name in enumerate(people, 1)}
        self.user = self.people['은하수길']
        self.guild.members = list(self.people.values())
        self.now = datetime(2027, 1, 2, 15, 0, tzinfo=KST)
        self.manager.scrim_month, self.manager.scrim_day = 1, 2
        self.manager.is_maintenance = False
        self.manager.log_action = mock.Mock()
        self.manager.save_backup = mock.Mock()
        self.seeds = [LUMIERE, TRIO]
        self.past = {}
        self.missing = []
        self.processor = TeamProcessor.__new__(TeamProcessor)
        bot = mock.Mock()
        bot.get_team_data_manager.return_value = self.manager
        bot.get_team_processor.return_value = self.processor
        bot.get_warning_manager.return_value = self.warnings
        bot.get_client.return_value = self.manager.client
        for target in (
            mock.patch.object(team_pipeline, 'BotManager', **{'get_instance.return_value': bot}),
            mock.patch.object(manager_module, 'BotManager', **{'get_instance.return_value': bot}),
            mock.patch.object(team_pipeline, 'get_current_kst_time', lambda: self.now),
            mock.patch.object(manager_module, 'get_current_kst_time', lambda: self.now),
            mock.patch.object(team_pipeline, 'validate_members_api', self._api),
            mock.patch.object(team_pipeline, '_fetch_team_mmr_or', mock.AsyncMock(return_value=9214.0)),
            mock.patch.object(labs_ops, 'seeds', lambda: self.seeds),
            mock.patch.object(labs_ops, 'tests', lambda: {}),
            mock.patch.object(labs_renames, 'history', lambda: labs_renames.History(names=self.past)),
            mock.patch.dict(team_pipeline._failed_inputs, clear=True),
        ):
            target.start()
            self.addCleanup(target.stop)

    async def _api(self, members, **_):
        return [name for name in members if name in self.missing], False

    def click(self, message, user=None):
        return SimpleNamespace(
            user=user or self.user, original_response=mock.AsyncMock(return_value=message),
            response=SimpleNamespace(
                edit_message=mock.AsyncMock(), defer=mock.AsyncMock(), send_message=mock.AsyncMock(), is_done=lambda: True,
            ),
            followup=SimpleNamespace(send=mock.AsyncMock()),
        )

    async def register(self, players, staff=('도토리묵',), name='달토끼단', user=None):
        message = FakeMessage()
        team = TeamData(name=name, players=list(players), staff=list(staff))
        await team_pipeline.process_team_registration(self.click(message, user), team, message)
        return message

    async def edit(self, players, staff=('도토리묵',), **kwargs):
        message = FakeMessage()
        await team_pipeline.process_team_edit(
            self.click(message), original_team_name='달토끼단', original_team_data=self.manager.teams['달토끼단'],
            new_team_data=TeamData(name='달토끼단', players=list(players), staff=list(staff)),
            temp_message=message, **{'is_roster_change': False, **kwargs},
        )
        return message

    async def press(self, message, button, user=None):
        click = self.click(message, user)
        await getattr(message.views[-1], button).callback(click)
        return click

    def rename(self, old, new):
        member = self.people[old]
        member.nick = member.display_name = new
        self.past[str(member.id)] = {old: (old, 1)}

    def saved(self):
        team = self.manager.teams['달토끼단']
        return team.players, team.staff


class RegisterTest(SeedCase):
    async def test_result_shows_registered_seed_name(self):
        message = await self.register(ROSTER)
        self.assertEqual(message.last, [
            '**달토끼단** 팀을 신청했습니다.\n선수: 은하수길, 모래시계탑, 카이로행, 라벤더차\n스태프: 도토리묵\n'
            '시드권: **Lumiere**\n팀 평균 MMR: **9214**',
        ])

    async def test_result_without_seed(self):
        for seeds, line in (
            ([TRIO], '시드권: 없음\n'), ([], ''),
            (None, '시드권: 확인하지 못함\n시드권은 조편성 때 다시 확인합니다.\n'),
        ):
            with self.subTest(seeds=seeds):
                self.manager.teams.clear()
                self.seeds = seeds
                [text] = (await self.register(ROSTER)).last
                self.assertTrue(text.endswith(f'스태프: 도토리묵\n{line}팀 평균 MMR: **9214**'), text)

    async def test_broken_seed_list_does_not_block_the_application(self):
        self.seeds = [{'team_name': 'Lumiere', 'players': 3}]
        with self.assertLogs('scrim-bot.team_pipeline', 'ERROR'):
            message = await self.register(ROSTER)
        self.assertIn('시드권: 확인하지 못함', message.last[0])

    async def test_question_lists_differences(self):
        first = '이대로 신청하면 **Lumiere** 시드권을 받지 못합니다.\n'
        for players, staff, expected in (
            (['은하수길', '모래시계탑', '라벤더차', '나침반'], ['도토리묵'], '빠진 선수: **카이로행**\n시드 명단에 없는 선수: **나침반**'),
            (['은하수길', '모래시계탑', '나침반', '바람개비'], [], '빠진 선수: **카이로행**, **라벤더차**\n시드 명단에 없는 선수: **나침반**, **바람개비**'),
            (['은하수길', '모래시계탑', '라벤더차'], [], '빠진 선수: **카이로행**'),
            ([*ROSTER, '나침반'], [], '시드 명단에 없는 선수: **나침반**'),
            (['은하수길', '모래시계탑', '라벤더차'], ['카이로행'], '스태프로 입력한 선수: **카이로행**'),
        ):
            with self.subTest(players=players, staff=staff):
                message = await self.register(players, staff)
                self.assertEqual(message.last, [first + expected, ASK[1]])
                self.assertEqual([self.manager.teams, message.views[-1].seed_button.label, message.views[-1].keep_button.label],
                                 [{}, '시드 명단으로 신청', '그대로 신청'])

    async def test_less_than_half_is_not_asked(self):
        message = await self.register(['종이배', '나침반', '바람개비'], user=self.people['종이배'])
        self.assertIn('시드권: 없음', message.last[0])

    async def test_one_press_applies_with_the_seed_roster(self):
        message = await self.register(['은하수길', '모래시계탑', '라벤더차'], ['카이로행', '도토리묵'])
        await self.press(message, 'seed_button')
        self.assertEqual(self.saved(), (ROSTER, ['도토리묵']))
        self.assertIn('시드권: **Lumiere**', message.last[0])

    async def test_keep_applies_the_input_without_asking_again(self):
        players = ['은하수길', '모래시계탑', '라벤더차', '나침반']
        message = await self.register(players)
        await self.press(message, 'keep_button')
        self.assertEqual(self.saved(), (players, ['도토리묵']))
        self.assertIn('시드권: 없음', message.last[0])

    async def test_applicant_outside_the_seed_roster_becomes_staff(self):
        message = await self.register(['나침반', '모래시계탑', '카이로행', '라벤더차'], user=self.people['나침반'])
        await self.press(message, 'seed_button', self.people['나침반'])
        self.assertEqual(self.saved(), (ROSTER, ['도토리묵', '나침반']))

    async def test_second_press_and_other_users_do_nothing(self):
        message = await self.register(['은하수길', '모래시계탑', '라벤더차'])
        view = message.views[-1]
        other = self.click(message, self.people['나침반'])
        self.assertFalse(await view.interaction_check(other))
        self.assertEqual(texts(other.response.send_message.await_args.kwargs['view']), ['신청자만 선택할 수 있습니다.'])
        self.assertTrue(await view.interaction_check(self.click(message)))

        clicks = [self.click(message), self.click(message)]
        await asyncio.gather(view.seed_button.callback(clicks[0]), view.keep_button.callback(clicks[1]))
        clicks[1].response.defer.assert_awaited_once()
        self.assertEqual(self.saved()[0], ROSTER)
        self.assertEqual(self.manager.log_action.call_count, 1)
        self.assertIn('팀을 신청했습니다', message.last[0])

    async def test_timeout(self):
        message = await self.register(['은하수길', '모래시계탑', '라벤더차'])
        await message.views[-1].on_timeout()
        self.assertEqual(message.last, ['10분 안에 선택하지 않아 팀을 신청하지 못했습니다.\n신청 및 수정을 다시 눌러주세요.'])

    async def test_seed_list_changed_while_asking_is_judged_again(self):
        players = ['은하수길', '모래시계탑', '라벤더차', '나침반']
        message = await self.register(players)
        self.seeds = [{'team_name': 'Lumiere', 'players': players}]
        await self.press(message, 'seed_button')
        self.assertEqual(self.saved()[0], players)
        self.assertIn('시드권: **Lumiere**', message.last[0])

    async def test_most_similar_seed_is_chosen(self):
        twin = {'team_name': 'Twin', 'players': ['모래시계탑', '카이로행', '라벤더차', '바람개비']}
        self.seeds = [twin, LUMIERE]
        # 같은 선수와 다른 선수 수가 같으면 신청자가 들어 있는 시드
        message = await self.register(['은하수길', '모래시계탑', '카이로행', '바람개비'])
        self.assertIn('**Lumiere**', message.last[0])


class FailureTest(SeedCase):
    PLAYERS = ['은하수길', '모래시계탑', '라벤더차', '나침반']

    async def _fail(self, arrange):
        message = await self.register(self.PLAYERS)
        arrange()
        await self.press(message, 'seed_button')
        self.assertNotIn('달토끼단', self.manager.teams)
        draft = team_pipeline.recall_failed_input(str(self.user.id))
        self.assertEqual((draft['players'], draft['staff']), (self.PLAYERS, ['도토리묵']))
        return message

    async def test_missing_in_server(self):
        message = await self._fail(lambda: self.guild.members.remove(self.people['카이로행']))
        self.assertEqual(message.last, [
            '서버 별명과 다른 닉네임: **카이로행**\n입력한 닉네임은 서버 별명, 게임 닉네임과 모두 같아야 합니다.',
            ASK[0], f'시드 명단이 잘못됐다면 그대로 신청한 뒤 {QNA}',
        ])
        await self.press(message, 'keep_button')
        self.assertEqual(self.saved()[0], self.PLAYERS)

    async def test_restricted_player_has_no_qna_note(self):
        def arrange():
            self.warnings.is_restricted.side_effect = lambda user_id, *_: (user_id == '3', '2027-01-03')
        message = await self._fail(arrange)
        self.assertEqual(message.last, [
            '경고로 참가가 제한된 닉네임이 있습니다.\n**카이로행**: 1월 3일 일요일까지\n'
            '마스터즈 진행일은 제한 일수에서 차감되지 않습니다.\n제한된 닉네임을 빼고 다시 입력해주세요.', ASK[0],
        ])

    async def _other_team(self, name='감자튀김단', players=('카이로행', '종이배', '연필깎이')):
        ok, reason = await self.manager.add_team(name, TeamData(name=name, players=list(players)), SimpleNamespace(id=3))
        self.assertTrue(ok, reason)

    async def test_player_taken_by_another_team_while_asking(self):
        message = await self.register(self.PLAYERS)
        await self._other_team()
        await self.press(message, 'seed_button')
        self.assertEqual(message.last, [
            '다른 팀에 이미 신청된 닉네임이 있습니다.\n**카이로행**: 감자튀김단\n위 닉네임을 빼거나 기존 팀에서 제외한 뒤 다시 입력해주세요.',
            ASK[0], f'시드 명단이 잘못됐다면 그대로 신청한 뒤 {QNA}',
        ])

    async def test_player_taken_just_before_saving(self):
        message = await self.register(self.PLAYERS)

        async def fetch(*_):
            await self._other_team()
            return 9214.0
        with mock.patch.object(team_pipeline, '_fetch_team_mmr_or', fetch):
            await self.press(message, 'seed_button')
        self.assertIn('**카이로행**: 감자튀김단', message.last[0])
        self.assertEqual(message.last[1], ASK[0])

    async def test_deadline_and_taken_team_name_show_only_the_error(self):
        message = await self.register(self.PLAYERS)
        await self._other_team('달토끼단', ('종이배', '연필깎이', '노을바다'))
        await self.press(message, 'keep_button')
        self.assertEqual(message.last, ['이미 신청된 팀명입니다: **달토끼단**\n다른 팀명을 입력해주세요.'])

        self.manager.teams.clear()
        for button in ('seed_button', 'keep_button'):
            self.now = self.now.replace(hour=15)
            message = await self.register(self.PLAYERS)
            self.now = self.now.replace(hour=17)
            await self.press(message, button)
            self.assertEqual((message.last, self.manager.teams), ([manager_module.DEADLINE_PASSED_MSG], {}))


class RenameTest(SeedCase):
    async def test_renamed_player_is_not_asked_and_old_name_is_hidden(self):
        self.rename('카이로행', '카이로달')
        message = await self.register(['은하수길', '모래시계탑', '카이로달', '라벤더차'])
        self.assertEqual(message.last, [
            '**달토끼단** 팀을 신청했습니다.\n선수: 은하수길, 모래시계탑, 카이로달, 라벤더차\n스태프: 도토리묵\n'
            '시드권: Lumiere 확인 중\n조편성 전에 닉네임 변경이 확인되면 시드권을 받습니다.\n팀 평균 MMR: **9214**',
        ])

    async def test_renamed_and_missing(self):
        self.rename('카이로행', '카이로달')
        message = await self.register(['은하수길', '모래시계탑', '카이로달'])
        self.assertTrue(message.last[0].endswith('받지 못합니다.\n빠진 선수: **라벤더차**'), message.last[0])
        await self.press(message, 'seed_button')
        self.assertEqual(self.saved()[0], ['은하수길', '모래시계탑', '카이로달', '라벤더차'])

    async def test_missing_player_is_shown_by_the_current_name(self):
        self.rename('카이로행', '카이로달')
        message = await self.register(['은하수길', '모래시계탑', '라벤더차'])
        self.assertTrue(message.last[0].endswith('빠진 선수: **카이로달**'), message.last[0])
        await self.press(message, 'seed_button')
        self.assertEqual(self.saved()[0], ['은하수길', '모래시계탑', '카이로달', '라벤더차'])
        self.assertIn('시드권: Lumiere 확인 중', message.last[0])

    async def test_name_used_by_another_person_now_is_kept(self):
        self.past['5'] = {'카이로행': ('카이로행', 1)}
        message = await self.register(['은하수길', '모래시계탑', '라벤더차', '나침반'])
        self.assertEqual(message.last, ASK)

    async def test_server_name_that_is_not_a_game_name_is_not_used(self):
        member = self.people['카이로행']
        member.global_name, member.nick, member.display_name = '카이로행', '카이로행 | 코치', '카이로행 | 코치'
        self.past['3'] = {'카이로행': ('카이로행', 1)}
        message = await self.register(['은하수길', '모래시계탑', '라벤더차'])
        self.assertTrue(message.last[0].endswith('빠진 선수: **카이로행**'), message.last[0])


class EditTest(SeedCase):
    PLAYERS = ['은하수길', '모래시계탑', '라벤더차', '나침반']

    async def test_gaining_the_seed(self):
        await self.press(await self.register(self.PLAYERS), 'keep_button')
        message = await self.edit(ROSTER)
        self.assertEqual(message.last, [
            '**달토끼단** 팀을 수정했습니다.\n제외: 나침반\n추가: 카이로행\n시드권: **Lumiere**\n팀 평균 MMR: **9214**',
        ])

    async def test_losing_the_seed_is_asked(self):
        await self.register(ROSTER)
        message = await self.edit(self.PLAYERS)
        self.assertEqual(message.last, [
            '이대로 수정하면 **Lumiere** 시드권이 없어집니다.\n빠진 선수: **카이로행**\n시드 명단에 없는 선수: **나침반**',
            f'시드 명단이 잘못됐다면 시드 명단으로 수정한 뒤 {QNA}',
        ])
        self.assertEqual(self.saved()[0], ROSTER)
        await self.press(message, 'keep_button')
        self.assertEqual(message.last, [
            '**달토끼단** 팀을 수정했습니다.\n제외: 카이로행\n추가: 나침반\n시드권: 없음\n팀 평균 MMR: **9214**',
        ])

    async def test_one_press_edits_to_the_seed_roster(self):
        await self.press(await self.register(self.PLAYERS), 'keep_button')
        message = await self.edit(['은하수길', '모래시계탑', '라벤더차', '바람개비'])
        self.assertIn('이대로 수정하면 **Lumiere** 시드권을 받지 못합니다.', message.last[0])
        await self.press(message, 'seed_button')
        self.assertEqual(self.saved()[0], ROSTER)
        self.assertIn('시드권: **Lumiere**', message.last[0])

    async def test_failure_keeps_the_edit_input(self):
        await self.register(ROSTER)
        message = await self.edit(self.PLAYERS)
        self.missing = ['카이로행']
        await self.press(message, 'seed_button')
        self.assertEqual(message.last[2], f'시드 명단이 잘못됐다면 그대로 수정한 뒤 {QNA}')
        draft = team_pipeline.recall_failed_input(str(self.user.id), original_team_name='달토끼단')
        self.assertEqual(draft['players'], self.PLAYERS)

    async def test_same_players_are_not_asked_again(self):
        await self.press(await self.register(self.PLAYERS), 'keep_button')
        message = await self.edit(self.PLAYERS, staff=[])
        self.assertIn('시드권: 없음', message.last[0])

    async def test_roster_change_after_the_assignment_has_no_seed(self):
        await self.register(ROSTER)
        self.manager.is_team_assignment_started = True
        message = await self.edit(self.PLAYERS, is_roster_change=True)
        self.assertIn('팀을 수정했습니다', message.last[0])
        self.assertNotIn('시드', message.last[0])


class KeepSeedTest(SeedCase):
    FIXED = {'team_name': 'Lumiere', 'players': ['은하수길', '모래시계탑', '라벤더차', '나침반']}

    def _marked(self, teams=None):
        teams = self.manager.teams if teams is None else teams
        self.processor.ensure_seeds_marked(teams)
        return {name: team.seed_name for name, team in teams.items()}

    async def test_kept_after_the_seed_list_changes_and_a_restart(self):
        await self.register(ROSTER)
        self.seeds = [self.FIXED]
        restored = {name: TeamData.from_dict(name, team.to_dict()) for name, team in self.manager.teams.items()}
        self.assertEqual(self._marked(restored), {'달토끼단': 'Lumiere'})
        self.assertEqual(self.processor.ensure_seeds_marked(restored), {'달토끼단': 1})

    async def test_lost_when_players_change_or_the_seed_is_deleted(self):
        await self.register(ROSTER)
        team = self.manager.teams['달토끼단']
        self.seeds = [TRIO]
        self.assertEqual(self._marked(), {'달토끼단': None})
        self.seeds = [self.FIXED]
        self.assertEqual(self._marked(), {'달토끼단': 'Lumiere'})
        team.players = [*ROSTER[:3], '바람개비']
        self.assertEqual(self._marked(), {'달토끼단': None})

    async def test_team_matching_the_new_list_comes_first(self):
        old = TeamData(name='옛팀', players=ROSTER, kept_seed={'team_name': 'Lumiere', 'players': ROSTER})
        new = TeamData(name='새팀', players=self.FIXED['players'])
        self.seeds = [self.FIXED]
        self.assertEqual(self._marked({'옛팀': old, '새팀': new}), {'옛팀': None, '새팀': 'Lumiere'})

    async def test_backup_without_the_value(self):
        row = TeamData(name='달토끼단', players=ROSTER).to_dict()
        del row['kept_seed']
        team = TeamData.from_dict('달토끼단', row)
        self.assertEqual(team.kept_seed, {})
        self.assertEqual(self._marked({'달토끼단': team}), {'달토끼단': 'Lumiere'})

    async def test_edit_of_staff_keeps_and_the_fixed_roster_matches(self):
        await self.register(ROSTER)
        self.seeds = [self.FIXED]
        self.assertIn('시드권: **Lumiere**', (await self.edit(ROSTER, staff=[])).last[0])
        self.assertIn('시드권: **Lumiere**', (await self.edit(self.FIXED['players'])).last[0])

    async def test_sync_saves_teams_from_an_old_backup_before_the_list_changes(self):
        self.manager.teams['달토끼단'] = TeamData(name='달토끼단', players=ROSTER)
        self.manager.mark_seeds()
        self.seeds = [self.FIXED]
        self.manager.mark_seeds()
        self.assertEqual(self.manager.teams['달토끼단'].seed_name, 'Lumiere')
        self.manager.save_backup.assert_called_once_with()

        self.manager.groups = []
        self.seeds = []
        self.manager.mark_seeds()
        self.assertEqual(self.manager.teams['달토끼단'].seed_name, 'Lumiere')


class ViewTest(SeedCase):
    async def test_names_are_escaped_and_fit_discord_limits(self):
        found = seed_check.SeedCheck(seed_check.DIFFERS, 'a_b*', ['x'], missing=['_가_'])
        view = SeedCheckView(
            found, action='신청', loses=False, user_id=1, message=None, on_seed=None, on_keep=None, qna='그대로 신청',
        )
        self.assertIn(r'**a\_b\*** 시드권', texts(view)[0])
        self.assertIn(r'빠진 선수: **\_가\_**', texts(view)[0])
        self.assertTrue(view.to_components())

    async def test_note_is_left_out_without_the_channel(self):
        with mock.patch.object(team_pipeline.settings, 'QNA_CHANNEL_ID', 0):
            message = await self.register(['은하수길', '모래시계탑', '라벤더차', '나침반'])
        self.assertEqual(message.last, ASK[:1])
