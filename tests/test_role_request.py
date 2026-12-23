import asyncio
import os
import tempfile
import unittest
from collections import defaultdict
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord

from commands import role_request
from config.settings import settings
from models import role_requests
from models.role_requests import APPROVED, PENDING, REJECTED
from models.team_data import TeamData
from services.discord_service import DiscordService
from utils.helpers import KST

ADMIN_ROLE = 777
EARLY = datetime(2026, 11, 25, 19, 30, tzinfo=KST)
LATE = datetime(2026, 11, 25, 19, 30, 1, tzinfo=KST)


def _text(view):
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


def _labels(view):
    return [item.item.label for item in view.walk_children() if isinstance(item, discord.ui.DynamicItem)]


class FakeRole(SimpleNamespace):
    def __hash__(self):
        return hash(self.name)


def _member(user_id, name="", *, admin=False, bot=False):
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.display_name = name or f"user{user_id}"
    member.global_name = None
    member.name = f"user{user_id}"
    member.roles = [SimpleNamespace(id=ADMIN_ROLE if admin else -1)]
    member.add_roles = AsyncMock()
    return member


def _request(kind=role_request.SUB, **changes):
    request = {
        'kind': kind, 'date': '2026-11-25', 'letter': 'A', 'team': 'Team ER', 'applicant': 10,
        'members': [20], 'out': ['가', '나'] if kind == role_request.SUB else [],
        **({'others': []} if kind == role_request.SUB else {}),
        'reason': '',
        'sanction': '주의' if kind == role_request.SUB else None, 'status': PENDING,
    }
    request.update(changes)
    return request


def _interaction(user, message_id=500):
    interaction = MagicMock()
    interaction.user = user
    interaction.message = SimpleNamespace(id=message_id, edit=AsyncMock())
    done = []
    interaction.response.is_done = MagicMock(side_effect=lambda: bool(done))
    interaction.response.send_message = AsyncMock(side_effect=lambda **_: done.append(True))
    interaction.response.send_modal = AsyncMock()
    interaction.response.edit_message = AsyncMock(side_effect=lambda **_: done.append(True))
    interaction.response.defer = AsyncMock(side_effect=lambda **_: done.append(True))
    interaction.original_response = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _sent_text(interaction):
    return _text(interaction.response.send_message.await_args.kwargs['view'])


class StoreCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = EARLY
        for target in (
            patch.object(settings, "ADMIN_ROLE_IDS", [ADMIN_ROLE]),
            patch.object(role_requests, "PATH", os.path.join(folder.name, "role_requests.json")),
            patch.object(role_requests, "_state", None),
            patch.object(role_requests, "get_current_kst_time", side_effect=lambda: self.now),
            patch.object(role_request, "get_current_kst_time", side_effect=lambda: self.now),
        ):
            target.start()
            self.addCleanup(target.stop)


class StoreTest(StoreCase):
    def test_request_closes_only_once(self):
        role_requests.add(1, _request())

        closed = role_requests.close(1, APPROVED, sanction='주의')

        self.assertEqual((closed['status'], closed['sanction']), (APPROVED, '주의'))
        self.assertIsNone(role_requests.close(1, REJECTED, sanction=None))

    def test_survives_restart(self):
        role_requests.set_panel_id(9)
        role_requests.add(1, _request())
        role_requests._state = None

        self.assertEqual(role_requests.panel_id(), 9)
        self.assertEqual(role_requests.get(1)['team'], 'Team ER')

    def test_past_day_requests_are_not_handled_and_get_removed(self):
        role_requests.add(1, _request(date='2026-11-24'))
        self.assertIsNone(role_requests.get(1))

        role_requests.add(2, _request())
        self.assertEqual(list(role_requests._load()['requests']), ['2'])


class ViewTest(unittest.TestCase):
    def test_sanction_turns_into_warning_after_thirty_minutes_before_start(self):
        self.assertEqual(role_request.sanction_kind(EARLY), '주의')
        self.assertEqual(role_request.sanction_kind(LATE), '경고')

    def test_panel_has_one_button_per_request_kind(self):
        view = role_request.panel_view()

        self.assertEqual(_text(view), "## 권한 신청")
        self.assertEqual(_labels(view), ["대타", "스태프"])

    def test_pending_sub_card(self):
        view = role_request.request_view(_request(), operators=[30])

        self.assertEqual(_text(view), "\n".join([
            "<@30>",
            "## 대타 신청",
            "**A조** `Team ER`",
            "**대타** <@20>",
            "**출전하지 않는 선수** 가, 나",
            "**제재** 주의",
            "**신청** <@10>",
        ]))
        self.assertEqual(_labels(view), ["승인", "제재 없이 승인", "거절"])

    def test_pending_staff_card(self):
        view = role_request.request_view(_request(role_request.STAFF, members=[20, 21]))

        self.assertEqual(_text(view), "\n".join([
            "## 스태프 권한 신청",
            "**A조** `Team ER`",
            "**스태프** <@20> <@21>",
            "**신청** <@10>",
        ]))
        self.assertEqual(_labels(view), ["승인", "거절"])

    def test_closed_card_has_no_buttons_or_operator_mention(self):
        view = role_request.request_view(_request(status=APPROVED), operators=[30])

        self.assertEqual(_text(view), "\n".join([
            "## 대타 승인",
            "**A조** `Team ER`",
            "**대타** <@20>",
            "**출전하지 않는 선수** 가, 나",
            "**제재** 주의",
            "**신청** <@10>",
        ]))
        self.assertEqual(_labels(view), [])

    def test_card_shows_the_reasons_of_the_applicant_and_the_operator(self):
        request = _request(reason="병원 진료", status=APPROVED, sanction=None, note="진단서 확인")
        self.assertEqual(_text(role_request.request_view(request)), "\n".join([
            "## 대타 승인",
            "**A조** `Team ER`",
            "**대타** <@20>",
            "**출전하지 않는 선수** 가, 나",
            "**사유** 병원 진료",
            "**제재 없음** 진단서 확인",
            "**신청** <@10>",
        ]))

        staff = _request(role_request.STAFF, reason="코치 추가", status=REJECTED, note="다른 팀 선수")
        self.assertEqual(_text(role_request.request_view(staff)), "\n".join([
            "## 스태프 권한 거절",
            "**A조** `Team ER`",
            "**스태프** <@20>",
            "**사유** 코치 추가",
            "**거절 사유** 다른 팀 선수",
            "**신청** <@10>",
        ]))

    def test_written_reason_cannot_add_formatting_or_mentions(self):
        text = _text(role_request.request_view(_request(reason="**굵게** <@123456789012345678> @everyone")))

        self.assertIn(r"**사유** \*\*굵게\*\*", text)
        self.assertNotIn("<@123456789012345678>", text)
        self.assertNotIn("@everyone", text)

    def test_absent_player_notice_tells_the_sanction(self):
        self.assertEqual(role_request.sanction_notice(EARLY), "선택한 선수는 주의를 받습니다.")
        self.assertEqual(role_request.sanction_notice(LATE), "선택한 선수는 경고를 받습니다.")


