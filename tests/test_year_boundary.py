import asyncio
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from commands import scrim
from commands.ui import views
from models import scrim_orchestrator, team_data_manager, warning_manager
from models.team_data import TeamData
from models.team_data_manager import TeamDataManager
from services import labs_api
from utils.helpers import KST, get_next_scrim_date, resolve_scrim_date


def _at(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=KST)


def _tdm(month, day):
    return SimpleNamespace(scrim_month=month, scrim_day=day)


def _expired(now, month, day):
    with patch.object(scrim_orchestrator, 'get_current_kst_time', return_value=now):
        return scrim_orchestrator.is_scrim_expired(_tdm(month, day))


class ResolveScrimDateTest(unittest.TestCase):
    def test_picks_nearest_year(self):
        cases = [
            (1, 1, date(2026, 12, 31), date(2027, 1, 1)),
            (12, 31, date(2026, 12, 31), date(2026, 12, 31)),
            (12, 31, date(2027, 1, 1), date(2026, 12, 31)),
            (1, 1, date(2027, 1, 1), date(2027, 1, 1)),
            (2, 29, date(2028, 3, 1), date(2028, 2, 29)),
        ]
        for month, day, today, expected in cases:
            self.assertEqual(resolve_scrim_date(month, day, today), expected)

    def test_impossible_date_is_none(self):
        self.assertIsNone(resolve_scrim_date(2, 30, date(2026, 12, 31)))
        self.assertTrue(_expired(_at(2026, 12, 31), 2, 30))


class ExpiryAroundNewYearTest(unittest.TestCase):
    def test_scrim_opened_at_22_stays_until_next_22(self):
        now = _at(2026, 12, 30)
        while now < _at(2027, 1, 3):
            info = get_next_scrim_date(now)
            self.assertFalse(_expired(now, info['month'], info['day']), now)
            now += timedelta(minutes=30)

    def test_previous_scrim_expires_at_22(self):
        for day in (_at(2026, 12, 30), _at(2026, 12, 31), _at(2027, 1, 1), _at(2027, 1, 2)):
            self.assertFalse(_expired(day.replace(hour=21, minute=59, second=59), day.month, day.day), day)
            self.assertTrue(_expired(day.replace(hour=22), day.month, day.day), day)

    def test_missed_transition_is_expired_after_new_year(self):
        self.assertTrue(_expired(_at(2027, 1, 1, 0, 1), 12, 31))
        self.assertTrue(_expired(_at(2027, 1, 2, 9), 12, 30))


class StoredBackupTest(unittest.IsolatedAsyncioTestCase):
    """백업에 연도가 없어도 12-31 밤 재시작 뒤 신청 유지"""

    async def test_restart_on_new_years_eve_keeps_teams(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'teams_backup.json')
            with patch.object(TeamDataManager, 'BACKUP_FILE', path):
                saved = TeamDataManager()
                saved.scrim_month, saved.scrim_day = 1, 1
                saved.teams['새해팀'] = TeamData(name='새해팀', players=['가', '나', '다'], staff=[])
                saved.save_backup()
                with open(path, encoding='utf-8') as f:
                    self.assertNotIn('scrim_year', json.load(f)['_meta'])

                restored = TeamDataManager()
                self.assertTrue(restored.load_backup())
        for now in (_at(2026, 12, 31, 22, 0, 1), _at(2026, 12, 31, 23, 59), _at(2027, 1, 1, 0, 0), _at(2027, 1, 1, 21, 59)):
            with patch.object(scrim_orchestrator, 'get_current_kst_time', return_value=now):
                self.assertFalse(scrim_orchestrator.is_scrim_expired(restored), now)
        self.assertIn('새해팀', restored.teams)

    async def test_daily_loop_transitions_once_on_new_years_eve(self):
        current = {'now': _at(2026, 12, 31, 21, 0)}
        tdm = _tdm(12, 31)
        transitions = []

        async def transition(*_):
            transitions.append(current['now'])
            info = get_next_scrim_date(current['now'])
            tdm.scrim_month, tdm.scrim_day = info['month'], info['day']
            return True

        async def sleep(seconds):
            current['now'] += timedelta(seconds=seconds)
            if current['now'] >= _at(2027, 1, 1, 21, 30):
                raise asyncio.CancelledError

        client = MagicMock(wait_until_ready=AsyncMock(), is_closed=MagicMock(return_value=False))
        with patch.object(scrim_orchestrator, 'BotManager') as manager, \
                patch.object(scrim_orchestrator, 'get_current_kst_time', side_effect=lambda: current['now']), \
                patch.object(scrim_orchestrator, '_run_scheduled_transition', new=transition), \
                patch.object(scrim_orchestrator.asyncio, 'sleep', new=sleep):
            manager.get_instance.return_value.get_team_data_manager.return_value = tdm
            with self.assertRaises(asyncio.CancelledError):
                await scrim_orchestrator.daily_reset_loop(client, AsyncMock())
        self.assertEqual(len(transitions), 1)
        self.assertEqual((tdm.scrim_month, tdm.scrim_day), (1, 1))


