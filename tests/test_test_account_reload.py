import unittest
from unittest.mock import patch

from models.team_processor import TeamProcessor


class TestAccountListTest(unittest.TestCase):
    def test_reads_copy_every_time(self):
        tp = TeamProcessor.__new__(TeamProcessor)
        for accounts, expected in (({"신규테스트 ": 6000.5}, True), ({}, False), (None, False)):
            with self.subTest(accounts=accounts), patch("models.team_processor.labs_ops.tests", return_value=accounts):
                self.assertEqual(tp.is_test_account(" 신규테스트"), expected)


if __name__ == "__main__":
    unittest.main()
