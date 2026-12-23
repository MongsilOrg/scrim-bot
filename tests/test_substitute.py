import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from commands import team_pipeline
from models import role_requests
from models.role_requests import APPROVED
from models.team_data import TeamData
from utils.helpers import KST

NOW = datetime(2026, 11, 25, 19, 0, tzinfo=KST)


class SubstituteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.original = TeamData(
            name="Team ER", players=["가", "나", "다", "라"], staff=["코치"], user_id="10", mmr=7000.0, is_seed=True,
            created_at=datetime(2026, 11, 24, 22, 30, tzinfo=KST),
        )
        self.bot = mock.Mock()
        self.manager = self.bot.get_team_data_manager.return_value
        self.manager.get_team_data.return_value = self.original
        self.manager.replace_team = mock.AsyncMock(return_value=(True, ""))
        self.fetch = mock.AsyncMock(return_value=7200.0)
        self.changed = mock.AsyncMock()
        self.recorded = mock.Mock()
        self.announced = mock.AsyncMock()
        manager_class = mock.patch.object(team_pipeline, "BotManager")
        manager_class.start().get_instance.return_value = self.bot
        self.addCleanup(manager_class.stop)
        for target in (
            mock.patch.object(team_pipeline, "_fetch_team_mmr_or", self.fetch),
            mock.patch.object(team_pipeline, "_update_changed_team", self.changed),
            mock.patch.object(team_pipeline, "_record_roster_change", self.recorded),
            mock.patch.object(team_pipeline, "update_group_announcement", self.announced),
            mock.patch.object(team_pipeline, "get_current_kst_time", return_value=NOW),
        ):
            target.start()
            self.addCleanup(target.stop)

    async def _substitute(self):
        return await team_pipeline.substitute_players(
            mock.Mock(), "A", "Team ER", ["나", "라"], [mock.Mock(id=77, display_name="대타닉")],
        )

    async def test_absent_players_leave_and_the_sub_joins_the_roster(self):
        self.assertEqual(await self._substitute(), "")

        name, saved, mmr = self.manager.replace_team.await_args.args
        self.assertEqual((name, mmr), ("Team ER", 7200.0))
        self.assertEqual(self.manager.replace_team.await_args.kwargs, {'enforce_rules': False})
        self.assertEqual(saved.players, ["가", "다", "대타닉"])
        self.assertEqual(saved.accounts, {"대타닉": ["77"]})
        self.assertEqual(
            (saved.staff, saved.user_id, saved.is_seed, saved.created_at, saved.updated_at),
            (["코치"], "10", True, self.original.created_at, NOW),
        )
        self.assertEqual(self.original.players, ["가", "나", "다", "라"])
        self.changed.assert_awaited_once_with("A", self.manager, "Team ER", "Team ER", 7200.0, grant_roles=False)
        self.recorded.assert_called_once()
        self.announced.assert_awaited_once_with("A")
        self.assertEqual(self.manager.log_action.call_args.kwargs['change'], "-나, 라 +대타닉")
        self.manager.report_restricted.assert_called_once_with(saved, ["대타닉"])

    async def test_roster_changes_with_the_old_mmr_when_the_lookup_fails(self):
        self.fetch.return_value = 0.0

        self.assertEqual(
            await self._substitute(), "MMR을 조회하지 못했습니다.\n로스터 변경에서 닉네임을 확인해주세요: 대타닉",
        )

        self.assertEqual(self.manager.replace_team.await_args.args[2], 7000.0)
        self.announced.assert_awaited_once_with("A")

    async def test_roster_change_saved_by_an_operator_meanwhile_is_kept(self):
        async def fetch(*_):
            self.manager.get_team_data.return_value = TeamData(name="Team ER", players=["가", "나", "다", "마"])
            return 7200.0

        self.fetch.side_effect = fetch

        self.assertEqual(await self._substitute(), team_pipeline.ROSTER_NOT_CHANGED_TEXT)

        self.manager.replace_team.assert_not_awaited()

    async def test_roster_without_the_absent_player_is_not_changed(self):
        self.original.players = ["가", "다", "라", "마"]

        self.assertEqual(await self._substitute(), team_pipeline.ROSTER_NOT_CHANGED_TEXT)

        self.fetch.assert_not_awaited()
        self.manager.replace_team.assert_not_awaited()

    async def test_operator_is_told_when_the_roster_is_not_changed(self):
        for prepare in (
            lambda: setattr(self.manager.get_team_data, "return_value", None),
            lambda: setattr(self.manager.replace_team, "return_value", (False, "취소된 팀")),
            lambda: setattr(self.manager.replace_team, "side_effect", OSError("disk full")),
        ):
            self.manager.get_team_data.return_value = self.original
            prepare()

            self.assertEqual(await self._substitute(), team_pipeline.ROSTER_NOT_CHANGED_TEXT)

        self.announced.assert_not_awaited()