class DashboardAroundNewYearTest(unittest.IsolatedAsyncioTestCase):
    def test_timestamps_use_scrim_year(self):
        for now, month, day, expected in (
            (_at(2026, 12, 31, 12), 12, 31, _at(2026, 12, 31, 17)),
            (_at(2026, 12, 31, 22, 30), 1, 1, _at(2027, 1, 1, 17)),
            (_at(2027, 1, 1, 12), 1, 1, _at(2027, 1, 1, 17)),
            (_at(2027, 1, 1, 22, 30), 1, 2, _at(2027, 1, 2, 17)),
        ):
            with patch.object(views, 'get_current_kst_time', return_value=now):
                view = views.TeamInputView(scrim_day=day, scrim_month=month, scrim_weekday='')
                self.assertIn(f"<t:{int(expected.timestamp())}:t> 신청 마감", view.children[0].children[0].children[0].content, now)

    async def test_rest_day_checks_next_year(self):
        now = _at(2026, 12, 31, 22, 30)
        tdm = MagicMock(scrim_month=1, scrim_day=1, teams={}, dashboard_message_id=5, mmr_message_id=None)
        tdm.registration_phase.return_value = 'open'
        rest_day = AsyncMock(return_value={'is_rest_day': True})
        with patch.object(scrim, 'BotManager') as manager, \
                patch.object(scrim, 'get_current_kst_time', return_value=now), \
                patch.object(scrim, 'get_next_scrim_date', return_value=get_next_scrim_date(now)), \
                patch.object(scrim, 'get_rest_day_info', new=rest_day), \
                patch.object(scrim, 'get_server_info', return_value={'operate': '', 'is_tournament': False}), \
                patch.object(scrim, 'TeamInputView') as view, \
                patch.object(scrim, 'upsert_persistent_message', new=AsyncMock(return_value=5)):
            manager.get_instance.return_value.get_team_data_manager.return_value = tdm
            await scrim._edit_scrim_dashboard(MagicMock())
        rest_day.assert_awaited_once_with(date(2027, 1, 1))
        self.assertEqual(view.call_args.kwargs['scrim_weekday'], '금요일')

    async def test_title_weekday_follows_saved_date(self):
        """22시 전환이 늦어 저장된 날짜가 어제여도 제목의 날짜와 요일은 같은 날"""
        now = _at(2026, 12, 31, 22, 30)
        tdm = MagicMock(scrim_month=12, scrim_day=31, teams={}, dashboard_message_id=5, mmr_message_id=None)
        with patch.object(scrim, 'BotManager') as manager, \
                patch.object(scrim, 'get_current_kst_time', return_value=now), \
                patch.object(scrim, 'get_next_scrim_date', return_value=get_next_scrim_date(now)), \
                patch.object(scrim, 'get_rest_day_info', new=AsyncMock(return_value={'is_rest_day': False})), \
                patch.object(scrim, 'get_server_info', return_value={'operate': '', 'is_tournament': False}), \
                patch.object(scrim, 'TeamInputView') as view, \
                patch.object(scrim, 'upsert_persistent_message', new=AsyncMock(return_value=5)):
            manager.get_instance.return_value.get_team_data_manager.return_value = tdm
            await scrim._edit_scrim_dashboard(MagicMock())
        self.assertEqual(view.call_args.kwargs['scrim_weekday'], '목요일')


class RegistrationAroundNewYearTest(unittest.IsolatedAsyncioTestCase):
    async def test_deadline(self):
        tdm = TeamDataManager()
        tdm.scrim_month, tdm.scrim_day = 1, 1
        for now, is_open in (
            (_at(2026, 12, 31, 22), True),
            (_at(2027, 1, 1, 16, 59, 59), True),
            (_at(2027, 1, 1, 17), False),
        ):
            self.assertEqual(tdm.check_team_time_rules(now)[0], is_open, now)

    async def test_restriction_until_new_years_eve(self):
        """12-31까지인 제한은 1-1 스크림 신청(12-31 22시부터)에 적용하지 않음"""
        rows = [{'kind': '경고', 'released': False, 'until': '2026-12-31', 'target_id': '', 'target_name': '가'}]
        tdm = TeamDataManager()
        with patch.object(warning_manager.labs_ops, 'sanctions', return_value=rows), \
                patch.object(team_data_manager, 'BotManager') as manager:
            manager.get_instance.return_value.get_warning_manager.return_value = warning_manager.WarningManager()
            blocked = await tdm.find_restricted_members(_at(2026, 12, 31, 21, 59), [('가', '')])
            free = await tdm.find_restricted_members(_at(2026, 12, 31, 22), [('가', '')])
        self.assertEqual(blocked, [('가', '12월 31일 목요일')])
        self.assertEqual(free, [])

    def test_warning_before_deadline_counts_for_previous_year(self):
        day = warning_manager.WarningManager._get_warning_date
        self.assertEqual(day(_at(2027, 1, 1, 16, 59)), date(2026, 12, 31))
        self.assertEqual(day(_at(2027, 1, 1, 17)), date(2027, 1, 1))


class LabsLinkAroundNewYearTest(unittest.TestCase):
    def test_link_is_only_for_the_same_day(self):
        state = {'date': '2026-12-31', 'groups': ['A']}
        with patch.object(labs_api, 'load_state', return_value=state), \
                patch.object(labs_api, 'enabled', return_value=True):
            self.assertTrue(labs_api.linked_today('A', date(2026, 12, 31)))
            self.assertFalse(labs_api.linked_today('A', date(2027, 1, 1)))


if __name__ == '__main__':
    unittest.main()
