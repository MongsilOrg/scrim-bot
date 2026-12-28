import glob
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from models.team_backup import TeamBackup
from utils.helpers import KST


class BackupQuarantineTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, 'teams_backup.json')
        self.backup = TeamBackup(SimpleNamespace(BACKUP_FILE=self.path))

    def _write(self, text):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(text)

    def _corrupt_files(self):
        return glob.glob(self.path + '.corrupt-*')

    def test_unparsable_backup_is_renamed_not_deleted(self):
        self._write('{"_meta": {"scrim_day": 6')
        with self.assertLogs('scrim-bot.team_backup', level='ERROR'):
            self.assertFalse(self.backup.should_restore())
        self.assertFalse(os.path.exists(self.path))
        kept = self._corrupt_files()
        self.assertEqual(len(kept), 1)
        with open(kept[0], encoding='utf-8') as f:
            self.assertEqual(f.read(), '{"_meta": {"scrim_day": 6')

    def test_backup_without_meta_is_renamed(self):
        self._write(json.dumps({'teams': {}}))
        self.assertFalse(self.backup.should_restore())
        self.assertEqual(len(self._corrupt_files()), 1)

    def test_valid_backup_stays(self):
        self._write(json.dumps({'_meta': {'scrim_day': 6}}))
        self.assertTrue(self.backup.should_restore())
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(self._corrupt_files(), [])

    def test_load_failure_renames_backup(self):
        from models.team_data_manager import TeamDataManager

        mgr = TeamDataManager()
        mgr.BACKUP_FILE = self.path
        self._write(json.dumps({'_meta': {'scrim_day': 6}, 'teams': {'팀A': 'not-a-dict'}}))
        self.assertFalse(mgr.load_backup())
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(len(self._corrupt_files()), 1)

    def test_cancel_message_id_survives_backup_round_trip(self):
        from models.team_data_manager import TeamDataManager

        mgr = TeamDataManager()
        mgr.BACKUP_FILE = self.path
        mgr.scrim_day, mgr.scrim_month = 6, 10
        mgr.cancel_message_id = 777
        mgr.save_backup()

        restored = TeamDataManager()
        restored.BACKUP_FILE = self.path
        self.assertTrue(restored.load_backup())
        self.assertEqual(restored.cancel_message_id, 777)

    def test_update_time_of_an_old_backup_gets_a_date(self):
        from models import team_backup
        from models.team_data_manager import TeamDataManager

        now = datetime(2026, 12, 30, 0, 10, tzinfo=KST)
        cases = {
            '23:50': int(datetime(2026, 12, 29, 23, 50, tzinfo=KST).timestamp()),
            '00:05': int(datetime(2026, 12, 30, 0, 5, tzinfo=KST).timestamp()),
            '': None, '깨진 값': None, None: None,
        }
        for saved, expected in cases.items():
            self._write(json.dumps({'_meta': {'scrim_day': 6, 'last_success_time': saved}}))
            mgr = TeamDataManager()
            mgr.BACKUP_FILE = self.path
            with mock.patch.object(team_backup, 'get_current_kst_time', return_value=now):
                self.assertTrue(mgr.load_backup(), saved)
            self.assertEqual(mgr._last_success_at, expected, saved)

        mgr._last_success_at = 1798529400
        mgr.save_backup()
        restored = TeamDataManager()
        restored.BACKUP_FILE = self.path
        self.assertTrue(restored.load_backup())
        self.assertEqual(restored._last_success_at, 1798529400)

    def test_missing_backup_is_not_an_error(self):
        self.assertFalse(self.backup.should_restore())
        self.assertEqual(self._corrupt_files(), [])


if __name__ == '__main__':
    unittest.main()
