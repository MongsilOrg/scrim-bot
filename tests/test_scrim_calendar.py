import unittest
from datetime import date, datetime
from unittest import mock

from config import logging_config
from services import labs_ops, scrim_calendar
from utils.helpers import KST


def row(kind, start, end='', version=''):
    return {'kind': kind, 'start': start, 'end': end, 'version': version}


PATCHES = [row('patch', '2026-12-10', '2026-12-22', '13.9'), row('patch', '2026-12-23', '', '13.10')]


class ScrimCalendarTest(unittest.TestCase):
    def setUp(self):
        logging_config._log_once_at.clear()

    def info(self, when, *rows):
        with mock.patch.object(labs_ops, 'schedule', return_value=[*PATCHES, *rows]):
            info = scrim_calendar.get_server_info(datetime.fromisoformat(when).replace(tzinfo=KST))
        return info['is_tournament'], info['broadcast']

    def test_tournament_server_until_cup_on_older_version(self):
        cup = row('cup', '2026-12-25', '2026-12-27', '13.9')
        self.assertEqual(self.info('2026-12-22 12:00', cup), (False, True))
        # 22시부터는 다음 날 스크림 기준
        self.assertEqual(self.info('2026-12-22 22:00', cup), (True, True))
        self.assertEqual(self.info('2026-12-23 12:00', cup), (True, True))
        self.assertEqual(self.info('2026-12-24 12:00', cup), (True, False))
        self.assertEqual(self.info('2026-12-24 22:00', cup), (False, False))
        self.assertEqual(self.info('2026-12-27 12:00', cup), (False, True))

    def test_only_nearest_cup_decides_server(self):
        self.assertEqual(self.info('2026-12-23 12:00', row('masters', '2026-12-26', '2026-12-26', '13.10'), row('cup', '2026-12-30', '2026-12-30', '13.9')), (False, True))

    def test_kel_only_keeps_live_on_its_days(self):
        kel = row('kel', '2026-12-24', '2026-12-24', '13.9')
        cup = row('cup', '2026-12-26', '2026-12-26', '13.9')
        self.assertEqual(self.info('2026-12-23 12:00', kel), (False, True))
        self.assertEqual(self.info('2026-12-23 12:00', kel, cup), (True, True))
        self.assertEqual(self.info('2026-12-24 12:00', kel, cup), (False, True))

    def test_cup_without_end_lasts_one_day(self):
        self.assertEqual(self.info('2026-12-26 12:00', row('cup', '2026-12-25')), (False, True))

    def test_broken_rows_are_skipped(self):
        self.assertEqual(self.info('2026-12-23 12:00', {'kind': 'cup'}, row('cup', '없음'), row('cup', '2026-12-26', '2026-12-26', '?')), (False, True))

    def test_without_schedule_shows_live_and_raises_for_masters(self):
        with mock.patch.object(labs_ops, 'schedule', return_value=None):
            with self.assertLogs('scrim-bot.scrim_calendar', level='WARNING'):
                self.assertEqual(scrim_calendar.get_server_info()['operate'], '라이브 서버, 송출 가능')
            with self.assertRaises(RuntimeError):
                scrim_calendar.get_masters_dates(date(2026, 12, 1), date(2026, 12, 2))

    def test_masters_dates_clipped_without_patch_and_kel(self):
        rows = [*PATCHES, row('masters', '2026-12-08', '2026-12-11'), row('cup', '2026-12-13', '2026-12-20'), row('kel', '2026-12-12', '2026-12-12')]
        with mock.patch.object(labs_ops, 'schedule', return_value=rows):
            days = scrim_calendar.get_masters_dates(date(2026, 12, 10), date(2026, 12, 13))
        self.assertEqual(days, {date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 13)})


if __name__ == '__main__':
    unittest.main()
