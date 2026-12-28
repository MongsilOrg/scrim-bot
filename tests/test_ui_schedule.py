import unittest
from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from commands.ui import schedule_views
from config.settings import settings
from models import schedule_manager
from models.schedule_manager import ScheduleManager
from services.image_generator import ImageGenerator
from utils.helpers import KST

MONDAY = datetime(2026, 11, 23, tzinfo=KST)


def _manager():
    mgr = ScheduleManager()
    mgr.week_start = MONDAY
    mgr.week_label = schedule_manager._week_label(MONDAY)
    mgr.admin_names = {"a": "Alice", "b": "Bob", "c": "Carol", "d": "Dan"}
    mgr.availability = {"a": {0, 1, 2, 3}, "b": {0, 1, 2}, "c": {2, 4}, "d": set()}
    mgr.absence_reasons = {"d": {-1: "출장"}}
    return mgr


def _status(mgr, today, groups=None):
    with patch.object(schedule_manager, "scrim_day", return_value=today):
        return mgr.status_text(mgr.get_week_status([(uid, name) for uid, name in mgr.admin_names.items()] + [("e", "Eve")], groups))


class WeekLabelTest(unittest.TestCase):
    def test_same_month_drops_second_month(self):
        self.assertEqual(schedule_manager._week_label(MONDAY), "11월 23일부터 27일까지")

    def test_month_change_keeps_second_month(self):
        self.assertEqual(schedule_manager._week_label(datetime(2026, 11, 30, tzinfo=KST)), "11월 30일부터 12월 4일까지")


class StatusTextTest(unittest.TestCase):
    def test_done_days_show_groups_and_remaining_days_show_ranked_names(self):
        mgr = _manager()
        mgr.actual_deployments = {0: ["a", "b"], 1: ["b", "a", "c"]}
        mgr.deploy_history = {"2026-11-23": ["a", "b"], "2026-11-24": ["b", "a", "c"]}

        text = _status(mgr, date(2026, 11, 25), {1: {"B": ["b"], "A": ["a", "x"]}})

        self.assertEqual(text, "\n".join([
            "## 주간 일정",
            "11월 23일부터 27일까지",
            "",
            "**진행**",
            "월 Alice, Bob",
            "화 A조 Alice, B조 Bob, Carol",
            "",
            "**참가**",
            "수 Carol, Bob, Alice",
            "목 Alice",
            "금 Carol",
            "",
            "**불참** Dan: 출장",
            "**미응답** Eve",
        ]))

    def test_past_day_without_record_is_left_out_and_empty_day_says_so(self):
        mgr = _manager()
        mgr.availability = {"a": {0, 4}}
        mgr.absence_reasons = {}

        text = _status(mgr, date(2026, 11, 26))

        self.assertNotIn("**진행**", text)
        self.assertIn("**참가**\n목 없음\n금 Alice", text)
        self.assertNotIn("**불참**", text)

    def test_rest_day_row(self):
        mgr = _manager()
        mgr.rest_days = {0, 3}

        text = _status(mgr, date(2026, 11, 24))

        self.assertIn("**진행**\n월 자율 진행", text)
        self.assertIn("목 자율 진행", text.split("**참가**")[1])

    def test_week_of_rest_days_has_no_missing_row(self):
        mgr = _manager()
        mgr.rest_days = {0, 1, 2, 3, 4}

        text = _status(mgr, date(2026, 11, 23))

        self.assertNotIn("**미응답**", text)
        self.assertIn("**불참** Dan: 출장", text)

    def test_everyone_answered_has_no_missing_row(self):
        mgr = _manager()
        with patch.object(schedule_manager, "scrim_day", return_value=date(2026, 11, 23)):
            text = mgr.status_text(mgr.get_week_status([("a", "Alice")]))
        self.assertNotIn("**미응답**", text)


class ScheduleImageTest(unittest.TestCase):
    def test_every_name_and_note_is_in_the_image(self):
        mgr = _manager()
        mgr.admin_names["a"] = "<Al>"
        mgr.actual_deployments = {0: ["a", "b"]}
        mgr.rest_days = {3}
        with patch.object(schedule_manager, "scrim_day", return_value=date(2026, 11, 24)):
            week = mgr.get_week_status([("e", "Eve")], {0: {"A": ["a"]}})
        html = ImageGenerator._create_schedule_html(week)

        for part in ("월 11/23", '<span class="group">A조</span> <span>&lt;Al&gt;</span>', "자율 진행", "Dan: 출장", "미응답", "Eve"):
            self.assertIn(part, html)
        self.assertNotIn("없음", html)
        self.assertEqual(html.count("<tr"), 2 + 3 + 2)


