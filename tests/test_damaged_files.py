import glob
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bot import events
from config.settings import settings
from models import role_requests, schedule_manager, user_team_cache
from models.team_data_manager import TeamDataManager
from models.team_data import TeamData
from services import labs_api, labs_logs
from utils import helpers


class DamagedFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, 'saved.json')
        self.addCleanup(helpers.damaged_files.clear)
        helpers.damaged_files.clear()

    def write(self, text):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(text)

    def assert_kept(self, text):
        kept = glob.glob(self.path + '.corrupt-*')
        self.assertEqual(len(kept), 1)
        with open(kept[0], encoding='utf-8') as f:
            self.assertEqual(f.read(), text)
        self.assertEqual(helpers.damaged_files, ['saved.json'])

    def test_role_requests_keep_original(self):
        self.write('{"panel_id": 1')
        with patch.object(role_requests, 'PATH', self.path), patch.object(role_requests, '_state', None):
            role_requests.set_panel_id(7)
        self.assert_kept('{"panel_id": 1')

    def test_labs_logs_queue_keeps_original(self):
        self.write('[{"key": "g:')
        with patch.object(settings, 'LABS_LOGS_PATH', self.path), patch.object(labs_logs, '_queue', None):
            labs_logs._push({'key': 'a'})
        self.assert_kept('[{"key": "g:')

    def test_labs_state_with_wrong_shape_is_kept(self):
        self.write('[]')
        with patch.object(settings, 'LABS_STATE_PATH', self.path):
            self.assertEqual(labs_api.load_state(), {})
        self.assert_kept('[]')

    def test_team_cache_keeps_original(self):
        self.write('INVALID')
        with patch.object(user_team_cache, '_cache', None), patch.object(user_team_cache, 'CACHE_PATH', self.path):
            user_team_cache.save('1', TeamData(name='a'))
        self.assert_kept('INVALID')

    def test_schedule_keeps_original_and_drops_half_read_values(self):
        text = json.dumps({'week_start': '2026-12-21T00:00:00+09:00', 'availability': {'1': [0]}, 'actual_deployments': []})
        self.write(text)
        with patch.object(schedule_manager, 'BACKUP_PATH', self.path):
            mgr = schedule_manager.ScheduleManager()
            self.assertFalse(mgr.load_backup())
            self.assertIsNone(mgr.week_start)
            self.assertEqual(mgr.availability, {})
        self.assert_kept(text)

    def test_missing_file_is_not_damaged(self):
        self.assertIsNone(helpers.load_json(self.path, dict))
        self.assertEqual(helpers.damaged_files, [])

    def test_team_backup_is_restored_all_or_nothing(self):
        mgr = TeamDataManager()
        mgr.BACKUP_FILE = self.path
        self.write(json.dumps({'_meta': {'scrim_day': 6, 'scrim_month': 1}, 'teams': {'팀A': 'not-a-dict'}}))
        self.assertFalse(mgr.load_backup())
        self.assertIsNone(mgr.scrim_day)
        self.assertEqual(mgr.teams, {})


class BootstrapAlertTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_resume_and_damaged_file_reach_operators(self):
        client = MagicMock()
        client.tree.sync = AsyncMock(return_value=[])
        manager = MagicMock()
        manager.get_team_data_manager.return_value.should_restore_backup.return_value = True
        helpers.damaged_files[:] = ['teams_backup.json']
        self.addCleanup(helpers.damaged_files.clear)
        dashboard = AsyncMock()
        with (
            patch.object(events, '_bootstrap_done', False),
            patch.object(events.BotManager, 'get_instance', return_value=manager),
            patch.object(events, '_resume_after_restore', AsyncMock(side_effect=RuntimeError('x'))),
            patch.object(events, 'setup_scrim_dashboard', dashboard),
            patch.object(events, 'setup_schedule_dashboard', AsyncMock()),
            patch.object(events, 'setup_role_request', AsyncMock()),
            patch.object(events, 'setup_ticket_cleanup'), patch.object(events, 'labs_api'),
            patch.object(events, 'labs_ops'), patch.object(events, 'key_sheet'),
            patch.object(events.alerts, 'send', new=AsyncMock()) as send,
        ):
            await events.bootstrap_on_ready(client)
        dashboard.assert_awaited_once()
        sent = [call.args[1].children[0].children[0].content for call in send.await_args_list]
        self.assertEqual(len(sent), 2)
        self.assertIn('조편성을 이어서', sent[0])
        self.assertIn('`teams_backup.json`', sent[1])


if __name__ == '__main__':
    unittest.main()
