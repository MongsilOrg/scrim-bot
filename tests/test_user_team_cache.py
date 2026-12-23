import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from models import user_team_cache
from models.team_data import TeamData


class UserTeamCacheTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'user_team_cache.json'
        for name, value in (('CACHE_PATH', str(self.path)), ('_cache', None)):
            patcher = mock.patch.object(user_team_cache, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_saved_team_survives_restart(self):
        user_team_cache.save('1', TeamData(name='옛팀', players=['가']))
        user_team_cache.save('123', TeamData(name='Persist', players=['p1', 'p2', 'p3'], staff=['s1'], accounts={'p1': ['7']}))
        user_team_cache._cache = None

        self.assertEqual(user_team_cache.get('123'),
                         {'team_name': 'Persist', 'players': ['p1', 'p2', 'p3'], 'staff': ['s1'], 'accounts': {'p1': ['7']}})
        self.assertEqual(user_team_cache.get('1')['team_name'], '옛팀')

    def test_missing_or_corrupted_file_is_empty(self):
        self.assertIsNone(user_team_cache.get('123'))
        self.path.write_text('INVALID JSON{{{')
        user_team_cache._cache = None
        self.assertIsNone(user_team_cache.get('123'))


if __name__ == '__main__':
    unittest.main()
