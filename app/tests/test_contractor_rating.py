import unittest

from _isolated_settings import isolated_settings

with isolated_settings():
    from services.contractor_rating import RatingPolicy, proximity_bonus


class ProximityBonusTests(unittest.TestCase):
    def test_fastest_gets_maximum(self):
        self.assertEqual(proximity_bonus(600, 600, 2400), 20.0)

    def test_slowest_gets_zero(self):
        self.assertEqual(proximity_bonus(2400, 600, 2400), 0.0)

    def test_middle_is_proportional(self):
        self.assertEqual(proximity_bonus(1500, 600, 2400), 10.0)

    def test_equal_times_get_equal_maximum(self):
        self.assertEqual(proximity_bonus(600, 600, 600), 20.0)

    def test_policy_defaults(self):
        policy = RatingPolicy()
        self.assertEqual(policy.max_proximity_bonus, 20.0)
        self.assertEqual(policy.neutral_score, 50.0)


if __name__ == "__main__":
    unittest.main()
