import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord

from commands import schedule
from commands.ui import schedule_views

KST = ZoneInfo("Asia/Seoul")


def _member(uid, name):
    return SimpleNamespace(id=uid, display_name=name, mention=f"<@{uid}>")


class ScheduleReminderTest(unittest.IsolatedAsyncioTestCase):
    def test_next_reminder_is_sunday_22(self):
        tue = datetime(2026, 10, 6, 15, 0, tzinfo=KST)
        self.assertEqual(schedule._next_reminder(tue), datetime(2026, 10, 11, 22, 0, tzinfo=KST))
        sun_late = datetime(2026, 10, 11, 22, 30, tzinfo=KST)
        self.assertEqual(schedule._next_reminder(sun_late), datetime(2026, 10, 18, 22, 0, tzinfo=KST))

    async def _run(self, *, week_start_offset=timedelta(hours=3), all_rest=False):
        now = datetime(2026, 10, 11, 22, 0, tzinfo=KST)
        mgr = SimpleNamespace(
            week_start=now + week_start_offset, week_label="10/12 ~ 10/17",
            get_responded_user_ids=lambda: {"1"}, reminder_message_ids=[7], reminder_shown=None, save_backup=MagicMock(),
            all_rest=all_rest,
        )
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=8)))
        guild = SimpleNamespace(get_channel=lambda cid: channel)
        client = SimpleNamespace(get_guild=lambda gid: guild)
        with patch.object(schedule.BotManager, "get_instance", return_value=SimpleNamespace(get_schedule_manager=lambda: mgr)), \
             patch.object(schedule, "schedule_members", return_value=[_member(1, "a"), _member(2, "b"), _member(3, "c")]), \
             patch.object(schedule, "get_current_kst_time", return_value=now):
            sent = await schedule.send_schedule_reminder(client)
        self.mgr = mgr
        return sent, channel.send

    async def test_mentions_only_non_responders(self):
        sent, send = await self._run()
        self.assertEqual(sent, 2)
        text = send.await_args.kwargs['view'].children[0].children[0].content
        self.assertEqual(text, "<@2> <@3>\n위 메시지에서 참가나 불참을 선택해주세요.")
        self.assertEqual(len(send.await_args.kwargs['view'].children[0].children), 1)
        self.assertEqual(self.mgr.reminder_message_ids, [7, 8])
        self.assertEqual(self.mgr.reminder_shown, ["2", "3"])
        self.mgr.save_backup.assert_called_once()

    async def test_skips_week_of_rest_days(self):
        self.assertEqual((await self._run(all_rest=True))[0], 0)

    async def test_skips_when_week_not_open(self):
        self.assertEqual((await self._run(week_start_offset=-timedelta(days=1)))[0], 0)


class DeleteOldRemindersTest(unittest.IsolatedAsyncioTestCase):
    async def test_skips_deleted_and_keeps_failed(self):
        response = SimpleNamespace(status=0, reason="")
        errors = {1: None, 2: schedule.discord.NotFound(response, "gone"), 3: schedule.discord.HTTPException(response, "fail")}

        def partial(message_id):
            return SimpleNamespace(delete=AsyncMock(side_effect=errors[message_id]))

        channel = SimpleNamespace(get_partial_message=partial)
        mgr = SimpleNamespace(reminder_message_ids=[1, 2, 3], reminder_shown=["1"], save_backup=MagicMock())
        await schedule.delete_old_reminders(channel, mgr)
        self.assertEqual(mgr.reminder_message_ids, [3])
        mgr.save_backup.assert_called_once()


class AnsweredReminderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.deleted, self.edited = AsyncMock(), AsyncMock()
        self.mgr = SimpleNamespace(
            reminder_message_ids=[7], reminder_shown=["1", "2", "3"], get_week_status=lambda admins, groups: None, status_text=lambda week: "일정",
            week_start=None, actual_deployments={}, rest_days=set(), all_rest=False,
            status_message_id=9, save_backup=MagicMock(),
        )

    async def _refresh(self, responded):
        channel = SimpleNamespace(
            id=5, get_partial_message=lambda message_id: SimpleNamespace(delete=self.deleted, edit=self.edited),
        )
        guild = SimpleNamespace(get_channel=lambda cid: channel)
        self.mgr.get_responded_user_ids = lambda: responded
        members = [_member(1, "a"), _member(2, "b"), _member(3, "c")]
        with patch.object(schedule_views, "schedule_members", return_value=members), \
             patch.object(schedule_views.ImageGenerator, "generate_schedule_image", return_value=None), \
             patch.object(schedule_views, "upsert_persistent_message", new=AsyncMock(return_value=9)):
            await schedule_views.refresh_dashboard(guild, schedule_mgr=self.mgr)

    async def test_reminder_is_deleted_once_everyone_answered(self):
        await self._refresh({"1", "2", "3"})
        self.assertEqual(self.mgr.reminder_message_ids, [])
        self.deleted.assert_awaited_once()
        self.edited.assert_not_awaited()

    async def test_reminder_keeps_only_the_operators_who_have_not_answered(self):
        await self._refresh({"1"})
        self.assertEqual(self.mgr.reminder_message_ids, [7])
        self.deleted.assert_not_awaited()
        text = self.edited.await_args.kwargs["view"].children[0].children[0].content
        self.assertEqual(text, "<@2> <@3>\n위 메시지에서 참가나 불참을 선택해주세요.")

        # 남은 사람이 그대로면 다시 편집하지 않음
        await self._refresh({"1"})
        self.edited.assert_awaited_once()

    async def test_failed_edit_is_retried_on_the_next_refresh(self):
        self.edited.side_effect = [discord.HTTPException(MagicMock(status=500), "down"), None]

        await self._refresh({"1"})
        self.assertIsNone(self.mgr.reminder_shown)
        await self._refresh({"1"})

        self.assertEqual(self.edited.await_count, 2)
        self.assertEqual(self.mgr.reminder_shown, ["2", "3"])

    async def test_reminder_is_deleted_in_a_week_of_rest_days(self):
        self.mgr.all_rest = True
        await self._refresh({"1"})
        self.assertEqual(self.mgr.reminder_message_ids, [])
        self.deleted.assert_awaited_once()


