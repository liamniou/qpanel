"""Run with: python -m unittest discover tests"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'app'))
import upgrade_gain  # noqa: E402

GB = 10 ** 9


def row(gain=1000, current_score=440000, current_size=20 * GB, release_size=25 * GB, **values):
    return SimpleNamespace(**{'season_number': None, 'release_episodes': None, 'current_files': 1, 'current_score': current_score,
                              'release_score': current_score + gain, 'current_size': current_size, 'release_size': release_size, **values})


def level(**values):
    return upgrade_gain.significance(row(**values))['level']


class UpgradeGainTest(unittest.TestCase):
    def test_level_follows_the_gain(self):
        gains = (6, 99, 100, 999, 1000, 9999, 10000, 99999, 100000, 1001029)
        self.assertEqual([level(gain=gain) for gain in gains], [1, 1, 2, 2, 3, 3, 4, 4, 5, 5])

    def test_same_size_is_negligible_whatever_the_gain(self):
        self.assertEqual(level(gain=999999, current_score=-555339, release_size=20 * GB), 1)
        self.assertEqual(level(gain=5000, release_size=20 * GB - 8_000_000), 3)  # 0.04%: SDR to Dolby Vision

    def test_nothing_to_compare_with(self):
        self.assertIsNone(upgrade_gain.significance(row(current_files=0)))
        self.assertIsNone(upgrade_gain.significance(row(release_score=None)))

    def test_smaller(self):
        self.assertTrue(upgrade_gain.is_smaller(row(release_size=17 * GB)))
        self.assertFalse(upgrade_gain.is_smaller(row(release_size=25 * GB)))
        self.assertFalse(upgrade_gain.is_smaller(row(release_size=20 * GB - 67)))

    def test_single_episode_is_not_smaller_than_its_season(self):
        self.assertFalse(upgrade_gain.is_smaller(row(release_size=2 * GB, season_number=2, release_episodes='Episode 4')))
        self.assertTrue(upgrade_gain.is_smaller(row(release_size=17 * GB, season_number=2, release_episodes='Season pack')))


if __name__ == '__main__':
    unittest.main()