class GroupRoleSyncTest(unittest.IsolatedAsyncioTestCase):
    async def _update(self, approved=frozenset(), **options):
        team = TeamData(name="Team ER", players=["가", "다", "대타닉"], accounts={"가": ["1"], "다": ["3"], "대타닉": ["4"]})
        before = TeamData(name="Team ER", players=["가", "나", "다"], accounts={"가": ["1"], "나": ["2"], "다": ["3"]})
        bot = mock.Mock()
        manager = bot.get_team_data_manager.return_value
        manager.groups = [[("Team ER", before, 7000.0)]]
        manager.teams = {"Team ER": team}
        service = bot.get_team_processor.return_value.discord_service
        service.change_group_role = mock.AsyncMock()
        service.rename_group_voice_channel = mock.AsyncMock()
        with mock.patch.object(team_pipeline, "BotManager") as manager_class, \
                mock.patch.object(team_pipeline.role_requests, "approved_members", return_value=approved) as asked, \
                mock.patch.object(team_pipeline, "_get_group_teams", return_value=manager.groups[0]):
            manager_class.get_instance.return_value = bot
            await team_pipeline._update_changed_team("A", manager, "Team ER", "Team ER", 7200.0, **options)
        if options.get('revoke_previous'):
            asked.assert_called_once_with("A", except_team="Team ER")
        else:
            asked.assert_not_called()
        self.assertEqual(manager.groups[0], [("Team ER", team, 7200.0)])
        service.rename_group_voice_channel.assert_awaited_once()
        return service.change_group_role

    async def test_approval_grants_no_role_by_nickname(self):
        (await self._update(grant_roles=False)).assert_not_awaited()

    async def test_roster_change_by_an_operator_grants_the_role_to_the_players_who_joined(self):
        change = await self._update()

        self.assertEqual(change.await_args.args[1:], ("A", {"4"}, set(), {"1", "3", "4"}))

    async def test_replaced_team_loses_the_role(self):
        change = await self._update(revoke_previous=True)

        self.assertEqual(change.await_args.args[1:], ("A", {"4"}, {"1", "2", "3"}, {"1", "3", "4"}))

    async def test_member_approved_for_another_team_of_the_group_keeps_the_role(self):
        change = await self._update(approved={31}, revoke_previous=True)

        self.assertEqual(change.await_args.args[4], {"1", "3", "4", "31"})


