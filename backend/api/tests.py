"""Unit tests for the spec's risk thresholds, load rules, and the route
recommendation preference order. Run: python manage.py test"""
from django.test import SimpleTestCase

from .risk import Risk, checkpoint_risk, rain_risk, recommend, snow_risk, summarise, wind_risk


class ThresholdTests(SimpleTestCase):
    def test_wind_boundaries(self):
        cases = [(0, Risk.LOW), (24.9, Risk.LOW), (25, Risk.MODERATE),
                 (34.9, Risk.MODERATE), (35, Risk.HIGH), (44.9, Risk.HIGH),
                 (45, Risk.SEVERE), (54.9, Risk.SEVERE), (55, Risk.NO_TRAVEL),
                 (80, Risk.NO_TRAVEL)]
        for mph, expected in cases:
            self.assertEqual(wind_risk(mph), expected, f"wind {mph}")

    def test_rain_boundaries(self):
        cases = [(0, Risk.LOW), (0.09, Risk.LOW), (0.10, Risk.MODERATE),
                 (0.24, Risk.MODERATE), (0.25, Risk.HIGH), (0.49, Risk.HIGH),
                 (0.50, Risk.SEVERE), (1.00, Risk.SEVERE), (1.01, Risk.NO_TRAVEL)]
        for rate, expected in cases:
            self.assertEqual(rain_risk(rate), expected, f"rain {rate}")

    def test_snow_boundaries(self):
        cases = [(0, Risk.LOW), (0.4, Risk.LOW), (0.5, Risk.MODERATE),
                 (0.9, Risk.MODERATE), (1.0, Risk.HIGH), (1.9, Risk.HIGH),
                 (2.0, Risk.SEVERE), (3.0, Risk.SEVERE), (3.1, Risk.NO_TRAVEL)]
        for rate, expected in cases:
            self.assertEqual(snow_risk(rate), expected, f"snow {rate}")


class CheckpointRiskTests(SimpleTestCase):
    def test_worst_condition_wins(self):
        # Calm wind, moderate rain, high snow -> High.
        self.assertEqual(checkpoint_risk(5, 0.15, 1.5, 10_000), Risk.HIGH)

    def test_no_travel_wind_any_load(self):
        self.assertEqual(checkpoint_risk(55, 0, 0, 0), Risk.NO_TRAVEL)
        self.assertEqual(checkpoint_risk(70, 0, 0, 45_000), Risk.NO_TRAVEL)

    def test_heavy_load_severe_wind_becomes_no_travel(self):
        self.assertEqual(checkpoint_risk(45, 0, 0, 30_001), Risk.NO_TRAVEL)
        self.assertEqual(checkpoint_risk(54, 0, 0, 35_000), Risk.NO_TRAVEL)
        # Exactly 30,000 lb is not ">30,000" -> stays Severe.
        self.assertEqual(checkpoint_risk(45, 0, 0, 30_000), Risk.SEVERE)
        self.assertEqual(checkpoint_risk(45, 0, 0, 20_000), Risk.SEVERE)

    def test_very_heavy_load_high_wind_becomes_severe(self):
        self.assertEqual(checkpoint_risk(35, 0, 0, 40_001), Risk.SEVERE)
        self.assertEqual(checkpoint_risk(44, 0, 0, 45_000), Risk.SEVERE)
        self.assertEqual(checkpoint_risk(35, 0, 0, 40_000), Risk.HIGH)

    def test_load_rules_do_not_downgrade_worse_weather(self):
        # Snow already No Travel; load rule must not soften it.
        self.assertEqual(checkpoint_risk(40, 0, 3.5, 45_000), Risk.NO_TRAVEL)


def _summary(no_travel=0, severe=0, high=0, avg=0.0, duration=3600):
    from .risk import RouteSummary
    return RouteSummary(no_travel, severe, high, avg, duration)


class RecommendationTests(SimpleTestCase):
    def test_fewest_severe_miles_wins_first(self):
        a = _summary(severe=50, high=0, avg=1.0, duration=3600)
        b = _summary(severe=25, high=200, avg=2.5, duration=7200)
        self.assertEqual(recommend([a, b]), 1)

    def test_no_travel_miles_rank_worse_than_severe(self):
        a = _summary(no_travel=10, severe=0)
        b = _summary(no_travel=0, severe=100)
        self.assertEqual(recommend([a, b]), 1)

    def test_then_high_miles_then_average_then_time(self):
        a = _summary(high=50, avg=0.5, duration=3600)
        b = _summary(high=25, avg=2.0, duration=7200)
        self.assertEqual(recommend([a, b]), 1)
        c = _summary(high=25, avg=1.0, duration=7200)
        d = _summary(high=25, avg=2.0, duration=3600)
        self.assertEqual(recommend([c, d]), 0)
        e = _summary(high=25, avg=1.0, duration=7200)
        f = _summary(high=25, avg=1.0, duration=3600)
        self.assertEqual(recommend([e, f]), 1)


class SummariseTests(SimpleTestCase):
    def test_distance_weighted_summary(self):
        checkpoints = [
            {"segment_miles": 25, "risk": Risk.LOW},
            {"segment_miles": 25, "risk": Risk.SEVERE},
            {"segment_miles": 10, "risk": Risk.HIGH},
            {"segment_miles": 0, "risk": Risk.NO_TRAVEL},  # destination point
        ]
        s = summarise(checkpoints, 7200)
        self.assertEqual(s.severe_miles, 25)
        self.assertEqual(s.high_miles, 10)
        self.assertEqual(s.no_travel_miles, 0)
        self.assertAlmostEqual(s.average_risk, (0 + 75 + 20) / 60, places=3)