class OpenTest(StoreCase):
    def _manager(self, *, started=True, team="Team ER"):
        roster = TeamData(name="Team ER", players=["가", "나", "다", "라"])
        other = TeamData(name="Other", players=["마", "바", "사"])
        manager = SimpleNamespace(
            is_team_assignment_started=started,
            groups=[[("Other", other, 0.0)], [("Team ER", roster, 0.0)]] if started else None,
            find_user_team=MagicMock(return_value=team),
        )
        target = patch.object(
            role_request.BotManager, "get_instance",
            return_value=SimpleNamespace(get_team_data_manager=lambda: manager),
        )
        target.start()
        self.addCleanup(target.stop)

    async def test_before_assignment(self):
        self._manager(started=False)
        interaction = _interaction(_member(10))

        await role_request._open(interaction, role_request.SUB)

        self.assertEqual(_sent_text(interaction), f"## 오류\n{role_request.NOT_ASSIGNED_TEXT}")
        interaction.response.send_modal.assert_not_awaited()

    async def test_only_members_of_an_assigned_team_can_request(self):
        self._manager(team=None)
        interaction = _interaction(_member(10))

        await role_request._open(interaction, role_request.STAFF)

        self.assertEqual(_sent_text(interaction), f"## 오류\n{role_request.NOT_IN_TEAM_TEXT}")

    async def test_sub_modal_lists_the_roster_of_the_applicants_team(self):
        self._manager()
        interaction = _interaction(_member(10))

        await role_request._open(interaction, role_request.SUB)

        modal = interaction.response.send_modal.await_args.args[0]
        self.assertEqual((modal.letter, modal.team_name), ("B", "Team ER"))
        self.assertEqual([option.label for option in modal.out_select.options], ["가", "나", "다", "라"])
        self.assertEqual((modal.out_select.min_values, modal.out_select.max_values), (2, 3))

    async def test_staff_modal(self):
        self._manager()
        interaction = _interaction(_member(10))

        await role_request._open(interaction, role_request.STAFF)

        self.assertIsInstance(interaction.response.send_modal.await_args.args[0], role_request.StaffModal)