class ScheduleViewTest(unittest.IsolatedAsyncioTestCase):
    async def test_buttons_and_no_footer(self):
        view = schedule_views.ScheduleView("## 주간 일정")

        buttons = [item for item in view.walk_children() if isinstance(item, discord.ui.Button)]
        self.assertEqual([button.label for button in buttons], ["참가", "불참", "진행 기록"])
        self.assertTrue(all(button.emoji is None for button in buttons))
        self.assertEqual(buttons[2].url, f"{settings.LABS_URL}/er/scrim/schedule?utm_source=scrimbot&utm_medium=discord&utm_campaign=schedule")
        texts = [item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)]
        self.assertEqual(texts, ["## 주간 일정"])
        self.assertFalse([item for item in view.walk_children() if isinstance(item, discord.ui.Separator)])

    async def _press(self, mgr):
        interaction = MagicMock()
        interaction.user = SimpleNamespace(id=1, roles=[SimpleNamespace(id=777)])
        interaction.response.send_modal = AsyncMock()
        sent = AsyncMock()
        with patch.object(settings, "ADMIN_ROLE_IDS", [777]), \
                patch.object(schedule_views, "check_cooldown", new=AsyncMock(return_value=False)), \
                patch.object(schedule_views, "send_response", new=sent), \
                patch.object(schedule_views.BotManager, "get_instance",
                             return_value=SimpleNamespace(get_schedule_manager=lambda: mgr)):
            await schedule_views.ScheduleView("일정").register_callback(interaction)
        return interaction.response.send_modal, sent

    async def test_modal_leaves_out_rest_days(self):
        mgr = _manager()
        mgr.rest_days = {4}

        send_modal, _ = await self._press(mgr)

        checkbox = send_modal.await_args.args[0].days_checkbox
        self.assertEqual([option.value for option in checkbox.options], ["0", "1", "2", "3"])
        self.assertEqual(checkbox.max_values, 4)

    async def test_week_of_rest_days_opens_no_modal(self):
        mgr = _manager()
        mgr.rest_days = {0, 1, 2, 3, 4}

        send_modal, sent = await self._press(mgr)

        send_modal.assert_not_awaited()
        sent.assert_awaited_once()


class RefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_fills_rest_days_and_groups(self):
        mgr = _manager()
        mgr.actual_deployments = {1: ["a"]}
        mgr.save_backup = MagicMock()
        mgr.status_message_id = 9
        channel = SimpleNamespace(id=5)
        guild = SimpleNamespace(get_channel=lambda cid: channel)
        upsert = AsyncMock(return_value=9)

        async def rest_info(day):
            return {"is_rest_day": day == date(2026, 11, 27)}

        with patch.object(schedule_views, "schedule_members", return_value=[]), \
                patch.object(schedule_views, "get_rest_day_info", new=rest_info), \
                patch.object(schedule_views.operator_log, "deployed", return_value={"C": ["a"]}) as deployed, \
                patch.object(schedule_manager, "scrim_day", return_value=date(2026, 11, 25)), \
                patch.object(schedule_views.ImageGenerator, "generate_schedule_image", return_value=None), \
                patch.object(schedule_views, "upsert_persistent_message", new=upsert):
            await schedule_views.refresh_dashboard(guild, schedule_mgr=mgr)

        self.assertEqual(mgr.rest_days, {4})
        deployed.assert_called_once_with(date(2026, 11, 24))
        text = upsert.await_args.args[2].children[0].children[0].content
        self.assertIn("화 C조 Alice", text)
        self.assertIn("금 자율 진행", text)
        mgr.save_backup.assert_not_called()

    async def test_image_replaces_the_text(self):
        mgr = _manager()
        mgr.status_message_id = 9
        guild = SimpleNamespace(get_channel=lambda cid: object())
        with patch.object(schedule_views, "schedule_members", return_value=[]), \
                patch.object(schedule_views, "_rest_days", new=AsyncMock(return_value=set())), \
                patch.object(schedule_views.ImageGenerator, "generate_schedule_image", return_value=BytesIO(b"png")), \
                patch.object(schedule_views, "upsert_persistent_message", new=AsyncMock(return_value=9)) as upsert:
            await schedule_views.refresh_dashboard(guild, schedule_mgr=mgr)

        _, _, view, files = upsert.await_args.args
        self.assertIsInstance(view.children[0].children[0], discord.ui.MediaGallery)
        self.assertEqual([b.label for b in view.children[0].children[1].children], ["참가", "불참", "진행 기록"])
        # 편집이 실패해 새로 올릴 때도 첨부가 비지 않음
        self.assertEqual([files()[0].fp.read(), files()[0].fp.read()], [b"png", b"png"])

    async def test_replaced_message_is_saved_and_reminders_wait_for_members(self):
        mgr = _manager()
        mgr.save_backup = MagicMock()
        mgr.status_message_id = 9
        channel = object()
        guild = SimpleNamespace(get_channel=lambda cid: channel)
        with patch.object(schedule_views, "schedule_members", return_value=[]), \
                patch.object(schedule_views, "_rest_days", new=AsyncMock(return_value=set())), \
                patch.object(schedule_views, "delete_old_reminders", new=AsyncMock()) as delete, \
                patch.object(schedule_views.ImageGenerator, "generate_schedule_image", return_value=None), \
                patch.object(schedule_views, "upsert_persistent_message", new=AsyncMock(return_value=10)) as upsert:
            await schedule_views.refresh_dashboard(guild, schedule_mgr=mgr)
            self.assertEqual(mgr.status_message_id, 10)
            mgr.save_backup.assert_called_once()
            delete.assert_not_awaited()

            channel = None
            await schedule_views.refresh_dashboard(guild, schedule_mgr=mgr)
        upsert.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
