import re
import unittest

from models.team_data import TeamData
from services import image_generator
from services.image_generator import IMAGE_HEIGHT, ImageGenerator, ImageHeader, _choose_layout, _layout_height, _rows_html, _split


def _row(team, marks=None):
    return _rows_html(ImageGenerator._team_texts([(team.name, team)], set(), {team.name: marks}))


class GroupImageMarksTest(unittest.TestCase):
    def test_row_without_marks_lists_the_roster_as_it_is(self):
        html = _row(TeamData(name='알파', players=['a1', 'a2', 'a3'], staff=['코치']))

        self.assertNotIn('joined', html)
        self.assertEqual(html.count('class="separator"'), 2)

    def test_sub_is_coloured_and_the_absent_player_stays(self):
        team = TeamData(name='알파', players=['a1', 'a2', '대타<1>'])
        html = _row(team, {'sub': ['대타<1>'], 'staff': [], 'out': ['a3']})

        names = re.findall(r'<span class="(player|joined)">(.*?)</span>', html)
        self.assertEqual(names, [('player', 'a1'), ('player', 'a2'), ('player', 'a3'), ('joined', '대타&lt;1&gt;')])

    def test_added_staff_is_coloured_after_the_staff_of_the_team(self):
        team = TeamData(name='알파', players=['a1', 'a2', 'a3'], staff=['코치'])
        html = _row(team, {'sub': [], 'staff': ['코치', '분석'], 'out': []})

        staff = html[html.index('class="staff"'):]
        self.assertIn('스태프 <span class="player">코치</span>', staff)
        self.assertIn('<span class="joined">분석</span>', staff)

    def test_marks_left_from_a_roster_changed_later_are_not_drawn_twice(self):
        team = TeamData(name='알파', players=['a1', 'a2', 'a3'])
        html = _row(team, {'sub': ['나간대타'], 'staff': [], 'out': ['a3']})

        self.assertNotIn('joined', html)
        self.assertEqual(html.count('a3'), 1)

    def test_marks_are_given_to_the_row_of_their_team_only(self):
        teams = [('알파', TeamData(name='알파', players=['a1'])), ('베타', TeamData(name='베타', players=['a1']))]
        html = ImageGenerator._create_mmr_html_template(
            teams, set(), server_info={'is_tournament': False}, marks={'베타': {'sub': ['a1'], 'out': ['빠진선수']}},
        )

        self.assertEqual(html.count('<span class="joined">a1</span>'), 1)
        self.assertEqual(html.count('빠진선수'), 1)


class MmrListTest(unittest.TestCase):
    def _teams(self, count, players=('시험선수1', '시험선수2', '시험선수3', '시험선수4')):
        return [(f'시험팀{i}', TeamData(name=f'시험팀{i}', players=list(players), mmr=9000 - i)) for i in range(count)]

    def _html(self, count, **options):
        return ImageGenerator._create_mmr_html_template(
            self._teams(count), set(), server_info={'is_tournament': False}, **options)

    def test_few_teams_are_one_table_with_column_names(self):
        html = self._html(9)

        self.assertEqual(html.count('<tr class="row">'), 9)
        self.assertIn('>MMR</th>', html)
        self.assertIn(f'font-size: {image_generator.TEAM_FONT}.0px', html)

    def test_many_teams_are_split_into_columns_in_rank_order(self):
        html = self._html(20)

        self.assertEqual(html.count('class="card"'), 20)
        ranks = [int(rank) for rank in re.findall(r'class="rank">(\d+)<', html)]
        self.assertEqual(ranks, list(range(1, 21)))
        self.assertEqual(html.count('class=gap'), 1)

    def test_columns_are_split_where_the_tallest_is_shortest(self):
        self.assertEqual(_split([3, 1, 1, 1, 1, 1], 2), [(0, 2), (2, 6)])
        self.assertEqual(_split([1] * 6, 3), [(0, 2), (2, 4), (4, 6)])

    def test_layout_fits_the_height_discord_shows_without_shrinking(self):
        for count in range(1, 44):
            teams = ImageGenerator._team_texts(self._teams(count), set(), None)
            columns, scale = _choose_layout(teams)
            self.assertLessEqual(_layout_height(teams, columns, scale), IMAGE_HEIGHT, count)
            self.assertGreaterEqual(scale, 1 if count <= 10 else 0.5, count)

    def test_group_image_stays_one_table(self):
        html = self._html(20, header=ImageHeader('A조'))

        self.assertEqual(html.count('<tr class="row">'), 20)
        self.assertNotIn('class="card"', html)

    def test_mmr_is_shown_without_decimals(self):
        teams = {'가': TeamData(name='가', players=['a'], mmr=7421.67), '나': TeamData(name='나', players=['a'])}
        texts = ImageGenerator._team_texts(list(teams.items()), set(), None)
        self.assertEqual([t.mmr for t in texts], ['7422', '미확인'])
        self.assertEqual(ImageGenerator._team_texts(list(teams.items()), {'가'}, None)[0].mmr, '점검')