class SubmitTest(StoreCase):
    def setUp(self):
        super().setUp()
        other = TeamData(name="Other", players=["마", "바", "사"])
        self.team = TeamData(name="Team ER")
        self.applicant_team = "Team ER"
        self.sub_team = None
        self.manager = SimpleNamespace(
            is_team_assignment_started=True,
            groups=[[("Team ER", self.team, 0.0)], [("Other", other, 0.0)]],
            find_user_team=MagicMock(
                side_effect=lambda user_id, member=None: self.applicant_team if user_id == "10" else self.sub_team,
            ),
            find_restricted_members=AsyncMock(return_value=[]),
            log_action=MagicMock(),
        )
        self.schedule = SimpleNamespace(pick=None)
        target = patch.object(
            role_request.BotManager, "get_instance",
            return_value=SimpleNamespace(
                get_team_data_manager=lambda: self.manager, get_schedule_manager=lambda: self.schedule,
            ),
        )
        target.start()
        self.addCleanup(target.stop)

    def _modal(self, players, subs, out):
        self.team.players = list(players)
        modal = role_request.SubModal("A", "Team ER", players)
        modal.sub_select._values = subs
        modal.out_select._values = out
        return modal

    async def test_three_player_roster_gives_up_one_player_per_sub(self):
        modal = self._modal(["가", "나", "다"], [_member(20)], ["나"])
        self.assertEqual((modal.out_select.min_values, modal.out_select.max_values), (1, 2))

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await modal.on_submit(_interaction(_member(10)))

        self.assertEqual(submit.await_args.args[1], _request(out=["나"]))

    async def test_four_player_roster_gives_up_two_players_for_one_sub(self):
        self.now = LATE
        modal = self._modal(["가", "나", "다", "라"], [_member(20)], ["라", "가"])

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await modal.on_submit(_interaction(_member(10)))

        self.assertEqual(submit.await_args.args[1], _request(out=["가", "라"], sanction='경고'))

    async def test_absent_player_count_follows_roster_size_and_sub_count(self):
        three, four = ["가", "나", "다"], ["가", "나", "다", "라"]
        # 로스터, 대타 수, 골라야 하는 출전하지 않는 선수 수
        for players, subs, need in ((three, 1, 1), (three, 2, 2), (four, 1, 2), (four, 2, 3)):
            for picked in range(1, len(players) + 1):
                with self.subTest(roster=len(players), subs=subs, picked=picked):
                    modal = self._modal(players, [_member(20 + i) for i in range(subs)], players[:picked])
                    interaction = _interaction(_member(10))

                    with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
                        await modal.on_submit(interaction)

                    if picked == need:
                        self.assertEqual(submit.await_args.args[1]['out'], players[:need])
                    else:
                        submit.assert_not_awaited()
                        self.assertEqual(
                            _sent_text(interaction),
                            f"## 오류\n대타가 {subs}명이면 출전하지 않는 선수는 {need}명입니다.\n다시 신청해주세요.",
                        )

    async def test_select_does_not_allow_fewer_absent_players_than_one_sub_needs(self):
        three = role_request.SubModal("A", "Team ER", ["가", "나", "다"])
        four = role_request.SubModal("A", "Team ER", ["가", "나", "다", "라"])

        self.assertEqual((three.out_select.min_values, three.out_select.max_values), (1, 2))
        self.assertEqual((four.out_select.min_values, four.out_select.max_values), (2, 3))

    async def test_modal_tells_the_sanction_and_carries_the_reason(self):
        modal = self._modal(["가", "나", "다"], [_member(20)], ["나"])
        modal.reason._value = "  병원   진료 \n"
        label = next(item for item in modal.children if getattr(item, 'component', None) is modal.out_select)
        self.assertEqual(label.description, role_request.sanction_notice(EARLY))
        self.assertFalse(modal.reason.required)
        self.assertEqual(modal.reason.max_length, 100)

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await modal.on_submit(_interaction(_member(10)))

        self.assertEqual(submit.await_args.args[1]['reason'], "병원 진료")

    async def test_roster_changed_while_the_modal_was_open_sends_the_request_back(self):
        modal = self._modal(["가", "나", "다"], [_member(20)], ["나"])
        self.team.players = ["가", "다", "마"]
        interaction = _interaction(_member(10))

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await modal.on_submit(interaction)

        submit.assert_not_awaited()
        self.assertEqual(_sent_text(interaction), f"## 오류\n{role_request.ROSTER_CHANGED_TEXT}")

    async def test_team_moved_to_another_group_sends_the_request_back(self):
        staff = role_request.StaffModal("B", "Team ER")
        staff.staff_select._values = [_member(20)]
        sub = self._modal(["가", "나", "다"], [_member(20)], ["나"])
        sub.letter = "B"
        for modal in (sub, staff):
            interaction = _interaction(_member(10))

            with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
                await modal.on_submit(interaction)

            submit.assert_not_awaited()
            self.assertEqual(_sent_text(interaction), f"## 오류\n{role_request.ROSTER_CHANGED_TEXT}")

    async def test_applicant_must_still_be_in_the_team_on_submit(self):
        for team, started, text in (
            ("Other", True, role_request.ROSTER_CHANGED_TEXT),
            (None, True, role_request.NOT_IN_TEAM_TEXT),
            ("Team ER", False, role_request.NOT_ASSIGNED_TEXT),
        ):
            self.applicant_team, self.manager.is_team_assignment_started = team, started
            staff = role_request.StaffModal("A", "Team ER")
            staff.staff_select._values = [_member(20)]
            for modal in (self._modal(["가", "나", "다"], [_member(20)], ["나"]), staff):
                interaction = _interaction(_member(10))

                with self.subTest(text=text, modal=type(modal).__name__):
                    with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
                        await modal.on_submit(interaction)

                    submit.assert_not_awaited()
                    self.assertEqual(_sent_text(interaction), f"## 오류\n{text}")

    async def test_request_is_sent_back_when_the_told_sanction_no_longer_holds(self):
        modal = self._modal(["가", "나", "다"], [_member(20)], ["나"])
        self.now = LATE
        interaction = _interaction(_member(10))

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await modal.on_submit(interaction)

        submit.assert_not_awaited()
        self.assertEqual(
            _sent_text(interaction), "## 오류\n선택한 선수가 받는 제재가 경고로 바뀌었습니다.\n다시 신청해주세요.",
        )

    async def test_wrong_number_of_absent_players_is_rejected(self):
        modal = self._modal(["가", "나", "다", "라"], [_member(20)], ["가", "나", "다"])
        interaction = _interaction(_member(10))

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await modal.on_submit(interaction)

        submit.assert_not_awaited()
        self.assertEqual(
            _sent_text(interaction), "## 오류\n대타가 1명이면 출전하지 않는 선수는 2명입니다.\n다시 신청해주세요.",
        )

    async def test_saved_account_decides_who_is_a_roster_player(self):
        renamed, namesake = _member(20, "새이름"), _member(21, "별명")
        namesake.global_name = "가"
        for sub, refused in ((renamed, True), (namesake, False)):
            modal = self._modal(["가", "나", "다"], [sub], ["나"])
            self.team.accounts = {"가": ["20"]}

            with self.subTest(sub=sub.id), patch.object(role_request, "_submit", new=AsyncMock()) as submit:
                await modal.on_submit(_interaction(_member(10)))
                self.assertEqual(submit.await_count, 0 if refused else 1)

    async def test_roster_player_and_bot_cannot_be_subs(self):
        for sub, text in (
            (_member(20, "가"), "이 팀의 로스터 선수는 대타로 선택할 수 없습니다."),
            (_member(21, bot=True), "봇은 선택할 수 없습니다."),
        ):
            modal = self._modal(["가", "나", "다"], [sub], ["나"])
            interaction = _interaction(_member(10))

            with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
                await modal.on_submit(interaction)

            submit.assert_not_awaited()
            self.assertEqual(_sent_text(interaction), f"## 오류\n{text}")

    async def test_same_person_cannot_be_requested_twice_unless_rejected(self):
        role_requests.add(1, _request())
        interaction = _interaction(_member(10))
        interaction.channel.send = AsyncMock(return_value=SimpleNamespace(id=2))

        await role_request._submit(interaction, _request())
        interaction.channel.send.assert_not_awaited()
        self.assertEqual(
            _text(interaction.followup.send.await_args.kwargs['view']),
            "## 오류\n이미 신청한 사람은 다시 선택할 수 없습니다.",
        )

        role_requests.close(1, REJECTED, sanction=None)
        await role_request._submit(interaction, _request())
        self.assertEqual(interaction.channel.send.await_count, 2)
        self.assertEqual(role_requests.get(2)['status'], PENDING)

    async def test_staff_request_counts_roster_staff_and_earlier_requests(self):
        head = "## 오류\n팀 스태프는 로스터에 등록한 스태프를 포함해 3명까지입니다."
        self.team.staff = ["코치"]
        role_requests.add(1, _request(role_request.STAFF, members=[30]))
        for picked, text in (
            ([20, 21], f"{head}\n1명만 선택해 다시 신청해주세요."),
            ([20], None),
            ([21], f"{head}\n스태프를 바꾸려면 운영진에게 문의해주세요."),
        ):
            staff = role_request.StaffModal("A", "Team ER")
            staff.staff_select._values = [_member(uid) for uid in picked]
            interaction = _interaction(_member(10))
            interaction.channel.send = AsyncMock(return_value=SimpleNamespace(id=2))

            with self.subTest(picked=picked):
                await staff.on_submit(interaction)

                if text:
                    interaction.channel.send.assert_not_awaited()
                    self.assertEqual(_text(interaction.followup.send.await_args.kwargs['view']), text)
                else:
                    self.assertEqual(role_requests.get(2)['members'], [20])

    async def test_roster_staff_who_was_also_requested_takes_one_place(self):
        self.team.staff, self.team.accounts = ["코치", "분석가"], {"분석가": ["30"]}
        role_requests.add(1, _request(role_request.STAFF, members=[30]))
        staff = role_request.StaffModal("A", "Team ER")
        staff.staff_select._values = [_member(20)]
        interaction = _interaction(_member(10))
        interaction.channel.send = AsyncMock(return_value=SimpleNamespace(id=2))

        await staff.on_submit(interaction)

        self.assertEqual(role_requests.get(2)['members'], [20])

    async def test_one_roster_staff_name_frees_one_place_only(self):
        self.team.staff, self.team.accounts = ["코치"], {"코치": ["20"]}
        staff = role_request.StaffModal("A", "Team ER")
        staff.staff_select._values = [_member(uid, "코치") for uid in (20, 21, 22, 23)]
        interaction = _interaction(_member(10))
        interaction.channel.send = AsyncMock()

        await staff.on_submit(interaction)

        interaction.channel.send.assert_not_awaited()
        self.assertIn("2명만 선택해 다시 신청해주세요.", _text(interaction.followup.send.await_args.kwargs['view']))

    async def test_roster_staff_can_request_the_role_when_the_team_is_full(self):
        self.team.staff, self.team.accounts = ["코치", "분석가", "매니저"], {"코치": ["20"]}
        role_requests.add(1, _request(role_request.STAFF, members=[30]))
        staff = role_request.StaffModal("A", "Team ER")
        staff.staff_select._values = [_member(20, "코치")]
        interaction = _interaction(_member(10))
        interaction.channel.send = AsyncMock(return_value=SimpleNamespace(id=2))

        await staff.on_submit(interaction)

        self.assertEqual(role_requests.get(2)['members'], [20])

    async def test_rejected_staff_request_frees_the_place(self):
        self.team.staff = ["코치", "분석가"]
        role_requests.add(1, _request(role_request.STAFF, members=[30]))
        role_requests.close(1, REJECTED, sanction=None)
        staff = role_request.StaffModal("A", "Team ER")
        staff.staff_select._values = [_member(20)]
        interaction = _interaction(_member(10))
        interaction.channel.send = AsyncMock(return_value=SimpleNamespace(id=2))

        await staff.on_submit(interaction)

        self.assertEqual(role_requests.get(2)['members'], [20])

    async def test_member_selects_are_required(self):
        sub = role_request.SubModal("A", "Team ER", ["가", "나", "다"])
        staff = role_request.StaffModal("A", "Team ER")

        self.assertTrue(sub.sub_select.required)
        self.assertTrue(sub.out_select.required)
        self.assertTrue(staff.staff_select.required)

    async def test_restricted_member_cannot_be_requested(self):
        self.manager.find_restricted_members.return_value = [("user20", "11월 28일")]
        staff = role_request.StaffModal("A", "Team ER")
        staff.staff_select._values = [_member(20)]
        interaction = _interaction(_member(10))

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await staff.on_submit(interaction)

        submit.assert_not_awaited()
        self.assertEqual(
            _sent_text(interaction),
            "## 오류\n경고로 참가가 제한된 사람은 선택할 수 없습니다.\n**user20**: 11월 28일까지",
        )

    async def test_card_shows_the_other_team_of_a_sub_until_it_is_decided(self):
        self.sub_team = "Other"
        modal = self._modal(["가", "나", "다"], [_member(20)], ["나"])

        with patch.object(role_request, "_submit", new=AsyncMock()) as submit:
            await modal.on_submit(_interaction(_member(10)))

        request = submit.await_args.args[1]
        self.assertEqual(request['others'], [[20, "B", "Other"]])
        self.assertIn("**다른 팀** <@20> B조 `Other`", _text(role_request.request_view(request)))
        self.assertNotIn("다른 팀", _text(role_request.request_view({**request, 'status': APPROVED})))

    async def test_card_mentions_only_the_operator_and_panel_moves_below_it(self):
        role_requests.set_panel_id(400)
        interaction = _interaction(_member(10))
        channel = interaction.channel
        channel.send = AsyncMock(side_effect=[SimpleNamespace(id=500), SimpleNamespace(id=501)])
        old_panel = channel.get_partial_message.return_value
        old_panel.delete = AsyncMock()
        self.schedule.pick = {'date': '2026-11-25', 'choices': {'A': '30'}, 'targets': ['30', '31']}
        applicant = interaction.user
        interaction.guild = SimpleNamespace(get_member=lambda uid: _member(uid, "대타닉") if uid == 20 else None)

        await role_request._submit(interaction, _request(reason="병원 진료"))

        self.manager.log_action.assert_called_once_with(
            "권한", applicant, 'Team ER', players=["대타닉"], staff=(),
            change="대타 신청\n출전하지 않는 선수 가, 나\n사유 병원 진료\n제재 주의", ids={"대타닉": "20"}, applicant_id=None,
        )
        card = channel.send.await_args_list[0].kwargs
        self.assertTrue(_text(card['view']).startswith("<@30>\n## 대타 신청"))
        self.assertEqual([user.id for user in card['allowed_mentions'].users], [30])
        self.assertEqual(role_requests.get(500)['status'], PENDING)
        self.assertEqual(_labels(channel.send.await_args_list[1].kwargs['view']), ["대타", "스태프"])
        channel.get_partial_message.assert_called_once_with(400)
        old_panel.delete.assert_awaited_once()
        self.assertEqual(role_requests.panel_id(), 501)

    async def test_operators_of_the_day_are_mentioned_until_the_group_is_picked(self):
        pick = self.schedule.pick = {'date': '2026-11-25', 'choices': {'B': '30'}, 'targets': ['30', '31']}

        self.assertEqual(role_request._operator_ids('A'), [30, 31])
        pick['date'] = '2026-11-24'
        self.assertEqual(role_request._operator_ids('A'), [])


class DecisionTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.role = FakeRole(name="A조")
        self.sub = _member(20)
        self.guild = SimpleNamespace(roles=[self.role], get_member=lambda uid: self.sub if uid == 20 else None)
        self.warnings = AsyncMock(return_value="2명에게 주의를 부여했습니다.")
        self.substitute = AsyncMock(return_value="")
        self.announce = AsyncMock()
        self.alert = AsyncMock(return_value=True)
        self.team = TeamData(name="Team ER", players=["가", "나", "다", "라"])
        self.manager = SimpleNamespace(
            is_team_assignment_started=True, log_action=MagicMock(), groups=[[("Team ER", self.team, 0.0)]],
            get_team_data=lambda name: self.team if name == self.team.name else None,
        )
        for target in (
            patch.object(role_request, "apply_roster_warnings", new=self.warnings),
            patch.object(role_request, "substitute_players", new=self.substitute),
            patch.object(role_request, "update_group_announcement", new=self.announce),
            # 잠금은 처음 기다린 테스트의 이벤트 루프에 묶임
            patch.object(role_request, "_roster_locks", defaultdict(asyncio.Lock)),
            patch.object(role_request.alerts, "send", new=self.alert),
            patch.object(
                role_request.BotManager, "get_instance",
                return_value=SimpleNamespace(get_team_data_manager=lambda: self.manager),
            ),
        ):
            target.start()
            self.addCleanup(target.stop)

    def _click(self, *, admin=True, message_id=500):
        interaction = _interaction(_member(1, admin=admin), message_id)
        interaction.guild = self.guild
        return interaction

    async def test_only_operators_can_decide(self):
        role_requests.add(500, _request())
        interaction = self._click(admin=False)

        await role_request._decide(interaction, role_request.APPROVE)

        self.assertEqual(role_requests.get(500)['status'], PENDING)
        self.sub.add_roles.assert_not_awaited()
        self.warnings.assert_not_awaited()

    async def test_approval_grants_role_and_sanctions_absent_players_once(self):
        role_requests.add(500, _request())
        first, second = self._click(), self._click()

        await role_request._decide(first, role_request.APPROVE)
        await role_request._decide(second, role_request.APPROVE)

        self.sub.add_roles.assert_awaited_once_with(self.role, reason="권한 신청 승인")
        self.warnings.assert_awaited_once_with(first, self.team, ['가', '나'], "대타", kind='주의')
        card = first.response.edit_message.await_args.kwargs['view']
        self.assertIn("## 대타 승인", _text(card))
        self.assertEqual(_labels(card), [])
        self.assertEqual(
            _text(first.followup.send.await_args.kwargs['view']), "## 대타 승인\n2명에게 주의를 부여했습니다.",
        )
        self.assertEqual(_sent_text(second), f"## 오류\n{role_request.CLOSED_TEXT}")

    async def test_player_sanctioned_by_a_roster_change_is_not_sanctioned_again(self):
        role_requests.mark_roster_sanctioned(["나"])
        role_requests.add(500, _request())

        first = self._click()
        await role_request._decide(first, role_request.APPROVE)

        self.warnings.assert_awaited_once_with(first, self.team, ['가'], "대타", kind='주의')
        self.assertEqual(
            _text(first.followup.send.await_args.kwargs['view']),
            f"## 대타 승인\n2명에게 주의를 부여했습니다.\n{role_request.ALREADY_SANCTIONED_TEXT}",
        )

        self.now = EARLY.replace(day=26)
        self.assertEqual(role_requests.roster_sanctioned(), set())

    async def test_request_is_not_approved_after_the_groups_are_cleared(self):
        role_requests.add(500, _request())
        self.manager.is_team_assignment_started = False
        interaction = self._click()

        await role_request._decide(interaction, role_request.APPROVE)

        self.assertEqual(_sent_text(interaction), f"## 오류\n{role_request.CLOSED_TEXT}")
        self.sub.add_roles.assert_not_awaited()

    async def test_role_and_sanction_are_given_even_if_the_connection_drops(self):
        role_requests.add(500, _request())
        interaction = self._click()
        interaction.response.edit_message = AsyncMock(side_effect=aiohttp.ClientConnectionError())
        interaction.message.edit = AsyncMock(side_effect=TimeoutError())
        self.sub.add_roles.side_effect = aiohttp.ClientConnectionError()

        await role_request._decide(interaction, role_request.APPROVE)

        self.warnings.assert_awaited_once()
        self.assertIn("조 역할을 부여하지 못했습니다.", _text(self.alert.await_args.args[1]))

    async def test_role_and_sanction_are_given_even_if_the_card_response_fails(self):
        role_requests.add(500, _request())
        interaction = self._click()
        interaction.response.edit_message = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=500, reason=""), "fail"),
        )

        await role_request._decide(interaction, role_request.APPROVE)

        self.assertIn("## 대타 승인", _text(interaction.message.edit.await_args.kwargs['view']))
        self.sub.add_roles.assert_awaited_once()
        self.warnings.assert_awaited_once()
        client, note = self.alert.await_args.args
        self.assertIs(client, interaction.client)
        self.assertEqual(_text(note), "## 대타 승인\n2명에게 주의를 부여했습니다.")
        interaction.followup.send.assert_not_awaited()

    async def test_late_request_gives_warning_with_its_reason(self):
        role_requests.add(500, _request(sanction='경고'))
        interaction = self._click()

        await role_request._decide(interaction, role_request.APPROVE)

        self.warnings.assert_awaited_once_with(
            interaction, self.team, ['가', '나'], role_request.LATE_REASON, kind='경고',
        )

    async def test_approval_without_sanction_keeps_the_reason_of_the_operator(self):
        role_requests.add(500, _request())
        interaction = self._click()

        await role_request._decide(interaction, role_request.WAIVE, "진단서 확인")

        self.sub.add_roles.assert_awaited_once()
        self.warnings.assert_not_awaited()
        card = _text(interaction.response.edit_message.await_args.kwargs['view'])
        self.assertIn("**제재 없음** 진단서 확인", card)
        self.assertNotIn("**제재** ", card)
        interaction.followup.send.assert_not_awaited()
        self.manager.log_action.assert_called_once_with(
            "권한", interaction.user, 'Team ER', players=["user20"], staff=(),
            change="대타 승인\n출전하지 않는 선수 가, 나\n제재 없음 진단서 확인", ids={"user20": "20"}, applicant_id=10,
        )

    async def test_rejection_changes_nothing_but_the_card(self):
        role_requests.add(500, _request())
        interaction = self._click()

        await role_request._decide(interaction, role_request.REJECT, "로스터에 없는 선수")

        card = _text(interaction.response.edit_message.await_args.kwargs['view'])
        self.assertIn("## 대타 거절", card)
        self.assertIn("**거절 사유** 로스터에 없는 선수", card)
        self.assertNotIn("**제재** ", card)
        self.sub.add_roles.assert_not_awaited()
        self.warnings.assert_not_awaited()

    async def test_approved_sub_replaces_the_absent_players_in_the_roster(self):
        role_requests.add(500, _request())
        role_requests.add(501, _request(members=[21]))
        role_requests.add(502, _request(role_request.STAFF, members=[22]))
        role_requests.add(503, _request(members=[23]))
        self.sub.display_name = "대타닉"
        self.guild.get_member = lambda uid: self.sub if uid in (20, 21, 22) else None

        first = self._click()
        await role_request._decide(first, role_request.APPROVE)
        await role_request._decide(self._click(message_id=501), role_request.WAIVE, "진단서 확인")
        await role_request._decide(self._click(message_id=502), role_request.APPROVE)
        await role_request._decide(self._click(message_id=503), role_request.REJECT, "서버에 없음")

        self.assertEqual(self.substitute.await_count, 2)
        self.assertEqual(self.substitute.await_args_list[0].args, (first, "A", "Team ER", ["가", "나"], [self.sub]))

    async def test_group_image_marks_come_from_approved_requests_only(self):
        role_requests.add(500, _request())
        role_requests.add(501, _request(role_request.STAFF, members=[21]))
        role_requests.add(502, _request(members=[22], out=['다']))
        role_requests.add(503, _request(role_request.STAFF, members=[23], letter='B', team='Other'))
        members = {20: _member(20, "대타닉"), 21: _member(21, "코치"), 22: _member(22, "거절된대타")}
        self.guild.get_member = members.get

        await role_request._decide(self._click(), role_request.WAIVE, "진단서 확인")
        self.announce.assert_not_awaited()
        await role_request._decide(self._click(message_id=501), role_request.APPROVE)
        await role_request._decide(self._click(message_id=502), role_request.REJECT, "인원 충분")

        self.announce.assert_awaited_once_with("A")
        self.assertEqual(
            role_requests.roster_marks("A"),
            {"Team ER": {'sub': ["대타닉"], 'staff': ["코치"], 'out': ['가', '나']}},
        )
        self.assertEqual(role_requests.roster_marks("B"), {})
        self.assertEqual(role_requests.approved_members("A", except_team="Other"), {20, 21})
        self.assertEqual(role_requests.approved_members("A", except_team="Team ER"), set())

        role_requests.rename_team("A", "Team ER", "Team ER2")
        self.assertEqual(list(role_requests.roster_marks("A")), ["Team ER2"])
        self.assertEqual(role_requests.approved_members("A", except_team="Team ER2"), set())
        self.assertEqual(role_requests.get(502)['team'], "Team ER")

    async def test_roster_problem_is_told_to_the_operator(self):
        role_requests.add(500, _request())
        self.substitute.return_value = "로스터를 바꾸지 못했습니다.\n로스터 변경에서 직접 바꿔주세요."
        interaction = self._click()

        await role_request._decide(interaction, role_request.APPROVE)

        self.assertEqual(
            _text(interaction.followup.send.await_args.kwargs['view']),
            "## 대타 승인\n로스터를 바꾸지 못했습니다.\n로스터 변경에서 직접 바꿔주세요.\n2명에게 주의를 부여했습니다.",
        )

    async def test_sub_who_left_the_server_is_not_approved(self):
        role_requests.add(500, _request(members=[23]))
        interaction = self._click()

        await role_request._decide(interaction, role_request.APPROVE)

        self.assertEqual(_sent_text(interaction), "## 오류\n대타가 서버에 없어 승인할 수 없습니다.\n거절해주세요.")
        self.assertEqual(role_requests.get(500)['status'], PENDING)
        self.substitute.assert_not_awaited()
        self.warnings.assert_not_awaited()

    async def test_sub_who_took_the_name_of_another_player_is_not_approved(self):
        other = _member(21, "다른대타")
        self.guild.get_member = {20: self.sub, 21: other}.get
        self.team.staff = ["코치"]
        self.team.accounts = {"코치": ["30"]}
        for name, members, out in (
            ("다", [20], ["가", "나"]), ("다른대타", [20, 21], ["가", "나", "다"]), ("코치", [20], ["가", "나"]),
        ):
            with self.subTest(name=name):
                role_requests.add(500, _request(members=members, out=out))
                self.sub.display_name = name
                interaction = self._click()

                await role_request._decide(interaction, role_request.APPROVE)

                self.assertEqual(
                    _sent_text(interaction),
                    "## 오류\n대타의 별명이 다른 선수와 같아 승인할 수 없습니다.\n대타의 별명을 확인해주세요.",
                )
                self.assertEqual(role_requests.get(500)['status'], PENDING)
        self.substitute.assert_not_awaited()

    async def test_staff_can_play_as_a_sub(self):
        self.team.staff = ["코치"]
        self.team.accounts = {"코치": ["20"]}
        self.sub.display_name = "코치"
        role_requests.add(500, _request())

        await role_request._decide(self._click(), role_request.APPROVE)

        self.assertEqual(role_requests.get(500)['status'], role_request.APPROVED)
        self.substitute.assert_awaited_once()

    async def test_next_approval_of_the_team_is_checked_against_the_changed_roster(self):
        role_requests.add(500, _request())
        role_requests.add(501, _request(members=[21], out=["나", "다"]))
        self.guild.get_member = lambda uid: self.sub

        async def substitute(interaction, letter, team, out, subs):
            await asyncio.sleep(0)
            self.team.players = [player for player in self.team.players if player not in out] + subs
            return ""

        self.substitute.side_effect = substitute
        second = self._click(message_id=501)

        await asyncio.gather(
            role_request._decide(self._click(), role_request.APPROVE),
            role_request._decide(second, role_request.APPROVE),
        )

        self.assertEqual(
            _text(second.followup.send.await_args.kwargs['view']),
            "## 오류\n로스터가 바뀌어 승인할 수 없습니다.\n거절해주세요.",
        )
        self.assertEqual(role_requests.get(501)['status'], PENDING)
        self.assertEqual(self.warnings.await_count, 1)

    async def test_approval_waiting_for_the_team_answers_before_the_deadline(self):
        role_requests.add(500, _request())
        role_requests.add(501, _request(role_request.STAFF, members=[21]))
        self.guild.get_member = lambda uid: self.sub

        async def substitute(*_):
            return await asyncio.sleep(0, "")

        self.substitute.side_effect = substitute
        first, second = self._click(), self._click(message_id=501)

        await asyncio.gather(
            role_request._decide(first, role_request.APPROVE),
            role_request._decide(second, role_request.APPROVE),
        )

        first.response.defer.assert_not_awaited()
        second.response.defer.assert_awaited_once()
        second.response.edit_message.assert_not_awaited()
        self.assertIn("승인", _text(second.edit_original_response.await_args.kwargs['view']))
        self.assertEqual(role_requests.get(501)['status'], APPROVED)

    async def test_request_is_not_approved_after_the_group_or_roster_changed(self):
        role_requests.add(500, _request())
        role_requests.add(501, _request(role_request.STAFF, members=[21]))
        stale = "## 오류\n로스터가 바뀌어 승인할 수 없습니다.\n거절해주세요."

        # 출전하지 않는 선수가 빠짐, 선수가 늘어 출전하지 않는 선수 수가 맞지 않음
        for players in (["가", "다", "라", "마"], ["가", "나", "다"]):
            self.team.players = players
            for action, note in ((role_request.APPROVE, ''), (role_request.WAIVE, "진단서 확인")):
                interaction = self._click()
                await role_request._decide(interaction, action, note)
                self.assertEqual(_sent_text(interaction), stale)

        self.team.players = ["가", "나", "다", "라"]
        self.manager.groups = [[], [("Team ER", self.team, 0.0)]]
        for message_id in (500, 501):
            interaction = self._click(message_id=message_id)
            await role_request._decide(interaction, role_request.APPROVE)
            self.assertEqual(_sent_text(interaction), stale)
        self.assertEqual(role_requests.get(500)['status'], PENDING)
        self.assertEqual(role_requests.get(501)['status'], PENDING)
        self.warnings.assert_not_awaited()

        await role_request._decide(self._click(), role_request.REJECT, "로스터 변경")
        self.assertEqual(role_requests.get(500)['status'], REJECTED)

    async def test_approve_button_decides_at_once_and_the_others_ask_for_a_reason(self):
        role_requests.add(500, _request())
        for action, title in ((role_request.WAIVE, "제재 없이 승인"), (role_request.REJECT, "대타 거절")):
            interaction = self._click()

            await role_request.DecisionButton(action).callback(interaction)

            modal = interaction.response.send_modal.await_args.args[0]
            self.assertEqual(modal.title, title)
            self.assertTrue(modal.note.required)
            self.assertEqual(role_requests.get(500)['status'], PENDING)

        approve = self._click()
        await role_request.DecisionButton(role_request.APPROVE).callback(approve)
        approve.response.send_modal.assert_not_awaited()
        self.assertEqual(role_requests.get(500)['status'], APPROVED)

    async def test_reason_modal_is_not_opened_for_others_or_closed_requests(self):
        role_requests.add(500, _request(role_request.STAFF))
        stranger = self._click(admin=False)
        await role_request.DecisionButton(role_request.REJECT).callback(stranger)
        stranger.response.send_modal.assert_not_awaited()
        self.assertIn("권한 없음", _sent_text(stranger))

        role_requests.close(500, APPROVED, sanction=None)
        late = self._click()
        await role_request.DecisionButton(role_request.REJECT).callback(late)
        late.response.send_modal.assert_not_awaited()
        self.assertEqual(_sent_text(late), f"## 오류\n{role_request.CLOSED_TEXT}")

    async def test_reason_modal_decides_with_the_written_reason(self):
        role_requests.add(500, _request(role_request.STAFF))
        modal = role_request.NoteModal(role_request.REJECT, role_request.STAFF)
        self.assertEqual(modal.title, "스태프 권한 거절")

        modal.note._value = "   "
        blank = self._click()
        await modal.on_submit(blank)
        self.assertEqual(_sent_text(blank), "## 오류\n사유를 입력해주세요.")
        self.assertEqual(role_requests.get(500)['status'], PENDING)

        modal.note._value = " 다른 팀  선수 "
        interaction = self._click()
        await modal.on_submit(interaction)
        self.assertEqual(role_requests.get(500)['note'], "다른 팀 선수")
        self.assertIn("**거절 사유** 다른 팀 선수", _text(interaction.response.edit_message.await_args.kwargs['view']))

    async def test_operator_is_told_when_a_role_could_not_be_granted(self):
        role_requests.add(500, _request(role_request.STAFF, members=[20, 21]))
        interaction = self._click()

        await role_request._decide(interaction, role_request.APPROVE)

        self.sub.add_roles.assert_awaited_once()
        self.assertEqual(
            _text(interaction.followup.send.await_args.kwargs['view']),
            "## 스태프 권한 승인\n조 역할을 부여하지 못했습니다.\n직접 부여해주세요: <@21>",
        )


