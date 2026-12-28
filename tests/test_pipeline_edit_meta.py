import unittest
from unittest import mock


class EditKeepsCreatedAtTest(unittest.IsolatedAsyncioTestCase):
    async def test_created_at_kept_and_updated_at_kst(self):
        from datetime import datetime

        from commands import team_pipeline
        from models.team_data import TeamData
        from utils.helpers import KST

        created = datetime(2026, 10, 5, 22, 30, tzinfo=KST)
        now = datetime(2026, 10, 6, 15, 0, tzinfo=KST)
        original = TeamData(name='알파팀', players=['a', 'b', 'c'], user_id='1', created_at=created)
        edited = TeamData(name='알파팀', players=['a', 'b', 'd'])

        bot = mock.Mock()
        mgr = bot.get_team_data_manager.return_value
        mgr.replace_team = mock.AsyncMock(return_value=(True, ''))
        mgr.get_team_data.return_value = original
        bot.get_client.return_value = None
        mgr.unverified_teams = set()
        interaction = mock.Mock()
        interaction.user.id = 1
        with mock.patch.object(team_pipeline, 'BotManager') as bm, \
                mock.patch.object(team_pipeline, '_validate_inputs', mock.AsyncMock(return_value=True)), \
                mock.patch.object(team_pipeline, '_validate_team_rules', mock.AsyncMock(return_value=(True, False))), \
                mock.patch.object(team_pipeline, '_fetch_team_mmr_or', mock.AsyncMock(return_value=0.0)), \
                mock.patch.object(team_pipeline.user_team_cache, 'save'), \
                mock.patch.object(team_pipeline, '_send_edit_result', mock.AsyncMock()), \
                mock.patch.object(team_pipeline, 'get_current_kst_time', return_value=now):
            bm.get_instance.return_value = bot
            await team_pipeline.process_team_edit(
                interaction,
                original_team_name='알파팀',
                original_team_data=original,
                new_team_data=edited,
                temp_message=mock.Mock(),
                is_roster_change=False,
            )

        saved = mgr.replace_team.call_args.args[1]
        self.assertIs(saved, edited)
        self.assertEqual(saved.created_at, created)
        self.assertEqual(saved.updated_at, now)
        self.assertEqual(saved.user_id, '1')


if __name__ == '__main__':
    unittest.main()