class ScheduleLoopTest(unittest.IsolatedAsyncioTestCase):
    """시각을 고정하고 sleep만큼 시계를 돌려 여러 날의 루프를 확인"""

    def setUp(self):
        self.now = datetime(2026, 12, 25, 21, 0, tzinfo=KST)
        self.sleeps = []
        self.mgr = SimpleNamespace(
            week_start=datetime(2026, 12, 21, tzinfo=KST), week_label="12/21", reminded_week=None,
            initialize_week=self._initialize,
        )
        self.channel = object()
        guild = SimpleNamespace(get_channel=lambda cid: self.channel)
        self.client = SimpleNamespace(
            wait_until_ready=AsyncMock(), is_closed=lambda: self.now >= self.until,
            get_guild=lambda gid: guild, add_view=MagicMock(),
        )
        self.refresh = AsyncMock()
        bot = SimpleNamespace(get_schedule_manager=lambda: self.mgr)
        for target, value in {
            "get_current_kst_time": lambda: self.now, "refresh_dashboard": self.refresh,
            "delete_old_reminders": AsyncMock(), "refresh_count_since": AsyncMock(), "start_close_task": MagicMock(),
        }.items():
            self._patch(patch.object(schedule, target, value))
        self._patch(patch.object(schedule.BotManager, "get_instance", return_value=bot))
        self._patch(patch.object(schedule.settings, "NEXT_SCRIM_OPEN_HOUR", 22))

    def _patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def _initialize(self):
        self.mgr.week_start += timedelta(days=7)
        self.opened_at = self.now

    async def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)

    async def _run(self, coro, until):
        self.until = until
        with patch.object(schedule.asyncio, "sleep", self._sleep):
            await coro

    async def test_week_opens_once_on_friday_and_never_sleeps_over_an_hour(self):
        await self._run(schedule._weekly_reset_loop(self.client), datetime(2027, 1, 1, 21, 0, tzinfo=KST))

        self.assertEqual(self.opened_at, datetime(2026, 12, 25, 22, 0, tzinfo=KST))
        self.assertEqual(self.mgr.week_start, datetime(2026, 12, 28, tzinfo=KST))
        self.refresh.assert_awaited_once()
        self.assertLessEqual(max(self.sleeps), 3600)

    async def test_failed_refresh_is_retried_without_opening_another_week(self):
        self.refresh.side_effect = [RuntimeError("503"), RuntimeError("503"), None]
        with self.assertLogs("scrim-bot", level="WARNING") as logs:
            await self._run(schedule._weekly_reset_loop(self.client), datetime(2026, 12, 26, 0, 0, tzinfo=KST))

        self.assertEqual(self.refresh.await_count, 3)
        self.assertEqual(self.mgr.week_start, datetime(2026, 12, 28, tzinfo=KST))
        self.assertEqual([r.levelname for r in logs.records], ["ERROR", "WARNING"])

    async def _remind(self, start, outcomes):
        self.now = start
        self.mgr.week_start = datetime(2026, 12, 28, tzinfo=KST)
        self.sent_at = []

        async def send(client):
            self.sent_at.append(self.now)
            if outcomes.pop(0):
                self.mgr.reminded_week = "2026-12-28"

        with patch.object(schedule, "send_schedule_reminder", send):
            await self._run(schedule._reminder_loop(self.client), datetime(2026, 12, 28, 1, 0, tzinfo=KST))

    async def test_failed_reminder_is_sent_again_the_same_night(self):
        await self._remind(datetime(2026, 12, 26, 9, 0, tzinfo=KST), [False, True])
        at = datetime(2026, 12, 27, 22, 0, tzinfo=KST)
        self.assertEqual(self.sent_at, [at, at + timedelta(minutes=5)])

    async def test_restart_after_22_sends_the_missed_reminder(self):
        start = datetime(2026, 12, 27, 22, 40, tzinfo=KST)
        await self._remind(start, [True])
        self.assertEqual(self.sent_at, [start])

    async def test_restart_after_sending_does_not_mention_again(self):
        self.mgr.reminded_week = "2026-12-28"
        await self._remind(datetime(2026, 12, 27, 22, 40, tzinfo=KST), [])
        self.assertEqual(self.sent_at, [])

    async def test_tasks_start_even_when_the_dashboard_cannot_be_shown(self):
        for label, channel, error in (("채널 없음", None, None), ("갱신 실패", object(), RuntimeError("503"))):
            with self.subTest(label), patch.object(schedule, "_weekly_reset_loop", new=AsyncMock()) as weekly, \
                    patch.object(schedule, "_reminder_loop", new=AsyncMock()) as reminder, \
                    self.assertLogs("scrim-bot", level="WARNING"):
                self.channel, self.refresh.side_effect = channel, error
                await schedule.setup_schedule_dashboard(self.client)
                weekly.assert_called_once_with(self.client, True)
                reminder.assert_called_once()
                schedule.start_close_task.assert_called()
                self.assertTrue(self.client.add_view.call_args.args[0].is_persistent())


class SaveThenRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_refresh_is_not_reported_as_a_failed_registration(self):
        modal = schedule_views.AbsenceReasonModal("출장")
        modal.reason_input = SimpleNamespace(value="출장")
        mgr = MagicMock()
        interaction = SimpleNamespace(user=_member(1, "a"), guild=object())
        with patch.object(schedule_views.BotManager, "get_instance", return_value=SimpleNamespace(get_schedule_manager=lambda: mgr)), \
             patch.object(schedule_views, "refresh_dashboard", new=AsyncMock(side_effect=RuntimeError("503"))), \
             patch.object(schedule_views, "send_response", new=AsyncMock()) as sent, \
             self.assertLogs("scrim-bot", level="ERROR"):
            await modal.on_submit(interaction)

        mgr.register_schedule.assert_called_once()
        texts = [call.args[1].children[0].children[0].content for call in sent.await_args_list]
        self.assertEqual(len(texts), 2)
        self.assertIn("전체 불참으로 등록했습니다", texts[0])
        self.assertIn("등록은 저장했지만", texts[1])


class WeekOpenTest(unittest.TestCase):
    def test_week_opens_friday_night(self):
        mgr = SimpleNamespace(week_start=datetime(2026, 10, 5, tzinfo=KST))
        with patch.object(schedule, "get_current_kst_time", return_value=datetime(2026, 10, 9, 21, 59, tzinfo=KST)):
            self.assertFalse(schedule._should_auto_reset(mgr))
        with patch.object(schedule, "get_current_kst_time", return_value=datetime(2026, 10, 9, 22, 0, tzinfo=KST)):
            self.assertTrue(schedule._should_auto_reset(mgr))


if __name__ == "__main__":
    unittest.main()
