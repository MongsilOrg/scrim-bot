import re
import unittest

from models.team_data import TeamData
from services.image_generator import ImageGenerator, ImageHeader, _list_html, _rows_html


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

    def test_every_team_is_one_row_in_rank_order(self):
        for count in (1, 8, 23, 40):
            html = self._html(count)
            ranks = [int(rank) for rank in re.findall(r'<td class="rank">(\d+)<', html)]
            self.assertEqual(ranks, list(range(1, count + 1)))
            self.assertEqual(html.count('<tr class="row">'), count)

    def test_line_is_drawn_between_every_eight_teams(self):
        for count, lines in ((1, 0), (8, 0), (9, 1), (16, 1), (17, 2), (24, 2), (32, 3)):
            html = self._html(count)
            self.assertEqual(html.count('<tr class="cut">'), lines, count)
            for below in re.findall(r'<tr class="cut">.*?</tr><tr class="row"><td class="rank">(\d+)<', html):
                self.assertEqual(int(below) % 8, 1)

    def test_rows_are_lower_only_above_24_teams(self):
        self.assertIn('height: 36px', self._html(24))
        self.assertIn('height: 30px', self._html(25))

    def test_shorter_mmr_keeps_the_place_of_its_digits(self):
        teams = [(n, TeamData(name=n, players=['a1'], mmr=mmr)) for n, mmr in (('가', 9014), ('나', 980))]
        for table in (_list_html, _rows_html):
            html = table(ImageGenerator._team_texts(teams, set(), None))
            digits = [''.join(re.findall(r'class="digit">(.)<', cell))
                      for cell in re.findall(r'<td class="mmr">.*?</td>', html)]
            self.assertEqual(digits, ['9014', ' 980'])

    def test_seed_and_staff_have_their_own_columns(self):
        seeded = TeamData(name='알파', players=['a1'], staff=['코치', '분석'])
        seeded.is_seed, seeded.seed_name = True, 'A&B'
        unnamed = TeamData(name='베타', players=['b1'])
        unnamed.is_seed = True
        teams = [(t.name, t) for t in (seeded, unnamed, TeamData(name='감마', players=['c1']))]
        html = _list_html(ImageGenerator._team_texts(teams, set(), None))

        self.assertEqual(re.findall(r'<td class="seed">(.*?)</td>', html), ['A&amp;B', '시드', ''])
        self.assertEqual(html.count('>코치<'), 1)
        self.assertNotIn('스태프 ', html)

    def test_group_image_has_no_line_between_teams(self):
        html = self._html(20, header=ImageHeader('A조'))

        self.assertEqual(html.count('<tr class="row">'), 20)
        self.assertNotIn('<tr class="cut">', html)

    def test_mmr_is_shown_without_decimals(self):
        teams = {'가': TeamData(name='가', players=['a'], mmr=7421.67), '나': TeamData(name='나', players=['a'])}
        texts = ImageGenerator._team_texts(list(teams.items()), set(), None)
        self.assertEqual([t.mmr for t in texts], ['7422', '미확인'])
        self.assertEqual(ImageGenerator._team_texts(list(teams.items()), {'가'}, None)[0].mmr, '점검')
