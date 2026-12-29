import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from models import user_team_cache
from models.team_data import TeamData
from services import labs_api, labs_ops, labs_renames
from utils import scrim_history


def row(at, teams):
    return json.dumps({'date': at[:10], 'at': at, 'reserve': [], 'groups': [[
        {'registrant': registrant, 'staff': [], 'players': [{'name': name, 'discord_id': uid} for name, uid in players]}
        for registrant, players in teams
    ]]}, ensure_ascii=False) + '\n'


class RenamesCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'history.jsonl'
        self.cache = {}
        self.copy = {'seeds': [], 'renames': []}
        self.teams = {}
        self.sent = []
        self.reply = {'status': 'ok'}
        bot = mock.Mock()
        bot.get_team_data_manager.return_value = SimpleNamespace(teams=self.teams)
        bot.get_team_processor.return_value.is_test_account = lambda name: False

        async def request(method, path, body, accept=(200,)):
            self.sent.append(body)
            return self.reply

        for target in (
            mock.patch.object(scrim_history, 'HISTORY_FILE', str(self.path)),
            mock.patch.object(user_team_cache, '_cache', self.cache),
            mock.patch.object(labs_ops, 'copy', lambda: self.copy),
            mock.patch.object(labs_api, 'enabled', lambda: True),
            mock.patch.object(labs_api, 'request', request),
            mock.patch.object(labs_renames, 'BotManager', **{'get_instance.return_value': bot}),
            mock.patch.object(labs_renames, '_answered', set()),
        ):
            target.start()
            self.addCleanup(target.stop)

    def _history(self, *rows):
        self.path.write_text(''.join(rows), encoding='utf-8')

    def _team(self, **accounts):
        self.teams['알파팀'] = TeamData(name='알파팀', players=list(accounts), accounts={k: [v] for k, v in accounts.items()}, user_id='1')


class CheckTest(RenamesCase):
    async def test_old_name_in_the_seeds_is_sent_once(self):
        self._history(
            row('2026-12-01T17:00:00+09:00', [('1', [('옛이름', '2')])]),
            row('2026-12-05T17:00:00+09:00', [('1', [('옛이름', '2')])]),
        )
        self.copy['seeds'] = [{'team_name': '시드', 'players': ['옛이름', 'b', 'c']}]
        self._team(새이름='2')

        self.assertTrue(await labs_renames.check())
        self.assertTrue(await labs_renames.check())

        self.assertEqual(self.sent, [{'id': '2', 'name': '새이름', 'old': '옛이름', 'at': 1796457600000}])

    async def test_name_left_nowhere_is_not_sent(self):
        self._history(row('2026-12-01T17:00:00+09:00', [('1', [('옛이름', '2')])]))
        self._team(새이름='2')

        self.assertTrue(await labs_renames.check())
        self.assertEqual(self.sent, [])

    async def test_same_name_with_other_case_and_other_accounts_are_not_sent(self):
        self._history(row('2026-12-01T17:00:00+09:00', [('1', [('Name', '2'), ('남', '3')])]))
        self.copy['seeds'] = [{'team_name': '시드', 'players': ['Name', '남', 'c']}]
        self._team(name='2')

        await labs_renames.check()
        self.assertEqual(self.sent, [])

    async def test_failure_is_sent_again(self):
        self._history(row('2026-12-01T17:00:00+09:00', [('1', [('옛이름', '2')])]))
        self.cache['5'] = {'players': ['옛이름'], 'accounts': {'옛이름': ['2']}}
        self._team(새이름='2')

        for reply in (None, {'status': 'busy'}):
            self.reply = reply
            self.assertFalse(await labs_renames.check())
        self.reply = {'status': 'ok'}
        self.assertTrue(await labs_renames.check())
        self.assertTrue(await labs_renames.check())
        self.assertEqual(len(self.sent), 3)

    async def test_broken_history_line_is_skipped(self):
        self._history('{"at": 1}\n', '깨진 줄\n', row('2026-12-01T17:00:00+09:00', [('1', [('옛이름', '2')])]))
        self.assertEqual(list(labs_renames.history().names), ['2'])


class RefreshTest(RenamesCase):
    def setUp(self):
        super().setUp()
        self.copy['renames'] = [{'id': '2', 'from': '옛이름', 'to': '새이름', 'at': 1796457600000}]

    def test_linked_name_is_replaced(self):
        entry = {'team_name': '팀', 'players': ['가', '옛이름'], 'staff': [], 'accounts': {'옛이름': ['2']}}
        self.assertEqual(labs_renames.refresh('1', entry)['players'], ['가', '새이름'])
        self.assertEqual(entry['players'], ['가', '옛이름'])

    def test_name_taken_by_another_account_is_kept(self):
        entry = {'players': ['옛이름'], 'staff': [], 'accounts': {'옛이름': ['8']}}
        self.assertEqual(labs_renames.refresh('1', entry)['players'], ['옛이름'])

    def test_entry_without_accounts_uses_the_applicants_history(self):
        self._history(
            row('2026-12-01T17:00:00+09:00', [('1', [('옛이름', '2')])]),
            row('2026-12-09T17:00:00+09:00', [('4', [('옛이름', '8')])]),
        )
        for applicant, expected in (('1', '새이름'), ('4', '옛이름'), ('5', '옛이름')):
            self.assertEqual(labs_renames.refresh(applicant, {'players': ['옛이름'], 'staff': []})['players'], [expected])

    def test_person_who_went_back_keeps_the_old_name(self):
        self._history(
            row('2026-12-05T17:00:00+09:00', [('1', [('옛이름', '2')])]),
            row('2026-12-09T17:00:00+09:00', [('1', [('옛이름', '2')])]),
        )
        entry = {'players': ['옛이름'], 'staff': [], 'accounts': {'옛이름': ['2']}}
        self.assertEqual(labs_renames.refresh('1', entry)['players'], ['옛이름'])

    def test_new_name_is_not_repeated(self):
        entry = {'players': ['옛이름', '새이름'], 'staff': [], 'accounts': {'옛이름': ['2']}}
        self.assertEqual(labs_renames.refresh('1', entry)['players'], ['옛이름', '새이름'])

    def test_failure_keeps_the_saved_list(self):
        entry = {'players': ['옛이름'], 'staff': [], 'accounts': {'옛이름': ['2']}}
        with mock.patch.object(labs_ops, 'renames', side_effect=RuntimeError):
            self.assertIs(labs_renames.refresh('1', entry), entry)