class RosterChangeSanctionTest(unittest.IsolatedAsyncioTestCase):
    async def _change(self, original, new, *, reserve=None, requests=(), failed=()):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bot = mock.Mock()
        bot.get_team_data_manager.return_value.replace_team = mock.AsyncMock(return_value=(True, ""))
        bot.get_team_data_manager.return_value.unverified_teams = set()
        bot.get_team_data_manager.return_value.find_reserve.return_value = reserve
        bot.get_team_data_manager.return_value.get_team_data.return_value = original
        bot.get_client.return_value = None
        failed = set(failed)

        async def grant(interaction, team, players, reason, *, granted):
            granted.extend(player for player in players if player not in failed)
            return "1명에게 주의를 부여했습니다."

        warnings = mock.AsyncMock(side_effect=grant)
        result = mock.AsyncMock()
        interaction = mock.Mock()
        with mock.patch.object(role_requests, "PATH", os.path.join(folder.name, "role_requests.json")), \
                mock.patch.object(role_requests, "_state", None), \
                mock.patch.object(role_requests, "get_current_kst_time", return_value=NOW), \
                mock.patch.object(team_pipeline, "BotManager") as manager_class, \
                mock.patch.object(team_pipeline, "_fetch_team_mmr_or", mock.AsyncMock(return_value=0.0)), \
                mock.patch.object(team_pipeline, "_update_changed_team", mock.AsyncMock()), \
                mock.patch.object(team_pipeline, "_record_roster_change"), \
                mock.patch.object(team_pipeline, "_collect_roster_warnings", mock.AsyncMock(return_value=[])), \
                mock.patch.object(team_pipeline, "_send_edit_result", result), \
                mock.patch.object(team_pipeline, "update_group_announcement", mock.AsyncMock()), \
                mock.patch.object(team_pipeline, "_announce_team_swap", mock.AsyncMock()), \
                mock.patch.object(team_pipeline, "apply_roster_warnings", warnings):
            manager_class.get_instance.return_value = bot
            for message_id, request in enumerate(requests, start=500):
                role_requests.add(message_id, {
                    'kind': 'sub', 'date': '2026-11-25', 'team': original.name, 'letter': 'A', 'members': [20],
                    'status': APPROVED, **request,
                })
            await team_pipeline.process_team_edit(
                interaction,
                group_letter="A",
                original_team_name=original.name,
                original_team_data=original,
                new_team_data=new,
                temp_message=mock.Mock(),
                is_roster_change=True,
                apply_warning=True,
            )
            targets = warnings.await_args.args[2] if warnings.await_args else None
            # 신청 승인이 같은 선수를 다시 제재하지 않게 제재를 받은 선수만 그날 기록에 남김
            self.assertEqual(role_requests.roster_sanctioned(), set(targets or ()) - failed)
        return targets, result.await_args.kwargs.get('sanction_line')

    async def test_only_the_players_who_left_the_roster_are_sanctioned(self):
        targets, _ = await self._change(
            TeamData(name="Team ER", players=["가", "나 ", "다", "라"], user_id="10"),
            TeamData(name="Team ER", players=["가", "나", "다", "대타닉"]),
        )

        self.assertEqual(targets, ["라"])

    async def test_granted_holds_only_the_players_who_got_the_sanction(self):
        bot = mock.Mock()
        bot.get_warning_manager.return_value.add_warning = mock.AsyncMock(
            side_effect=[(True, "", None, 0), (False, "저장 실패", None, 0)],
        )
        granted = []
        bot.get_client.return_value.get_guild.return_value.members = []
        team = TeamData(name="Team ER", players=["가", "나", "다", "라"])
        with mock.patch.object(team_pipeline, "BotManager") as manager_class:
            manager_class.get_instance.return_value = bot
            line = await team_pipeline.apply_roster_warnings(mock.Mock(), team, ["다", "라"], "대타", granted=granted)

        self.assertEqual(granted, ["다"])
        self.assertIn("1명에게 주의를 부여했습니다.", line)

    async def test_player_whose_sanction_failed_is_not_recorded_as_sanctioned(self):
        targets, _ = await self._change(
            TeamData(name="Team ER", players=["가", "나", "다", "라"], user_id="10"),
            TeamData(name="Team ER", players=["가", "나", "대타닉", "대타둘"]),
            failed=["라"],
        )

        self.assertEqual(targets, ["다", "라"])

    async def test_player_sanctioned_by_an_approved_request_is_not_sanctioned_again(self):
        # 제재 없이 승인한 신청의 선수는 로스터 변경에서 제재를 받을 수 있음
        targets, _ = await self._change(
            TeamData(name="Team ER", players=["가", "나 ", "다"], user_id="10"),
            TeamData(name="Team ER", players=["가", "대타닉", "대타둘"]),
            requests=({'out': ['나'], 'sanction': '주의'}, {'out': ['다'], 'sanction': None}),
        )

        self.assertEqual(targets, ["다"])

    async def test_nobody_is_sanctioned_when_no_player_left(self):
        targets, line = await self._change(
            TeamData(name="Team ER", players=["가", "나", "다"], user_id="10"),
            TeamData(name="Team ER", players=["가", "나", "다"], staff=["코치"]),
        )

        self.assertIsNone(targets)
        self.assertEqual(line, team_pipeline.NO_ROSTER_WARNING_TARGET_TEXT)

    async def test_whole_team_is_sanctioned_when_the_team_is_replaced(self):
        original = TeamData(name="Team ER", players=["가", "나", "다"], user_id="10")
        for new, reserve in (
            (TeamData(name="Team New", players=["하나", "둘", "셋"]), None),
            # 취소팀 선수가 예비팀에도 적혀 있어도 팀 교체라 전원이 대상
            (TeamData(name="Reserve", players=["가", "둘", "셋"]), TeamData(name="Reserve", players=["가", "둘", "셋"], user_id="30")),
        ):
            with self.subTest(new=new.name):
                targets, _ = await self._change(original, new, reserve=reserve)

                self.assertEqual(targets, ["가", "나", "다"])


if __name__ == '__main__':
    unittest.main()