class GroupRoleGrantTest(unittest.IsolatedAsyncioTestCase):
    async def _change(self, *accounts):
        role = FakeRole(name="A조")
        joined, holder, left, other_team = _member(20, "새선수"), _member(21, "새선수2"), _member(22, "나"), _member(23, "취소팀원")
        joined.roles = []
        holder.roles = left.roles = other_team.roles = [role]
        guild = SimpleNamespace(roles=[role], members=[joined, holder, left, other_team])
        service = DiscordService(processor=SimpleNamespace(client=None), team_data_manager=SimpleNamespace())
        service._apply_role_updates = AsyncMock(return_value=[])

        await service.change_group_role(guild, 'A', *accounts)

        return [(member.id, bool(add)) for member, _, add in service._apply_role_updates.await_args.args[0]]

    async def test_roster_change_grants_the_role_and_takes_none_away(self):
        self.assertEqual(await self._change({"20", "21"}), [(20, True)])

    async def test_replaced_team_loses_the_role_and_other_teams_keep_it(self):
        self.assertEqual(await self._change({"20", "21"}, {"22", "21"}), [(20, True), (22, False)])

    async def test_member_of_another_team_in_the_group_keeps_the_role(self):
        self.assertEqual(await self._change(set(), {"22", "23"}, {"22"}), [(23, False)])


if __name__ == '__main__':
    unittest.main()
